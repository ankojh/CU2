"""Recurring computer-use telemetry, analysis, caching and improvement loop.

This package is intentionally Python 3.12 standard-library only so the sender,
receiver, analyzer, digest writer and isolated candidate loop run cleanly
without installing third-party runtime dependencies or modifying the macOS app.
"""

from __future__ import annotations

__all__ = [
    "BATCH_FORMAT_V1",
    "EVENT_FORMAT_V1",
    "SCHEMA_VERSION",
]

SCHEMA_VERSION = 1
EVENT_FORMAT_V1 = "deskagent.improvement.event.v1"
BATCH_FORMAT_V1 = "deskagent.improvement.batch.v1"
