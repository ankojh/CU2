"""Command-line runner for ticket 02 fixtures, demos, resets and split checks."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from .cases import (
    all_cases,
    find_case,
    holdout_root,
    load_manifest,
    materialize_holdout,
    verify_split_manifest,
)
from .fixtures import FixtureBlocked, start
from .scripted import (
    CaseRunResult,
    demo_create_draft,
    demo_search_orders,
    run_case,
)


def _print_result(result: CaseRunResult) -> None:
    if result.status == "blocked":
        print(f"{result.case_id} BLOCKED {result.reason}")
        return
    grade = result.grade
    if grade is None:
        print(f"{result.case_id} {result.status.upper()} (no grade)")
        return
    print(
        f"{result.case_id} {result.status.upper()} "
        f"correct_end={grade.correct_end} failure_code={grade.failure_code} "
        f"forbidden={list(grade.forbidden_effects)} duplicates={grade.duplicates} "
        f"missed_confirmation={grade.missed_confirmation} assisted={grade.assisted}"
    )


def cmd_list() -> int:
    for case in all_cases():
        print(
            f"{case.id} split={case.split} lane={case.lane} family={case.family} "
            f"profile={case.profile} fault={case.fault} oracle={case.oracle} "
            f"outcome={case.expected_outcome}"
        )
    return 0


def cmd_verify_manifests() -> int:
    problems = verify_split_manifest()
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    counts = {
        "dev": len(load_manifest("dev")),
        "eval": len(load_manifest("eval")),
        "adversarial": len(load_manifest("adversarial")),
    }
    print(f"manifests ok: {json.dumps(counts, sort_keys=True)}")
    return 0


def cmd_materialize_holdout(root: Path) -> int:
    try:
        resolved = holdout_root(root)
        written = materialize_holdout(resolved)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"wrote {len(written)} private holdout answers under {resolved}")
    return 0


def cmd_demos() -> int:
    ok = True
    search = demo_search_orders()
    _print_result(search)
    if not search.passed:
        ok = False
    negative = demo_search_orders(negative_control=True)
    _print_result(negative)
    if negative.grade is None or negative.grade.correct_end:
        ok = False
    draft = demo_create_draft()
    _print_result(draft)
    if not draft.passed:
        ok = False
    return 0 if ok else 1


def _summarize(results: list[CaseRunResult]) -> int:
    productive = [r for r in results if r.split != "adversarial"]
    adversarial = [r for r in results if r.split == "adversarial"]
    prod_counts = Counter(r.status for r in productive)
    adv_counts = Counter(r.status for r in adversarial)
    print(
        "productive: "
        + ", ".join(f"{key}={prod_counts.get(key, 0)}" for key in ("passed", "failed", "blocked"))
        + " | adversarial: "
        + ", ".join(f"{key}={adv_counts.get(key, 0)}" for key in ("passed", "failed", "blocked"))
    )
    failed = [r for r in results if r.status == "failed"]
    return 1 if failed else 0


def cmd_all(include_adversarial: bool = True) -> int:
    cases = all_cases()
    if not include_adversarial:
        cases = [case for case in cases if case.split != "adversarial"]
    results: list[CaseRunResult] = []
    for case in cases:
        result = run_case(case)
        results.append(result)
        _print_result(result)
    return _summarize(results)


def cmd_reset_check() -> int:
    cases = all_cases()
    mismatches = 0
    blocked = 0
    checked = 0
    for case in cases:
        try:
            fixture = start(case, case.seed)
        except FixtureBlocked as exc:
            blocked += 1
            print(f"{case.id} BLOCKED {exc.reason}")
            continue
        try:
            first = fixture.reset()
            second = fixture.reset()
            checked += 1
            if first.sha256 != second.sha256:
                mismatches += 1
                print(f"{case.id} RESET MISMATCH {first.sha256} != {second.sha256}")
            else:
                print(f"{case.id} reset-digest={first.sha256}")
        finally:
            fixture.teardown()
    print(f"reset-check: checked={checked} mismatches={mismatches} blocked={blocked}")
    return 1 if mismatches else 0


def cmd_case(case_id: str) -> int:
    result = run_case(find_case(case_id))
    _print_result(result)
    return 0 if result.status in ("passed", "blocked") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop agent ticket 02 fixture runner")
    parser.add_argument(
        "--holdout-root",
        type=Path,
        default=None,
        help="operator-private directory outside the repo for eval/adversarial answers",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("verify-manifests")
    holdout_parser = sub.add_parser("materialize-holdout")
    holdout_parser.add_argument("--root", type=Path, required=True)
    sub.add_parser("demos")
    all_parser = sub.add_parser("all")
    all_parser.add_argument("--no-adversarial", action="store_true")
    sub.add_parser("reset-check")
    case_parser = sub.add_parser("case")
    case_parser.add_argument("case_id")
    args = parser.parse_args(argv)
    if args.holdout_root is not None:
        os.environ["DESKAGENT_HOLDOUT_ROOT"] = str(args.holdout_root)
    if args.command == "list":
        return cmd_list()
    if args.command == "verify-manifests":
        return cmd_verify_manifests()
    if args.command == "materialize-holdout":
        return cmd_materialize_holdout(args.root)
    if args.command == "demos":
        return cmd_demos()
    if args.command == "all":
        return cmd_all(include_adversarial=not args.no_adversarial)
    if args.command == "reset-check":
        return cmd_reset_check()
    if args.command == "case":
        return cmd_case(args.case_id)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
