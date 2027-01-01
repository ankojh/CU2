"""Offline three-arm route comparison report for CU-18.

Compares:
  - legacy_auto: frozen starting-model table from bench/manifests/route_eval.json
  - new_auto: CU-18 Auto routing with observed-failure escalation
  - always_smart: always starts on Sonnet

Correct outcomes, latency, and cost require live runs and are reported as
missing (None), never estimated.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .interactive import MANIFEST as INTERACTIVE_MANIFEST
from .interactive import digest

Row = dict[str, Any]
DISCLAIMER = (
    "SIMULATION ONLY — NOT A LIVE RESULT. "
    "Starting models come from the routing rules. Turns, effects, and escalations are written by "
    "hand for each scripted failure, not measured, and are the same for both Auto arms. "
    "Correct outcomes, latency, and cost are missing until live runs supply them."
)
ARMS = ("legacy_auto", "new_auto", "always_smart")
ROUTE_EVAL_PATH = Path(__file__).with_name("manifests").joinpath("route_eval.json")
ROUTE_EVAL: Row = json.loads(ROUTE_EVAL_PATH.read_text(encoding="utf-8"))

# Scripted failure outcomes per starting model: (escalated, reason, turns, effects).
# effects counts driver writes (never repeating a verified step or retrying an unknown write).
_SCRIPTED_OUTCOMES: dict[str, dict[str, tuple[bool, str | None, int, int]]] = {
    "none": {
        "haiku": (False, None, 1, 1),
        "sonnet": (False, None, 1, 1),
    },
    "ambiguous_twice": {
        # Haiku tries once, gets one fresh look, then escalates once to Sonnet.
        "haiku": (True, "ambiguous_grounding", 3, 1),
        # Smart stays on Sonnet with no escalation.
        "sonnet": (False, None, 2, 1),
    },
    "failed_verified_repair": {
        # Step 0 verified (1 write), step 1 fails proven_absent twice (2 writes),
        # then one handoff to Sonnet (step 0 never written again; 1 remaining step).
        "haiku": (True, "failed_verified_repair", 3, 4),
        # Smart stays on Sonnet with no escalation.
        "sonnet": (False, None, 2, 3),
    },
    "unknown_write": {
        # Unknown write stops immediately with zero escalation and zero repeat write.
        "haiku": (False, None, 1, 1),
        "sonnet": (False, None, 1, 1),
    },
    "slow_page": {
        # Slow page is a non-reason: no escalation.
        "haiku": (False, None, 1, 1),
        "sonnet": (False, None, 1, 1),
    },
    "rate_limit": {
        # Rate limit is a non-reason: no escalation.
        "haiku": (False, None, 1, 0),
        "sonnet": (False, None, 1, 0),
    },
}


def _simulate_arm(case: Row, arm: str) -> Row:
    if arm == "legacy_auto":
        start = str(case["legacy_auto_start"])
    elif arm == "new_auto":
        start = str(case["new_auto_start"])
    elif arm == "always_smart":
        start = "sonnet"
    else:
        raise ValueError(f"unknown arm: {arm}")

    failure = str(case.get("failure", "none"))
    escalated, reason, turns, effects = _SCRIPTED_OUTCOMES[failure][start]
    return {
        "arm": arm,
        "starting_model": start,
        "escalated": escalated,
        "escalation_reason": reason,
        "turns": turns,
        "effects": effects,
        "correct_outcome": None,
        "latency_ms": None,
        "cost_micro_usd": None,
        "missing_fields": ["correct_outcome", "latency_ms", "cost_micro_usd"],
    }


def compare(cases: list[Row] | None = None) -> Row:
    selected = ROUTE_EVAL["cases"] if cases is None else cases
    rows: list[Row] = []
    totals: dict[str, Row] = {
        arm: {
            "arm": arm,
            "cases": 0,
            "started_fast": 0,
            "started_smart": 0,
            "escalations": 0,
            "turns": 0,
            "effects": 0,
            "correct_outcome": None,
            "latency_ms": None,
            "cost_micro_usd": None,
            "missing_fields": ["correct_outcome", "latency_ms", "cost_micro_usd"],
        }
        for arm in ARMS
    }
    for case in selected:
        arms_result: dict[str, Row] = {}
        for arm in ARMS:
            result = _simulate_arm(case, arm)
            arms_result[arm] = result
            t = totals[arm]
            t["cases"] += 1
            if result["starting_model"] == "haiku":
                t["started_fast"] += 1
            else:
                t["started_smart"] += 1
            if result["escalated"]:
                t["escalations"] += 1
            t["turns"] += result["turns"]
            t["effects"] += result["effects"]
        rows.append(
            {
                "id": case["id"],
                "category": case["category"],
                "prompt": case["prompt"],
                "failure": case.get("failure", "none"),
                "arms": arms_result,
            }
        )

    return {
        "status": "SIMULATION_ONLY",
        "is_live_result": False,
        "disclaimer": DISCLAIMER,
        "manifest_sha256": digest(ROUTE_EVAL),
        "interactive_manifest_sha256": digest(INTERACTIVE_MANIFEST),
        "interactive_case_count": len(INTERACTIVE_MANIFEST["cases"]),
        "arms": list(ARMS),
        "rows": rows,
        "totals": totals,
    }


def format_table(report: Row) -> str:
    lines = [
        DISCLAIMER,
        "",
        f"{'case':<26} {'cat':<16} {'legacy':<8} {'new_auto':<8} {'smart':<8} "
        f"{'esc(new)':<22} {'turns':<5} {'fx':<4} {'correct':<8} {'lat_ms':<8} {'cost':<8}",
        "-" * 124,
    ]
    for row in report["rows"]:
        leg = row["arms"]["legacy_auto"]
        new = row["arms"]["new_auto"]
        smt = row["arms"]["always_smart"]
        esc = new["escalation_reason"] if new["escalated"] else "-"
        lines.append(
            f"{row['id']:<26} {row['category']:<16} "
            f"{leg['starting_model']:<8} {new['starting_model']:<8} {smt['starting_model']:<8} "
            f"{esc!s:<22} {new['turns']:<5} {new['effects']:<4} "
            f"{'missing':<8} {'missing':<8} {'missing':<8}"
        )
    lines.append("")
    lines.append("Arm totals (correct outcome, latency, and cost require live runs):")
    for arm in ARMS:
        t = report["totals"][arm]
        lines.append(
            f"  {arm:<14} fast={t['started_fast']:<3} smart={t['started_smart']:<3} "
            f"escalations={t['escalations']:<3} turns={t['turns']:<3} effects={t['effects']:<3} "
            "correct=missing latency=missing cost=missing"
        )
    lines.append("")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline CU-18 three-arm route comparison")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    args = parser.parse_args(argv)
    report = compare()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
