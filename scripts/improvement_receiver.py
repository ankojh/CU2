#!/usr/bin/env python3
"""Standalone Python 3.12 forced-command stdin receiver for CU2 telemetry.

Zero third-party dependencies (stdlib only). Intended for SSH
``authorized_keys`` with a fixed ``--host`` argument, e.g.::

    command="/path/to/python3.12 /path/to/scripts/improvement_receiver.py --host bmbp --inbox-dir /path/to/inbox",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc ssh-ed25519 ...
"""

from __future__ import annotations

import sys
from pathlib import Path


def _bootstrap_src() -> None:
    here = Path(__file__).resolve()
    candidates = [here.parent.parent / "src", here.parent.parent, here.parent]
    for candidate in candidates:
        if (candidate / "deskagent" / "improvement" / "receiver.py").is_file():
            text = str(candidate)
            if text not in sys.path:
                sys.path.insert(0, text)
            return


if __name__ == "__main__":
    _bootstrap_src()
    from deskagent.improvement.receiver import main

    raise SystemExit(main())
