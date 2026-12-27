#!/usr/bin/env python3
"""Summarize real-speed recordings. Never launches or acts in an owner app.

Record audio externally as 01.wav ... 10.wav from requests.json. For each
screen recording, annotate monotonic seconds speech_start, speech_end and
first_visible_action in a JSON array, with matching id and recording path.
Run: python3 measure.py observed.json. Absent measurements stay untested.
Screen access and playback require v2-run/screen.sh acquire 07 first.
"""

import json
import statistics
import sys
from pathlib import Path


def report(path: str) -> int:
    observations = {x["id"]: x for x in json.loads(Path(path).read_text())}
    requests = json.loads(Path(__file__).with_name("requests.json").read_text())
    latencies, longer, early = [], 0, 0
    print("id\tduration_s\tfirst_action_s\tbefore_end\trecording")
    for request in requests:
        row = observations.get(request["id"])
        if not row or any(
            row.get(k) is None for k in ("speech_start", "speech_end", "first_visible_action")
        ):
            print(f"{request['id']}\tUNTESTED")
            continue
        start, end, action = (
            float(row[k]) for k in ("speech_start", "speech_end", "first_visible_action")
        )
        if end < start or action < start:
            raise ValueError(f"Invalid event order for {request['id']}")
        duration, latency, before = end - start, action - start, action < end
        latencies.append(latency)
        if duration > 4:
            longer += 1
            early += before
        print(
            f"{request['id']}\t{duration:.3f}\t{latency:.3f}\t{before}\t{row.get('recording', '')}"
        )
    median = statistics.median(latencies) if latencies else None
    print(f"measured={len(latencies)}/10 median_s={median} early_long={early}/{longer}")
    passed = (
        len(latencies) == 10 and median is not None and median < 2.5 and longer >= 8 and early >= 8
    )
    print("PASS" if passed else "NOT YET ACCEPTED")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(report(sys.argv[1]))
