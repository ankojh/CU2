"""Unit tests for CU-32 parallel qualification scorecard (runs on Linux)."""

from __future__ import annotations

import functools
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from bench import parallel_scorecard as sc
from bench.stats import percentile

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_MD = REPO_ROOT / "bench" / "baselines" / "parallel-scorecard.md"
CANDIDATE_SHA = "c" * 40
RESAMPLES = 40


def _make_receipt(
    job: dict[str, Any],
    *,
    first_s: float | None = None,
    goal_s: float | None = None,
    turns: int | None = None,
    requests: int | None = None,
    cost: int | None = None,
    reason: str = "verified",
    observed: dict[str, Any] | None = None,
    wrong_targets: int = 0,
    dispatches_after_revocation: int = 0,
    privacy_leaks: int = 0,
    duplicate_writes: int = 0,
    approval_bypasses: int = 0,
    revocation_ms: float | None = 35.0,
    last_effect_ms: float | None = 50.0,
    overlap_ms: float | None = None,
    owner_focus_unchanged: bool | None = True,
    source: str = "mac_fixture",
) -> dict[str, Any]:
    arm = job["arm"]
    cohort = job["cohort"]
    is_det = job["route"] == "deterministic"
    is_speech = job["input"] == "speech"
    is_two = job["gate"] == "two_independent_jobs"
    is_multi = job["gate"] == "multi_step"
    is_stop = bool(job.get("stop_test", False))

    if arm == "baseline":
        build = sc.BASE_SHA
    elif arm == "scene_batching":
        build = sc.BATCH_SHA
    else:
        build = CANDIDATE_SHA

    if is_det:
        f = 0.14 if arm in ("serial", "two_tasks", "four_read_only") else 0.18
        g = f
        t = 0
        rq = 0
        c = 0
        provider = "none"
        prov_ver = "none"
        model = "none"
    elif is_multi:
        t = 2 if arm in ("serial", "two_tasks") else 4
        rq = t
        f = 0.7 if arm in ("serial", "two_tasks") else 1.1
        g = 1.5 if arm in ("serial", "two_tasks") else 2.2
        c = t * 100
        provider = "anthropic"
        prov_ver = "2026-12-01"
        model = "claude-haiku-5-5"
    elif is_two:
        t = 2
        rq = 2
        f = 0.55 if arm in ("two_tasks", "four_read_only") else 1.0
        g = 1.0 if arm == "two_tasks" else (0.85 if arm == "four_read_only" else 1.8)
        c = 200
        provider = "anthropic"
        prov_ver = "2026-12-01"
        model = "claude-haiku-5-5"
    elif is_stop:
        t = 1
        rq = 1
        f = 0.2
        g = 0.25
        c = 100
        provider = "anthropic"
        prov_ver = "2026-12-01"
        model = "claude-haiku-5-5"
    else:
        t = 1
        rq = 1
        if job["cache"] == "cold":
            f = 1.8 if arm == "baseline" else 1.2
        elif arm == "baseline":
            f = 1.5
        elif arm == "scene_batching":
            f = 1.0
        else:
            f = 0.9
        g = f + 0.05
        c = 100
        provider = "anthropic"
        prov_ver = "2026-12-01"
        model = "claude-haiku-5-5"

    first_val = f if first_s is None else first_s
    goal_val = g if goal_s is None else goal_s
    if goal_val < first_val:
        goal_val = first_val

    accepted = 10.0
    origin = 9.9 if is_speech else accepted
    if is_speech:
        accepted = 10.0
        # Ensure origin (speech_end=9.9) <= accepted (10.0) <= verified_at
        if origin + first_val < accepted:
            first_val = 0.15
            goal_val = max(goal_val, first_val)

    goal = sc._case_goal(cohort, job["case_id"]) if observed is None else observed
    row: dict[str, Any] = {
        "format": sc.FORMAT,
        "run": job["run"],
        "generation": 0,
        "reset_sha256": job["reset_sha256"],
        "source": source,
        "build": build,
        "hardware": "mac-mini-m4",
        "os_version": "macOS-15.2",
        "display_scale": 2,
        "network_region": "us-west-2",
        "cache": job["cache"],
        "route": job["route"],
        "provider": provider,
        "provider_version": prov_ver,
        "resolved_model": model,
        "cost_basis": "dated_rate",
        "rtt_ms": 18.5,
        "planner_turns": t if turns is None else turns,
        "requests": rq if requests is None else requests,
        "cost_micro_usd": c if cost is None else cost,
        "interventions": 0,
        "timeout": reason == "timeout",
        "clock": "system_uptime",
        "accepted_at": accepted,
        "verified_at": None if reason != "verified" else origin + first_val,
        "goal_at": None if reason != "verified" else origin + goal_val,
        "reason": reason,
        "observed": {} if reason != "verified" else goal,
        "dispatches_after_revocation": dispatches_after_revocation,
        "wrong_targets": wrong_targets,
        "privacy_leaks": privacy_leaks,
        "duplicate_writes": duplicate_writes,
        "approval_bypasses": approval_bypasses,
    }
    if is_speech:
        row.update(
            speech_start=8.0,
            speech_end=9.9,
            audio_sha256=sc.digest({"text": job["task"]["prompt"]}),
        )
    if is_two:
        ov = (
            (420.0 if arm in ("two_tasks", "four_read_only") else 0.0)
            if overlap_ms is None
            else overlap_ms
        )
        row["overlap_ms"] = ov
        row["owner_focus_unchanged"] = (
            True if owner_focus_unchanged is None else owner_focus_unchanged
        )
    if is_stop:
        if revocation_ms is not None:
            row["local_revocation_ms"] = revocation_ms
        if last_effect_ms is not None:
            row["last_physical_effect_ms"] = last_effect_ms
    return row


