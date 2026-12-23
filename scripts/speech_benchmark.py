#!/usr/bin/env python3
"""Manual, microphone-free synthetic speech benchmark. Never plays audio.

Usage: python3 scripts/speech_benchmark.py /path/DeskAgent /tmp/desk-speech-benchmark
For a quick steady-noise check, append --noise-check <phrase-0.wav>.
Creates only synthetic fixtures and event JSON in the explicitly supplied directory.
"""

import json
import math
import random
import re
import struct
import subprocess
import sys
import wave
from pathlib import Path

PHRASES = [
    "Open TextEdit and write the number three.",
    "Open Notes and make a new note.",
    "Switch to Finder and open Downloads.",
    "Open Calculator and enter forty two plus eight.",
    "Open Safari and search for the weather in Mumbai.",
    "Draw a blue circle in the middle.",
    "Make that circle a little bigger.",
    "Move the window to the left.",
    "Scroll down three pages.",
    "Go back to the previous tab.",
    "Select the last sentence.",
    "Change the heading to Project Plan.",
    "Open Calendar and show next week.",
    "Open Preview and zoom in.",
    "Find the word meeting in this document.",
    "Open System Settings.",
    "Stop what you are doing.",
    "Replace that word with tomorrow.",
    "Draw a red star beside the circle.",
    "Open TextEdit and type hello world.",
]
CONTEXT = "TextEdit,Notes,Finder,Downloads,Calculator,Safari,Mumbai,Calendar,Preview,System Settings,Project Plan"
VOICES = [("India", "Rishi (English (India))"), ("US", "Samantha")]


