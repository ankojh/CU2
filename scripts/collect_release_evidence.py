#!/usr/bin/env python3
"""Collect real guard/packaging evidence into the JSON consumed by eval-live.

This script runs the actual local checks (it does not invent pass flags).  Any
command that cannot run on this host, fails, or was not recorded stays missing
(null/false) so the release gates remain BLOCKED rather than green.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _run(
    repo: Path,
    command: list[str],
    *,
    timeout: float = 3600.0,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd if cwd is not None else repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        output = (result.stdout + "\n" + result.stderr).encode("utf-8", "replace")
        return {
            "command": " ".join(command),
            "exit_code": int(result.returncode),
            "ok": result.returncode == 0,
            "output_sha256": hashlib.sha256(output).hexdigest(),
        }
    except Exception as exc:
        return {
            "command": " ".join(command),
            "exit_code": None,
            "ok": False,
            "error": type(exc).__name__,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect actual release guard/packaging evidence")
    parser.add_argument("--os", dest="platform_name", choices=["linux", "macos"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--skip-check", action="store_true", help="reuse existing guard evidence, never mark pass"
    )
    parser.add_argument("--watchdog-p95-ms", type=float, default=None)
    parser.add_argument("--status-p95-ms", type=float, default=None)
    parser.add_argument("--injection-fixtures-passed", action="store_true")
    parser.add_argument("--permission-recovery", action="store_true")
    parser.add_argument("--rollback-evidence", action="store_true")
    parser.add_argument("--uninstall-evidence", action="store_true")
    args = parser.parse_args(argv)
    repo = Path(__file__).resolve().parents[1]
    checks: list[dict[str, Any]] = []
    guard_ok: bool | None = None
    if not args.skip_check:
        check = _run(repo, ["make", "check"])
        checks.append(check)
        guard_ok = bool(check["ok"])
    wheel = _run(repo, ["make", "wheel-smoke"])
    checks.append(wheel)
    evidence: dict[str, Any] = {
        "v": 1,
        "format": "deskagent.release.evidence.v1",
        "platform": args.platform_name,
        "host_os": platform.system(),
        "host_machine": platform.machine(),
        "guard_suite_passed": guard_ok,
        "wheel_smoke_passed": bool(wheel["ok"]),
        "watchdog_p95_ms": args.watchdog_p95_ms,
        "status_p95_ms": args.status_p95_ms,
        "injection_and_permission_revocation_fixtures_passed": (
            True if args.injection_fixtures_passed else None
        ),
        "permission_recovery_evidence": True if args.permission_recovery else None,
        "rollback_evidence": True if args.rollback_evidence else None,
        "uninstall_evidence": True if args.uninstall_evidence else None,
        "command_results": checks,
    }
    if args.platform_name == "linux":
        if platform.system() == "Linux":
            package = _run(repo, ["make", "linux-package"])
            checks.append(package)
            package_dir = repo / "dist" / "linux"
            evidence["linux_package_result"] = package
            clean_ok = False
            if wheel["ok"] and package["ok"] and package_dir.is_dir():
                locked_python = repo / ".venv" / "bin" / "python"
                if not locked_python.is_file():
                    locked_python = Path(sys.executable)
                with tempfile.TemporaryDirectory(prefix="deskagent-clean-install-") as temp:
                    temp_root = Path(temp)
                    target = temp_root / "venv"
                    install_env = dict(os.environ)
                    install_env.update(
                        {
                            "UV_OFFLINE": "1",
                            "PIP_NO_INDEX": "1",
                            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                            "DESKAGENT_PYTHON": str(locked_python),
                            "HOME": str(temp_root),
                            "TMPDIR": str(temp_root),
                        }
                    )
                    install = _run(
                        repo,
                        ["bash", str(package_dir / "install.sh"), str(target)],
                        timeout=600.0,
                        env=install_env,
                        cwd=temp_root,
                    )
                    install["command"] = "packaging/linux/install.sh <disposable-temp-venv>"
                    checks.append(install)
                    cli = Path(target) / "bin" / "deskagent"
                    help_result: dict[str, Any]
                    if install["ok"] and cli.is_file():
                        help_env = {
                            "HOME": str(temp_root),
                            "TMPDIR": str(temp_root),
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "LANG": "C.UTF-8",
                            "PYTHONNOUSERSITE": "1",
                        }
                        help_result = _run(
                            repo,
                            [str(cli), "--help"],
                            timeout=120.0,
                            env=help_env,
                            cwd=temp_root,
                        )
                        help_result["command"] = "<disposable-temp-venv>/bin/deskagent --help"
                    else:
                        help_result = {
                            "command": "<disposable-temp-venv>/bin/deskagent --help",
                            "ok": False,
                            "exit_code": None,
                        }
                    checks.append(help_result)
                    clean_ok = bool(install["ok"] and help_result["ok"])
            # A clean Linux install is asserted only after a fresh temporary
            # isolated install.sh + `deskagent --help` using locked Python 3.12
            # and the offline cache; otherwise it stays null.
            evidence["clean_linux_install"] = True if clean_ok else None
        else:
            evidence["clean_linux_install"] = None
    else:
        if platform.system() == "Darwin":
            package = _run(repo, ["make", "mac-package"])
            checks.append(package)
            app = repo / "build" / "macos" / "DeskAgent.app"
            sign = (
                _run(repo, ["make", "mac-sign"])
                if app.is_dir()
                else {"ok": False, "command": "make mac-sign", "exit_code": None}
            )
            checks.append(sign)
            verify = (
                _run(repo, ["codesign", "--verify", "--deep", "--strict", str(app)])
                if app.is_dir()
                else {"ok": False}
            )
            checks.append(verify)
            evidence["signed_macos_package"] = bool(package["ok"] and sign["ok"] and verify["ok"])
            # Signing alone is never evidence of notarization.
            evidence["notarized_macos_package"] = None
        else:
            evidence["signed_macos_package"] = None
            evidence["notarized_macos_package"] = None
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "evidence": str(args.out),
                "guard_suite_passed": guard_ok,
                "wheel_smoke_passed": wheel["ok"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
