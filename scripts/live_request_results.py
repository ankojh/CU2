#!/usr/bin/env python3
"""Report verified latency (seconds) from a typed RunLog or DEV speech events.

python3 scripts/live_request_results.py events.jsonl [run-log-directory]
A fixture reader may append a fixture_change only after independently observing
the expected transition. Include run, generation, id (step), clock=system_uptime,
at and reason=expected_change. Never include state, input or tool arguments.
"""

import contextlib
import json
import math
import statistics
import sys
from collections import Counter
from pathlib import Path

RUNS = Path.home() / "Library/Application Support/DeskAgent/runs"
SETUP = {"launch_app", "bring_to_front", "move_cursor"}


def timestamp(value):
    return type(value) in (float, int) and 0 <= value < math.inf


def rows(path):
    result = []
    for line in path.read_text().splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            row = json.loads(line)
            if (
                isinstance(row, dict)
                and isinstance(row.get("event"), str)
                and timestamp(row.get("at"))
            ):
                result.append(dict(row, run_file=str(path)))
    return sorted(result, key=lambda r: r["at"])


def union(spans):
    total = right = 0
    for start, end in sorted(spans):
        total += max(0, end - max(right, start))
        right = max(right, end)
    return total


def summarize(trace, origin, accepted, speech=None):
    read_only = {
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
    }

    def first(kind):
        return next((r["at"] for r in trace if r["event"] == kind), None)

    def key(r):
        return r["run_file"], r["id"]

    completion = first("result")
    cutoff = completion if completion is not None else math.inf
    steps = [r for r in trace if isinstance(r.get("id"), str) and r["at"] <= cutoff]
    acts = [
        r
        for r in steps
        if r.get("event") == "action_start"
        and isinstance(r.get("tool"), str)
        and r["tool"] not in read_only
    ]
    counts = Counter(map(key, acts))
    ends = {key(r): r for r in steps if r.get("event") == "action_end"}
    pairs = []
    for a in acts:
        end = ends.get(key(a))
        if end and counts[key(a)] == 1 and a["at"] <= end["at"] and a["tool"] == end.get("tool"):
            pairs.append((a, end))
    successes = [a for a, end in pairs if end.get("ok") is True]
    useful = [a for a in successes if a["tool"] not in SETUP]
    commands = {}
    for r in steps:
        if r["event"] == "command_ready":
            commands.setdefault(key(r), r["at"])
        elif r["event"] == "action_start" and timestamp(r.get("exact_command_at")):
            commands[key(r)] = r["exact_command_at"]

    def step_times(action):
        return dict(
            command_at=commands.get(key(action)) if action else None,
            gate_at=action["gate_at"] if timestamp(action.get("gate_at")) else None,
            dispatch_at=action.get("at"),
            ack_at=next((end["at"] for a, end in pairs if a is action), None),
        )

    # Legacy fields describe dispatch only. Never forward arbitrary log payloads.
    def metadata(actions):
        if actions:
            return {k: actions[0][k] for k in ("event", "at", "run_file", "id", "tool")}

    start = speech["speech_start"] if speech else origin
    result = dict(
        accepted_at=accepted,
        engine_ready_at=first("engine_ready"),
        scene_ready_at=first("scene_ready"),
        first_command_at=min(commands.values(), default=None),
        action_time=union((a["at"], e["at"]) for a, e in pairs),
        completion_at=completion,
        first_action=metadata(acts),
        first_successful=metadata(successes),
        next_useful=metadata(useful),
        first_successful_latency=successes[0]["at"] - start if successes else None,
        next_useful_latency=useful[0]["at"] - start if useful else None,
        first_visible_action=None,
        early=False,
        verified_at=None,
        latency=None,
        reason="missing_verification",
        **step_times(acts[0] if acts else {}),
    )
    if accepted is None:
        return dict(result, reason="missing_acceptance")
    if any(r.get("clock") != "system_uptime" for r in trace):
        return dict(result, reason="clock_mismatch")
    if speech and not speech["feed_start"] <= start <= origin <= accepted:
        return dict(result, reason="clock_mismatch")
    if first("interrupt") is not None:
        return dict(result, reason="interrupted")
    by_id = {a["id"]: a for a in acts if a.get("id") and counts[key(a)] == 1}
    for r in steps:
        action = by_id.get(r["id"])
        if not action or not start <= action["at"] <= r["at"]:
            continue
        exact = (
            r.get("event") == "target_frontmost"
            and action["tool"] == "launch_app"
            and timestamp(action.get("exact_command_at"))
            and accepted <= action["exact_command_at"] <= action["at"]
            and not speech
        )
        fixture = (
            r.get("event") == "fixture_change"
            and r.get("reason") == "expected_change"
            and r.get("tool", action["tool"]) == action["tool"]
            and action["tool"] not in SETUP
        )
        if exact or fixture:
            if any(
                t.get("event") in {"input", "fault"}
                and t.get("owner_or_unknown") is not False
                and start <= t["at"] <= r["at"]
                for t in trace
            ):
                return dict(result, reason="owner_input")
            # The recording rubric starts at speech onset. CU-02 additionally
            # requires dispatch after acceptance of the final utterance.
            if speech and result["first_visible_action"] is None:
                result.update(first_visible_action=r["at"], early=r["at"] < origin)
            if action["at"] < accepted:
                continue
            result.update(
                **step_times(action),
                verified_at=r["at"],
                verified_step=r["id"],
                latency=r["at"] - origin,
                reason="verified",
                from_acceptance=r["at"] - accepted,
            )
            if speech:
                result["from_speech_start"] = r["at"] - start
            break
    return result


