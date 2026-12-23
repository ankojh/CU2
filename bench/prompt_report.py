"""Print before/after results, retaining missing measurements as unmeasured."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path


def summarize(rows, task):
    chosen = [r for r in rows if r["task"] == task]
    times = [r["seconds"] for r in chosen if "seconds" in r]
    trips = [r["round_trips"] for r in chosen if "round_trips" in r]
    tokens = [r["tokens"] for r in chosen if r.get("tokens") is not None]
    return (
        f"{statistics.median(times):.3f}s / {max(times):.3f}s" if times else "unmeasured",
        str(statistics.median(trips)) if trips else "—",
        str(statistics.median(tokens)) if tokens else "unavailable",
        f"{sum(bool(r.get('success')) for r in chosen)}/{len(chosen)}",
    )


def print_report(before_path: Path, after_path: Path | None = None):
    before = json.loads(before_path.read_text())
    after = json.loads(after_path.read_text()) if after_path else []
    tasks = json.loads(Path(__file__).with_name("prompt_tasks.json").read_text())
    print(
        "| Task | Before median / worst | Trips | Tokens | Success | After median / worst | Trips | Tokens | Success |"
    )
    print("|---|---|---|---|---|---|---|---|---|")
    for task in tasks:
        print(
            "| "
            + " | ".join(
                (task["id"], *summarize(before, task["id"]), *summarize(after, task["id"]))
            )
            + " |"
        )
    # Compare only a complete, matched successful set. Missing work is not an improvement.
    ids = [t["id"] for t in tasks if not t.get("status")]
    matched = all(
        sum(r["task"] == t and r.get("success", False) for r in rows) == 3
        for t in ids
        for rows in (before, after)
    )
    if matched:
        medians = [statistics.median(r["seconds"] for r in rows) for rows in (before, after)]
        print(f"Overall median reduction: {100 * (1 - medians[1] / medians[0]):.1f}%")
    else:
        print(
            "Overall reduction: unmeasured (requires three successful runs per active task in both sets)."
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path, nargs="?")
    args = parser.parse_args()
    print_report(args.before, args.after)


if __name__ == "__main__":
    main()
