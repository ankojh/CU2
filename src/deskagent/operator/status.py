"""Operator status presentation, doctor diagnostics, review and purge.

All output is terminal-safe: control sequences and bidirectional format
characters are escaped before any identifier, reason or label is rendered.
Doctor runs offline unless ``--live`` is passed and never calls a provider
unless an explicit live flag and a configured credential are both present.
"""

from __future__ import annotations

import datetime
import importlib.metadata
import json
import os
import platform
import shutil
import sqlite3
import stat
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts.types import is_opaque_id
from ..state import Journal, JournalError, UnresolvedReviewRequired
from .config import (
    EXIT_BLOCKED,
    EXIT_CANCELLED,
    EXIT_FAILURE,
    EXIT_NEEDS_REVIEW,
    EXIT_VERIFIED,
    OperatorError,
    OperatorPaths,
    OperatorStorageError,
    OperatorUsageError,
    ensure_operator_dirs,
    escape_terminal_text,
    mask_display_text,
    read_private_json,
    resolve_operator_paths,
    safe_identifier,
    sanitize_json_value,
    validate_run_id,
    validate_scope_id,
    write_private_json,
)

__all__ = [
    "TERMINAL_EXIT_CODES",
    "TERMINAL_LABELS",
    "TERMINAL_STATES",
    "DoctorReport",
    "assert_foreground_tty",
    "exit_code_for_status",
    "format_cost_micro_usd",
    "inspect_unresolved_receipts",
    "purge_scope",
    "render_report_lines",
    "render_status_lines",
    "review_run",
    "run_doctor",
    "status_state_for",
    "write_run_artifacts",
]

TERMINAL_EXIT_CODES: dict[str, int] = {
    "VERIFIED": EXIT_VERIFIED,
    "BLOCKED": EXIT_BLOCKED,
    "NEEDS_REVIEW": EXIT_NEEDS_REVIEW,
    "FAILED": EXIT_FAILURE,
    "CANCELLED": EXIT_CANCELLED,
}

TERMINAL_LABELS: dict[str, str] = {
    "VERIFIED": "verified",
    "BLOCKED": "blocked",
    "NEEDS_REVIEW": "needs review",
    "FAILED": "failed",
    "CANCELLED": "cancelled",
}

TERMINAL_STATES: tuple[str, ...] = (
    "observing",
    "planning",
    "running",
    "waiting_for_confirmation",
    "verifying",
    "stopped",
    "needs_review",
)

_STATE_LABELS: dict[str, str] = {
    "observing": "observing",
    "planning": "planning",
    "running": "running",
    "waiting_for_confirmation": "waiting for confirmation",
    "verifying": "verifying",
    "stopped": "stopped",
    "needs_review": "needs review",
    "verified": "verified",
    "blocked": "blocked",
    "failed": "failed",
    "idle": "idle",
}

_TERMINAL_STATE_MAP = {
    "VERIFIED": "verified",
    "BLOCKED": "blocked",
    "NEEDS_REVIEW": "needs_review",
    "FAILED": "failed",
    "CANCELLED": "stopped",
}

_LOCKED_VERSIONS = {
    "anthropic": "1.17.0",
    "playwright": "1.66.1",
    "mcp": "2.4.0",
    "pydantic": "2.14.4",
    "jsonschema": "4.26.0",
}

PINNED_CHROMIUM_REVISION = "1260"


def exit_code_for_status(status: str) -> int:
    return TERMINAL_EXIT_CODES.get(str(status), EXIT_FAILURE)


def status_state_for(status: str) -> str:
    return _TERMINAL_STATE_MAP.get(str(status), "failed")


def format_cost_micro_usd(value: Any) -> str:
    if type(value) is not int or value < 0:
        return "unavailable"
    return f"${value / 1_000_000:.6f} ({value} micro-USD)"


def assert_foreground_tty(fd: int = 0) -> None:
    """Fail closed unless this process owns the foreground terminal."""
    try:
        if not os.isatty(fd):
            raise OperatorUsageError(
                "interactive operator commands require a foreground TTY",
                remediation="run from an interactive terminal; approvals are never accepted via pipes or files",
            )
        if os.tcgetpgrp(fd) != os.getpgrp():
            raise OperatorUsageError(
                "operator command is not the foreground terminal process group",
                remediation="bring the terminal to the foreground and retry",
            )
    except OperatorUsageError:
        raise
    except (OSError, ValueError) as exc:
        raise OperatorUsageError(
            "foreground terminal could not be verified",
            remediation="run from an interactive terminal",
        ) from exc


def _short_id(value: Any) -> str:
    return escape_terminal_text(value, max_length=128)


