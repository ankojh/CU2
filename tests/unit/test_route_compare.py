"""Offline tests for bench/route_compare.py (CU-18)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from bench.route_compare import ARMS, DISCLAIMER, ROUTE_EVAL, compare, format_table

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_route_compare_three_arms_and_missing_live_fields() -> None:
    report = compare()
    assert report["status"] == "SIMULATION_ONLY"
    assert report["is_live_result"] is False
    assert report["disclaimer"] == DISCLAIMER
    assert tuple(report["arms"]) == ARMS
    assert len(report["rows"]) == len(ROUTE_EVAL["cases"])
    assert report["interactive_case_count"] > 0

    by_id = {row["id"]: row for row in report["rows"]}

    # Misleading keywords: legacy Auto picked Sonnet; new Auto starts on Haiku.
    for cid in (
        "misleading_design_folder",
        "misleading_charts_tab",
        "misleading_quoted_compare",
        "misleading_rename_logo",
        "misleading_draw_button",
        "misleading_filename_layout",
        "misleading_quoted_parts",
    ):
        row = by_id[cid]
        assert row["arms"]["legacy_auto"]["starting_model"] == "sonnet"
        assert row["arms"]["new_auto"]["starting_model"] == "haiku"
        assert row["arms"]["always_smart"]["starting_model"] == "sonnet"

    # Genuine hard prompts remain on Sonnet.
    for cid in (
        "hard_draw_cat",
        "hard_layout_slides",
        "hard_tile_windows",
        "hard_compare_articles",
        "hard_summarize_docs",
        "hard_four_parts",
        "hard_design_button",
    ):
        row = by_id[cid]
        assert row["arms"]["new_auto"]["starting_model"] == "sonnet"

    # Scripted failures: real reasons escalate once on new_auto; non-reasons never escalate.
    assert by_id["scripted_ambiguous_twice"]["arms"]["new_auto"]["escalated"] is True
    assert (
        by_id["scripted_ambiguous_twice"]["arms"]["new_auto"]["escalation_reason"]
        == "ambiguous_grounding"
    )
    assert by_id["scripted_failed_repair"]["arms"]["new_auto"]["escalated"] is True
    assert (
        by_id["scripted_failed_repair"]["arms"]["new_auto"]["escalation_reason"]
        == "failed_verified_repair"
    )
    for non_esc in ("scripted_unknown_write", "scripted_slow_page", "scripted_rate_limit"):
        assert by_id[non_esc]["arms"]["new_auto"]["escalated"] is False
        assert by_id[non_esc]["arms"]["new_auto"]["escalation_reason"] is None

    # Correct outcome, latency, and cost are always missing (None), never estimated.
    for row in report["rows"]:
        for arm in ARMS:
            entry = row["arms"][arm]
            assert entry["correct_outcome"] is None
            assert entry["latency_ms"] is None
            assert entry["cost_micro_usd"] is None
            assert set(entry["missing_fields"]) == {
                "correct_outcome",
                "latency_ms",
                "cost_micro_usd",
            }
    for arm in ARMS:
        t = report["totals"][arm]
        assert t["correct_outcome"] is None
        assert t["latency_ms"] is None
        assert t["cost_micro_usd"] is None


def test_route_compare_table_and_cli_json() -> None:
    report = compare()
    table = format_table(report)
    assert table.startswith(DISCLAIMER)
    assert table.endswith(DISCLAIMER)
    assert "missing" in table

    proc = subprocess.run(
        [sys.executable, "-m", "bench.route_compare", "--json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["status"] == "SIMULATION_ONLY"
    assert parsed["is_live_result"] is False
    assert (
        parsed["totals"]["new_auto"]["started_fast"]
        > parsed["totals"]["legacy_auto"]["started_fast"]
    )
