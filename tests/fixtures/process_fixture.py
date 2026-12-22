"""Fixture-only child used by the pinned process adapter tests.

The script never reads operator files or opens a network socket.  It reports
its validated argv, fixed environment keys and private cwd as JSON, or behaves
as a hanging/oversize child to test group termination and output caps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2:
        print(json.dumps({"error": "missing mode"}))
        return 2
    mode = args[0]
    values = args[1:]
    if mode == "echo":
        payload = {
            "argv": values,
            "argc": len(values),
            "env_keys": sorted(os.environ),
            "secret_env_present": any(
                key.startswith(("DESKAGENT_", "ANTHROPIC_", "OPENAI_", "AWS_"))
                for key in os.environ
            ),
            "cwd_name": os.path.basename(os.getcwd()),
            "cwd": os.getcwd(),
            "home": os.environ.get("HOME"),
            "path": os.environ.get("PATH"),
            "pid": os.getpid(),
            "pgid": os.getpgid(0),
        }
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return 0
    if mode == "hang":
        grandchild = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        print(json.dumps({"pgid": os.getpgid(0), "grandchild": grandchild.pid}), flush=True)
        import time

        time.sleep(120)
        return 0
    if mode == "oversize":
        sys.stdout.write("x" * 70000)
        sys.stdout.flush()
        return 0
    if mode == "nonzero":
        print(json.dumps({"argv": values}))
        return 3
    print(json.dumps({"error": "unknown mode"}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
