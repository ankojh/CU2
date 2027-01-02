#!/usr/bin/env python3
"""Standalone Python 3.12 incremental telemetry sender for DeskAgent run logs.

Zero third-party dependencies (stdlib only). Tails new complete JSONL lines
from ``--runs-dir``, tracks offsets/outbox in a separate ``--state-dir``, and
ships sanitized v1 batches over a pinned SSH config alias (or ``--mode file``
for offline fixtures).
"""

from __future__ import annotations

import sys
from pathlib import Path


def _bootstrap_src() -> None:
    here = Path(__file__).resolve()
    candidates = [here.parent.parent / "src", here.parent.parent, here.parent]
    for candidate in candidates:
        if (candidate / "deskagent" / "improvement" / "sender.py").is_file():
            text = str(candidate)
            if text not in sys.path:
                sys.path.insert(0, text)
            return


if __name__ == "__main__":
    _bootstrap_src()
    from deskagent.improvement.sender import main

    raise SystemExit(main())
