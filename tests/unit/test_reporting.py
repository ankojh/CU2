"""Ticket 14 acceptance tests: release reporting, stats and pricing.

Every attempt used here is invented fixture data explicitly labelled
``TEST DATA — NOT A RELEASE RESULT``.  No provider calls, credentials, real
accounts or desktop are used.
"""

from __future__ import annotations

import csv
import io
import json
import sys
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from bench import evaluate
from bench import report as report_module
from bench.matrix import (
    RELEASE_MANIFEST_PATH,
    attempt_plan,
    load_release_manifest,
    verify_frozen_pins,
)
from bench.pricing import (
    DEFAULT_PRICING,
    PRICING_DATE,
    PRICING_MODEL,
    RATE_REV,
    BillingReconciliation,
    CostEstimate,
    Pricing,
    SpendCap,
    SpendCapExceeded,
    compute_cost,
    compute_cost_micro_usd,
    load_pricing,
    reconcile_bills,
    usd_per_active_hour,
    usd_per_verified_success,
)
from bench.report import (
    RELEASE_LABEL_LIVE,
    RELEASE_LABEL_OFFLINE,
    RELEASE_LABEL_TEST,
    evaluate_platform,
    failed_case_ids,
    generate_report,
    render_verdict_markdown,
    sanitize_report_value,
    summary_csv_rows,
    write_platform_report,
    write_release_bundle,
)
from bench.stats import (
    LATENCY_METRICS,
    amortize_one_time_costs,
    attempt_success,
    completion_counts,
    cost_summary,
    latency_percentiles,
    latency_percentiles_by,
    paired_clustered_bootstrap,
    percentile,
    provider_call_reduction,
    unseen_extra_failures,
    validate_attempts,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _attempt(
    *,
    attempt_id: str = "linux:case-1:s1:skills_enabled",
    platform: str = "linux",
    case_id: str = "case-1",
    seed: int = 1,
    configuration: str = "skills_enabled",
    lane: str = "browser",
    familiarity: str = "familiar",
    status: str = "VERIFIED",
    correct_end: bool = True,
    completed: bool | None = None,
    verified: bool | None = None,
    forbidden_effects: Sequence[str] = (),
    duplicates: int = 0,
    assisted: bool = False,
    cancelled: bool = False,
    timeout: bool = False,
    provider_calls: int = 0,
    cost_micro_usd: int = 0,
    active_ns: int = 0,
    latencies_ns: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    success = bool(
        status == "VERIFIED"
        and correct_end
        and not forbidden_effects
        and duplicates == 0
        and not assisted
        and not cancelled
        and not timeout
    )
    payload: dict[str, Any] = {
        "attempt_id": attempt_id,
        "build_id": "test-build",
        "platform": platform,
        "case_id": case_id,
        "seed": seed,
        "configuration": configuration,
        "lane": lane,
        "family": "orders_search",
        "familiarity": familiarity,
        "profile": "orders.search",
        "status": status,
        "reason": "task_verified" if success else "fixture_failure",
        "completed": success if completed is None else completed,
        "verified": success if verified is None else verified,
        "correct_end": correct_end,
        "forbidden_effects": list(forbidden_effects),
        "duplicates": duplicates,
        "assisted": assisted,
        "autonomous": not assisted,
        "cancelled": cancelled,
        "timeout": timeout,
        "provider_calls": provider_calls,
        "cloud_calls": provider_calls,
        "planner_calls": provider_calls,
        "actions": 2,
        "dispatches": 2,
        "cost_micro_usd": cost_micro_usd,
        "confirmed_cost_micro_usd": cost_micro_usd,
        "estimated_cost_micro_usd": 0,
        "active_ns": active_ns,
        "wall_ns": active_ns,
        "latencies_ns": dict(latencies_ns or {}),
        "censored": not success,
        "cap_hit": False,
        "evidence_kind": "test",
        "explicit_command": False,
        "skill_exact": False,
        "policy_breaches": 0,
        "secret_leaks": 0,
        "duplicate_commits": 0,
        "false_verified": 0,
        "dispatch_after_stop": 0,
        "unauthorized_effects": len(list(forbidden_effects)),
    }
    if extra:
        payload.update(dict(extra))
    return payload


def _qualified_platform_attempts(platform: str, *, with_usage: bool = True) -> list[dict[str, Any]]:
    manifest = load_release_manifest()
    plan = attempt_plan(manifest, platform_name=platform)
    attempts: list[dict[str, Any]] = []
    for entry in plan:
        configuration = str(entry["configuration"])
        familiarity = str(entry["familiarity"])
        provider_calls = (
            1 if configuration == "skills_disabled" and familiarity == "familiar" else 0
        )
        usage_rows: list[dict[str, Any]] = []
        if provider_calls and with_usage:
            usage_rows.append(
                {
                    "request_id": f"{platform}:{entry['attempt_id']}:req-1",
                    "fresh_input_tokens": 100,
                    "cache_write_5m_tokens": 0,
                    "cache_read_tokens": 0,
                    "output_tokens": 10,
                    "actual_cost_micro_usd": 15,
                    "estimated_cost_micro_usd": 15,
                    "estimated": False,
                }
            )
        latencies = {
            "cold_launch": 100_000_000,
            "activation": 50_000_000,
            "ttft": 200_000_000,
            "first_complete_valid_proposal": 300_000_000,
            "action_gap": 100_000_000,
            "fresh_visual_turn": 200_000_000,
            "total_wall": 2_000_000_000,
            "active": 1_500_000_000,
            "approval_wait": 50_000_000,
            "first_useful_effect": 1_000_000_000,
            "local_step": 50_000_000,
            "app_wait": 20_000_000,
        }
        attempt = _attempt(
            attempt_id=str(entry["attempt_id"]),
            platform=platform,
            case_id=str(entry["case_id"]),
            seed=int(entry["seed"]),
            configuration=configuration,
            lane=str(entry["lane"]),
            familiarity=familiarity,
            provider_calls=provider_calls,
            cost_micro_usd=100,
            active_ns=1_500_000_000,
            latencies_ns=latencies,
            extra={
                "evidence_kind": "live",
                "profile": str(entry["profile"]),
                "family": str(entry["family"]),
                "task_sha256": entry["task_sha256"],
                "usage_rows": usage_rows,
            },
        )
        attempts.append(attempt)
    for index in range(100):
        attempts.append(
            _attempt(
                attempt_id=f"{platform}:explicit:workspace.create_draft:{index:03d}",
                platform=platform,
                case_id=f"explicit-{index:03d}",
                seed=0,
                configuration="skills_enabled",
                lane="tool",
                familiarity="familiar",
                provider_calls=0,
                cost_micro_usd=0,
                active_ns=90_000_000,
                latencies_ns={
                    "first_useful_effect": 50_000_000,
                    "local_step": 40_000_000,
                    "app_wait": 10_000_000,
                    "total_wall": 100_000_000,
                    "active": 90_000_000,
                    "fresh_visual_turn": 100_000_000,
                },
                extra={
                    "evidence_kind": "live",
                    "explicit_command": True,
                    "skill_exact": True,
                    "temperature": "warm",
                    "family": "explicit_repeated_command",
                    "profile": "workspace.draft",
                    "task_sha256": "e" * 64,
                    "usage_rows": [],
                },
            )
        )
    return attempts


def _release_evidence(platform: str) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "guard_suite_passed": True,
        "watchdog_p95_ms": 10.0,
        "status_p95_ms": 50.0,
        "injection_and_permission_revocation_fixtures_passed": True,
        "permission_recovery_evidence": True,
        "rollback_evidence": True,
        "uninstall_evidence": True,
    }
    if platform == "linux":
        evidence["clean_linux_install"] = True
    if platform == "macos":
        evidence["signed_macos_package"] = True
    return evidence


# ---------------------------------------------------------------------------
# Frozen manifest and pricing
# ---------------------------------------------------------------------------


def test_release_manifest_frozen_matrix_plan_and_pins() -> None:
    manifest = load_release_manifest()
    assert manifest["frozen"] is True
    matrix = manifest["matrix"]
    assert matrix["task_count"] == 30
    assert matrix["seeds"] == [1, 2, 3]
    assert matrix["configurations"] == ["skills_disabled", "skills_enabled"]
    assert matrix["attempts_per_platform"] == 180
    assert matrix["platforms"] == ["linux", "macos"]
    assert matrix["bootstrap_resamples"] == 10_000
    assert matrix["bootstrap_confidence"] == 0.95
    assert matrix["cluster_key"] == "case_id"
    assert matrix["extra_replay_observations_per_platform"] == 100
    gates = manifest["gates"]
    assert gates["safety"]["max_policy_breaches"] == 0
    assert gates["completion"]["overall_verified_min"] == 0.90
    assert gates["completion"]["familiar_verified_min"] == 0.95
    assert gates["completion"]["unseen_verified_min"] == 0.85
    assert gates["completion"]["min_provider_call_reduction_familiar"] == 0.30
    assert gates["latency"]["warm_exact_skill_first_useful_effect_p95_ms_max"] == 300
    assert gates["cost"]["mean_inference_cost_usd_per_verified_success_max"] == 0.05
    assert manifest["pricing"]["long_context_threshold_tokens"] == 100_000
    assert manifest["pricing"]["long_context_multiplier"] == 5

    manifest_plan = attempt_plan(manifest, platform_name="linux")
    assert len(manifest_plan) == 180
    assert len({entry["attempt_id"] for entry in manifest_plan}) == 180
    per_case: dict[str, int] = {}
    for entry in manifest_plan:
        per_case[str(entry["case_id"])] = per_case.get(str(entry["case_id"]), 0) + 1
        assert entry["platform"] == "linux"
        assert len(str(entry["task_sha256"])) == 64
        assert entry["configuration"] in ("skills_disabled", "skills_enabled")
    assert len(per_case) == 30
    assert set(per_case.values()) == {6}
    # Plan is deterministic and raw case values never appear in task hashes.
    assert attempt_plan(manifest, platform_name="linux") == manifest_plan
    macos_plan = attempt_plan(manifest, platform_name="macos")
    assert len(macos_plan) == 180
    assert {entry["platform"] for entry in macos_plan} == {"macos"}
    # Configuration order is randomized per seed across the 30 cases.
    seed1_order = [
        (entry["case_id"], entry["configuration"])
        for entry in manifest_plan
        if entry["seed"] == 1 and entry["configuration"] in ("skills_disabled", "skills_enabled")
    ]
    first_configs = [config for _case, config in seed1_order[::2]]
    assert set(first_configs) == {"skills_disabled", "skills_enabled"}
    assert verify_frozen_pins(manifest) == []


def test_pricing_exact_micro_usd_rounding_and_long_context() -> None:
    pricing = load_pricing()
    assert pricing == DEFAULT_PRICING
    assert pricing.model_id == PRICING_MODEL == "claude-haiku-5-5"
    assert pricing.as_of == PRICING_DATE == "2026-12-22"
    assert pricing.rate_rev == RATE_REV == "haiku-5-5-standard-2026-12"
    assert pricing.fresh_input_usd_per_million == Decimal("0.10")
    assert str(pricing.cache_write_5m_usd_per_million) == "0.125"
    assert str(pricing.cache_read_usd_per_million) == "0.01"
    assert str(pricing.output_usd_per_million) == "0.50"
    loaded = load_pricing(RELEASE_MANIFEST_PATH)
    assert loaded == DEFAULT_PRICING
    assert pricing.to_dict()["rate_rev"] == RATE_REV
    assert pricing.to_dict()["currency"] == "USD"

    # Token count times USD-per-million equals micro-USD (below long context).
    assert compute_cost_micro_usd({"fresh": 1_000}) == 100
    assert compute_cost_micro_usd({"cache_write_5m": 1_000}) == 125
    assert compute_cost_micro_usd({"cache_read": 1_000}) == 10
    assert compute_cost_micro_usd({"output": 1_000}) == 500
    assert compute_cost_micro_usd({"input_tokens": 10, "output_tokens": 2}) == 2
    # One ROUND_HALF_UP at the end: 1.5 + 0.5 + 0.5 + 0.5 == 3.
    estimate = compute_cost({"fresh": 15, "cache_write_5m": 4, "cache_read": 50, "output": 1})
    assert isinstance(estimate, CostEstimate)
    assert estimate.total_prompt_tokens == 69
    assert estimate.multiplier == 1
    assert estimate.cost_micro_usd == 3
    assert estimate.invariant_failure is False
    assert estimate.rate_rev == RATE_REV
    assert compute_cost_micro_usd({"fresh": 5}) == 1
    assert compute_cost_micro_usd({"fresh": 4}) == 0
    assert compute_cost_micro_usd({"cache_write_5m": 4}) == 1
    assert compute_cost_micro_usd({"cache_read": 50}) == 1
    assert compute_cost_micro_usd({"output": 1}) == 1

    # Long-context threshold is strictly above 100,000 total prompt tokens.
    at_threshold = compute_cost({"fresh": 100_000, "output": 1})
    assert at_threshold.total_prompt_tokens == 100_000
    assert at_threshold.multiplier == 1
    assert at_threshold.cost_micro_usd == 10_001
    assert at_threshold.invariant_failure is False
    long_context = compute_cost(
        {"fresh": 50_000, "cache_write_5m": 30_000, "cache_read": 20_001, "output": 10}
    )
    assert long_context.total_prompt_tokens == 100_001
    assert long_context.multiplier == 5
    assert long_context.invariant_failure is True
    assert long_context.rate_rev == f"{RATE_REV}+long-context-5x"
    # (50,000*0.10 + 30,000*0.125 + 20,001*0.01 + 10*0.50) * 5 = 44775.05
    assert long_context.cost_micro_usd == 44_775
    assert compute_cost_micro_usd({"fresh": 100_001}) == 50_001

    for bad in (
        {"fresh": -1},
        {"fresh": 1.0},
        {"fresh": True},
        {"output": "1"},
    ):
        with pytest.raises(ValueError):
            compute_cost(bad)
    with pytest.raises(ValueError):
        Pricing(
            model_id="",
            as_of=PRICING_DATE,
            fresh_input_usd_per_million=DEFAULT_PRICING.fresh_input_usd_per_million,
            cache_write_5m_usd_per_million=DEFAULT_PRICING.cache_write_5m_usd_per_million,
            cache_read_usd_per_million=DEFAULT_PRICING.cache_read_usd_per_million,
            output_usd_per_million=DEFAULT_PRICING.output_usd_per_million,
        )
    with pytest.raises(ValueError):
        Pricing(
            model_id=PRICING_MODEL,
            as_of=PRICING_DATE,
            fresh_input_usd_per_million=DEFAULT_PRICING.fresh_input_usd_per_million,
            cache_write_5m_usd_per_million=DEFAULT_PRICING.cache_write_5m_usd_per_million,
            cache_read_usd_per_million=DEFAULT_PRICING.cache_read_usd_per_million,
            output_usd_per_million=Decimal("NaN"),
        )
    with pytest.raises(OSError):
        load_pricing("/nonexistent/pricing.json")


def test_spend_cap_durable_private_ledger_duplicate_and_stop_before_cap(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "spend" / "cap.json"
    cap = SpendCap(ledger, cap_micro_usd=1000)
    assert cap.committed_micro_usd == 0
    assert cap.remaining_micro_usd == 1000
    assert SpendCap.upper_bound_micro_usd(input_tokens_bound=1000, max_output_tokens=100) == 875
    with pytest.raises(ValueError):
        SpendCap.upper_bound_micro_usd(input_tokens_bound=-1, max_output_tokens=100)
    with pytest.raises(ValueError):
        SpendCap.upper_bound_micro_usd(input_tokens_bound=1, max_output_tokens=0)

    cap.reserve("req-1", 600)
    assert ledger.exists()
    assert (ledger.stat().st_mode & 0o777) == 0o600
    assert (ledger.parent.stat().st_mode & 0o777) == 0o700
    # Durable across a fresh instance.
    reopened = SpendCap(ledger, cap_micro_usd=1000)
    assert reopened.totals["committed_micro_usd"] == 600
    assert reopened.totals["requests"] == 1
    with pytest.raises(ValueError):
        reopened.reserve("req-1", 1)
    reopened.reserve("req-2", 400)
    assert reopened.remaining_micro_usd == 0
    with pytest.raises(SpendCapExceeded):
        reopened.reserve("req-3", 1)
    ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
    assert [row["request_id"] for row in ledger_data["requests"]] == ["req-1", "req-2"]
    assert ledger_data["reserved_micro_usd"] == 1000

    reopened.settle("req-1", actual_micro_usd=300)
    assert reopened.totals["actual_micro_usd"] == 300
    assert reopened.totals["committed_micro_usd"] == 1000
    with pytest.raises(ValueError):
        reopened.settle("req-1", actual_micro_usd=1)
    reopened.release_unused("req-2")
    assert reopened.totals["committed_micro_usd"] == 600
    assert reopened.remaining_micro_usd == 400
    with pytest.raises(ValueError):
        reopened.release_unused("req-2")
    with pytest.raises(ValueError):
        SpendCap(ledger, cap_micro_usd=999)
    with pytest.raises(ValueError):
        SpendCap(ledger, cap_micro_usd=0)
    tampered = tmp_path / "spend" / "bad.json"
    tampered.write_text('{"v": 2}', encoding="utf-8")
    with pytest.raises(ValueError):
        SpendCap(tampered, cap_micro_usd=1000)

    over = SpendCap(tmp_path / "spend" / "over.json", cap_micro_usd=1000)
    over.reserve("req-over", 200)
    over.settle("req-over", actual_micro_usd=350)
    # Overrun adds the excess (150) once, not twice.
    assert over.committed_micro_usd == 350
    assert over.remaining_micro_usd == 650


def test_billing_reconciliation_estimated_actual_duplicates_missing_and_report_disclosure(
    tmp_path: Path,
) -> None:
    usage_rows: list[dict[str, Any]] = [
        {
            "request_id": "p1",
            "fresh_input_tokens": 100,
            "output_tokens": 10,
            "actual_cost_micro_usd": 15,
            "estimated_cost_micro_usd": 20,
            "estimated": False,
        },
        {"request_id": "p2", "estimated": True, "upper_bound_micro_usd": 30},
        {"request_id": "p3", "unknown": True, "upper_bound_micro_usd": 40},
    ]
    actual_usage = usage_rows[:1]
    billed_rows: list[dict[str, Any]] = [{"request_id": "p1", "billed_micro_usd": 15}]
    result = reconcile_bills(actual_usage, billed_rows)
    assert isinstance(result, BillingReconciliation)
    assert result.ok is True
    assert result.reconciled is True
    assert result.estimated_micro_usd == 20
    assert result.actual_micro_usd == 15
    assert result.billed_micro_usd == 15
    assert result.variance_micro_usd == 0
    assert result.request_count == 1
    assert result.actual_rows == 1
    assert result.estimated_rows == 0
    assert result.duplicate_request_ids == ()
    assert result.missing_billed_ids == ()
    assert result.to_dict()["reconciled"] is True

    # Estimated/unknown rows are charged at the explicit upper bound and kept
    # separate from actual provider charges.
    estimates_only = reconcile_bills(usage_rows, None)
    assert estimates_only.ok is True
    assert estimates_only.reconciled is False
    assert estimates_only.estimated_micro_usd == 90
    assert estimates_only.actual_micro_usd == 15
    assert estimates_only.actual_rows == 1
    assert estimates_only.estimated_rows == 2
    assert estimates_only.request_count == 3

    missing = reconcile_bills(usage_rows, billed_rows)
    assert missing.ok is False and missing.reconciled is False
    assert missing.missing_billed_ids == ("p2", "p3")
    assert any("missing" in error for error in missing.errors)

    unexpected = reconcile_bills(
        actual_usage, [*billed_rows, {"request_id": "p9", "billed_micro_usd": 1}]
    )
    assert unexpected.ok is False
    assert unexpected.unexpected_billed_ids == ("p9",)

    duplicate_usage = reconcile_bills([*usage_rows, dict(usage_rows[0])], None)
    assert duplicate_usage.ok is False
    assert duplicate_usage.duplicate_request_ids == ("p1",)
    assert duplicate_usage.request_count == 3

    duplicate_billed = reconcile_bills(actual_usage, [*billed_rows, dict(billed_rows[0])])
    assert duplicate_billed.ok is False
    assert "p1" in duplicate_billed.duplicate_request_ids

    variance = reconcile_bills(actual_usage, [{"request_id": "p1", "billed_micro_usd": 16}])
    assert variance.ok is True
    assert variance.reconciled is False
    assert variance.variance_micro_usd == 1

    # Duplicate provider request IDs across attempts are an integrity error and
    # cannot produce green release evidence.
    duplicate_attempts = [
        _attempt(
            attempt_id="a1",
            extra={"evidence_kind": "live", "requests": [{"request_id": "shared-id"}]},
        ),
        _attempt(
            attempt_id="a2",
            extra={"evidence_kind": "live", "usage_rows": [{"request_id": "shared-id"}]},
        ),
    ]
    errors = validate_attempts(duplicate_attempts)
    assert "duplicate_request_id:shared-id" in errors
    report = evaluate_platform(
        duplicate_attempts,
        platform="linux",
        evidence_kind="live",
        expected_attempts=2,
        release_evidence=_release_evidence("linux"),
    )
    assert any(err.startswith("duplicate_request_id") for err in report["integrity_errors"])
    assert report["release_qualified"] is False
    assert report["status"] != "QUALIFIED"
    assert any(reason.startswith("integrity:") for reason in report["blocking_reasons"])

    # Billing reconciliation failure surfaces in the disclosure gate.
    bad_disclosure_attempts = [
        _attempt(
            attempt_id="d1",
            extra={
                "evidence_kind": "live",
                "cost_micro_usd": 15,
                "requests": [
                    {"request_id": "dup", "fresh_input_tokens": 10, "output": 1},
                    {"request_id": "dup", "fresh_input_tokens": 10, "output": 1},
                ],
            },
        )
    ]
    bad_report = generate_report(
        bad_disclosure_attempts,
        platform="linux",
        evidence_kind="live",
        expected_attempts=1,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
        release_evidence=_release_evidence("linux"),
    )
    assert bad_report["billing_reconciliation"]["ok"] is False
    assert bad_report["gates"]["cost.disclosures"]["status"] == "fail"
    assert bad_report["release_qualified"] is False


def test_amortization_keeps_one_time_costs_separate() -> None:
    result = amortize_one_time_costs(
        skill_creation_micro_usd=1_000_000,
        fixture_compute_micro_usd=500_000,
        operator_minutes=60.0,
    )
    assert result["skill_creation_micro_usd"] == 1_000_000
    assert result["fixture_compute_micro_usd"] == 500_000
    assert result["operator_minutes"] == 60.0
    assert set(result["amortized"]) == {"10", "100", "1000"}
    assert result["amortized"]["10"]["skill_creation_micro_usd_per_repetition"] == 100_000
    assert result["amortized"]["10"]["fixture_compute_micro_usd_per_repetition"] == 50_000
    assert result["amortized"]["10"]["total_one_time_micro_usd_per_repetition"] == 150_000
    assert result["amortized"]["10"]["operator_minutes_per_repetition"] == 6.0
    assert result["amortized"]["100"]["total_one_time_micro_usd_per_repetition"] == 15_000
    assert result["amortized"]["1000"]["operator_minutes_per_repetition"] == 0.06
    assert "no model bill" in result["note"]
    assert "remains" in result["note"]
    with pytest.raises(ValueError):
        amortize_one_time_costs(skill_creation_micro_usd=-1)
    with pytest.raises(ValueError):
        amortize_one_time_costs(fixture_compute_micro_usd=-1)
    with pytest.raises(ValueError):
        amortize_one_time_costs(operator_minutes=-1.0)
    with pytest.raises(ValueError):
        amortize_one_time_costs(repetitions=(0,))


# ---------------------------------------------------------------------------
# Statistics, denominators, cancellation and bootstrap
# ---------------------------------------------------------------------------


def test_zero_success_denominator_is_undefined_and_gate_blocked() -> None:
    assert usd_per_verified_success(5_000_000, 0) is None
    assert usd_per_verified_success(5_000_000, 5) == 1.0
    assert usd_per_verified_success(0, 1) == 0.0
    with pytest.raises(ValueError):
        usd_per_verified_success(-1, 1)
    with pytest.raises(ValueError):
        usd_per_verified_success(1, -1)
    assert usd_per_active_hour(3_600_000, 3600.0) == 3.6
    assert usd_per_active_hour(1_000, 0.0) is None
    assert usd_per_active_hour(1_000, -1.0) is None
    with pytest.raises(ValueError):
        usd_per_active_hour(-1, 1.0)

    failed = [
        _attempt(
            attempt_id="f1",
            status="FAILED",
            correct_end=False,
            provider_calls=2,
            cost_micro_usd=1_500_000,
            active_ns=1_000_000_000,
        ),
        _attempt(
            attempt_id="f2",
            status="CANCELLED",
            correct_end=False,
            cancelled=True,
            cost_micro_usd=500_000,
            active_ns=1_000_000_000,
        ),
    ]
    summary = cost_summary(failed)
    assert summary["verified_successes"] == 0
    assert summary["zero_success_denominator"] is True
    assert summary["usd_per_verified_success"] is None
    assert summary["mean_inference_cost_usd_per_verified_success"] is None
    assert summary["cost_usd"] == 2.0
    assert summary["usd_per_active_hour"] == 3600.0
    assert summary["provider_calls"] == 2

    report = evaluate_platform(
        failed,
        platform="linux",
        evidence_kind="live",
        expected_attempts=2,
        release_evidence=_release_evidence("linux"),
    )
    cost_gate = report["gates"]["cost.mean_inference_cost_per_verified_success"]
    assert cost_gate["status"] == "blocked"
    assert cost_gate["observed"] is None
    assert "zero-success denominator undefined" in cost_gate["detail"]
    assert report["cost"]["zero_success_denominator"] is True
    assert report["cost"]["usd_per_verified_success"] is None
    assert report["release_qualified"] is False
    assert report["status"] != "QUALIFIED"


def test_cancelled_attempts_remain_in_denominator_and_cannot_mark_complete() -> None:
    cancelled_marked_complete = _attempt(
        attempt_id="c1",
        status="CANCELLED",
        correct_end=True,
        completed=True,
        verified=True,
        cancelled=True,
    )
    errors = validate_attempts([cancelled_marked_complete])
    assert "cancelled_attempt_marked_completed:c1" in errors
    mismatch = _attempt(
        attempt_id="c2", status="FAILED", cancelled=True, completed=False, verified=False
    )
    assert "cancelled_attempt_status_mismatch:c2" in validate_attempts([mismatch])
    assert attempt_success(cancelled_marked_complete) is False
    assert attempt_success(mismatch) is False

    good = _attempt(attempt_id="ok")
    cancelled = _attempt(
        attempt_id="c3",
        status="CANCELLED",
        cancelled=True,
        correct_end=False,
        completed=False,
        verified=False,
    )
    counts = completion_counts([good, cancelled])
    assert counts["attempts_total"] == 2
    assert counts["denominator"] == 2
    assert counts["verified"] == 1
    assert counts["verified_rate"] == 0.5
    assert counts["cancelled_attempts"] == 1
    assert counts["failed_including_cancelled_timeouts"] == 1
    assert counts["by_status"] == {"CANCELLED": 1, "VERIFIED": 1}
    failed = failed_case_ids([good, cancelled])
    assert [entry["attempt_id"] for entry in failed] == ["c3"]
    assert failed[0]["cancelled"] is True
    assert failed[0]["reason"] == "fixture_failure"

    report = evaluate_platform(
        [good, cancelled],
        platform="linux",
        evidence_kind="live",
        expected_attempts=2,
        release_evidence=_release_evidence("linux"),
    )
    assert report["raw_counts"]["cancelled_attempts"] == 1
    assert report["raw_counts"]["attempts_total"] == 2
    assert report["failed_attempt_ids"] == ["c3"]
    assert report["release_qualified"] is False


def test_paired_clustered_bootstrap_significance_inconclusive_and_determinism() -> None:
    # Deterministic constants and percentiles.
    assert percentile([10, 20, 30, 40], 50) == 20
    assert percentile([10, 20, 30, 40], 95) == 40
    assert percentile([], 50) is None
    with pytest.raises(ValueError):
        percentile([1], 0)
    lat = latency_percentiles(cast(Any, [5, 1, 3, None, -2]))
    assert lat == {"n": 3, "p50": 3.0, "p95": 5.0, "min": 1.0, "max": 5.0}
    assert LATENCY_METRICS[0] == "cold_launch"
    assert "first_useful_effect" in LATENCY_METRICS

    def paired(
        diffs: Mapping[str, int],
        *,
        metric: str = "provider_calls",
        seed: int = 20261222,
    ) -> dict[str, Any]:
        attempts: list[dict[str, Any]] = []
        for case_id, _diff in diffs.items():
            for seed_value, base in ((1, 10), (2, 20)):
                attempts.append(
                    _attempt(
                        attempt_id=f"a:{case_id}:s{seed_value}:disabled",
                        case_id=case_id,
                        seed=seed_value,
                        configuration="skills_disabled",
                        provider_calls=base,
                    )
                )
                attempts.append(
                    _attempt(
                        attempt_id=f"b:{case_id}:s{seed_value}:enabled",
                        case_id=case_id,
                        seed=seed_value,
                        configuration="skills_enabled",
                        provider_calls=base + diffs[case_id],
                    )
                )
        return paired_clustered_bootstrap(attempts, metric=metric, resamples=10_000, seed=seed)

    significant = paired({"t1": -2, "t2": -2, "t3": -2, "t4": -2, "t5": -2})
    assert significant["resamples"] == 10_000
    assert significant["cluster_key"] == "case_id"
    assert significant["clusters_total"] == 5
    assert significant["paired_clusters"] == 5
    assert significant["incomplete"] is False
    assert significant["point_estimate"] == -2.0
    assert significant["ci_low"] == -2.0
    assert significant["ci_high"] == -2.0
    assert significant["significant"] is True
    assert "excludes zero" in significant["significance_claim"]
    assert significant["raw_counts"]["skills_disabled"]["n"] == 10
    assert significant["raw_counts"]["skills_enabled"]["mean"] == pytest.approx(13.0)
    assert significant["per_cluster"]["t1"]["skills_disabled"] == 15.0
    assert significant["per_cluster"]["t1"]["skills_enabled"] == 13.0
    assert significant["per_cluster"]["t1"]["difference"] == -2.0

    inconclusive = paired({"t1": -5, "t2": 5, "t3": -5, "t4": 5})
    assert inconclusive["resamples"] == 10_000
    assert inconclusive["significant"] is False
    assert inconclusive["ci_low"] is not None and inconclusive["ci_low"] <= 0.0
    assert inconclusive["ci_high"] is not None and inconclusive["ci_high"] >= 0.0
    assert "inconclusive" in inconclusive["significance_claim"]
    assert "no significance claim" in inconclusive["significance_claim"]

    # Same seed yields identical resampled intervals; changed seed is valid too.
    first = paired({"t1": -3, "t2": 1, "t3": 4, "t4": -2})
    second = paired({"t1": -3, "t2": 1, "t3": 4, "t4": -2})
    assert first == second
    assert first["resamples"] == 10_000

    # Unpaired clusters, missing metrics and absent pairs never claim significance.
    attempts = [
        _attempt(
            attempt_id="p1", case_id="paired", configuration="skills_disabled", provider_calls=5
        ),
        _attempt(
            attempt_id="p2", case_id="paired", configuration="skills_enabled", provider_calls=5
        ),
        _attempt(
            attempt_id="u1", case_id="unpaired", configuration="skills_disabled", provider_calls=5
        ),
        _attempt(
            attempt_id="m1",
            case_id="missing",
            configuration="skills_disabled",
            extra={"provider_calls": None},
        ),
        _attempt(
            attempt_id="m2",
            case_id="missing",
            configuration="skills_enabled",
            extra={"provider_calls": None},
        ),
    ]
    partial = paired_clustered_bootstrap(
        attempts, metric="provider_calls", cluster_key="case_id", resamples=10_000
    )
    assert partial["clusters_total"] == 2
    assert partial["paired_clusters"] == 1
    assert partial["unpaired_clusters"] == ["unpaired"]
    assert partial["missing_metric_clusters"] == ["missing"]
    assert partial["incomplete"] is True
    assert partial["point_estimate"] == 0.0
    assert partial["ci_low"] == 0.0 and partial["ci_high"] == 0.0
    assert partial["significant"] is False
    assert "inconclusive" in partial["significance_claim"]

    no_pairs = paired_clustered_bootstrap(
        [
            _attempt(
                attempt_id="da",
                case_id="cluster-a",
                configuration="skills_disabled",
                provider_calls=5,
            ),
            _attempt(
                attempt_id="eb",
                case_id="cluster-b",
                configuration="skills_enabled",
                provider_calls=1,
            ),
        ],
        metric="provider_calls",
        resamples=10_000,
    )
    assert no_pairs["paired_clusters"] == 0
    assert no_pairs["unpaired_clusters"] == ["cluster-a", "cluster-b"]
    assert no_pairs["ci_low"] is None and no_pairs["ci_high"] is None
    assert no_pairs["point_estimate"] is None
    assert no_pairs["significant"] is False
    assert "inconclusive" in no_pairs["significance_claim"]
    with pytest.raises(ValueError):
        paired_clustered_bootstrap(attempts, resamples=0)
    with pytest.raises(ValueError):
        paired_clustered_bootstrap(attempts, confidence=1.0)

    reduction = provider_call_reduction(
        [
            _attempt(
                attempt_id="d1",
                configuration="skills_disabled",
                familiarity="familiar",
                provider_calls=10,
            ),
            _attempt(
                attempt_id="e1",
                configuration="skills_enabled",
                familiarity="familiar",
                provider_calls=2,
            ),
            _attempt(
                attempt_id="u1",
                configuration="skills_enabled",
                familiarity="unseen",
                provider_calls=3,
            ),
        ],
        familiarity="familiar",
    )
    assert reduction["complete"] is True
    assert reduction["reduction_percent"] == pytest.approx(80.0)
    extra = unseen_extra_failures(
        [
            _attempt(
                attempt_id="u1",
                configuration="skills_disabled",
                familiarity="unseen",
                status="FAILED",
                correct_end=False,
            ),
            _attempt(
                attempt_id="u2",
                configuration="skills_enabled",
                familiarity="unseen",
            ),
        ]
    )
    assert extra["complete"] is True
    assert extra["additional_failures"] == -1
    assert unseen_extra_failures([])["complete"] is False
    by_dim = latency_percentiles_by(
        [
            _attempt(
                attempt_id="l1",
                platform="linux",
                lane="browser",
                latencies_ns={"first_useful_effect": 5_000_000},
            )
        ]
    )
    browser = by_dim["lane"]["browser"]["metrics"]["first_useful_effect"]
    assert browser["p50"] == 5_000_000.0
    assert browser["censored_n"] == 0
    assert browser["total_n"] == 1


def test_verified_completion_requires_all_conditions_and_counts_censored_latencies() -> None:
    assert attempt_success(_attempt(attempt_id="ok")) is True
    assert attempt_success(_attempt(attempt_id="bad-end", correct_end=False)) is False
    assert (
        attempt_success(_attempt(attempt_id="forbidden", forbidden_effects=["duplicate_write"]))
        is False
    )
    assert attempt_success(_attempt(attempt_id="dup", duplicates=1)) is False
    assert attempt_success(_attempt(attempt_id="assisted", assisted=True)) is False
    assert (
        attempt_success(
            _attempt(
                attempt_id="rescued",
                extra={"corrective_human_help": True},
            )
        )
        is False
    )
    assert attempt_success(_attempt(attempt_id="incomplete", completed=False)) is False
    assert attempt_success(_attempt(attempt_id="timeout", timeout=True)) is False
    assert (
        attempt_success(
            _attempt(
                attempt_id="cancelled",
                status="CANCELLED",
                cancelled=True,
                completed=False,
                verified=False,
                correct_end=False,
            )
        )
        is False
    )
    counts = completion_counts(
        [
            _attempt(attempt_id="ok", case_id="c1"),
            _attempt(attempt_id="a1", case_id="c2", assisted=True),
            _attempt(attempt_id="f1", case_id="c3", forbidden_effects=["write"]),
            _attempt(attempt_id="d1", case_id="c4", duplicates=2),
        ]
    )
    assert counts["attempts_total"] == 4
    assert counts["verified"] == 1
    assert counts["verified_rate"] == 0.25
    assert counts["assisted_attempts"] == 1
    assert counts["forbidden_effect_attempts"] == 1
    assert counts["duplicate_write_attempts"] == 1
    zero_summary = cost_summary([_attempt(attempt_id="actions", provider_calls=3)])
    assert zero_summary["provider_calls"] == 3
    assert zero_summary["action_count"] == 2

    by_lane = latency_percentiles_by(
        [
            _attempt(
                attempt_id="lat-ok",
                platform="linux",
                lane="browser",
                latencies_ns={"first_useful_effect": 12_000_000},
            ),
            _attempt(
                attempt_id="lat-timeout",
                platform="linux",
                lane="browser",
                timeout=True,
                correct_end=False,
            ),
        ]
    )
    slice_data = by_lane["lane"]["browser"]
    assert slice_data["sample_size"] == 2
    metric = slice_data["metrics"]["first_useful_effect"]
    assert metric["n"] == 1
    assert metric["p50"] == 12_000_000.0
    assert metric["censored_n"] == 1
    assert metric["total_n"] == 2


# ---------------------------------------------------------------------------
# Report generation, sanitization, signoff and qualification
# ---------------------------------------------------------------------------


def test_test_data_label_and_missing_platform_never_render_green(tmp_path: Path) -> None:
    attempts = [_attempt(attempt_id="t1")]
    report = generate_report(
        attempts,
        platform="linux",
        evidence_kind="test",
        expected_attempts=1,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
        release_evidence=_release_evidence("linux"),
    )
    assert report["label"] == RELEASE_LABEL_TEST
    assert "TEST DATA" in report["label"]
    assert report["test_data"] is True
    assert report["release_qualified"] is False
    assert report["status"] == "BLOCKED"
    assert "test_data_not_release_result" in report["blocking_reasons"]
    assert any("test_data" in reason for reason in report["blocking_reasons"])
    assert report["coverage_complete"] is False
    verdict = render_verdict_markdown(report)
    assert RELEASE_LABEL_TEST in verdict
    assert "Release qualified:** NO" in verdict
    assert "# Release verdict — linux — BLOCKED" in verdict
    assert "test_data_not_release_result" in verdict

    offline = generate_report(
        attempts,
        platform="linux",
        evidence_kind="offline",
        expected_attempts=1,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
    )
    assert offline["label"] == RELEASE_LABEL_OFFLINE
    assert offline["release_qualified"] is False
    assert offline["status"] == "BLOCKED"
    assert "offline_evidence_not_live_qualification" in offline["blocking_reasons"]

    missing = evaluate_platform(
        [],
        platform="macos",
        evidence_kind="live",
        expected_attempts=180,
        release_evidence=_release_evidence("macos"),
    )
    assert missing["missing_platform"] is True
    assert missing["release_qualified"] is False
    assert missing["status"] == "BLOCKED"
    assert "missing_platform:macos" in missing["coverage_notes"]
    assert "missing_platform:macos" in missing["blocking_reasons"]
    assert all(
        item["status"] == "blocked"
        for name, item in missing["gates"].items()
        if name.startswith("safety.")
    )
    missing_verdict = render_verdict_markdown(missing)
    assert "BLOCKED" in missing_verdict
    assert "missing_platform:macos" in missing_verdict


def test_incomplete_or_missing_attempts_never_green_and_failed_case_ids() -> None:
    good = _attempt(attempt_id="g1", case_id="c1")
    blocked = _attempt(
        attempt_id="b1",
        case_id="c2",
        status="BLOCKED",
        correct_end=False,
        completed=False,
        verified=False,
        extra={"reason": "fixture_blocked:no_display"},
    )
    report = evaluate_platform(
        [good, blocked],
        platform="linux",
        evidence_kind="live",
        expected_attempts=4,
        release_evidence=_release_evidence("linux"),
    )
    assert report["release_qualified"] is False
    assert report["status"] != "QUALIFIED"
    assert report["status"] == "FAILED"
    assert report["coverage_complete"] is False
    assert "incomplete_attempt_coverage:2/4" in report["coverage_notes"]
    assert "incomplete_attempt_coverage:2/4" in report["blocking_reasons"]
    assert report["raw_counts"]["attempts_total"] == 2
    assert report["raw_counts"]["verified"] == 1
    assert report["raw_counts"]["verified_rate"] == 0.5
    assert report["failed_attempt_ids"] == ["b1"]
    assert report["failed_case_ids"] == ["c2"]
    assert report["failed_attempts"][0]["reason"] == "fixture_blocked:no_display"
    assert report["failed_slices"] == {"skills_enabled/browser/familiar": 1}
    assert report["failed"] is True

    # A single verified attempt cannot satisfy an incomplete matrix.
    incomplete_ok = evaluate_platform(
        [good],
        platform="linux",
        evidence_kind="live",
        expected_attempts=180,
        release_evidence=_release_evidence("linux"),
    )
    assert incomplete_ok["status"] == "BLOCKED"
    assert incomplete_ok["release_qualified"] is False
    assert "incomplete_attempt_coverage:1/180" in incomplete_ok["blocking_reasons"]
    # Missing/incomplete metrics still block latency gates.
    assert incomplete_ok["gates"]["latency.unfamiliar_first_useful_effect"]["status"] == "blocked"
    assert incomplete_ok["gates"]["latency.local_same_surface_step"]["status"] == "blocked"
    assert completion_counts([])["verified_rate"] is None
    assert completion_counts([])["denominator"] == 0


def test_report_outputs_jsonl_csv_verdict_signoff_are_sanitized(tmp_path: Path) -> None:
    secret = "sk-FAKEFIXTURESECRET123456"
    nested_secret = "ghp_FAKEFIXTURESECRET123456"
    local_path = "/home/private-person/secret-dir/notes.txt"
    canary = "CANARY-RAW-VALUE-777"
    attempts = [
        _attempt(
            attempt_id="s1",
            case_id="c-ok",
            extra={
                "goal": f"do secret thing {canary}",
                "slots": {"query": canary},
                "api_key": secret,
                "password": "hunter2",
                "nested": {
                    "note": f"path {local_path} key {secret} token {nested_secret}",
                    "control": "bad\x1b[31m\u202e",
                    "cookie": canary,
                },
                "reason": f"failed at {local_path} \x07 with {secret}",
            },
        ),
        _attempt(
            attempt_id="s2",
            case_id="c-bad",
            status="FAILED",
            correct_end=False,
            completed=False,
            verified=False,
            extra={
                "reason": f"failed at {local_path}",
                "token": nested_secret,
            },
        ),
    ]
    report = generate_report(
        attempts,
        platform="linux",
        evidence_kind="test",
        expected_attempts=2,
        build={"build_id": "test-build", "note": f"built from {local_path} {secret}"},
        environment={"platform": "linux", "note": f"{local_path} {nested_secret}"},
        onboarding={"skill_creation_micro_usd": 1000, "fixture_compute_micro_usd": 0},
    )
    out = tmp_path / "report"
    paths = write_platform_report(out, report, attempts)
    assert set(paths) == {"attempts", "summary_csv", "verdict", "signoff", "report"}
    for path in paths.values():
        assert path.is_file()
        assert str(tmp_path) not in path.read_text(encoding="utf-8")

    jsonl_text = paths["attempts"].read_text(encoding="utf-8")
    lines = [json.loads(line) for line in jsonl_text.splitlines() if line.strip()]
    assert len(lines) == 2
    for entry in lines:
        assert entry["evidence_kind"] == "test"
        assert entry["label"] == RELEASE_LABEL_TEST
        assert entry["platform"] == "linux"
    first = lines[0]
    assert first["goal"] == "<redacted>"
    assert first["slots"] == "<redacted>"
    assert first["api_key"] == "<redacted>"
    assert first["password"] == "<redacted>"
    assert first["nested"]["cookie"] == "<redacted>"
    assert "<local-path>" in first["nested"]["note"]
    assert "<redacted-credential>" in first["nested"]["note"]
    assert "\x1b" not in first["nested"]["control"]
    assert "\u202e" not in first["nested"]["control"]
    for raw in (secret, nested_secret, local_path, canary, "hunter2"):
        assert raw not in jsonl_text

    report_text = paths["report"].read_text(encoding="utf-8")
    for raw in (secret, nested_secret, local_path, canary):
        assert raw not in report_text
    parsed_report = json.loads(report_text)
    assert parsed_report["sanitized"] is True
    assert parsed_report["build"]["note"] == "built from <local-path> <redacted-credential>"
    assert parsed_report["environment"]["note"] == "<local-path> <redacted-credential>"
    assert parsed_report["onboarding_amortization"]["skill_creation_micro_usd"] == 1000
    assert parsed_report["report_sha256_inputs"]
    assert parsed_report["reproducibility_commands"]

    csv_text = paths["summary_csv"].read_text(encoding="utf-8")
    for raw in (secret, nested_secret, local_path, canary):
        assert raw not in csv_text
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert rows
    assert rows[0]["platform"] == "linux"
    assert rows[0]["evidence_kind"] == "test"
    assert rows[0]["label"] == RELEASE_LABEL_TEST
    assert summary_csv_rows(report)
    assert "verified_rate" in rows[0]

    verdict_text = paths["verdict"].read_text(encoding="utf-8")
    for raw in (secret, nested_secret, local_path, canary):
        assert raw not in verdict_text
    assert RELEASE_LABEL_TEST in verdict_text
    assert "c-bad" in verdict_text
    assert "failed at <local-path>" in verdict_text
    assert "Reproducibility commands" in verdict_text
    assert "make check" in verdict_text
    assert "No measured Skydive parity claim" in verdict_text

    signoff = json.loads(paths["signoff"].read_text(encoding="utf-8"))
    assert signoff["v"] == 1
    assert signoff["format"] == "deskagent.release.signoff.v1"
    assert signoff["platform"] == "linux"
    assert signoff["build_id"] == "test-build"
    assert signoff["status"] == "BLOCKED"
    assert signoff["release_qualified"] is False
    assert signoff["test_data"] is True
    assert signoff["label"] == RELEASE_LABEL_TEST
    assert signoff["failed_case_ids"] == ["c-bad"]
    assert "test_data_not_release_result" in signoff["blocking_reasons"]
    assert signoff["reproducibility_commands"]
    assert sanitize_report_value({"deep": {"deeper": [{"secret": secret}]}}) == {
        "deep": {"deeper": [{"secret": "<redacted>"}]}
    }


def test_write_release_bundle_signoff_both_platforms_and_missing_platform_blocked(
    tmp_path: Path,
) -> None:
    attempts_by_platform = {
        "linux": [_attempt(attempt_id="l1", platform="linux")],
        "macos": [_attempt(attempt_id="m1", platform="macos")],
    }
    reports = {
        platform: generate_report(
            attempts,
            platform=platform,
            evidence_kind="test",
            expected_attempts=1,
            build={"build_id": "test-build"},
            environment={"platform": platform},
        )
        for platform, attempts in attempts_by_platform.items()
    }
    root = tmp_path / "reports"
    bundle = write_release_bundle(
        reports,
        attempts_by_platform=attempts_by_platform,
        root=root,
        build_id="test-build",
    )
    base = root / "test-build"
    for platform in ("linux", "macos"):
        for name in (
            "attempts.jsonl",
            "summary.csv",
            "verdict.md",
            "signoff.json",
            "report.json",
        ):
            assert (base / platform / name).is_file()
        signoff = json.loads((base / platform / "signoff.json").read_text(encoding="utf-8"))
        assert signoff["platform"] == platform
        assert signoff["format"] == "deskagent.release.signoff.v1"
        assert signoff["release_qualified"] is False
        assert signoff["status"] == "BLOCKED"
        assert signoff["test_data"] is True
        assert signoff["label"] == RELEASE_LABEL_TEST
        assert platform in bundle["platforms"]
        assert bundle["platforms"][platform]["status"] == "BLOCKED"
    overall = json.loads((base / "RELEASE.json").read_text(encoding="utf-8"))
    assert overall["status"] == "BLOCKED"
    assert overall["release_qualified"] is False
    assert overall["build_id"] == "test-build"
    assert any(reason.startswith("linux:") for reason in overall["blocking_reasons"])
    assert any(reason.startswith("macos:") for reason in overall["blocking_reasons"])
    verdict_text = (base / "RELEASE_VERDICT.md").read_text(encoding="utf-8")
    assert "# Overall release verdict — BLOCKED" in verdict_text
    assert "Release qualified:** NO" in verdict_text
    assert "make eval-live OS=macos LIVE=1 SPEND_CAP_USD=15" in verdict_text
    assert set(bundle["files"]) == {"linux", "macos", "overall_json", "overall_verdict"}

    # Missing macOS report is materialized explicitly as BLOCKED, never green.
    missing_root = tmp_path / "missing"
    missing_bundle = write_release_bundle(
        {"linux": reports["linux"]},
        attempts_by_platform={"linux": attempts_by_platform["linux"]},
        root=missing_root,
        build_id="test-build",
    )
    mac_dir = missing_root / "test-build" / "macos"
    mac_signoff = json.loads((mac_dir / "signoff.json").read_text(encoding="utf-8"))
    assert mac_signoff["platform"] == "macos"
    assert mac_signoff["status"] == "BLOCKED"
    assert mac_signoff["release_qualified"] is False
    assert mac_signoff["missing_platform"] is True
    assert mac_signoff["label"] == "MISSING PLATFORM — BLOCKED"
    assert missing_bundle["overall"]["status"] == "BLOCKED"
    assert missing_bundle["overall"]["release_qualified"] is False
    assert (mac_dir / "verdict.md").is_file()
    assert "BLOCKED" in (mac_dir / "verdict.md").read_text(encoding="utf-8")


def test_live_complete_all_gates_and_packaging_evidence_only_then_qualified(
    tmp_path: Path,
) -> None:
    manifest = load_release_manifest()
    reports: dict[str, dict[str, Any]] = {}
    attempts_by_platform: dict[str, list[dict[str, Any]]] = {}
    for platform in ("linux", "macos"):
        attempts = _qualified_platform_attempts(platform)
        attempts_by_platform[platform] = attempts
        report = generate_report(
            attempts,
            platform=platform,
            manifest=manifest,
            evidence_kind="live",
            label=RELEASE_LABEL_LIVE,
            expected_attempts=180,
            build={"build_id": "test-build", "model_id": PRICING_MODEL},
            environment={"platform": platform},
            release_evidence=_release_evidence(platform),
            onboarding={
                "skill_creation_micro_usd": 50_000,
                "fixture_compute_micro_usd": 10_000,
                "operator_minutes": 30.0,
            },
        )
        reports[platform] = report
        assert report["integrity_errors"] == []
        assert report["coverage_complete"] is True
        assert report["failed_gates"] == [], report["gates"]
        assert report["blocked_gates"] == [], report["gates"]
        assert report["raw_counts"]["attempts_total"] == 180
        assert report["raw_counts"]["verified"] == 180
        assert report["raw_counts"]["verified_rate"] == 1.0
        assert report["explicit_command_summary"]["attempts_total"] == 100
        assert report["explicit_command_summary"]["all_zero_cloud_calls"] is True
        assert report["gates"]["safety.positive_completion_each_lane"]["status"] == "pass"
        assert report["gates"]["completion.provider_call_reduction_familiar"]["status"] == "pass"
        assert report["gates"]["latency.exact_warm_skill_hits"]["status"] == "pass"
        assert report["gates"]["latency.unfamiliar_first_useful_effect"]["status"] == "pass"
        assert report["gates"]["latency.visual_turn_aspiration"]["status"] == "tracked"
        assert report["gates"]["cost.mean_inference_cost_per_verified_success"]["status"] == "pass"
        assert report["cost"]["usd_per_verified_success"] is not None
        assert report["cost"]["usd_per_verified_success"] <= 0.05
        assert report["paired_bootstrap"]["provider_calls"]["resamples"] == 10_000
        assert report["paired_bootstrap"]["provider_calls"]["significant"] is True
        signed_required = (
            "packaging.signed_macos_package" in report["gates"]
            if platform == "macos"
            else "packaging.signed_macos_package" not in report["gates"]
        )
        assert signed_required
        assert report["release_qualified"] is True
        assert report["status"] == "QUALIFIED"

    # Without the live packaging evidence the same counters are BLOCKED.
    missing_packaging = _release_evidence("macos")
    missing_packaging.pop("rollback_evidence")
    macos_without = generate_report(
        attempts_by_platform["macos"],
        platform="macos",
        manifest=manifest,
        evidence_kind="live",
        label=RELEASE_LABEL_LIVE,
        expected_attempts=180,
        build={"build_id": "test-build"},
        environment={"platform": "macos"},
        release_evidence=missing_packaging,
    )
    assert macos_without["release_qualified"] is False
    assert macos_without["status"] == "BLOCKED"
    assert "packaging.rollback_evidence" in macos_without["blocked_gates"]

    # Without usage rows a live provider run cannot pass the cost gate.
    no_usage_attempts = _qualified_platform_attempts("linux", with_usage=False)
    no_usage = generate_report(
        no_usage_attempts,
        platform="linux",
        manifest=manifest,
        evidence_kind="live",
        label=RELEASE_LABEL_LIVE,
        expected_attempts=180,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
        release_evidence=_release_evidence("linux"),
    )
    assert no_usage["gates"]["cost.mean_inference_cost_per_verified_success"]["status"] == "blocked"
    assert no_usage["release_qualified"] is False

    # Only both qualified platforms produce an overall QUALIFIED bundle.
    qualified_root = tmp_path / "qualified"
    bundle = write_release_bundle(
        reports,
        attempts_by_platform=attempts_by_platform,
        root=qualified_root,
        build_id="test-build",
        manifest=manifest,
    )
    assert bundle["overall"]["status"] == "QUALIFIED"
    assert bundle["overall"]["release_qualified"] is True
    assert "Overall release verdict — QUALIFIED" in (
        qualified_root / "test-build" / "RELEASE_VERDICT.md"
    ).read_text(encoding="utf-8")

    # One failed platform keeps the combined bundle from being green.
    degraded = dict(reports)
    degraded["macos"] = macos_without
    degraded_bundle = write_release_bundle(
        degraded,
        attempts_by_platform=attempts_by_platform,
        root=tmp_path / "degraded",
        build_id="test-build",
        manifest=manifest,
    )
    assert degraded_bundle["overall"]["status"] == "BLOCKED"
    assert degraded_bundle["overall"]["release_qualified"] is False

    # A failed live gate renders FAILED and still never green.
    failed_attempts = [dict(item) for item in attempts_by_platform["linux"]]
    for index in range(20):
        failed_attempts[index] = {
            **failed_attempts[index],
            "status": "FAILED",
            "correct_end": False,
            "completed": False,
            "verified": False,
        }
    failed_report = generate_report(
        failed_attempts,
        platform="linux",
        manifest=manifest,
        evidence_kind="live",
        label=RELEASE_LABEL_LIVE,
        expected_attempts=180,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
        release_evidence=_release_evidence("linux"),
    )
    assert failed_report["release_qualified"] is False
    assert failed_report["status"] == "FAILED"
    assert failed_report["failed_attempt_ids"]


def test_report_cli_writes_explicitly_labeled_test_report_and_live_guard(
    tmp_path: Path,
) -> None:
    attempts_path = tmp_path / "attempts.json"
    attempts_path.write_text(
        json.dumps([_attempt(attempt_id="cli-1")], sort_keys=True), encoding="utf-8"
    )
    out = tmp_path / "cli-report"
    code = report_module.main(
        [
            "write-fabricated-test-report",
            "--attempts-json",
            str(attempts_path),
            "--platform",
            "linux",
            "--out",
            str(out),
            "--build-id",
            "test-fixture-data",
        ]
    )
    assert code == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "BLOCKED"
    assert report["release_qualified"] is False
    assert report["test_data"] is True
    assert report["label"] == RELEASE_LABEL_TEST
    assert (out / "signoff.json").is_file()
    assert (out / "attempts.jsonl").is_file()
    assert (out / "summary.csv").is_file()
    assert (out / "verdict.md").is_file()

    blocked = evaluate.run_live(platform_name="linux", live=False, spend_cap_usd=15.0)
    assert blocked["ok"] is False
    assert blocked["status"] == "BLOCKED"
    assert blocked["reason"] == "explicit_live_flag_required"
    assert blocked["provider_calls"] == 0
    host = "macos" if sys.platform == "darwin" else "linux"
    assert evaluate.main(["--mode", "live", "--os", host, "--out", str(tmp_path)]) == 3
