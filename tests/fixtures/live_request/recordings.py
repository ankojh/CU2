#!/usr/bin/env python3
"""Prepare deterministic speech audio and annotate real-speed playback.

Prepare (silent): python3 recordings.py prepare /absolute/path/to/audio
Playback, ONLY while holding the shared 07 screen lease and with a test app
frontmost: python3 recordings.py play /absolute/path/to/audio --id 1

Audio route: afplay -> current default output -> room -> current default input
-> DeskAgent's on-device recognizer. On this Mac that is MacBook Pro Speakers
(audible) to MacBook Pro Microphone. There is no digital audio injection.
The owner must enable the installed DeskAgent mic switch before playback, and
microphone permission must already be granted. A system/hardware mic mute must
be off. This script does not change devices, volume, switches or permissions.
Press Return at the first visible action; it logs its monotonic timestamp and
the afplay start/end timestamps as JSON. Check the screen recording to refine
any human reaction delay, then combine rows into observed.json for measure.py.
No claim of measured performance comes from the prepare command.
"""

import argparse
import json
import subprocess
import threading
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["prepare", "play"])
    parser.add_argument("audio", type=Path)
    parser.add_argument("--id", type=int)
    args = parser.parse_args()
    requests = json.loads(Path(__file__).with_name("requests.json").read_text())
    if args.mode == "prepare":
        args.audio.mkdir(parents=True, exist_ok=True)
        for row in requests:
            subprocess.run(
                ["say", "-r", "150", "-o", str(args.audio / f"{row['id']:02}.aiff"), row["text"]],
                check=True,
            )
        return
    if args.id not in range(1, 11):
        parser.error("--id 1..10 is required for playback")
    path = args.audio / f"{args.id:02}.aiff"
    if not path.is_file():
        parser.error("prepare the audio files first")
    devices = json.loads(
        subprocess.check_output(["system_profiler", "SPAudioDataType", "-json"], text=True)
    )
    items = devices.get("SPAudioDataType", [{}])[0].get("_items", [])
    outputs = [
        item["_name"]
        for item in items
        if item.get("coreaudio_default_audio_output_device") == "spaudio_yes"
    ]
    inputs = [
        item["_name"]
        for item in items
        if item.get("coreaudio_default_audio_input_device") == "spaudio_yes"
    ]
    print(
        f"Audible acoustic playback: {', '.join(outputs) or 'unknown output'} -> room -> {', '.join(inputs) or 'unknown microphone'}",
        flush=True,
    )
    print(
        "DeskAgent mic switch must be ON; microphone permission granted; system/hardware mic mute OFF.",
        flush=True,
    )
    row = {"id": args.id, "recording": str(path.resolve()), "first_visible_action": None}
    input("Hold screen lease 07, focus your test app, enable the mic, then press Return to play: ")
    row["speech_start"] = time.monotonic()
    process = subprocess.Popen(["afplay", str(path)])

    def ended() -> None:
        process.wait()
        row["speech_end"] = time.monotonic()

    watcher = threading.Thread(target=ended)
    watcher.start()
    input("Press Return at the first visible action: ")
    row["first_visible_action"] = time.monotonic()
    watcher.join()
    print(json.dumps(row))


if __name__ == "__main__":
    main()