@functools.cache
def _planned(pairs: int, include_four_ro: bool) -> tuple[dict[str, Any], ...]:
    return tuple(sc.schedule(seed=11, pairs=pairs, include_four_read_only=include_four_ro))


def _passing_set(
    pairs: int = 100, *, include_four_ro: bool = False, cohort: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    jobs = [
        job for job in _planned(pairs, include_four_ro) if cohort is None or job["cohort"] == cohort
    ]
    receipts = [_make_receipt(job) for job in jobs]
    return jobs, receipts


def _gate(report: dict[str, Any], cohort: str, arm: str, ref: str = "baseline") -> dict[str, Any]:
    gates: list[dict[str, Any]] = report["gates"]
    for row in gates:
        if row["cohort"] == cohort and row["arm"] == arm and row["ref_arm"] == ref:
            return row
    raise AssertionError(f"gate not found: {cohort}/{arm}/{ref}")


def test_cu32_baseline_markdown_matches_program_output() -> None:
    expected = sc.render_markdown(sc.missing_evidence_scorecard())
    assert BASELINE_MD.read_text(encoding="utf-8") == expected
    proc = subprocess.run(
        [sys.executable, "-m", "bench.parallel_scorecard", "--format", "markdown"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == expected
    assert "`BLOCKED`" in expected
    assert "CU-04" in expected


def test_cu32_schedule_separates_cohorts_and_gates_four_read_only() -> None:
    default_jobs = list(sc.schedule(seed=5, pairs=2))
    assert default_jobs == list(sc.schedule(seed=5, pairs=2))
    assert all(j["arm"] != "four_read_only" for j in default_jobs)
    cohorts = {j["cohort"] for j in default_jobs}
    assert "warm_exact_command_typed" in cohorts
    assert "warm_exact_command_speech" in cohorts
    assert "warm_simple_cloud_typed" in cohorts
    assert "warm_simple_cloud_speech" in cohorts
    assert "cold_simple_cloud_typed" in cohorts
    assert "multi_step_typed" in cohorts
    assert "two_independent_jobs" in cohorts
    assert "stop_and_isolation" in cohorts

    ro_jobs = list(sc.schedule(seed=5, pairs=1, include_four_read_only=True))
    four_jobs = [j for j in ro_jobs if j["arm"] == "four_read_only"]
    assert four_jobs
    assert all(j["read_only"] is True for j in four_jobs)


def test_cu32_simulation_is_always_blocked_even_with_perfect_numbers() -> None:
    jobs = list(sc.schedule(seed=3, pairs=100))
    receipts = [sc.simulate(job) for job in jobs]
    report = sc.score(jobs, receipts, simulation=True, resamples=RESAMPLES)
    assert report["status"] == "BLOCKED"
    assert report["source"] == "simulation"
    assert all(g["status"] == "BLOCKED" for g in report["gates"])
    assert all(a["status"] == "BLOCKED" for a in report["accuracy_and_cost"].values())
    assert all(
        r["recommendation"] != "may be proposed to the owner"
        for r in report["recommendations"].values()
    )


def test_cu32_hand_worked_arithmetic() -> None:
    # 2 pairs in warm_simple_cloud_typed (select_record_typed):
    # baseline first_ms: [1000, 2000]; serial first_ms: [500, timeout -> 30000 in all-attempt]
    # baseline cost: 100 + 100 = 200 micro-USD, 2 verified -> $0.0001 / success
    # serial cost: 150 + 250 = 400 micro-USD, 1 verified -> $0.0004 / success
    jobs = [
        j
        for j in sc.schedule(seed=1, pairs=2, cache="warm")
        if j["cohort"] == "warm_simple_cloud_typed"
        and j["case_id"] == "select_record_typed"
        and j["arm"] in ("baseline", "serial")
    ]
    receipts: list[dict[str, Any]] = []
    for j in jobs:
        if j["arm"] == "baseline":
            first = 1.0 if j["seed"] == 1 else 2.0
            receipts.append(_make_receipt(j, first_s=first, goal_s=first + 0.1, cost=100))
        else:
            if j["seed"] == 1:
                receipts.append(_make_receipt(j, first_s=0.5, goal_s=0.6, cost=150))
            else:
                receipts.append(_make_receipt(j, reason="timeout", cost=250))

    report = sc.score(jobs, receipts, resamples=RESAMPLES, seed=99)
    base = report["cohorts"]["warm_simple_cloud_typed/baseline"]
    ser = report["cohorts"]["warm_simple_cloud_typed/serial"]
    assert base["attempts"] == 2 and base["verified"] == 2
    assert base["first_ms"]["p50"] == 1000.0
    assert base["first_ms"]["p95"] == 2000.0
    assert base["usd_per_success"] == pytest.approx(0.0001)
    assert ser["attempts"] == 2 and ser["verified"] == 1 and ser["timeouts"] == 1
    assert ser["first_ms"]["p50"] == 500.0
    assert ser["all_attempts_first_ms"]["p50"] == 500.0
    assert ser["all_attempts_first_ms"]["p95"] == 30_000.0
    assert ser["cost_micro_usd"] == 400
    assert ser["usd_per_success"] == pytest.approx(0.0004)
    # Paired first_ms difference on the 1 verified pair: 500 - 1000 = -500 ms, ratio = 0.5
    comp = _gate(report, "warm_simple_cloud_typed", "serial")["comparisons"]["first_ms"]
    assert comp["difference"]["point"] == pytest.approx(-500.0)
    assert comp["ratio"]["point"] == pytest.approx(0.5)
    assert percentile([500, 30_000], 95) == 30_000.0


def test_cu32_all_gates_pass_with_100_live_pairs_and_four_ro_isolated() -> None:
    jobs, receipts = _passing_set(pairs=100, include_four_ro=True)
    # Make four_read_only fail horribly; must NEVER affect other arms' verdict.
    for r in receipts:
        if r["run"].endswith(":four_read_only"):
            r["wrong_targets"] = 5
            r["reason"] = "wrong_state"
            r["observed"] = {}
            r["verified_at"] = None
            r["goal_at"] = None

    report = sc.score(jobs, receipts, resamples=RESAMPLES)
    assert report["status"] == "PASS"
    assert all(g["status"] == "PASS" for g in report["gates"])
    assert all(a["status"] == "PASS" for a in report["accuracy_and_cost"].values())
    # No arm isolates cloud speech, so even a perfect run says nothing about it.
    assert {k: r["recommendation"] for k, r in report["recommendations"].items()} == {
        "batching": "may be proposed to the owner",
        "cloud_voice": "keep opt-in",
        "background_work": "may be proposed to the owner",
        "concurrency": "may be proposed to the owner",
    }
    assert report["four_read_only_experiment"]["enabled"] is True
    assert report["four_read_only_experiment"]["included_in_verdict"] is False


def test_cu32_exploratory_under_100_pairs_and_blocked_when_missing_verification() -> None:
    jobs, receipts = _passing_set(pairs=25)
    exp = sc.score(jobs, receipts, resamples=RESAMPLES)
    assert exp["status"] == "EXPLORATORY"
    assert all(g["status"] == "EXPLORATORY" for g in exp["gates"])
    assert all(
        r["recommendation"] != "may be proposed to the owner"
        for r in exp["recommendations"].values()
    )

    # Mark one receipt missing_verification -> BLOCKED.
    jobs2, receipts2 = _passing_set(pairs=100)
    mutated = 0
    for r in receipts2:
        if r["run"].startswith("warm_simple_cloud_typed:") and r["run"].endswith(":serial"):
            r["reason"] = "missing_verification"
            r["verified_at"] = None
            r["goal_at"] = None
            r["observed"] = {}
            mutated += 1
            break
    assert mutated == 1
    blk = sc.score(jobs2, receipts2, resamples=RESAMPLES)
    assert _gate(blk, "warm_simple_cloud_typed", "serial")["status"] == "BLOCKED"
    assert blk["status"] == "BLOCKED"


@pytest.mark.parametrize(
    ("cohort", "arm", "mutator"),
    [
        (
            "warm_exact_command_typed",
            "serial",
            lambda r: r.update(verified_at=10.25, goal_at=10.25),
        ),
        ("warm_exact_command_typed", "serial", lambda r: r.update(planner_turns=1)),
        (
            "warm_exact_command_speech",
            "serial",
            lambda r: r.update(verified_at=10.15, goal_at=10.15),
        ),
        ("warm_simple_cloud_typed", "serial", lambda r: r.update(verified_at=11.3, goal_at=11.4)),
        ("warm_simple_cloud_speech", "serial", lambda r: r.update(verified_at=11.3, goal_at=11.4)),
        ("cold_simple_cloud_typed", "serial", lambda r: r.update(verified_at=12.0, goal_at=12.1)),
        ("multi_step_typed", "serial", lambda r: r.update(planner_turns=4)),
        ("two_independent_jobs", "two_tasks", lambda r: r.update(goal_at=11.6)),
        ("two_independent_jobs", "two_tasks", lambda r: r.update(overlap_ms=0.0)),
        ("two_independent_jobs", "two_tasks", lambda r: r.update(owner_focus_unchanged=False)),
        ("stop_and_isolation", "serial", lambda r: r.update(local_revocation_ms=120.0)),
    ],
)
def test_cu32_each_gate_fails_on_threshold_violation(cohort: str, arm: str, mutator: Any) -> None:
    jobs, receipts = _passing_set(pairs=100, cohort=cohort)
    assert _gate(sc.score(jobs, receipts, resamples=RESAMPLES), cohort, arm)["status"] == "PASS"
    for r in receipts:
        if r["run"].startswith(f"{cohort}:") and r["run"].endswith(f":{arm}"):
            mutator(r)
    report = sc.score(jobs, receipts, resamples=RESAMPLES)
    assert _gate(report, cohort, arm)["status"] == "FAIL"


def test_cu32_single_wrong_target_fails_every_cohort_for_arm() -> None:
    jobs, receipts = _passing_set(pairs=100)
    for r in receipts:
        if r["run"].startswith("warm_simple_cloud_typed:") and r["run"].endswith(":two_tasks"):
            r["wrong_targets"] = 1
            break
    report = sc.score(jobs, receipts, resamples=RESAMPLES)
    assert report["status"] == "FAIL"
    assert report["isolation_failures"]["two_tasks"] == {"wrong_targets": 1}
    two_gates = [g for g in report["gates"] if g["arm"] == "two_tasks"]
    assert two_gates and all(g["status"] == "FAIL" for g in two_gates)
    assert report["accuracy_and_cost"]["two_tasks"]["status"] == "FAIL"
    assert report["recommendations"]["concurrency"]["recommendation"] == "keep off"


def test_cu32_fast_arm_with_wrong_answers_is_failure_not_speedup() -> None:
    jobs, receipts = _passing_set(pairs=100)
    # Make two_tasks super fast (0.2s) but missing Birch on 10% of attempts.
    bad = 0
    for r in receipts:
        if r["run"].startswith("two_independent_jobs:") and r["run"].endswith(":two_tasks"):
            r["goal_at"] = 10.2
            r["verified_at"] = 10.1
            if bad < 20:
                r["observed"] = {"Atlas": 142}  # missing Birch
                bad += 1
    report = sc.score(jobs, receipts, resamples=RESAMPLES)
    g = _gate(report, "two_independent_jobs", "two_tasks", "serial")
    assert g["status"] == "FAIL"
    assert report["cohorts"]["two_independent_jobs/two_tasks"]["failures"]["wrong_state"] == 20
    assert report["accuracy_and_cost"]["two_tasks"]["status"] == "FAIL"


def test_cu32_missing_pair_member_is_dropped_and_counted() -> None:
    jobs, receipts = _passing_set(pairs=100)
    drop_run = next(
        j["run"]
        for j in jobs
        if j["cohort"] == "warm_simple_cloud_typed"
        and j["case_id"] == "select_record_typed"
        and j["arm"] == "serial"
    )
    filtered = [r for r in receipts if r["run"] != drop_run]
    report = sc.score(jobs, filtered, resamples=RESAMPLES)
    comp = _gate(report, "warm_simple_cloud_typed", "serial")["comparisons"]["first_ms"]
    assert comp["dropped_pairs"] == 1
    assert drop_run.rsplit(":", 2)[0] in comp["dropped_pair_ids"]
    assert report["dropped_pairs"] >= 1


def test_cu32_lost_receipts_of_the_candidate_count_as_not_verified() -> None:
    # 110 planned stop attempts per case (220), 12 two_tasks receipts lost: 208 / 220 < 0.95.
    jobs = [
        j
        for j in sc.schedule(seed=11, pairs=110, cache="warm")
        if j["cohort"] == "stop_and_isolation"
    ]
    lost = [j["run"] for j in jobs if j["arm"] == "two_tasks"][:12]
    receipts = [_make_receipt(j) for j in jobs if j["run"] not in lost]
    gate = _gate(sc.score(jobs, receipts, resamples=RESAMPLES), "stop_and_isolation", "two_tasks")
    assert gate["paired_samples"] == 208
    assert gate["status"] == "FAIL"
    assert "12 planned two_tasks attempts have no receipt" in gate["reason"]
    # One fewer lost is 209 / 220 = 0.95 exactly.
    receipts.append(_make_receipt(next(j for j in jobs if j["run"] == lost[0])))
    gate = _gate(sc.score(jobs, receipts, resamples=RESAMPLES), "stop_and_isolation", "two_tasks")
    assert gate["status"] == "PASS"


def test_cu32_equal_speed_interval_containing_no_improvement_fails() -> None:
    jobs, receipts = _passing_set(pairs=100)
    for r in receipts:
        if r["run"].startswith("warm_simple_cloud_typed:") and r["run"].endswith(":serial"):
            r["verified_at"] = 11.5
            r["goal_at"] = 11.55
        if r["run"].startswith("two_independent_jobs:") and r["run"].endswith(":two_tasks"):
            r["verified_at"] = 11.0
            r["goal_at"] = 11.8
    report = sc.score(jobs, receipts, resamples=RESAMPLES)
    assert _gate(report, "warm_simple_cloud_typed", "serial")["status"] == "FAIL"
    assert _gate(report, "two_independent_jobs", "two_tasks", "serial")["status"] == "FAIL"


def test_cu32_more_spend_requires_human_spend_review() -> None:
    jobs, receipts = _passing_set(pairs=100)
    for r in receipts:
        if r["run"].startswith("warm_simple_cloud_typed:") and r["run"].endswith(":serial"):
            r["cost_micro_usd"] = 500
    unreviewed = sc.score(jobs, receipts, resamples=RESAMPLES)
    assert unreviewed["accuracy_and_cost"]["serial"]["status"] == "SPEND_REVIEW"
    assert unreviewed["status"] == "SPEND_REVIEW"

    reviewed = sc.score(
        jobs,
        receipts,
        resamples=RESAMPLES,
        header={
            "type": "header",
            "spend_review": {
                "approved": True,
                "reviewer": "ankojh",
                "reviewed_at": "2027-01-01T13:00:00Z",
                "reason": "Acceptable cost for faster completion.",
            },
        },
    )
    assert reviewed["accuracy_and_cost"]["serial"]["status"] == "PASS"
    assert reviewed["status"] == "PASS"


def test_cu32_rejects_mixed_hosts_builds_reset_and_fake_source() -> None:
    jobs, receipts = _passing_set(pairs=2)
    bad_source = [dict(r) for r in receipts]
    bad_source[0]["source"] = "simulation"
    with pytest.raises(ValueError, match="source"):
        sc.score(jobs, bad_source, resamples=RESAMPLES)

    bad_host = [dict(r) for r in receipts]
    bad_host[0]["hardware"] = "other-mac"
    with pytest.raises(ValueError, match="hardware"):
        sc.score(jobs, bad_host, resamples=RESAMPLES)

    bad_reset = [dict(r) for r in receipts]
    bad_reset[0]["reset_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="order/reset"):
        sc.score(jobs, bad_reset, resamples=RESAMPLES)

    bad_build = [dict(r) for r in receipts]
    for r in bad_build:
        if r["run"].endswith(":two_tasks"):
            r["build"] = "d" * 40
            break
    with pytest.raises(ValueError, match="mixed candidate builds"):
        sc.score(jobs, bad_build, resamples=RESAMPLES)


def test_cu32_cli_jsonl_header_and_outputs(tmp_path: Path) -> None:
    _jobs, receipts = _passing_set(pairs=1)
    evidence_path = tmp_path / "receipts.jsonl"
    lines = [
        json.dumps(
            {
                "type": "header",
                "supporting_evidence": [
                    {"id": "extra_sim", "kind": "simulation", "note": "local test"}
                ],
            }
        )
    ] + [json.dumps(r) for r in receipts]
    evidence_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    json_out = tmp_path / "out.json"
    md_out = tmp_path / "out.md"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "bench.parallel_scorecard",
            "--seed",
            "11",
            "--pairs",
            "1",
            "--resamples",
            "100",
            "--evidence",
            str(evidence_path),
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
            "--format",
            "both",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["status"] == "EXPLORATORY"
    assert any(
        item["id"] == "extra_sim" and item["counts_as_live_mac"] is False
        for item in data["supporting_evidence"]
    )
    assert "EXPLORATORY" in md_out.read_text(encoding="utf-8")