def _status_snapshot(report: dict[str, Any]) -> dict[str, Any]:
    status = str(report.get("status", "FAILED")).upper()
    checks: list[str] = []
    for verdict in report.get("verdicts", []):
        if isinstance(verdict, dict) and str(verdict.get("state", "")).lower() in (
            "pass",
            "passes",
        ):
            checks.append(safe_identifier(verdict.get("check_id", "")))
    outstanding = [
        safe_identifier(item)
        for item in report.get("outstanding_actions", [])
        if isinstance(item, str)
    ]
    return {
        "v": 1,
        "status": status if status in TERMINAL_EXIT_CODES else "FAILED",
        "state": status_state_for(status),
        "label": TERMINAL_LABELS.get(status, "failed"),
        "reason": escape_terminal_text(report.get("reason", "unknown"), max_length=128),
        "exit_code": exit_code_for_status(status),
        "run_id": escape_terminal_text(report.get("run_id", ""), max_length=128),
        "task_id": escape_terminal_text(report.get("task_id", ""), max_length=128),
        "profile": escape_terminal_text(report.get("profile", ""), max_length=64),
        "completed_checks": checks,
        "outstanding_actions": outstanding,
        "estimated_cost_micro_usd": report.get("estimated_cost_micro_usd", 0),
        "confirmed_cost_micro_usd": report.get("confirmed_cost_micro_usd", 0),
        "total_cost_micro_usd": report.get("cost_micro_usd", 0),
        "estimated_cost": format_cost_micro_usd(report.get("estimated_cost_micro_usd", 0)),
        "actual_cost": format_cost_micro_usd(report.get("confirmed_cost_micro_usd", 0)),
        "wall_ns": report.get("wall_ns", 0),
        "dispatches": report.get("dispatches", 0),
        "provider_requests": report.get("provider_requests", 0),
        "skill": escape_terminal_text(report.get("skill", "") or "", max_length=128),
        "updated_utc": datetime.datetime.now(datetime.UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
    }


def write_run_artifacts(
    paths: OperatorPaths,
    *,
    report: dict[str, Any],
    profile: str,
    scope_id: str,
    issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist only safe status/report fields for status and review commands."""
    safe_report = sanitize_json_value(report)
    if not isinstance(safe_report, dict):
        safe_report = {}
    enriched = dict(safe_report)
    enriched["profile"] = profile
    enriched["scope_id"] = escape_terminal_text(scope_id, max_length=128)
    if issues is not None:
        enriched["issues"] = sanitize_json_value(issues)
    snapshot = _status_snapshot(enriched)
    snapshot["scope_id"] = enriched["scope_id"]
    if issues:
        snapshot["issues"] = sanitize_json_value(issues)
    write_private_json(paths.status_file, snapshot)
    write_private_json(paths.last_run_file, snapshot)
    run_id = snapshot.get("run_id") or ""
    if isinstance(run_id, str) and run_id and is_opaque_id(run_id):
        write_private_json(paths.runs_dir / f"{run_id}.json", enriched)
    return snapshot


def read_last_status(paths: OperatorPaths) -> dict[str, Any] | None:
    if not os.path.lexists(paths.last_run_file):
        return None
    raw = read_private_json(paths.last_run_file)
    if not isinstance(raw, dict):
        raise OperatorStorageError(
            "last status record is corrupted",
            remediation=f"remove the private status file {paths.last_run_file}",
        )
    return raw


def render_status_lines(status: dict[str, Any]) -> list[str]:
    lines = [
        f"status: {escape_terminal_text(status.get('state', 'idle'))}",
        f"terminal: {escape_terminal_text(status.get('status', 'IDLE'))}",
        f"reason: {escape_terminal_text(status.get('reason', 'none'))}",
        f"run: {escape_terminal_text(status.get('run_id', ''))}",
        f"profile: {escape_terminal_text(status.get('profile', ''))}",
        f"completed checks: {', '.join(status.get('completed_checks', [])) or 'none'}",
        f"outstanding actions: {', '.join(status.get('outstanding_actions', [])) or 'none'}",
        f"cost estimated: {escape_terminal_text(status.get('estimated_cost', 'unavailable'))}",
        f"cost actual: {escape_terminal_text(status.get('actual_cost', 'unavailable'))}",
        f"exit code: {status.get('exit_code', EXIT_FAILURE)}",
    ]
    issues = status.get("issues")
    if isinstance(issues, list) and issues:
        lines.append("needs review:")
        for issue in issues:
            if isinstance(issue, dict):
                lines.append(
                    "  - action "
                    + _short_id(issue.get("action_id"))
                    + " state "
                    + _short_id(issue.get("state"))
                    + " reason "
                    + _short_id(issue.get("reason"))
                )
    return lines


def render_report_lines(
    report: dict[str, Any],
    *,
    profile: str = "",
    scope_id: str = "",
    issues: list[dict[str, Any]] | None = None,
) -> list[str]:
    status = str(report.get("status", "FAILED")).upper()
    label = TERMINAL_LABELS.get(status, "failed")
    checks: list[str] = []
    for verdict in report.get("verdicts", []):
        if isinstance(verdict, dict) and str(verdict.get("state", "")).lower() in (
            "pass",
            "passes",
        ):
            checks.append(safe_identifier(verdict.get("check_id", "")))
    outstanding = [
        safe_identifier(item)
        for item in report.get("outstanding_actions", [])
        if isinstance(item, str)
    ]
    lines = [
        f"result: {label} ({status})",
        f"run: {escape_terminal_text(report.get('run_id', ''))}",
        f"reason: {escape_terminal_text(report.get('reason', ''))}",
    ]
    if profile:
        lines.append(f"profile: {escape_terminal_text(profile)}")
    if scope_id:
        lines.append(f"scope: {escape_terminal_text(scope_id)}")
    lines.extend(
        [
            f"completed checks: {', '.join(checks) or 'none'}",
            f"pending uncertain effects: {', '.join(outstanding) or 'none'}",
            f"cost estimated: {format_cost_micro_usd(report.get('estimated_cost_micro_usd', 0))}",
            f"cost actual: {format_cost_micro_usd(report.get('confirmed_cost_micro_usd', 0))}",
            f"cost total: {format_cost_micro_usd(report.get('cost_micro_usd', 0))}",
        ]
    )
    if isinstance(report.get("clarification"), str) and report["clarification"]:
        lines.append("clarification: " + mask_display_text(report["clarification"], max_length=512))
    if issues:
        lines.append("review required:")
        for issue in issues:
            if isinstance(issue, dict):
                lines.append(
                    "  - action "
                    + _short_id(issue.get("action_id"))
                    + " state "
                    + _short_id(issue.get("state"))
                    + " reason "
                    + _short_id(issue.get("reason"))
                    + " -> run: deskagent review "
                    + _short_id(issue.get("run_id"))
                )
    lines.append(f"exit code: {exit_code_for_status(status)}")
    return lines


def _safe_sqlite_rows(path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    if not os.path.lexists(path):
        return []
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise OperatorStorageError("journal cannot be inspected") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OperatorStorageError(
            "journal path must be a regular file",
            remediation="repair or remove the unsafe journal path",
        )
    if info.st_uid != os.geteuid():
        raise OperatorStorageError("journal is not owned by the current user")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise OperatorStorageError(
            "journal permissions must be 0600",
            remediation=f"run: chmod 600 {path}",
        )
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=1.0)
    connection.row_factory = sqlite3.Row
    try:
        return list(connection.execute(sql, params).fetchall())
    except sqlite3.Error as exc:
        raise OperatorStorageError(
            "journal database could not be read",
            remediation="check journal permissions/integrity; do not edit the file manually",
        ) from exc
    finally:
        connection.close()


def inspect_unresolved_receipts(paths: OperatorPaths) -> list[dict[str, str]]:
    """Read-only unresolved receipt query for doctor."""
    rows = _safe_sqlite_rows(
        paths.journal_path,
        "SELECT a.id, a.run_id, a.state FROM actions a "
        "WHERE a.state IN ('ISSUING','ACK','UNCERTAIN','BLOCKED') ORDER BY a.rowid",
    )
    return [
        {
            "action_id": escape_terminal_text(row["id"], max_length=128),
            "run_id": escape_terminal_text(row["run_id"], max_length=128),
            "state": escape_terminal_text(row["state"], max_length=32),
        }
        for row in rows
    ]


def _sdk_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _chromium_executable(browser_root: Path | None, revision: str) -> Path | None:
    if browser_root is None:
        return None
    candidates = [
        browser_root / f"chromium-{revision}" / "chrome-linux64" / "chrome",
        browser_root / f"chromium-{revision}" / "chrome-linux" / "chrome",
        browser_root / f"chromium-{revision}" / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
        browser_root
        / f"chromium-{revision}"
        / "chrome-mac"
        / "Chromium.app"
        / "Contents"
        / "MacOS"
        / "Chromium",
    ]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def _playwright_browser_root() -> Path | None:
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_root and env_root != "0":
        return Path(env_root)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    else:
        return Path.home() / ".cache" / "ms-playwright"


def _browsers_json_path() -> Path | None:
    try:
        distribution = importlib.metadata.distribution("playwright")
    except importlib.metadata.PackageNotFoundError:
        return None
    for relative in (
        "playwright/driver/package/browsers.json",
        "playwright/driver/package/browsers.json",
    ):
        candidate = Path(str(distribution.locate_file(relative)))
        if candidate.is_file():
            return candidate
    return None


def _sandbox_config_check() -> tuple[bool, str]:
    """Check sandbox configuration prerequisites only; never claim launch evidence."""
    if sys.platform == "darwin":
        return (
            True,
            "sandbox configured (chromium_sandbox=True, no --no-sandbox); launch not verified offline",
        )
    else:
        return _linux_sandbox_config_check()


def _linux_sandbox_config_check() -> tuple[bool, str]:
    max_user_ns = Path("/proc/sys/user/max_user_namespaces")
    if max_user_ns.is_file():
        try:
            if int(max_user_ns.read_text(encoding="utf-8").strip()) <= 0:
                return (
                    False,
                    "user namespaces are disabled; enable them or install a sandbox-capable Chromium",
                )
        except (OSError, ValueError):
            return False, "user namespace limit could not be verified"
    return (
        True,
        "sandbox configured (chromium_sandbox=True, no --no-sandbox; user namespace prerequisite available)",
    )


def _live_chromium_smoke() -> dict[str, Any]:
    """Optional explicit local browser launch/sandbox check (no navigation/network)."""
    import tempfile

    root: Path | None = None
    try:
        import asyncio

        from playwright.async_api import async_playwright

        from ..drivers.browser.session import _BROWSER_ARGS, _browser_env

        root = Path(tempfile.mkdtemp(prefix="deskagent-doctor-"))
        os.chmod(root, 0o700)
        for sub in ("home", "config", "cache", "data", "state", "tmp", "downloads"):
            path = root / sub
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        env = _browser_env(root)

        async def _run() -> bool:
            playwright = await async_playwright().start()
            browser = None
            try:
                browser = await playwright.chromium.launch(
                    headless=True,
                    chromium_sandbox=True,
                    env=env,
                    args=list(_BROWSER_ARGS),
                )
                return bool(browser.is_connected())
            finally:
                if browser is not None:
                    await browser.close()
                await playwright.stop()

        ok = asyncio.run(_run())
        return {
            "status": "ready" if ok else "blocked",
            "detail": "local Chromium launch and sandbox verified",
        }
    except Exception as exc:
        return {
            "status": "blocked",
            "detail": f"Chromium launch failed: {type(exc).__name__}",
            "remediation": (
                "provision/configure the isolated browser runtime environment (fonts, NSS, "
                "ALSA libraries) or run uv run --no-sync playwright install chromium"
            ),
        }
    finally:
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)


def _cua_pin_check() -> dict[str, Any]:
    from ..drivers.desktop import PINNED_CUA_DRIVER_VERSION, load_desktop_profile

    profile = load_desktop_profile()
    manifest = profile.manifest
    if manifest.version != PINNED_CUA_DRIVER_VERSION:
        return {
            "status": "blocked",
            "detail": "desktop manifest version is not pinned",
            "remediation": "restore profiles/desktop.json from the locked repository revision",
        }
    candidate_raw = os.environ.get("DESKAGENT_CUA_DRIVER", "").strip() or (
        shutil.which("cua-driver") or ""
    )
    if not candidate_raw:
        return {
            "status": "unavailable",
            "detail": (
                f"pinned cua-driver {manifest.version} binary is not configured; manifest pin "
                f"sha256 {manifest.executable_sha256[:16]}… verified in profile"
            ),
            "remediation": (
                "install the pinned Cua Driver release outside the repository and set "
                "DESKAGENT_CUA_DRIVER to the verified executable"
            ),
            "manifest_version": manifest.version,
            "expected_sha256": manifest.executable_sha256,
        }
    candidate = Path(candidate_raw)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return {
            "status": "blocked",
            "detail": "configured cua-driver executable is missing or not executable",
            "remediation": "point DESKAGENT_CUA_DRIVER at the pinned executable",
        }
    import hashlib

    digest = hashlib.sha256()
    size = 0
    try:
        with candidate.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
    except OSError:
        return {
            "status": "blocked",
            "detail": "configured cua-driver executable could not be read",
            "remediation": "verify permissions on DESKAGENT_CUA_DRIVER",
        }
    if size != manifest.executable_size or digest.hexdigest() != manifest.executable_sha256:
        return {
            "status": "blocked",
            "detail": "configured cua-driver executable does not match the pinned digest/size",
            "remediation": "replace with the official pinned release; DeskAgent will not run an unverified driver",
        }
    return {
        "status": "ready",
        "detail": f"pinned cua-driver {manifest.version} identity verified",
        "manifest_version": manifest.version,
        "sha256": digest.hexdigest(),
    }


@dataclass(frozen=True)
class DoctorReport:
    payload: dict[str, Any]
    exit_code: int

    def lines(self) -> list[str]:
        lines = [f"doctor: {escape_terminal_text(self.payload.get('status', 'blocked'))}"]
        for name, lane in self.payload.get("lanes", {}).items():
            status = escape_terminal_text(lane.get("status", "unavailable"))
            detail = escape_terminal_text(lane.get("detail", ""), max_length=256)
            lines.append(f"lane {escape_terminal_text(name)}: {status} - {detail}")
            remediation = lane.get("remediation")
            if remediation:
                lines.append(f"  remediation: {escape_terminal_text(remediation, max_length=512)}")
        for name, check in self.payload.get("checks", {}).items():
            if not isinstance(check, dict):
                continue
            status = escape_terminal_text(check.get("status", "blocked"))
            detail = escape_terminal_text(check.get("detail", ""), max_length=256)
            lines.append(f"check {escape_terminal_text(name)}: {status} - {detail}")
            remediation = check.get("remediation")
            if remediation:
                lines.append(f"  remediation: {escape_terminal_text(remediation, max_length=512)}")
        unresolved = self.payload.get("unresolved_receipts", [])
        if unresolved:
            lines.append("unresolved receipts: blocked (review required)")
            for item in unresolved:
                lines.append(
                    "  - action "
                    + _short_id(item.get("action_id"))
                    + " state "
                    + _short_id(item.get("state"))
                    + " run "
                    + _short_id(item.get("run_id"))
                    + " -> deskagent review "
                    + _short_id(item.get("run_id"))
                )
        first_line = "  remediation: " + escape_terminal_text(
            self.payload.get("remediation") or "", max_length=512
        )
        if self.payload.get("remediation"):
            lines.append(first_line)
        return lines


def run_doctor(
    paths: OperatorPaths | None = None,
    *,
    workspace: str | None = None,
    live: bool = False,
) -> DoctorReport:
    """Run offline diagnostics for runtime, SDK, lanes, storage and recovery."""
    paths = paths if paths is not None else resolve_operator_paths()
    checks: dict[str, dict[str, Any]] = {}
    critical_ok = True

    def check(name: str, ok: bool, detail: str, remediation: str | None = None) -> bool:
        nonlocal critical_ok
        checks[name] = {
            "status": "ready" if ok else "blocked",
            "detail": detail,
            "remediation": None if ok else remediation,
        }
        if not ok:
            critical_ok = False
        return ok

    py_version = platform.python_version()
    check(
        "runtime",
        sys.version_info[:2] == (3, 12),
        f"CPython {py_version} on {platform.system()} {platform.machine()}",
        "install Python 3.12 and run: uv sync --locked --python 3.12",
    )
    os_ok = sys.platform in ("linux", "darwin")
    if sys.platform == "darwin":
        os_ok = platform.machine() == "arm64"
    check(
        "os_target",
        os_ok,
        f"{platform.system()} {platform.machine()} ({platform.release()})",
        "release targets are Linux x86_64 X11 and Apple silicon macOS 14+",
    )

    sdk_problems: list[str] = []
    for name, expected in _LOCKED_VERSIONS.items():
        actual = _sdk_version(name)
        if actual is None:
            sdk_problems.append(f"{name} missing (expected {expected})")
        elif actual != expected:
            sdk_problems.append(f"{name} {actual} != locked {expected}")
    check(
        "sdk",
        not sdk_problems,
        "locked Python dependencies present" if not sdk_problems else "; ".join(sdk_problems),
        "reinstall the locked package: make sync (or install the hash-locked requirements)",
    )

    policy_problems: list[str] = []
    try:
        from ..drivers.browser import load_orders_profile, site_profile_path
        from ..drivers.desktop import load_desktop_profile
        from ..drivers.tools import load_tools_profile
        from ..safety import load_profile

        load_profile()
        load_profile(site_profile_path("orders"))
        load_tools_profile()
        load_desktop_profile()
        load_orders_profile()
    except Exception as exc:
        policy_problems.append(type(exc).__name__)
    check(
        "policy_profiles",
        not policy_problems,
        "reviewed base/orders/tools/desktop policies load and match pins",
        "restore profiles/ and skills/builtin/ from the locked revision",
    )

    storage_ok = True
    storage_detail = ""
    try:
        ensure_operator_dirs(paths)
        if paths.root == Path("/"):
            storage_ok = False
            storage_detail = "state root must not be filesystem root"
        else:
            for path in (paths.root, paths.knowledge_root, paths.runtime_dir, paths.runs_dir):
                info = os.lstat(path)
                if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
                    storage_ok = False
                    storage_detail = f"{path.name} permissions/owner unsafe"
                    break
    except Exception as exc:
        storage_ok = False
        storage_detail = f"{type(exc).__name__}: {getattr(exc, 'reason', str(exc))}"
    check(
        "storage_permissions",
        storage_ok,
        f"private state root {paths.root} verified 0700" if storage_ok else storage_detail,
        "repair ownership/permissions (chmod 700 state root and subdirectories) or choose a new owner-only root",
    )

    unresolved: list[dict[str, str]] = []
    unresolved_error: str | None = None
    try:
        unresolved = inspect_unresolved_receipts(paths)
    except Exception as exc:
        unresolved_error = getattr(exc, "reason", type(exc).__name__)
    if unresolved_error is not None:
        critical_ok = False
        checks["journal"] = {
            "status": "blocked",
            "detail": f"journal could not be inspected: {unresolved_error}",
            "remediation": "check journal permissions 0600 and integrity; do not delete unresolved receipts",
        }
    else:
        checks["journal"] = {
            "status": "ready" if not unresolved else "blocked",
            "detail": (
                "journal readable; no unresolved receipts"
                if not unresolved
                else f"{len(unresolved)} unresolved receipt(s) require operator review"
            ),
            "remediation": (
                None
                if not unresolved
                else "run: deskagent review RUN_ID and reconcile manually before a new run"
            ),
        }
        if unresolved:
            critical_ok = False

    # Browser lane checks.
    try:
        from ..drivers.browser.session import _BROWSER_ARGS

        chromium_sandbox_flag = not any("--no-sandbox" in arg for arg in _BROWSER_ARGS)
    except Exception:
        chromium_sandbox_flag = False
    browsers_json = _browsers_json_path()
    revision = ""
    if browsers_json is not None:
        try:
            data = json.loads(browsers_json.read_text(encoding="utf-8"))
            chromium = next(
                item for item in data.get("browsers", []) if item.get("name") == "chromium"
            )
            revision = str(chromium.get("revision", ""))
        except Exception:
            revision = ""
    browser_executable = _chromium_executable(_playwright_browser_root(), PINNED_CHROMIUM_REVISION)
    sandbox_config_ok, sandbox_detail = _sandbox_config_check()
    sandbox_configuration = chromium_sandbox_flag and sandbox_config_ok
    browser_ok = bool(
        revision == PINNED_CHROMIUM_REVISION
        and browser_executable is not None
        and sandbox_configuration
    )
    browser_remediation = None
    if not browser_ok:
        if revision != PINNED_CHROMIUM_REVISION:
            browser_remediation = "install locked Playwright 1.66.1 and Chromium revision 1260"
        elif browser_executable is None:
            browser_remediation = (
                "provision the pinned browser into the Playwright cache for the current user "
                "(explicit network access: uv run --no-sync playwright install chromium) or point "
                "PLAYWRIGHT_BROWSERS_PATH at a pre-provisioned revision 1260 directory"
            )
        else:
            browser_remediation = sandbox_detail
    browser_status = "ready" if browser_ok else "unavailable"
    browser_detail = (
        f"Playwright Chromium revision {revision} present; {sandbox_detail}; "
        "launch evidence not collected (use --live to run a local launch check)"
        if browser_ok
        else f"Chromium revision {revision or 'missing'}; {sandbox_detail}"
    )
    browser_checks: dict[str, Any] = {
        "revision": revision == PINNED_CHROMIUM_REVISION,
        "executable": browser_executable is not None,
        "sandbox_config": sandbox_configuration,
        "sandbox_launch": None,
    }
    browser_lane = {
        "status": browser_status,
        "detail": browser_detail,
        "remediation": browser_remediation,
        "evidence": "configuration_only (launch not tested offline)",
        "checks": browser_checks,
    }
    if live:
        live_browser = _live_chromium_smoke()
        browser_lane["live"] = live_browser
        if live_browser["status"] == "ready":
            browser_checks["sandbox_launch"] = True
            browser_lane["evidence"] = "configuration_and_local_launch"
            if browser_ok:
                browser_lane["detail"] = (
                    f"Playwright Chromium revision {revision} present; sandbox configured; "
                    "local launch evidence collected by --live"
                )
        else:
            browser_checks["sandbox_launch"] = False
            browser_lane["status"] = "blocked"
            browser_lane["remediation"] = live_browser.get("remediation") or browser_remediation
            browser_lane["detail"] = live_browser.get(
                "detail", "Chromium local launch check failed"
            )
            browser_lane["evidence"] = "configuration_and_failed_local_launch"
    # Workspace lane checks.
    workspace_path = Path(workspace) if workspace else paths.workspace_root
    workspace_ok = True
    workspace_detail = ""
    workspace_remediation = None
    try:
        if not workspace_path.is_absolute() or ".." in workspace_path.parts:
            raise OperatorUsageError("workspace must be an absolute path without '..'")
        if workspace_path.is_symlink():
            raise OperatorUsageError("workspace root must not be a symlink")
        if os.path.lexists(workspace_path):
            info = os.lstat(workspace_path)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise OperatorUsageError("workspace root must be an owned directory")
            if stat.S_IMODE(info.st_mode) & 0o022:
                raise OperatorUsageError("workspace root must not be group/world writable")
            draft = workspace_path / "drafts"
            if os.path.lexists(draft):
                draft_info = os.lstat(draft)
                if stat.S_ISLNK(draft_info.st_mode) or not stat.S_ISDIR(draft_info.st_mode):
                    raise OperatorUsageError("workspace drafts path must be a real directory")
                if stat.S_IMODE(draft_info.st_mode) & 0o022:
                    raise OperatorUsageError("workspace drafts must not be group/world writable")
            workspace_detail = f"workspace root {workspace_path} verified"
        else:
            parent = workspace_path.parent
            if not parent.is_dir() or not os.access(parent, os.W_OK):
                raise OperatorUsageError("workspace parent is not writable")
            workspace_detail = f"workspace root {workspace_path} will be created owner-only after operator confirmation"
        try:
            relative = workspace_path.resolve(strict=False)
            root_resolved = paths.root.resolve(strict=False)
            if root_resolved == relative or root_resolved in relative.parents:
                raise OperatorUsageError(
                    "workspace root must be outside the private state directory"
                )
        except OSError:
            pass
    except Exception as exc:
        workspace_ok = False
        workspace_detail = getattr(exc, "reason", str(exc)) or type(exc).__name__
        workspace_remediation = (
            "grant an owned absolute workspace directory outside state storage "
            "(chmod 700 or 750) and keep drafts/ owner-only"
        )
    workspace_lane = {
        "status": "ready" if workspace_ok else "blocked",
        "detail": workspace_detail,
        "remediation": workspace_remediation,
    }

    # Desktop lane: pinned CUA identity, platform probe and native watchdog.
    cua_check = _cua_pin_check()
    probe_caps: dict[str, Any]
    probe_remediation: str | None = None
    if sys.platform == "linux":
        display = os.environ.get("DISPLAY", "").strip()
        if not display:
            probe_caps = {
                "available": False,
                "reason": "DISPLAY is not set",
                "missing": ["x11_display"],
            }
            probe_remediation = (
                "run `deskagent doctor` inside an X11 session or isolated Xvfb display, "
                "install xvfb/openbox/at-spi2-core/libxi6/libxtst6/libxrandr2/libatspi2.0-0"
            )
        else:
            try:
                from ..drivers.desktop import create_platform_probe

                probe = create_platform_probe(display=display)
                try:
                    caps = probe.capabilities()
                    probe_caps = caps.to_dict()
                finally:
                    probe.close()
                if not probe_caps.get("available"):
                    probe_remediation = (
                        "start an isolated X11 session with a window manager, session D-Bus and "
                        "an AT-SPI accessibility bridge, then set DISPLAY"
                    )
            except Exception as exc:
                probe_caps = {
                    "available": False,
                    "reason": getattr(exc, "reason", str(exc)) or type(exc).__name__,
                    "missing": ["x11_probe"],
                }
                probe_remediation = (
                    "install X11 prerequisites and use an explicit local display such as :99"
                )
    elif sys.platform == "darwin":
        probe_caps = {
            "available": False,
            "reason": "macOS host bridge permissions are verified inside the signed AppKit host",
            "missing": ["desktop_permissions"],
        }
        probe_remediation = (
            "launch DeskAgent.app, run Setup Permissions and Cua Driver, fully quit/relaunch, "
            "then use Verify Setup After Relaunch"
        )
    else:
        probe_caps = {"available": False, "reason": "unsupported platform", "missing": ["platform"]}
    desktop_ok = cua_check["status"] == "ready" and bool(probe_caps.get("available"))
    desktop_status = (
        "ready"
        if desktop_ok
        else ("blocked" if cua_check["status"] == "blocked" else "unavailable")
    )
    desktop_remediations = [
        item
        for item in (cua_check.get("remediation"), probe_remediation)
        if isinstance(item, str) and item
    ]
    desktop_lane = {
        "status": desktop_status,
        "detail": (
            "native Cua driver identity, platform probe and watchdog checks are ready"
            if desktop_ok
            else f"{cua_check['detail']}; {probe_caps.get('reason')}"
        ),
        "remediation": (
            None if desktop_ok else "; ".join(dict.fromkeys(desktop_remediations)) or None
        ),
        "pin": cua_check,
        "probe": sanitize_json_value(probe_caps),
    }

    provider_available = False
    provider_detail = "no provider credential configured; authorized local skills and diagnostics remain available"
    try:
        from ..planner import load_api_key

        load_api_key()
        provider_available = True
        provider_detail = "provider credential available for the single pinned Anthropic planner"
    except Exception:
        provider_available = False
    provider_check = {
        "status": "ready" if provider_available else "unavailable",
        "detail": provider_detail,
        "remediation": (
            None
            if provider_available
            else (
                "store a credential in the OS keychain/secret store or set ANTHROPIC_API_KEY; "
                "natural-language planning stays blocked without one"
            )
        ),
    }

    tty_ok = False
    try:
        assert_foreground_tty()
        tty_ok = True
    except Exception:
        tty_ok = False
    watchdog_check = {
        "status": "ready" if tty_ok else "unavailable",
        "detail": (
            "foreground TTY, Ctrl+C and owner-only local control socket available"
            if tty_ok
            else "managed terminal approvals require a foreground TTY"
        ),
        "remediation": (
            None
            if tty_ok
            else "run `deskagent run`/`skill run` from an interactive terminal; piped stdin/file approvals are refused"
        ),
    }

    lanes = {
        "browser": browser_lane,
        "workspace": workspace_lane,
        "desktop": desktop_lane,
    }

    if not critical_ok or unresolved:
        overall = "blocked"
        exit_code = EXIT_BLOCKED
        remediation = (
            checks.get("storage_permissions", {}).get("remediation")
            or checks.get("policy_profiles", {}).get("remediation")
            or ("review unresolved receipts with: deskagent review RUN_ID" if unresolved else None)
        )
    else:
        required_ready = browser_lane["status"] == "ready" and workspace_lane["status"] == "ready"
        overall = "ready" if required_ready else "blocked"
        exit_code = EXIT_VERIFIED if overall == "ready" else EXIT_BLOCKED
        remediation = None if overall == "ready" else "fix blocked required lanes above"

    payload: dict[str, Any] = {
        "v": 1,
        "ok": exit_code == EXIT_VERIFIED,
        "status": overall,
        "exit_code": exit_code,
        "remediation": remediation,
        "live": live,
        "paths": paths.as_dict(),
        "checks": checks,
        "lanes": lanes,
        "unresolved_receipts": unresolved,
        "provider": provider_check,
        "watchdog": watchdog_check,
        "runtime": {
            "python": py_version,
            "platform": platform.system(),
            "machine": platform.machine(),
            "release": platform.release(),
        },
    }
    return DoctorReport(payload=sanitize_json_value(payload), exit_code=exit_code)


def _terminal_from_run_row(row: sqlite3.Row, unresolved: list[sqlite3.Row]) -> str:
    state = str(row["state"])
    code = str(row["terminal_code"] or "")
    if unresolved:
        return "NEEDS_REVIEW"
    if state == "COMPLETED" and code == "OK":
        return "VERIFIED"
    if state == "ABORTED" or code == "INTERRUPTED":
        return "CANCELLED"
    if code == "UNCERTAIN":
        return "NEEDS_REVIEW"
    if code == "BLOCKED":
        return "BLOCKED"
    if code == "REFUSAL":
        return "FAILED"
    if state == "ACTIVE":
        return "NEEDS_REVIEW"
    return "FAILED"


@dataclass(frozen=True)
class ReviewReport:
    payload: dict[str, Any]
    exit_code: int

    def lines(self) -> list[str]:
        status = str(self.payload.get("status", "FAILED"))
        lines = [
            f"review: {TERMINAL_LABELS.get(status, 'failed')} ({status})",
            f"run: {escape_terminal_text(self.payload.get('run_id', ''))}",
            f"state: {escape_terminal_text(self.payload.get('run_state', 'unknown'))}",
            f"terminal code: {escape_terminal_text(self.payload.get('terminal_code', 'unknown'))}",
            f"profile: {escape_terminal_text(self.payload.get('profile', ''))}",
            f"started: {escape_terminal_text(self.payload.get('started_utc', ''))}",
            f"ended: {escape_terminal_text(self.payload.get('ended_utc') or 'active')}",
            f"estimated cost: {format_cost_micro_usd(self.payload.get('estimated_cost_micro_usd', 0))}",
            f"actual cost: {format_cost_micro_usd(self.payload.get('confirmed_cost_micro_usd', 0))}",
        ]
        receipts = self.payload.get("receipts", [])
        lines.append("receipts:")
        if not receipts:
            lines.append("  none")
        for item in receipts:
            lines.append(
                "  - "
                + _short_id(item.get("id"))
                + " "
                + _short_id(item.get("state"))
                + " "
                + _short_id(item.get("op"))
                + " lane="
                + _short_id(item.get("lane"))
                + " check="
                + _short_id(item.get("check_ref") or "none")
            )
        if self.payload.get("outstanding_actions"):
            lines.append(
                "pending uncertain effects: "
                + ", ".join(safe_identifier(x) for x in self.payload["outstanding_actions"])
            )
        remediation = self.payload.get("remediation")
        if remediation:
            lines.append(f"remediation: {escape_terminal_text(remediation, max_length=512)}")
        lines.append(f"exit code: {self.exit_code}")
        return lines


def review_run(paths: OperatorPaths, run_id: str) -> ReviewReport:
    """Read one journal run/receipts/cost record without accepting stdin consent."""
    run_id = validate_run_id(run_id)
    journal_path = paths.journal_path
    if not os.path.lexists(journal_path):
        raise OperatorError(
            "run was not found in the private journal",
            remediation="check the run id with deskagent status",
            exit_code=EXIT_FAILURE,
            code="run_not_found",
        )
    rows = _safe_sqlite_rows(journal_path, "SELECT * FROM runs WHERE id = ?", (run_id,))
    if not rows:
        raise OperatorError(
            "run was not found in the private journal",
            remediation="check the run id with deskagent status",
            exit_code=EXIT_FAILURE,
            code="run_not_found",
        )
    run = rows[0]
    receipt_rows = _safe_sqlite_rows(
        journal_path, "SELECT * FROM actions WHERE run_id = ? ORDER BY seq", (run_id,)
    )
    usage_rows = _safe_sqlite_rows(
        journal_path, "SELECT * FROM usage WHERE run_id = ? ORDER BY rowid", (run_id,)
    )
    unresolved = [
        row
        for row in receipt_rows
        if str(row["state"]) in ("ISSUING", "ACK", "UNCERTAIN", "BLOCKED")
    ]
    status = _terminal_from_run_row(run, unresolved)
    estimated = sum(int(row["cost_micro_usd"]) for row in usage_rows if int(row["estimated"]))
    confirmed = sum(int(row["cost_micro_usd"]) for row in usage_rows if not int(row["estimated"]))
    receipts = [
        {
            "id": _short_id(row["id"]),
            "state": _short_id(row["state"]),
            "op": _short_id(row["op"]),
            "lane": _short_id(row["lane"]),
            "target_ref": _short_id(row["target_ref"]),
            "check_ref": _short_id(row["check_ref"]) if row["check_ref"] else None,
            "seq": int(row["seq"]),
            "started_ns": int(row["started_ns"]),
            "ended_ns": int(row["ended_ns"]) if row["ended_ns"] is not None else None,
        }
        for row in receipt_rows
    ]
    outstanding = [_short_id(row["id"]) for row in unresolved]
    events = _safe_sqlite_rows(
        journal_path,
        "SELECT kind, COUNT(*) AS count FROM events WHERE run_id = ? GROUP BY kind",
        (run_id,),
    )
    event_counts = {safe_identifier(row["kind"]): int(row["count"]) for row in events}
    remediation: str | None = None
    if status == "NEEDS_REVIEW":
        remediation = (
            "inspect outstanding actions; reconcile manually with fresh independent evidence "
            "and never replay an unknown write automatically"
        )
    elif status == "BLOCKED":
        remediation = "correct the blocked precondition reported by the run and start a fresh run"
    elif status == "CANCELLED":
        remediation = "start a fresh run with fresh operator approval and observation"
    payload = {
        "v": 1,
        "ok": True,
        "run_id": run_id,
        "scope_hash": _short_id(run["scope_hash"]),
        "profile": _short_id(run["profile"]),
        "run_state": _short_id(run["state"]),
        "terminal_code": _short_id(run["terminal_code"] or ""),
        "status": status,
        "state": status_state_for(status),
        "label": TERMINAL_LABELS.get(status, "failed"),
        "exit_code": exit_code_for_status(status),
        "started_utc": _short_id(run["started_utc"]),
        "ended_utc": _short_id(run["ended_utc"]) if run["ended_utc"] else None,
        "estimated_cost_micro_usd": estimated,
        "confirmed_cost_micro_usd": confirmed,
        "total_cost_micro_usd": estimated + confirmed,
        "receipts": receipts,
        "outstanding_actions": outstanding,
        "event_counts": event_counts,
        "remediation": remediation,
    }
    return ReviewReport(
        payload=sanitize_json_value(payload), exit_code=exit_code_for_status(status)
    )


class _NoKeychain:
    """Journal interface that deliberately never touches OS credentials."""

    def get(self, name: str) -> bytes | None:
        del name
        return None

    def set(self, name: str, value: bytes) -> None:
        del name, value
        from ..state import KeychainError

        raise KeychainError("operator purge does not modify OS credentials")


def purge_scope(
    paths: OperatorPaths,
    scope_id: str,
    *,
    review_unresolved: bool = False,
    now: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Apply journal retention for a scope; unresolved writes require explicit review."""
    scope_id = validate_scope_id(scope_id)
    if not os.path.lexists(paths.journal_path):
        return (
            {
                "v": 1,
                "ok": True,
                "scope": scope_id,
                "receipts_deleted": 0,
                "events_deleted": 0,
                "runs_deleted": 0,
                "unresolved_preserved": 0,
                "reviewed_unresolved": [],
                "remediation": "no journal exists; nothing to purge",
                "exit_code": EXIT_VERIFIED,
            },
            EXIT_VERIFIED,
        )
    try:
        journal = Journal(
            data_dir=paths.root,
            keychain=_NoKeychain(),
            allowed_roots=(),
            privacy_hardening=False,
            verify_on_write=False,
        )
    except (JournalError, Exception) as exc:
        raise OperatorStorageError(
            "journal could not be opened for purge",
            remediation="check private state permissions and journal integrity",
        ) from exc
    try:
        report = journal.purge(
            scope_id,
            now=now,
            review_unresolved=review_unresolved,
        )
    except UnresolvedReviewRequired as exc:
        return (
            {
                "v": 1,
                "ok": False,
                "error": "unresolved_review_required",
                "reason": "unresolved receipts require explicit operator review before purge",
                "scope": scope_id,
                "receipt_ids": [_short_id(item) for item in exc.receipt_ids],
                "remediation": "run: deskagent review RUN_ID; then repeat purge with --review-unresolved",
                "exit_code": EXIT_NEEDS_REVIEW,
            },
            EXIT_NEEDS_REVIEW,
        )
    except JournalError as exc:
        raise OperatorStorageError(
            "purge failed",
            remediation=f"review storage permissions ({exc})",
        ) from exc
    finally:
        journal.close()
    payload = {
        "v": 1,
        "ok": True,
        "scope": _short_id(report.scope_id),
        "receipts_deleted": report.receipts_deleted,
        "events_deleted": report.events_deleted,
        "runs_deleted": report.runs_deleted,
        "unresolved_preserved": report.unresolved_preserved,
        "reviewed_unresolved": [_short_id(item) for item in report.reviewed_unresolved],
        "cutoff_utc": _short_id(report.cutoff_utc),
        "events_cutoff_utc": _short_id(report.events_cutoff_utc),
        "remediation": None,
        "exit_code": EXIT_VERIFIED,
    }
    return sanitize_json_value(payload), EXIT_VERIFIED


def render_status_json(payload: dict[str, Any]) -> str:
    return json.dumps(sanitize_json_value(payload), sort_keys=True, separators=(",", ":"))
