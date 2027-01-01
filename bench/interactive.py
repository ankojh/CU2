"""Offline Mac paired replay schedule and receipt scorer. See bench/INTERACTIVE.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .apps.desktop.seed import build_desktop_seed
from .pricing import usd_per_verified_success
from .stats import latency_percentiles

Row = dict[str, Any]
MANIFEST = json.loads(
    Path(__file__).with_name("manifests").joinpath("interactive.json").read_text()
)
BASE = MANIFEST["baseline"]
DEADLINE = MANIFEST["deadline_ms"]
HOST = ("hardware", "os_version", "display_scale", "network_region", "cache")
ROUTE = ("route", "resolved_model", "cost_basis")
FAILURES = {"interrupted", "owner_input", "missing_verification", "wrong_state", "timeout"}


def digest(value: Row) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def reset(case: Row, seed: int) -> Row:
    windows = {}
    for tenant, target in [("Atlas", 142), ("Birch", 263)]:
        if tenant == "Birch" and case["id"] != "two_windows":
            continue
        data = build_desktop_seed(
            seed=seed, tenant=tenant, target_id=target, query="", fault=case.get("fault")
        )
        windows[tenant] = dict(
            records=list(data.main_records),
            sibling_records=list(data.sibling_records),
            fault=case.get("fault"),
            target_id=target,
            note_field=True,
            selected_record=None,
            entry_text="",
            note="",
        )
    return windows


def schedule(seed: int, pairs: int, cache: str) -> Iterator[Row]:
    rng = random.Random(seed)
    manifest_sha256 = digest(MANIFEST)
    for repeat in range(pairs):
        cases = MANIFEST["cases"].copy()
        rng.shuffle(cases)
        for case in cases:
            arms = ["baseline", "candidate"]
            rng.shuffle(arms)
            for arm in arms:
                task = dict(
                    manifest_sha256=manifest_sha256,
                    case_id=case["id"],
                    seed=seed + repeat,
                    input=case["input"],
                    prompt=case["prompt"],
                    cache=cache,
                    deadline_ms=DEADLINE,
                    windows=reset(case, seed + repeat),
                )
                yield dict(
                    run=f"{case['id']}:{seed + repeat}:{cache}:{arm}",
                    arm=arm,
                    reset_sha256=digest(task),
                    task=task,
                )


def simulate(job: Row) -> Row:
    """Disposable in-memory fixture. Fabricated clocks and charges, never Mac evidence."""
    task = job["task"]
    case = task["case_id"]
    windows = task["windows"]
    main = windows["Atlas"]
    row: Row = dict(
        run=job["run"],
        generation=0,
        reset_sha256=digest(task),
        source="simulation",
        build=BASE if job["arm"] == "baseline" else "f" * 40,
        hardware="fixture",
        os_version="fixture",
        display_scale=2,
        network_region="fixture",
        cache=task["cache"],
        route="hosted",
        resolved_model="fixture",
        cost_basis="fixture",
        rtt_ms=10,
        cost_micro_usd=100,
        interventions=0,
        timeout=False,
        clock="system_uptime",
        accepted_at=10,
        verified_at=10.2,
        goal_at=10.2,
        reason="verified",
    )
    if task["input"] == "speech":
        row.update(speech_start=8, speech_end=9.9, audio_sha256=digest({"text": task["prompt"]}))
    observed: Row
    if case == "search":
        ids = [r["id"] for r in main["records"] if "145" in r["label"]]
        main.update(entry_text="145", visible_record_ids=ids)
        observed = dict(entry_text=main["entry_text"], visible_record_ids=ids)
    elif case == "two_windows":
        observed = {name: w["records"][0]["id"] for name, w in windows.items()}
        row.update(goal_at=10.5)
    elif case == "exact_open":
        observed = {"frontmost": "com.apple.calculator"}
        row.update(route="deterministic", resolved_model="none", cost_micro_usd=0)
    elif case in {"typed", "speech", "ambiguous"}:
        main["selected_record"] = main["records"][-1 if case == "ambiguous" else 0]["id"]
        observed = {"selected_record": main["selected_record"]}
    else:
        main["note"] = {
            "draft": "Review tomorrow",
            "correction": "blue",
            "canvas": "CANVAS ANCHOR",
        }[case]
        observed = {"note": main["note"]}
    if case == "canvas" and task["seed"] % 2:
        row.update(reason="timeout", timeout=True, verified_at=None, goal_at=None)
        observed = {}
    if case == "correction" and task["seed"] % 2:
        row.update(interventions=1)
    return dict(row, observed=observed)


def number(value: Any) -> bool:
    return type(value) in (float, int) and bool(0 <= value < math.inf)


def check(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def measure(job: Row, row: Row, simulation: bool) -> Row:
    task = job["task"]
    check(row["source"] == ("simulation" if simulation else "mac_fixture"), "source")
    check(row["run"] == job["run"] and row["reset_sha256"] == job["reset_sha256"], "order/reset")
    check(
        row["clock"] == "system_uptime"
        and type(row["generation"]) is int
        and row["generation"] == 0,
        "clock/generation",
    )
    check(
        re.fullmatch("[0-9a-f]{40}", row["build"])
        and (row["build"] == BASE) == (job["arm"] == "baseline"),
        "build",
    )
    placeholders = {"", "unknown"} if simulation else {"", "unknown", "fixture", "simulation"}
    for key in (*HOST, *ROUTE):
        if key != "display_scale":
            check(isinstance(row[key], str) and row[key].strip().lower() not in placeholders, key)
    check(number(row["display_scale"]) and row["display_scale"] > 0, "scale")
    check(row["cache"] == task["cache"] and number(row["rtt_ms"]), "cache/rtt")
    for key in ("interventions", "cost_micro_usd"):
        check(type(row[key]) is int and row[key] >= 0, key)
    check(
        row["route"] in ("hosted", "deterministic")
        and (row["route"] == "deterministic") == (row["resolved_model"] == "none"),
        "route",
    )
    check(
        type(row["timeout"]) is bool and row["timeout"] == (row["reason"] == "timeout"), "timeout"
    )
    speech = task["input"] == "speech"
    if speech:
        check(re.fullmatch("[0-9a-f]{64}", row["audio_sha256"]), "audio")
    if row["reason"] in FAILURES:
        return {"failure": row["reason"]}
    check(row["reason"] == "verified", "reason")
    accepted, first, end = row["accepted_at"], row["verified_at"], row["goal_at"]
    check(all(map(number, [accepted, first, end])) and accepted <= first <= end, "verification")
    origin = accepted
    if speech:
        start, origin = row["speech_start"], row["speech_end"]
        check(number(start) and number(origin) and start < origin <= accepted, "speech")
    goal = next(case["goal"] for case in MANIFEST["cases"] if case["id"] == task["case_id"])
    if end > origin + DEADLINE / 1000:
        return {"failure": "timeout"}
    if row["observed"] != goal:
        return {"failure": "wrong_state"}
    if row["interventions"]:
        return {"failure": "intervention"}
    result = dict(
        first_ms=round((first - origin) * 1000, 3), completion_ms=round((end - origin) * 1000, 3)
    )
    if speech:
        result["from_speech_start_ms"] = round((first - start) * 1000, 3)
    return result


def summarize(rows: list[Row]) -> Row:
    successes = [r for r in rows if "failure" not in r]
    n = len(successes)
    cost = sum(r["cost_micro_usd"] for r in rows)
    failures = Counter(r["failure"] for r in rows if "failure" in r)
    return dict(
        **{k: rows[0][k] for k in ROUTE},
        attempts=len(rows),
        verified=n,
        verified_rate=n / len(rows),
        failures=failures,
        timeouts=failures["timeout"],
        interventions=sum(r["interventions"] for r in rows),
        cost_micro_usd=cost,
        usd_per_success=usd_per_verified_success(cost, n),
        rtt_ms=latency_percentiles([r["rtt_ms"] for r in rows]),
        all_attempts_ms=latency_percentiles([r.get("first_ms", DEADLINE) for r in rows]),
        **{
            k: latency_percentiles([r[k] for r in successes if k in r])
            for k in ("first_ms", "completion_ms", "from_speech_start_ms")
        },
    )


def score(jobs: list[Row], receipts: list[Row], simulation: bool = False) -> Row:
    check(len(jobs) == len(receipts) > 0, f"expected {len(jobs)} receipts, found {len(receipts)}")
    groups: dict[str, list[Row]] = defaultdict(list)
    builds: Row = {}
    host: Row = {}
    audio: Row = {}
    routes: Row = {}
    for job, row in zip(jobs, receipts, strict=True):
        try:
            metric = measure(job, row, simulation)
            arm = job["arm"]
            check(builds.setdefault(arm, row["build"]) == row["build"], "build changed")
            for key in HOST:
                check(host.setdefault(key, row[key]) == row[key], key)
            cohort = job["task"]["case_id"]
            group = groups[f"{cohort}/{arm}"]
            if job["task"]["input"] == "speech":
                clip = row["audio_sha256"]
                check(audio.setdefault(cohort, clip) == clip, "audio mismatch")
            route = row["route"]
            check(not group or group[0]["route"] == route, "route changed")
            config = {k: row[k] for k in ROUTE}
            check(routes.setdefault(f"{cohort}/{route}", config) == config, "model/cost mismatch")
            for key in (*ROUTE, "cost_micro_usd", "interventions", "rtt_ms"):
                metric[key] = row[key]
            group.append(metric)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{job['run']}: invalid receipt ({exc})") from exc
    results = {key: summarize(rows) for key, rows in sorted(groups.items())}
    missing = [
        key
        for key, r in results.items()
        if not r["verified"] or r["failures"]["missing_verification"]
    ]
    return dict(
        status="BLOCKED" if simulation or missing else "EXPLORATORY",
        source="simulation" if simulation else "mac_fixture",
        reason="synthetic only" if simulation else "missing verification" if missing else None,
        missing_verification=missing,
        builds=builds,
        environment=host,
        cohorts=results,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=3)
    parser.add_argument("--pairs", type=int, default=2)
    parser.add_argument("--cache", choices=("warm", "cold"), default="warm")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--simulate", action="store_true")
    mode.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error("pairs must be positive")
    jobs = list(schedule(args.seed, args.pairs, args.cache))
    if args.plan:
        for job in jobs:
            print(json.dumps(job))
        return 0
    try:
        if args.simulate:
            rows = [simulate(job) for job in jobs]
        elif args.evidence:
            rows = [json.loads(line) for line in args.evidence.read_text().splitlines()]
        else:
            raise ValueError("missing live Mac fixture receipts")
        result = score(jobs, rows, args.simulate)
    except OSError:
        result = dict(status="BLOCKED", reason="cannot read Mac fixture receipts")
    except ValueError as exc:
        result = dict(status="BLOCKED", reason=str(exc))
    result.update(
        seed=args.seed, pairs=args.pairs, cache=args.cache, manifest_sha256=digest(MANIFEST)
    )
    print(json.dumps(result, indent=2))
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