def joined(events, logs, link, clip=None):
    run, generation = link.get("run"), link.get("generation")
    headers = [r for r in logs if r.get("event") == "run_start" and r.get("run") == run]
    if not run or type(generation) is not int or generation < 0 or len(headers) != 1:
        return summarize([], 0, None)
    header = headers[0]

    def scoped(r):
        return (
            r.get("run") == run
            and type(r.get("generation")) is int
            and r["generation"] == generation
            and r["at"] >= header["at"]
        )

    trace = [r for r in logs if r["run_file"] == header["run_file"] and scoped(r)]
    accepted = link["at"]
    origin = clip["speech_end"] if clip else accepted
    if clip:
        if not any(r.get("event") == "speech_accepted" and r["at"] == accepted for r in trace):
            accepted = None
        trace.extend(r for r in events if r.get("event") == "fixture_change" and scoped(r))
        trace.extend([clip, link, header])
    # OwnerWatch stamps system uptime without a clock label. Only these
    # session-wide veto events may omit it.
    for r in events:
        if (
            r["event"] in ("input", "fault")
            and r.get("owner_or_unknown") is not False
            and (not r.get("run") or (clip and scoped(r)))
            and r["at"] >= (clip["speech_start"] if clip else accepted)
        ):
            trace.append({"clock": "system_uptime", **r})
    trace.sort(key=lambda r: r["at"])
    return dict(summarize(trace, origin, accepted, clip), run=run, generation=generation)


def measurements(events, folder=RUNS):
    audio = [r for r in events if r["event"] == "audio"]
    if not audio:
        return [
            dict(joined(events, events, r), id=r.get("run"))
            for r in events
            if r.get("event") == "run_start" and r.get("input") == "typed"
        ]
    logs = [r for path in folder.glob("*.jsonl") for r in rows(path)]
    output = []
    for index, clip in enumerate(audio):
        if not all(timestamp(clip.get(k)) for k in ("feed_start", "speech_start", "speech_end")):
            output.append(dict(summarize([], 0, None), id=clip.get("id"), reason="missing_audio"))
            continue
        end = audio[index + 1]["at"] if index + 1 < len(audio) else events[-1]["at"] + 0.05
        window = [r for r in events if clip["feed_start"] <= r["at"] < end]
        links = [
            r for r in window if r.get("event") == "speech_accepted" and r.get("id") == clip["id"]
        ]
        if len(links) == 1:
            row = joined(window, logs, links[0], clip)
        else:
            # Legacy time-window matches can never establish verification.
            legacy = [r for r in logs if "run" not in r and clip["feed_start"] <= r["at"] < end]
            legacy.sort(key=lambda r: r["at"])
            row = summarize(legacy, clip["speech_end"], None, clip)
        row.update(
            id=clip["id"],
            speech_start=clip["speech_start"],
            speech_end=clip["speech_end"],
            duration=clip["speech_end"] - clip["speech_start"],
        )
        output.append(row)
    return output


def main():
    output = measurements(rows(Path(sys.argv[1])), Path(sys.argv[2]) if len(sys.argv) > 2 else RUNS)
    observed = [r["latency"] for r in output if r["latency"] is not None]
    print(
        json.dumps(
            {
                "requests": output,
                "median": statistics.median(observed) if observed else None,
                "early_long": sum(r["early"] and r["duration"] > 4 for r in output),
                "missing": len(output) - len(observed),
                "clock": "system_uptime seconds from typed acceptance or last voiced sample",
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