def words(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def distance(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        new = [i]
        for j, y in enumerate(b, 1):
            new.append(min(new[-1] + 1, row[j] + 1, row[j - 1] + (x != y)))
        row = new
    return row[-1]


def percentile(xs, p):
    xs = sorted(xs)
    return xs[max(0, math.ceil(len(xs) * p) - 1)] if xs else None


def fixture(root, index, voice):
    tag, name = voice
    path = root / f"{tag}-{index:02}.wav"
    aiff = path.with_suffix(".aiff")
    subprocess.run(["say", "-v", name, "-r", "190", "-o", str(aiff), PHRASES[index]], check=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16", str(aiff), str(path)], check=True)
    with wave.open(str(path), "rb") as f:
        params = f.getparams()
        data = f.readframes(f.getnframes())
    samples = struct.unpack("<" + "h" * (len(data) // 2), data)
    active = [i // params.nchannels for i, x in enumerate(samples) if abs(x) > 260]
    onset = min(active) / params.framerate
    offset = max(active) / params.framerate
    with wave.open(str(path), "wb") as f:
        f.setparams(params)
        f.writeframes(data + bytes(int(params.framerate * 1.5) * params.nchannels * 2))
    return path, onset, offset


def run_case(binary, root, audio, index, voice, locale, context):
    path, onset, offset = audio
    cmd = [binary, "--transcribe", str(path), "--locale", locale]
    if context:
        cmd += ["--context", CONTEXT]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    stem = f"{voice}-{index:02}-{locale}-{'context' if context else 'plain'}"
    (root / f"{stem}.json").write_text(json.dumps(events, indent=2))
    started = next((e["time"] for e in events if e["event"] == "started"), 0)
    partials = [
        e for e in events if e["event"] in ("partial", "final") and e.get("text", "").strip()
    ]
    finals = [e for e in events if e["event"] == "final"]
    # Apply time-range replacement, matching the app's transcript assembly.
    segments = []
    for event in finals:
        segments = [
            s
            for s in segments
            if not (s["start"] < event["end"] and event["start"] < s["end"])
            and abs(s["start"] - event["start"]) >= 0.001
        ]
        segments.append(event)
    text = " ".join(e["text"] for e in sorted(segments, key=lambda e: e["start"]))
    reference = words(PHRASES[index])
    row = dict(
        phrase=index,
        voice=voice,
        locale=locale,
        context=context,
        reference=PHRASES[index],
        transcript=text,
        exit=result.returncode,
        word_errors=distance(reference, words(text)),
        words=len(reference),
        first_words=partials[0]["time"] - started - onset if partials else None,
        phrase_final=max(e["time"] for e in finals) - started - offset if finals else None,
    )
    print(json.dumps(row), flush=True)
    return row


def noise_check(binary, root, clean_path):
    """Mix seeded steady noise into phrase 0; use clean PCM for the speech boundary."""
    with wave.open(str(clean_path), "rb") as f:
        params = f.getparams()
        data = f.readframes(f.getnframes())
    clean = struct.unpack("<" + "h" * (len(data) // 2), data)
    rate, channels = params.framerate, params.nchannels
    offset = max(i // channels for i, value in enumerate(clean) if abs(value) > 260) / rate
    generator = random.Random(6)
    rows = []
    for rms in [0.01, 0.015, 0.02]:
        padded = [0] * (rate * channels) + list(clean) + [0] * int(rate * channels * 1.5)
        noisy = [max(-32768, min(32767, int(x + generator.gauss(0, rms * 32768)))) for x in padded]
        path = root / f"noise-{rms}.wav"
        with wave.open(str(path), "wb") as f:
            f.setparams(params)
            f.writeframes(struct.pack("<" + "h" * len(noisy), *noisy))
        result = subprocess.run(
            [binary, "--transcribe", str(path), "--locale", "en_IN", "--context", CONTEXT],
            capture_output=True,
            text=True,
            timeout=30,
        )
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        (root / f"noise-{rms}-events.json").write_text(json.dumps(events, indent=2))
        started = next(e["time"] for e in events if e["event"] == "started")
        finals = [e for e in events if e["event"] == "final"]
        row = dict(
            noise_rms=rms,
            final_latency=max(e["time"] for e in finals) - started - offset - 1,
            transcript=" ".join(e["text"] for e in finals),
            exit=result.returncode,
        )
        rows.append(row)
        print(json.dumps(row), flush=True)
    (root / "noise-report.json").write_text(json.dumps(rows, indent=2))


def main():
    binary, folder = sys.argv[1:3]
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) > 3 and sys.argv[3] == "--noise-check":
        noise_check(binary, root, Path(sys.argv[4]))
        return
    fixtures = [
        (i, voice[0], fixture(root, i, voice)) for voice in VOICES for i in range(len(PHRASES))
    ]
    # Sequential transcription avoids contention influencing latency measurements.
    rows = [
        run_case(binary, root, audio, i, voice, locale, context)
        for locale in ["en_IN", "en_US"]
        for context in [False, True]
        for i, voice, audio in fixtures
    ]
    summary = []
    for locale in ["en_IN", "en_US"]:
        for context in [False, True]:
            group = [r for r in rows if r["locale"] == locale and r["context"] == context]
            first = [r["first_words"] for r in group if r["first_words"] is not None]
            final = [r["phrase_final"] for r in group if r["phrase_final"] is not None]
            summary.append(
                dict(
                    locale=locale,
                    context=context,
                    samples=len(group),
                    wer=sum(r["word_errors"] for r in group) / sum(r["words"] for r in group),
                    first_p50=percentile(first, 0.5),
                    first_p95=percentile(first, 0.95),
                    final_p50=percentile(final, 0.5),
                    final_p95=percentile(final, 0.95),
                    failures=sum(r["exit"] != 0 or not r["transcript"] for r in group),
                )
            )
    report = dict(
        note="Synthetic Rishi (India) and Samantha (US) voices, not the owner. 20 phrases per voice; real-time file input; no microphone. WER normalizes case/punctuation only; timing uses PCM amplitude threshold (260/32768) for speech onset/offset. Sequential runs.",
        summary=summary,
        rows=rows,
    )
    (root / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
