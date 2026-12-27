#!/usr/bin/env python3
"""Join DEV speech-file sample clocks to RunLog actions; never drives the desktop.

python3 scripts/live_request_results.py events.jsonl [run-log-directory]
An action_start is a driver dispatch timestamp, not proof of screen change.
Keep the window-list/screenshot cross-checks beside these results.
"""

import contextlib
import json
import statistics
import sys
from pathlib import Path


def rows(path):
    result = []
    for line in path.read_text().splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            result.append(json.loads(line))
    return result


def main():
    events = rows(Path(sys.argv[1]))
    folder = (
        Path(sys.argv[2])
        if len(sys.argv) > 2
        else Path.home() / "Library/Application Support/DeskAgent/runs"
    )
    audio = sorted((r for r in events if r.get("event") == "audio"), key=lambda r: r["feed_start"])
    logs = []
    for path in folder.glob("*.jsonl"):
        for row in rows(path):
            row["run_file"] = str(path)
            logs.append(row)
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
    output = []
    for index, clip in enumerate(audio):
        end = (
            audio[index + 1]["feed_start"]
            if index + 1 < len(audio)
            else max(r["at"] for r in events) + 0.05
        )
        acts = sorted(
            (
                r
                for r in logs
                if r.get("event") == "action_start"
                and r.get("tool") not in read_only
                and clip["feed_start"] <= r.get("at", -1) < end
            ),
            key=lambda r: r["at"],
        )
        first = acts[0] if acts else None
        endings = {
            (r.get("run_file"), r.get("id")): r
            for r in logs
            if r.get("event") == "action_end" and clip["feed_start"] <= r.get("at", -1) < end
        }
        successes = [
            r for r in acts if endings.get((r.get("run_file"), r.get("id")), {}).get("ok") is True
        ]
        successful = successes[0] if successes else None
        useful = next(
            (
                r
                for r in successes
                if r.get("tool") not in {"launch_app", "bring_to_front", "move_cursor"}
            ),
            None,
        )
        row = {
            "id": clip["id"],
            "duration": clip["speech_end"] - clip["speech_start"],
            "speech_start": clip["speech_start"],
            "speech_end": clip["speech_end"],
            "first_action": first,
            "latency": first["at"] - clip["speech_start"] if first else None,
            "early": first["at"] < clip["speech_end"] if first else False,
        }
        row.update(
            first_successful=successful,
            first_successful_latency=successful["at"] - clip["speech_start"]
            if successful
            else None,
            next_useful=useful,
            next_useful_latency=useful["at"] - clip["speech_start"] if useful else None,
        )
        output.append(row)
    observed = [r["latency"] for r in output if r["latency"] is not None]
    print(
        json.dumps(
            {
                "requests": output,
                "median": statistics.median(observed) if observed else None,
                "early_long": sum(r["early"] and r["duration"] > 4 for r in output),
                "missing": sum(r["latency"] is None for r in output),
                "clock": "action_start requires visible-state cross-check",
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
