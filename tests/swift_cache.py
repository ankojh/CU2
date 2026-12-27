"""Cache compiled Swift test harnesses across pytest processes.

The cache key is a SHA-256 of swiftc's version, every compile argument, and
the bytes of every source file argument. A lock file makes parallel pytest
processes compile a missing harness only once; the binary is written under a
temporary name and atomically renamed into place.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import platform
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest


def require_swiftc() -> str:
    """Return swiftc's path, or skip the calling test outside macOS."""
    swiftc = shutil.which("swiftc")
    if platform.system() != "Darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    return swiftc


def cached_swift_harness(swiftc: str, arguments: list[str], timeout: float = 120) -> Path:
    cache_dir = Path(tempfile.gettempdir()) / "deskagent-swift-harness-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    version = subprocess.run([swiftc, "--version"], capture_output=True, text=True, timeout=30)
    digest = hashlib.sha256()
    digest.update(b"deskagent-swift-harness-v1\0")
    digest.update(((version.stdout or "") + (version.stderr or "")).encode())
    for argument in arguments:
        digest.update(b"\0")
        digest.update(argument.encode())
        path = Path(argument)
        if path.is_file():
            digest.update(b"\0file\0")
            digest.update(path.read_bytes())
    key = digest.hexdigest()
    binary = cache_dir / f"harness-{key}"
    lock_path = cache_dir / f"harness-{key}.lock"
    with open(lock_path, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            if binary.is_file() and os.access(binary, os.X_OK):
                return binary
            temporary = cache_dir / f".harness-{key}-{os.getpid()}-{uuid.uuid4().hex}"
            built = subprocess.run(
                [swiftc, *arguments, "-o", str(temporary)],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if built.returncode != 0:
                temporary.unlink(missing_ok=True)
                raise AssertionError(built.stderr)
            os.replace(temporary, binary)
            return binary
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
