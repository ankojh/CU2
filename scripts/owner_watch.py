"""Metadata-only owner input watchdog. Never types, clicks or asks for access.

Use OwnerWatch(trusted_executables=[driver_binary, deskagent_binary]) as a
context manager. Wait for seconds_since_owner >= 20 before taking a lease.
During a run, snapshot generation then abort if it changes. Agent events with
an exact allowlisted executable, trusted PID, or the DRAW tag do not change
generation. Unknown origins and tap failures always abort; never mask an entire
tool call.
"""

import hashlib
import json
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path


class OwnerWatch:
    def __init__(self, trusted_executables=(), trusted_pids=(), log=None):
        source = Path(__file__).with_suffix(".swift")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
        binary = Path(tempfile.gettempdir()) / f"desk-owner-watch-{digest}"
        if not binary.is_file():
            subprocess.run(
                ["swiftc", "-parse-as-library", "-O", str(source), "-o", str(binary)],
                check=True,
                capture_output=True,
                timeout=60,
            )
        command = [str(binary)]
        for executable in trusted_executables:
            command.extend(["--trusted-executable", str(Path(executable).resolve())])
        for pid in trusted_pids:
            command.extend(["--trusted-pid", str(int(pid))])
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.generation = 0
        self.last_owner = time.monotonic()
        self.fault = None
        self.ready = queue.Queue()
        self.log = Path(log) if log else None
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()
        try:
            event = self.ready.get(timeout=5)
        except queue.Empty as err:
            self.close()
            raise RuntimeError("Owner watchdog unavailable: startup_timeout") from err
        if event != "ready":
            self.close()
            raise RuntimeError(f"Owner watchdog unavailable: {event}")

    def _read(self):
        saw_ready = False
        try:
            assert self.process.stdout is not None
            for line in self.process.stdout:
                row = json.loads(line)
                if self.log:
                    with self.log.open("a") as handle:
                        handle.write(json.dumps(row) + "\n")
                if row["event"] in ("ready", "fault"):
                    saw_ready = True
                    self.ready.put(row.get("reason", row["event"]))
                if row["event"] == "input" and row["owner_or_unknown"]:
                    self.generation += 1
                    self.last_owner = time.monotonic()
                if row["event"] == "fault":
                    self.fault = row.get("reason")
        finally:
            self.fault = self.fault or "watchdog_exited"
            if not saw_ready:
                self.ready.put(self.fault)

    @property
    def seconds_since_owner(self):
        self.check()
        return time.monotonic() - self.last_owner

    def check(self, generation=None):
        if self.fault or self.process.poll() is not None:
            raise RuntimeError(f"Owner watchdog failed: {self.fault}")
        if generation is not None and generation != self.generation:
            raise RuntimeError("Owner or unknown input detected")

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        if self.process.stdout is not None:
            self.process.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
