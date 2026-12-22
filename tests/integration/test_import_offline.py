"""Offline import test for the ticket-01 contract package."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"


def test_clean_import_has_no_display_network_or_profile_side_effects() -> None:
    script = "\n".join(
        [
            "import socket",
            "class _BlockedSocket:",
            "    def __init__(self, *args, **kwargs):",
            "        raise AssertionError('socket opened during import')",
            "def _blocked(*args, **kwargs):",
            "    raise AssertionError('network call during import')",
            "socket.socket = _BlockedSocket",
            "socket.create_connection = _blocked",
            "socket.getaddrinfo = _blocked",
            "import sys",
            "import deskagent.contracts",
            "import deskagent.contracts.actions",
            "import deskagent.contracts.errors",
            "import deskagent.contracts.export",
            "import deskagent.contracts.ports",
            "import deskagent.contracts.types",
            "forbidden = {",
            "    'tkinter', 'PyQt5', 'PyQt6', 'PySide6', 'Xlib', 'pynput',",
            "    'pyautogui', 'playwright', 'selenium', 'requests', 'httpx',",
            "    'aiohttp', 'urllib3', 'openai', 'anthropic', 'keyring',",
            "    'google', 'boto3', 'platformdirs',",
            "}",
            "loaded = sorted({name.split('.')[0] for name in sys.modules if name.split('.')[0] in forbidden})",
            "assert not loaded, loaded",
            "for bad_module in ('urllib.request', 'http.client', 'ssl'):",
            "    assert bad_module not in sys.modules, bad_module",
            "for module in list(sys.modules):",
            "    if module.startswith('deskagent'):",
            "        assert module == 'deskagent' or module.startswith('deskagent.contracts'), module",
        ]
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(SRC_DIR) if not existing else f"{SRC_DIR}{os.pathsep}{existing}"
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
