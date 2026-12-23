#!/usr/bin/env python3
"""About a minute, after explicit owner approval and authorization in a signed DEV copy.

DESKAGENT_OWNER_ALLOWED_MIC=1 python3 scripts/speech_live_check.py /path/to/test/DeskAgent.app
Build the copy with DESKAGENT_DEV_HARNESS, retain microphone entitlements when signing,
and never install it. Does not build, sign, install, click a prompt, or lock the Mac.
Audio-file checks cover this process's likely write locations, not the whole filesystem.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCREEN = Path(
    "/Users/ankojh/.traycer/epics/58ef6b5d-e9f0-4825-9d16-2d66718693f4/scratch/v2-run/screen.sh"
)
AUDIO = {".aif", ".aiff", ".wav", ".caf", ".m4a", ".mp3", ".flac", ".ogg", ".pcm", ".raw"}


def idle():
    text = subprocess.check_output(["/usr/sbin/ioreg", "-c", "IOHIDSystem"], text=True)
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', text)
    if not match:
        raise RuntimeError("Cannot observe owner input; stopping")
    return int(match[1]) / 1e9


def audio_files(roots):
    snapshot = {}
    for root in roots:
        for folder, _, files in os.walk(root, followlinks=False):
            for name in files:
                path = Path(folder) / name
                if path.suffix.lower() not in AUDIO:
                    continue
                try:
                    stat = path.stat()
                    snapshot[str(path)] = (stat.st_size, stat.st_mtime_ns)
                except OSError:
                    pass
    return snapshot


def launch(app, arguments, timeout=40):
    # LaunchServices preserves the app's TCC attribution; direct exec may use the terminal's.
    with tempfile.TemporaryDirectory(prefix="desk-speech-live-") as folder:
        output, error = Path(folder) / "out", Path(folder) / "err"
        try:
            result = subprocess.run(
                [
                    "/usr/bin/open",
                    "-W",
                    "-n",
                    "--stdout",
                    str(output),
                    "--stderr",
                    str(error),
                    str(app),
                    "--args",
                    *arguments,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            for line in output.read_text().splitlines() if output.exists() else []:
                try:
                    pid = json.loads(line).get("diagnostic_pid")
                    if pid:
                        command = subprocess.check_output(
                            ["/bin/ps", "-p", str(pid), "-o", "comm="], text=True
                        ).strip()
                        if command == str(app / "Contents/MacOS/DeskAgent"):
                            os.kill(pid, 15)
                except (ValueError, ProcessLookupError, subprocess.CalledProcessError):
                    pass
            raise RuntimeError("Live check timed out; stopped the diagnostic copy") from None
        lines = output.read_text().splitlines() if output.exists() else []
        return result.returncode, [json.loads(line) for line in lines if line.startswith("{")]


def main():
    if os.environ.get("DESKAGENT_OWNER_ALLOWED_MIC") != "1":
        raise RuntimeError("Requires explicit owner-allowed confirmation; no microphone started")
    app = Path(sys.argv[1]).resolve()
    if app == (Path.home() / "Applications/DeskAgent.app").resolve():
        raise RuntimeError("Use a throwaway test copy, never the installed app")
    binary = app / "Contents/MacOS/DeskAgent"
    check = json.loads(subprocess.check_output([str(binary), "--check-access"], text=True))
    if check.get("dev_harness") != "DESKAGENT_DEV_HARNESS_BUILD":
        raise RuntimeError("Refusing a build without the dev-harness check")
    _, ready_rows = launch(app, ["--speech-live-ready"], timeout=10)
    ready = ready_rows[-1] if ready_rows else {}
    if not ready.get("ready"):
        raise RuntimeError(
            "Mic is not already authorized in this signed copy, or Mac is locked; no prompt requested"
        )
    subprocess.run([str(SCREEN), "acquire", "06-live-check", "0"], check=True)
    try:
        previous = idle()
        for _ in range(100):
            time.sleep(0.2)
            current = idle()
            if current + 0.05 < previous:
                raise RuntimeError("Owner input detected; stopping")
            previous = current
        roots = [
            app,
            Path.cwd(),
            Path.home() / "Library/Application Support/DeskAgent",
            Path("/private/tmp"),
            Path(tempfile.gettempdir()),
        ]
        before = audio_files(roots)
        returncode, rows = launch(app, ["--speech-live-check"])
        after = audio_files(roots)
        changed = sorted(path for path, stat in after.items() if before.get(path) != stat)
        report = rows[-1] if rows else {"error": "no_report"}
        report["audio_files_created_or_changed"] = changed
        report["audio_check_scope"] = [str(root) for root in roots]
        report["no_audio_files_created_or_changed"] = not changed
        report["passed"] = report.get("passed", False) and not changed and returncode == 0
        print(json.dumps(report, indent=2))
        return 0 if report["passed"] else 1
    finally:
        subprocess.run([str(SCREEN), "release", "06-live-check"], check=False)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(json.dumps({"passed": False, "error": str(error)}))
        sys.exit(1)
