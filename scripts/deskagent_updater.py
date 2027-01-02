#!/usr/bin/env python3
"""Safe background updater for DeskAgent on macOS.

Fetches only the ``release`` branch from ``https://github.com/ankojh/CU2.git``
into its own clone under ``~/Library/Application Support/DeskAgent/updater/``,
builds either a native update (``dev_build.sh``) or a complete bundle
(``build_app.sh``), verifies the revision stamp, LocalSpeech retention, and
signature, and installs via ``dev_install.sh`` only when idle (or when the
owner clicks ``Update ready: Install Now`` in the DA menu).

Standard library only; Python 3.12+.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import errno
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import xml.parsers.expat
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

REPO_URL = "https://github.com/ankojh/CU2.git"
RELEASE_BRANCH = "release"
MAIN_BRANCH = "main"
STATUS_VERSION = 1

DEFAULT_COOLDOWN_SECONDS = 300.0
DEFAULT_HID_IDLE_SECONDS = 180.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (900.0, 3600.0)

MAX_JSON_BYTES = 65536
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_INSTALL_NOW_BYTES = 64
LOCAL_SPEECH_MARKER = b"ParakeetTranscriber"
DEV_HARNESS_MARKER = b"DESKAGENT_DEV_HARNESS_BUILD"

FETCH_TIMEOUT_SECONDS = 120.0
BUILD_TIMEOUT_SECONDS = 1800.0
INSTALL_TIMEOUT_SECONDS = 180.0
CMD_TIMEOUT_SECONDS = 15.0
# A deep check hashes the whole bundle, including Python and the browser.
VERIFY_TIMEOUT_SECONDS = 120.0
RECOVERY_ERRORS_BEFORE_NEWER_RELEASE = 3

STATUS_FILENAME = "status.json"
STATE_FILENAME = "state.json"
SETTINGS_FILENAME = "settings.json"
LOCK_FILENAME = "updater.lock"
INSTALL_NOW_FILENAME = "install-now"
INSTALL_NOW_CLAIMED_PREFIX = ".install-now.claimed."
PENDING_INSTALL_FILENAME = "pending-install.json"
READY_MANIFEST_FILENAME = "ready-manifest.json"

HEX_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HID_IDLE_TIME_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')
PROMPT_STATE_RE = re.compile(r"^prompt-state-([1-9][0-9]*)(?:-(.+))?\.json$")
DESIGNATED_REQ_RE = re.compile(r"^(?:# )?designated\s*=>\s*(.+)$", re.MULTILINE)

BuildKind = Literal["none", "native", "complete"]
UpdaterState = Literal[
    "up_to_date",
    "checking",
    "building",
    "ready",
    "installing",
    "blocked",
    "failed",
]

_IMPROVEMENT_APP_FILES = frozenset(
    {
        "src/deskagent/improvement/__init__.py",
        "src/deskagent/improvement/cache.py",
        "src/deskagent/improvement/cache_config.json",
    }
)
_BUNDLE_EXACT_PATHS = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "packaging/macos/build_app.sh",
        "packaging/macos/worker_entry.py",
        "scripts/stage_macos_bundle.py",
    }
)
_BUNDLE_PREFIXES = (
    "profiles/",
    "prompts/",
    "skills/",
    "examples/",
    "schemas/",
    "bench/",
    "mac/Fixture/",
    "packaging/macos/licenses/",
)
_NATIVE_EXACT_PATHS = frozenset(
    {
        "packaging/macos/dev_build.sh",
        "packaging/macos/dev_sign_lib.sh",
    }
)
_NATIVE_PREFIXES = (
    "mac/DeskAgent/",
    "mac/LocalSpeech/",
    "mac/DeskAgent.xcodeproj/",
)
_BUSY_INSTALL_MARKERS = (
    "a prompt is running",
    "a worker is running",
    "a prompt started while staging",
    "a worker started while staging",
)
_COMMIT_BLOCK_CODES = frozenset(
    {
        "unrelated_history",
        "installed_revision_missing_in_repo",
        "local_speech_lost",
        "missing_source_revision",
        "source_revision_mismatch",
        "dev_harness_build",
        "signature_cdhash",
        "requirement_mismatch",
        "incomplete_bundle",
        "retry_limit_reached",
    }
)


@dataclasses.dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[
    [Sequence[str], Path | None, Mapping[str, str] | None, float],
    CommandResult,
]


class _UpdaterError(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class UpdaterBlocked(_UpdaterError):
    """Non-retryable refusal or missing prerequisite."""


class UpdaterRetryableError(_UpdaterError):
    """Transient build, verification, or install error eligible for retry."""


@dataclasses.dataclass(frozen=True)
class UpdaterConfig:
    state_dir: Path
    app_path: Path
    support_dir: Path
    repo_url: str = REPO_URL
    allow_local_repo_url: bool = False
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    hid_idle_seconds: float = DEFAULT_HID_IDLE_SECONDS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_backoff_seconds: tuple[float, ...] = DEFAULT_RETRY_BACKOFF_SECONDS
    runner: CommandRunner | None = None
    clock: Callable[[], float] = time.time


def _default_runner(
    cmd: Sequence[str],
    cwd: Path | None,
    env: Mapping[str, str] | None,
    timeout: float,
) -> CommandResult:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"command timed out after {int(timeout)}s")
    except OSError as exc:
        return CommandResult(127, "", str(exc))


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short_rev(rev: str | None) -> str | None:
    if rev is None:
        return None
    cleaned = rev.strip().lower()
    if HEX_REV_RE.match(cleaned):
        return cleaned[:12]
    return None


def _check_not_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise UpdaterBlocked("unsafe_path", f"Refusing symlink path: {path.name}")


def _ensure_owner_dir(path: Path) -> None:
    _check_not_symlink(path)
    if path.exists():
        if not path.is_dir():
            raise UpdaterBlocked("unsafe_path", f"Expected directory at {path.name}")
    else:
        path.mkdir(parents=True, mode=0o700)
    os.chmod(path, 0o700)


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key}")
        out[key] = value
    return out


def _read_regular_bytes(path: Path, *, max_bytes: int) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(16384, max_bytes - total + 1))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_json_dict(path: Path, *, max_bytes: int = MAX_JSON_BYTES) -> dict[str, Any] | None:
    raw = _read_regular_bytes(path, max_bytes=max_bytes)
    if raw is None:
        return None
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _ensure_owner_dir(path.parent)
    _check_not_symlink(path)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(encoded)
        offset = 0
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise OSError("short write")
            offset += written
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _remove_tree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    shutil.rmtree(path, ignore_errors=True)


def _clear_ready_cache(state_dir: Path) -> None:
    _remove_tree(state_dir / "ready")
    with contextlib.suppress(OSError):
        (state_dir / READY_MANIFEST_FILENAME).unlink()


def _hash_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UpdaterRetryableError("build_invalid", f"Non-regular file in bundle: {path.name}")
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        os.close(fd)
    return digest.hexdigest()


def _build_bundle_manifest(app_path: Path) -> list[dict[str, Any]]:
    if app_path.is_symlink() or not app_path.is_dir():
        raise UpdaterRetryableError(
            "build_invalid", "Cached app bundle is missing or not a directory."
        )
    entries: list[dict[str, Any]] = []

    def walk_dir(current: Path, rel_prefix: str) -> None:
        with os.scandir(current) as it:
            children = sorted(it, key=lambda e: e.name)
        for entry in children:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            st = entry.stat(follow_symlinks=False)
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                entries.append({"kind": "symlink", "path": rel, "target": os.readlink(entry.path)})
            elif stat.S_ISDIR(mode):
                entries.append({"kind": "dir", "path": rel})
                walk_dir(Path(entry.path), rel)
            elif stat.S_ISREG(mode):
                entries.append(
                    {
                        "exec_bits": stat.S_IMODE(mode) & 0o111,
                        "kind": "file",
                        "path": rel,
                        "sha256": _hash_file_sha256(Path(entry.path)),
                        "size": st.st_size,
                    }
                )
            else:
                raise UpdaterRetryableError(
                    "build_invalid", f"Unexpected special file in bundle: {rel}"
                )

    walk_dir(app_path, "")
    return entries


def _write_bundle_manifest(
    manifest_path: Path,
    app_path: Path,
    *,
    target_sha: str,
    build_kind: BuildKind,
) -> None:
    entries = _build_bundle_manifest(app_path)
    _atomic_write_json(
        manifest_path,
        {
            "v": 2,
            "target_sha": target_sha,
            "build_kind": build_kind,
            "entries": entries,
        },
    )


def _verify_bundle_manifest(
    manifest_path: Path,
    app_path: Path,
    *,
    target_sha: str,
    build_kind: BuildKind,
) -> bool:
    try:
        st = os.lstat(manifest_path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    saved = _read_json_dict(manifest_path, max_bytes=MAX_MANIFEST_BYTES)
    if saved is None:
        return False
    if (
        saved.get("v") != 2
        or saved.get("target_sha") != target_sha
        or saved.get("build_kind") != build_kind
        or not isinstance(saved.get("entries"), list)
    ):
        return False
    try:
        actual = _build_bundle_manifest(app_path)
    except (OSError, UpdaterRetryableError):
        return False
    return bool(actual == saved["entries"])


def _file_contains_marker(path: Path, marker: bytes) -> bool:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        overlap = max(0, len(marker) - 1)
        tail = b""
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                return False
            buf = tail + chunk
            if marker in buf:
                return True
            tail = buf[-overlap:] if overlap > 0 else b""
    finally:
        os.close(fd)


def _parse_plist_dict(raw: bytes) -> dict[str, Any] | None:
    """Parse XML or binary plist bytes into a dict, catching ExpatError too."""
    try:
        parsed = plistlib.loads(raw)
    except (plistlib.InvalidFileException, xml.parsers.expat.ExpatError, ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def read_bundle_revision(app_path: Path) -> str | None:
    """Return validated lowercase hex ``DeskAgentSourceRevision`` or ``None``."""
    plist_path = app_path / "Contents" / "Info.plist"
    raw = _read_regular_bytes(plist_path, max_bytes=256 * 1024)
    if raw is None:
        return None
    info = _parse_plist_dict(raw)
    if info is None:
        return None
    rev = info.get("DeskAgentSourceRevision")
    if not isinstance(rev, str):
        return None
    cleaned = rev.strip().lower()
    if HEX_REV_RE.match(cleaned):
        return cleaned
    return None


def _has_local_speech(app_path: Path) -> bool:
    return _file_contains_marker(app_path / "Contents" / "MacOS" / "DeskAgent", LOCAL_SPEECH_MARKER)


def _has_dev_harness_marker(app_path: Path) -> bool:
    return _file_contains_marker(app_path / "Contents" / "MacOS" / "DeskAgent", DEV_HARNESS_MARKER)


def _load_settings(state_dir: Path) -> dict[str, str]:
    """Read only safe bundle-input directory paths from ``settings.json``."""
    parsed = _read_json_dict(state_dir / SETTINGS_FILENAME)
    if parsed is None:
        return {}
    out: dict[str, str] = {}
    for key in ("python_root", "playwright_browsers"):
        value = parsed.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and Path(stripped).is_absolute():
                out[key] = stripped
    return out


def classify_changed_paths(paths: Iterable[str]) -> BuildKind:
    """Classify changed repository paths into ``none``, ``native``, or ``complete``."""
    needs_native = False
    for raw_path in paths:
        norm = raw_path.replace("\\", "/").strip()
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm:
            continue
        if norm in _BUNDLE_EXACT_PATHS or norm in _IMPROVEMENT_APP_FILES:
            return "complete"
        if norm.startswith(_BUNDLE_PREFIXES):
            return "complete"
        if "/" not in norm and norm.startswith("requirements") and norm.endswith(".txt"):
            return "complete"
        if norm.startswith("src/") and not norm.startswith("src/deskagent/improvement/"):
            return "complete"
        if norm in _NATIVE_EXACT_PATHS or norm.startswith(_NATIVE_PREFIXES):
            needs_native = True
    return "native" if needs_native else "none"


def _base_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "USER", "LOGNAME"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    default_path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    raw_path = env.get("PATH", "")
    if not raw_path:
        env["PATH"] = default_path
    else:
        parts = [p for p in raw_path.split(":") if p]
        for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
            if extra not in parts:
                parts.append(extra)
        env["PATH"] = ":".join(parts)
    env.setdefault("LC_ALL", "C")
    return env


def _git_env(config: UpdaterConfig) -> dict[str, str]:
    env = _base_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    if not config.allow_local_repo_url:
        env["GIT_ALLOW_PROTOCOL"] = "https"
    return env


def _git_cmd(repo_dir: Path, *args: str) -> list[str]:
    return [
        "git",
        "-C",
        str(repo_dir),
        "-c",
        "credential.helper=",
        "-c",
        "core.askPass=",
        "-c",
        "http.followRedirects=false",
        *args,
    ]


def _validate_repo_url(config: UpdaterConfig) -> None:
    if not config.allow_local_repo_url and config.repo_url != REPO_URL:
        raise UpdaterBlocked("invalid_repo_url", "Refusing unexpected repository URL.")


def _ensure_clone_and_fetch(config: UpdaterConfig, run: CommandRunner) -> str:
    _validate_repo_url(config)
    repo_dir = config.state_dir / "repo"
    env = _git_env(config)
    if not (repo_dir / ".git").exists():
        _remove_tree(repo_dir)
        clone_cmd = [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "core.askPass=",
            "-c",
            "http.followRedirects=false",
            "clone",
            "--single-branch",
            "--branch",
            RELEASE_BRANCH,
            "--no-checkout",
            config.repo_url,
            str(repo_dir),
        ]
        cloned = run(clone_cmd, None, env, FETCH_TIMEOUT_SECONDS)
        if cloned.returncode != 0:
            raise UpdaterRetryableError(
                "fetch_failed", _brief_error(cloned, "Could not clone release branch.")
            )
        fetched_main = run(
            _git_cmd(
                repo_dir,
                "fetch",
                "--prune",
                "origin",
                f"+refs/heads/{MAIN_BRANCH}:refs/remotes/origin/{MAIN_BRANCH}",
            ),
            None,
            env,
            FETCH_TIMEOUT_SECONDS,
        )
        if fetched_main.returncode != 0:
            raise UpdaterRetryableError(
                "fetch_failed", _brief_error(fetched_main, "Could not fetch main branch.")
            )
    else:
        _check_not_symlink(repo_dir)
        remote = run(
            _git_cmd(repo_dir, "remote", "get-url", "origin"), None, env, CMD_TIMEOUT_SECONDS
        )
        if remote.returncode != 0 or remote.stdout.strip() != config.repo_url:
            raise UpdaterBlocked(
                "unexpected_remote_url",
                "Updater clone origin does not match the official repository.",
            )
        fetched = run(
            _git_cmd(
                repo_dir,
                "fetch",
                "--prune",
                "origin",
                f"+refs/heads/{RELEASE_BRANCH}:refs/remotes/origin/{RELEASE_BRANCH}",
                f"+refs/heads/{MAIN_BRANCH}:refs/remotes/origin/{MAIN_BRANCH}",
            ),
            None,
            env,
            FETCH_TIMEOUT_SECONDS,
        )
        if fetched.returncode != 0:
            raise UpdaterRetryableError(
                "fetch_failed", _brief_error(fetched, "Could not fetch release and main branches.")
            )
    resolved = run(
        _git_cmd(
            repo_dir, "rev-parse", "--verify", f"refs/remotes/origin/{RELEASE_BRANCH}^{{commit}}"
        ),
        None,
        env,
        CMD_TIMEOUT_SECONDS,
    )
    sha = resolved.stdout.strip().lower()
    if resolved.returncode != 0 or not FULL_SHA_RE.match(sha):
        raise UpdaterRetryableError("fetch_failed", "Could not resolve origin/release commit SHA.")
    resolved_main = run(
        _git_cmd(
            repo_dir, "rev-parse", "--verify", f"refs/remotes/origin/{MAIN_BRANCH}^{{commit}}"
        ),
        None,
        env,
        CMD_TIMEOUT_SECONDS,
    )
    main_sha = resolved_main.stdout.strip().lower()
    if resolved_main.returncode != 0 or not FULL_SHA_RE.match(main_sha):
        raise UpdaterRetryableError("fetch_failed", "Could not resolve origin/main commit SHA.")
    on_main = _is_ancestor(config, sha, main_sha, run)
    if on_main is False:
        raise UpdaterBlocked(
            "release_not_on_main",
            "Release commit is not in origin/main history; leaving installed app untouched.",
        )
    if on_main is None:
        raise UpdaterRetryableError(
            "fetch_failed", "Could not verify release commit against origin/main."
        )
    return sha


def _brief_error(res: CommandResult, fallback: str) -> str:
    text = (res.stderr or res.stdout or "").strip()
    if not text:
        return fallback
    last_line = text.splitlines()[-1].strip()
    return last_line[:160] if last_line else fallback


def _resolve_commit_in_repo(config: UpdaterConfig, rev: str, run: CommandRunner) -> str | None:
    repo_dir = config.state_dir / "repo"
    res = run(
        _git_cmd(repo_dir, "rev-parse", "--verify", f"{rev}^{{commit}}"),
        None,
        _git_env(config),
        CMD_TIMEOUT_SECONDS,
    )
    sha = res.stdout.strip().lower()
    if res.returncode == 0 and FULL_SHA_RE.match(sha):
        return sha
    return None


def _is_ancestor(config: UpdaterConfig, older: str, newer: str, run: CommandRunner) -> bool | None:
    repo_dir = config.state_dir / "repo"
    res = run(
        _git_cmd(repo_dir, "merge-base", "--is-ancestor", older, newer),
        None,
        _git_env(config),
        CMD_TIMEOUT_SECONDS,
    )
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    return None


def _diff_changed_paths(
    config: UpdaterConfig, base_sha: str, target_sha: str, run: CommandRunner
) -> list[str]:
    repo_dir = config.state_dir / "repo"
    res = run(
        _git_cmd(repo_dir, "diff", "--name-only", "--no-renames", "-z", base_sha, target_sha),
        None,
        _git_env(config),
        CMD_TIMEOUT_SECONDS,
    )
    if res.returncode != 0:
        raise UpdaterRetryableError(
            "diff_failed", _brief_error(res, "Could not compare installed and release commits.")
        )
    return [entry for entry in res.stdout.split("\0") if entry]


def _is_valid_python_root(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    py = path / "bin" / "python3.12"
    return py.is_file() and os.access(py, os.X_OK)


def _is_valid_browsers_dir(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    return (path / "chromium-1260").is_dir() and (path / "chromium_headless_shell-1260").is_dir()


def _resolve_bundle_inputs(config: UpdaterConfig, settings: Mapping[str, str]) -> tuple[Path, Path]:
    python_candidates: list[Path] = []
    if "python_root" in settings:
        python_candidates.append(Path(settings["python_root"]))
    python_candidates.append(config.app_path / "Contents" / "Resources" / "python")
    python_root = next((p for p in python_candidates if _is_valid_python_root(p)), None)
    if python_root is None:
        raise UpdaterBlocked(
            "missing_python_input",
            "No usable arm64 Python 3.12 runtime found in settings or installed app.",
        )

    browser_candidates: list[Path] = []
    if "playwright_browsers" in settings:
        browser_candidates.append(Path(settings["playwright_browsers"]))
    browser_candidates.append(config.app_path / "Contents" / "Resources" / "browser")
    browsers_dir = next((p for p in browser_candidates if _is_valid_browsers_dir(p)), None)
    if browsers_dir is None:
        raise UpdaterBlocked(
            "missing_browser_input",
            "No usable Playwright Chromium assets found in settings or installed app.",
        )
    return python_root, browsers_dir


def _prepare_clean_checkout(config: UpdaterConfig, target_sha: str, run: CommandRunner) -> Path:
    repo_dir = config.state_dir / "repo"
    checkout_dir = config.state_dir / "checkout"
    env = _git_env(config)
    _check_not_symlink(checkout_dir)
    if (checkout_dir / ".git").exists():
        co = run(
            _git_cmd(checkout_dir, "checkout", "--detach", "--force", target_sha),
            None,
            env,
            FETCH_TIMEOUT_SECONDS,
        )
        if co.returncode == 0:
            clean = run(_git_cmd(checkout_dir, "clean", "-fdx"), None, env, CMD_TIMEOUT_SECONDS)
            head = run(_git_cmd(checkout_dir, "rev-parse", "HEAD"), None, env, CMD_TIMEOUT_SECONDS)
            dirty = run(
                _git_cmd(checkout_dir, "status", "--porcelain"), None, env, CMD_TIMEOUT_SECONDS
            )
            if (
                clean.returncode == 0
                and head.returncode == 0
                and head.stdout.strip().lower() == target_sha
                and dirty.returncode == 0
                and not dirty.stdout.strip()
            ):
                return checkout_dir
    _remove_tree(checkout_dir)
    run(_git_cmd(repo_dir, "worktree", "prune"), None, env, CMD_TIMEOUT_SECONDS)
    add = run(
        _git_cmd(repo_dir, "worktree", "add", "--force", "--detach", str(checkout_dir), target_sha),
        None,
        env,
        FETCH_TIMEOUT_SECONDS,
    )
    if add.returncode != 0:
        raise UpdaterRetryableError(
            "checkout_failed", _brief_error(add, "Could not prepare clean checkout.")
        )
    head = run(_git_cmd(checkout_dir, "rev-parse", "HEAD"), None, env, CMD_TIMEOUT_SECONDS)
    if head.returncode != 0 or head.stdout.strip().lower() != target_sha:
        raise UpdaterRetryableError(
            "checkout_failed", "Checkout HEAD does not match release commit."
        )
    return checkout_dir


def _build_and_verify(
    config: UpdaterConfig,
    checkout_dir: Path,
    target_sha: str,
    build_kind: Literal["native", "complete"],
    settings: Mapping[str, str],
    run: CommandRunner,
) -> Path:
    build_dir = config.state_dir / "build"
    ready_dir = config.state_dir / "ready"
    ready_app = ready_dir / "DeskAgent.app"
    _remove_tree(build_dir)
    _ensure_owner_dir(build_dir)

    installed_has_local_speech = _has_local_speech(config.app_path)
    env = _base_env()
    env["DESKAGENT_MACOS_BUILD_DIR"] = str(build_dir)
    env["DESKAGENT_SUPPORT_DIR"] = str(config.support_dir)
    env["DESKAGENT_DEV_SIGN"] = "identity"
    env.pop("DESKAGENT_DEV_HARNESS", None)

    if build_kind == "native":
        script = checkout_dir / "packaging" / "macos" / "dev_build.sh"
        built_app = build_dir / "products" / "DeskAgent.app"
    else:
        python_root, browsers_dir = _resolve_bundle_inputs(config, settings)
        env["DESKAGENT_MACOS_PYTHON_ROOT"] = str(python_root)
        env["DESKAGENT_PLAYWRIGHT_BROWSERS"] = str(browsers_dir)
        script = checkout_dir / "packaging" / "macos" / "build_app.sh"
        built_app = build_dir / "DeskAgent.app"

    if not script.is_file():
        _remove_tree(build_dir)
        raise UpdaterBlocked("missing_build_script", f"Missing build script: {script.name}")

    res = run(["nice", "-n", "10", "bash", str(script)], checkout_dir, env, BUILD_TIMEOUT_SECONDS)
    if res.returncode != 0:
        _remove_tree(build_dir)
        msg = _brief_error(res, f"{script.name} failed (exit {res.returncode}).")
        if build_kind == "complete" and res.returncode == 2:
            raise UpdaterBlocked("build_blocked", msg)
        raise UpdaterRetryableError("build_failed", msg)

    try:
        _verify_app_bundle(
            config,
            built_app,
            target_sha,
            build_kind,
            run,
            installed_has_local_speech=installed_has_local_speech,
        )
    except (UpdaterBlocked, UpdaterRetryableError):
        _remove_tree(build_dir)
        raise

    _clear_ready_cache(config.state_dir)
    _ensure_owner_dir(ready_dir)
    shutil.move(str(built_app), str(ready_app))
    try:
        _write_bundle_manifest(
            config.state_dir / READY_MANIFEST_FILENAME,
            ready_app,
            target_sha=target_sha,
            build_kind=build_kind,
        )
    except Exception:
        _clear_ready_cache(config.state_dir)
        _remove_tree(build_dir)
        raise
    _remove_tree(build_dir)
    return ready_app


def _extract_designated_requirement(output: str) -> str | None:
    match = DESIGNATED_REQ_RE.search(output)
    if match is None:
        return None
    expr = match.group(1).strip()
    return expr or None


def _verify_designated_requirement(
    installed_app: Path, candidate_app: Path, run: CommandRunner
) -> None:
    if not installed_app.is_dir():
        return
    env = _base_env()
    installed_req = run(
        ["codesign", "-d", "-r-", str(installed_app)], None, env, CMD_TIMEOUT_SECONDS
    )
    if installed_req.returncode != 0:
        raise UpdaterBlocked(
            "requirement_mismatch",
            "Could not read designated requirement of installed app.",
        )
    req_expr = _extract_designated_requirement(installed_req.stdout + "\n" + installed_req.stderr)
    if req_expr is None:
        raise UpdaterBlocked(
            "requirement_mismatch",
            "Installed app has no designated requirement.",
        )
    check = run(
        ["codesign", "--verify", "--deep", "--strict", f"-R={req_expr}", str(candidate_app)],
        None,
        env,
        VERIFY_TIMEOUT_SECONDS,
    )
    if check.returncode != 0:
        raise UpdaterBlocked(
            "requirement_mismatch",
            "Built app does not satisfy the installed app's designated requirement.",
        )


def _verify_app_bundle(
    config: UpdaterConfig,
    app_path: Path,
    target_sha: str,
    build_kind: Literal["native", "complete"],
    run: CommandRunner,
    *,
    installed_has_local_speech: bool,
) -> None:
    executable = app_path / "Contents" / "MacOS" / "DeskAgent"
    if not app_path.is_dir() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise UpdaterRetryableError(
            "build_missing_app", "Build completed without a runnable DeskAgent.app."
        )

    if _has_dev_harness_marker(app_path):
        raise UpdaterBlocked("dev_harness_build", "Refusing a dev-harness build.")

    built_rev = read_bundle_revision(app_path)
    if built_rev is None:
        raise UpdaterBlocked(
            "missing_source_revision",
            "Built app is missing DeskAgentSourceRevision in Info.plist.",
        )
    if not target_sha.startswith(built_rev):
        raise UpdaterBlocked(
            "source_revision_mismatch",
            f"Built revision {built_rev[:12]} does not match release {target_sha[:12]}.",
        )

    if installed_has_local_speech and not _has_local_speech(app_path):
        raise UpdaterBlocked(
            "local_speech_lost",
            "Built app lost LocalSpeech; Xcode is required to build updates.",
        )

    if build_kind == "complete":
        res_dir = app_path / "Contents" / "Resources"
        if not (
            _is_valid_python_root(res_dir / "python")
            and (res_dir / "browser").is_dir()
            and (res_dir / "site-packages").is_dir()
        ):
            raise UpdaterBlocked(
                "incomplete_bundle",
                "Complete bundle is missing Python, site-packages, or browser resources.",
            )
    else:
        env = _base_env()
        verify = run(
            ["codesign", "--verify", "--deep", "--strict", str(app_path)],
            None,
            env,
            VERIFY_TIMEOUT_SECONDS,
        )
        if verify.returncode != 0:
            raise UpdaterRetryableError(
                "signature_invalid", "Built app failed codesign verification."
            )
        req = run(["codesign", "-d", "-r-", str(app_path)], None, env, CMD_TIMEOUT_SECONDS)
        if req.returncode != 0:
            raise UpdaterRetryableError(
                "signature_invalid", "Could not inspect designated requirement of built app."
            )
        if "cdhash" in (req.stdout + "\n" + req.stderr).lower():
            raise UpdaterBlocked(
                "signature_cdhash",
                "Built app has a cdhash-based requirement; refusing to preserve permissions.",
            )
        _verify_designated_requirement(config.app_path, app_path, run)


def _verify_clean_checkout(
    config: UpdaterConfig, checkout_dir: Path, target_sha: str, run: CommandRunner
) -> None:
    _check_not_symlink(checkout_dir)
    if not (checkout_dir / ".git").exists():
        raise UpdaterRetryableError("checkout_failed", "Checkout is missing before install.")
    env = _git_env(config)
    head = run(_git_cmd(checkout_dir, "rev-parse", "HEAD"), None, env, CMD_TIMEOUT_SECONDS)
    if head.returncode != 0 or head.stdout.strip().lower() != target_sha:
        raise UpdaterRetryableError(
            "checkout_failed", "Checkout HEAD does not match release commit."
        )
    dirty = run(_git_cmd(checkout_dir, "status", "--porcelain"), None, env, CMD_TIMEOUT_SECONDS)
    if dirty.returncode != 0 or dirty.stdout.strip():
        raise UpdaterRetryableError("checkout_failed", "Checkout is not clean before install.")


def _is_prompt_or_worker_running(config: UpdaterConfig, run: CommandRunner) -> str | None:
    env = _base_env()
    app_exec = str(config.app_path / "Contents" / "MacOS" / "DeskAgent")
    run_dir = config.support_dir / "run"
    if run_dir.is_dir() and not run_dir.is_symlink():
        for entry in sorted(run_dir.glob("prompt-state-*.json")):
            match = PROMPT_STATE_RE.match(entry.name)
            if match is None:
                continue
            pid = int(match.group(1))
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                return "prompt_running"
            ps = run(["ps", "-p", str(pid), "-o", "comm="], None, env, CMD_TIMEOUT_SECONDS)
            if ps.returncode != 0:
                return "idle_check_unavailable"
            comm = ps.stdout.strip()
            if comm == app_exec or Path(comm).name == "DeskAgent":
                return "prompt_running"

    pmset = run(["pmset", "-g", "assertions"], None, env, CMD_TIMEOUT_SECONDS)
    if pmset.returncode != 0:
        return "idle_check_unavailable"
    for line in pmset.stdout.splitlines():
        if "Running a prompt" in line and "(DeskAgent)" in line:
            return "prompt_running"

    pgrep = run(["pgrep", "-f", f"^{app_exec}$"], None, env, CMD_TIMEOUT_SECONDS)
    if pgrep.returncode == 0:
        app_pid = next((ln.strip() for ln in pgrep.stdout.splitlines() if ln.strip().isdigit()), "")
        if app_pid:
            ps_all = run(["ps", "-axo", "ppid=,command="], None, env, CMD_TIMEOUT_SECONDS)
            if ps_all.returncode != 0:
                return "idle_check_unavailable"
            for line in ps_all.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2 and parts[0] == app_pid and "worker.py" in parts[1]:
                    return "worker_running"
    elif pgrep.returncode != 1:
        return "idle_check_unavailable"
    return None


def _seconds_since_last_run(config: UpdaterConfig, now: float) -> float | None:
    runs_dir = config.support_dir / "runs"
    if not runs_dir.is_dir() or runs_dir.is_symlink():
        return None
    newest: float | None = None
    for entry in runs_dir.glob("*.jsonl"):
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if newest is None or st.st_mtime > newest:
            newest = st.st_mtime
    if newest is None:
        return None
    return max(0.0, now - newest)


def _is_screen_unlocked(run: CommandRunner) -> bool:
    res = run(["ioreg", "-n", "Root", "-d1", "-a"], None, _base_env(), CMD_TIMEOUT_SECONDS)
    if res.returncode != 0:
        return False
    parsed = _parse_plist_dict(res.stdout.encode("utf-8"))
    if parsed is None:
        return False
    users = parsed.get("IOConsoleUsers")
    if not isinstance(users, list) or not users:
        return False
    on_console = [
        entry
        for entry in users
        if isinstance(entry, dict) and entry.get("kCGSSessionOnConsoleKey") is True
    ]
    if not on_console:
        return False
    return not any(bool(entry.get("CGSSessionScreenIsLocked")) for entry in on_console)


def _hid_idle_seconds(run: CommandRunner) -> float | None:
    res = run(["/usr/sbin/ioreg", "-c", "IOHIDSystem"], None, _base_env(), CMD_TIMEOUT_SECONDS)
    if res.returncode != 0:
        return None
    match = HID_IDLE_TIME_RE.search(res.stdout)
    if not match:
        return None
    return int(match.group(1)) / 1e9


def _read_and_unlink_install_request(path: Path) -> str | None:
    raw: bytes | None = None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        with contextlib.suppress(OSError):
            path.unlink()
        return None
    if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_INSTALL_NOW_BYTES:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            fd = -1
        if fd >= 0:
            try:
                fst = os.fstat(fd)
                if stat.S_ISREG(fst.st_mode) and 0 < fst.st_size <= MAX_INSTALL_NOW_BYTES:
                    chunk = os.read(fd, MAX_INSTALL_NOW_BYTES + 1)
                    if 0 < len(chunk) <= MAX_INSTALL_NOW_BYTES:
                        raw = chunk
            except OSError:
                raw = None
            finally:
                os.close(fd)
    with contextlib.suppress(OSError):
        path.unlink()
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8").strip().lower()
    except UnicodeDecodeError:
        return None
    if not text or not HEX_REV_RE.match(text):
        return None
    return text


def _consume_install_request(state_dir: Path) -> str | None:
    req_path = state_dir / INSTALL_NOW_FILENAME
    result: str | None = None

    # Recover any claimed request left behind by an earlier crash (oldest first
    # so a newer claimed or live request wins).
    stale_claimed: list[tuple[float, str, Path]] = []
    with contextlib.suppress(OSError):
        for entry in os.scandir(state_dir):
            if entry.name.startswith(INSTALL_NOW_CLAIMED_PREFIX):
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    mtime = 0.0
                stale_claimed.append((mtime, entry.name, Path(entry.path)))
    for _, _, claimed_path in sorted(stale_claimed):
        rev = _read_and_unlink_install_request(claimed_path)
        if rev is not None:
            result = rev

    # Atomically claim the live install-now file before reading so a second
    # replacement arriving concurrently stays in place for the next cycle.
    claimed_live = state_dir / f"{INSTALL_NOW_CLAIMED_PREFIX}{os.getpid()}.{time.time_ns()}"
    try:
        os.rename(req_path, claimed_live)
    except FileNotFoundError:
        return result
    except OSError:
        return result
    live_rev = _read_and_unlink_install_request(claimed_live)
    return live_rev if live_rev is not None else result


def _matches_ready_rev(clicked: str | None, ready_sha: Any) -> bool:
    if clicked is None or not isinstance(ready_sha, str) or not FULL_SHA_RE.match(ready_sha):
        return False
    return clicked == ready_sha or clicked == _short_rev(ready_sha)


def _is_within_dir(child: Path, parent: Path) -> bool:
    try:
        parent_resolved = parent.resolve(strict=False)
        child_resolved = child.resolve(strict=False)
        if not child_resolved.is_relative_to(parent_resolved) or child_resolved == parent_resolved:
            return False
        cur = child
        while cur != parent and cur != cur.parent:
            if cur.is_symlink():
                return False
            cur = cur.parent
        return True
    except OSError:
        return False


def _find_app_pid(config: UpdaterConfig, run: CommandRunner) -> int | None:
    app_exec = str(config.app_path / "Contents" / "MacOS" / "DeskAgent")
    pgrep = run(["pgrep", "-f", f"^{app_exec}$"], None, _base_env(), CMD_TIMEOUT_SECONDS)
    if pgrep.returncode != 0:
        return None
    pid_str = next((ln.strip() for ln in pgrep.stdout.splitlines() if ln.strip().isdigit()), "")
    return int(pid_str) if pid_str else None


def _confirm_pid_survives(config: UpdaterConfig, run: CommandRunner, started_pid: int) -> bool:
    if config.runner is None:
        time.sleep(1.5)
        try:
            os.kill(started_pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    app_exec = str(config.app_path / "Contents" / "MacOS" / "DeskAgent")
    confirm = run(["pgrep", "-f", f"^{app_exec}$"], None, _base_env(), CMD_TIMEOUT_SECONDS)
    if confirm.returncode != 0:
        return False
    return str(started_pid) in {
        ln.strip() for ln in confirm.stdout.splitlines() if ln.strip().isdigit()
    }


def _write_pending_install(
    pending_file: Path,
    *,
    phase: str,
    dest: Path,
    backup_dir: str,
    backup_app: str,
    stage_app: str,
    old_rev: str,
    target_rev: str,
    displaced_dir: str = "",
    displaced_app: str = "",
    tried_both: bool = False,
    failed_target_rev: str = "",
) -> None:
    payload: dict[str, Any] = {
        "backup_app": backup_app,
        "backup_dir": backup_dir,
        "dest": str(dest),
        "old_rev": old_rev,
        "phase": phase,
        "stage_app": stage_app,
        "target_rev": target_rev,
    }
    if displaced_dir or displaced_app:
        payload["displaced_dir"] = displaced_dir
        payload["displaced_app"] = displaced_app
    if tried_both:
        payload["tried_both"] = True
    if failed_target_rev:
        payload["failed_target_rev"] = failed_target_rev
    _atomic_write_json(pending_file, payload)


def _launch_and_confirm_app(config: UpdaterConfig, run: CommandRunner) -> bool:
    env = _base_env()
    opened = run(["open", str(config.app_path)], None, env, CMD_TIMEOUT_SECONDS)
    if opened.returncode != 0:
        return False
    app_exec = str(config.app_path / "Contents" / "MacOS" / "DeskAgent")
    attempts = 20 if config.runner is None else 2
    started_pid: int | None = None
    for idx in range(attempts):
        pgrep = run(["pgrep", "-f", f"^{app_exec}$"], None, env, CMD_TIMEOUT_SECONDS)
        if pgrep.returncode == 0:
            pid_str = next(
                (ln.strip() for ln in pgrep.stdout.splitlines() if ln.strip().isdigit()), ""
            )
            if pid_str:
                started_pid = int(pid_str)
                break
        if config.runner is None and idx + 1 < attempts:
            time.sleep(0.25)
    if started_pid is None:
        return False
    return _confirm_pid_survives(config, run, started_pid)


BundleHealth = Literal["good", "broken", "unknown"]
RecoveryHoldKind = Literal["relaunch", "term_failed", "verify_unknown"]


def _is_bundle_startable(app_path: Path) -> bool:
    """Return True if ``app_path`` has a regular executable and a readable Info.plist."""
    if app_path.is_symlink() or not app_path.is_dir():
        return False
    executable = app_path / "Contents" / "MacOS" / "DeskAgent"
    try:
        exe_st = os.lstat(executable)
    except OSError:
        return False
    if (
        not stat.S_ISREG(exe_st.st_mode)
        or (stat.S_IMODE(exe_st.st_mode) & 0o111) == 0
        or not os.access(executable, os.X_OK)
    ):
        return False
    plist_path = app_path / "Contents" / "Info.plist"
    raw_plist = _read_regular_bytes(plist_path, max_bytes=256 * 1024)
    if raw_plist is None:
        return False
    return _parse_plist_dict(raw_plist) is not None


def _check_bundle_health(config: UpdaterConfig, app_path: Path, run: CommandRunner) -> BundleHealth:
    """Return ``good``, ``broken``, or ``unknown`` for ``app_path``."""
    if not _is_bundle_startable(app_path):
        return "broken"
    if sys.platform == "darwin" or config.runner is not None:
        verify = run(
            ["codesign", "--verify", "--deep", "--strict", str(app_path)],
            None,
            _base_env(),
            VERIFY_TIMEOUT_SECONDS,
        )
        if verify.returncode == 0:
            return "good"
        if verify.returncode in (124, 127):
            return "unknown"
        return "broken"
    return "good"


def _nearest_existing_dev(path: Path) -> int | None:
    cur = path
    while True:
        try:
            return os.stat(cur).st_dev
        except FileNotFoundError:
            parent = cur.parent
            if parent == cur:
                return None
            cur = parent
        except OSError:
            return None


def _check_same_volume(config: UpdaterConfig) -> None:
    if not config.app_path.exists():
        return
    app_parent = config.app_path.parent
    backup_dir = config.support_dir / "install-backups"
    stage_dir = config.state_dir / "stage"
    devs = {
        "app folder": (app_parent, _nearest_existing_dev(app_parent)),
        "install-backups": (backup_dir, _nearest_existing_dev(backup_dir)),
        "stage folder": (stage_dir, _nearest_existing_dev(stage_dir)),
    }
    missing = [name for name, (_, dev) in devs.items() if dev is None]
    if missing:
        raise UpdaterBlocked(
            "cross_volume",
            f"Could not determine filesystem device for {', '.join(missing)}; leaving the installed app untouched.",
        )
    unique_devs = {dev for _, dev in devs.values()}
    if len(unique_devs) > 1:
        details = ", ".join(f"{name}={dev}" for name, (_, dev) in devs.items())
        raise UpdaterBlocked(
            "cross_volume",
            f"App folder, install-backups, and stage folder must be on the same volume ({details}); refusing to install.",
        )


def _backup_try_key(app_path: Path) -> str:
    rev = read_bundle_revision(app_path) or ""
    return f"{app_path}|{rev}"


def _find_fallback_backup(
    config: UpdaterConfig,
    backup_root: Path,
    tried_keys: set[str],
    run: CommandRunner,
) -> tuple[Path, Path, str] | None:
    """Return newest owned, non-symlink, signature-good ``*/DeskAgent.app`` not yet tried."""
    if not backup_root.is_dir() or backup_root.is_symlink():
        return None
    uid = os.getuid()
    candidates: list[tuple[float, str, Path, Path]] = []
    with contextlib.suppress(OSError):
        for entry in os.scandir(backup_root):
            try:
                dir_st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != uid:
                continue
            parent_dir = Path(entry.path)
            app_path = parent_dir / "DeskAgent.app"
            try:
                app_st = os.lstat(app_path)
            except OSError:
                continue
            if not stat.S_ISDIR(app_st.st_mode) or app_st.st_uid != uid:
                continue
            if not _is_within_dir(app_path, backup_root):
                continue
            candidates.append((dir_st.st_mtime, entry.name, parent_dir, app_path))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, parent_dir, app_path in candidates:
        key = _backup_try_key(app_path)
        if key in tried_keys:
            continue
        if _check_bundle_health(config, app_path, run) == "good":
            return parent_dir, app_path, key
    return None


def _is_displaced_dir(path: Path | None, backup_root: Path) -> bool:
    return (
        path is not None
        and path.name.startswith("DeskAgent-displaced-")
        and _is_within_dir(path, backup_root)
    )


def _allocate_displaced_paths(backup_root: Path) -> tuple[Path, Path]:
    backup_root.mkdir(parents=True, exist_ok=True)
    base = f"DeskAgent-displaced-{time.time_ns()}-{os.getpid()}"
    candidate_dir = backup_root / base
    suffix = 1
    while candidate_dir.exists() or candidate_dir.is_symlink():
        candidate_dir = backup_root / f"{base}-{suffix}"
        suffix += 1
    candidate_dir.mkdir(parents=True)
    return candidate_dir, candidate_dir / "DeskAgent.app"


def _cleanup_displaced_dir(backup_dir: Path | None, backup_root: Path) -> None:
    if _is_displaced_dir(backup_dir, backup_root):
        assert backup_dir is not None
        _remove_tree(backup_dir)


def _stop_app_process(config: UpdaterConfig, pid: int, run: CommandRunner) -> bool:
    """Send SIGTERM to ``pid`` and wait briefly for the app process to exit."""
    if config.runner is None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        for idx in range(20):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            if idx + 1 < 20:
                time.sleep(0.25)
        return False

    term = run(["kill", "-TERM", str(pid)], None, _base_env(), CMD_TIMEOUT_SECONDS)
    if term.returncode != 0:
        return _find_app_pid(config, run) is None
    return any(_find_app_pid(config, run) is None for _ in range(2))


def _restore_backup_app(
    config: UpdaterConfig,
    pending_file: Path,
    backup_app: Path,
    backup_dir: Path | None,
    old_rev: str,
    run: CommandRunner,
    *,
    backup_root: Path,
    existing_displaced_app: Path | None = None,
    existing_displaced_dir: Path | None = None,
    failed_target_rev: str = "",
) -> tuple[bool, bool]:
    """Swap ``backup_app`` into ``config.app_path`` without deleting the displaced copy first.

    Returns ``(restored_ok, kept_startable_displaced)``. Every rename is preceded
    by a pending-record write naming every copy on disk.
    """
    displaced_dir = existing_displaced_dir
    displaced_app = existing_displaced_app

    if config.app_path.exists() or config.app_path.is_symlink():
        # Reuse or remove any empty displaced directory left by an earlier crash
        # before rename_1 so no orphan empty folders accumulate.
        if (
            displaced_dir is not None
            and _is_displaced_dir(displaced_dir, backup_root)
            and displaced_dir.is_dir()
        ):
            with contextlib.suppress(OSError):
                displaced_dir.rmdir()
        # Allocate a fresh slot under install-backups and record both copies
        # before moving the app in place aside.
        displaced_dir, displaced_app = _allocate_displaced_paths(backup_root)
        _write_pending_install(
            pending_file,
            phase="rolling_back",
            dest=config.app_path,
            backup_dir=str(backup_dir) if backup_dir is not None else "",
            backup_app=str(backup_app),
            stage_app="",
            old_rev=old_rev,
            target_rev=old_rev,
            displaced_dir=str(displaced_dir),
            displaced_app=str(displaced_app),
            failed_target_rev=failed_target_rev,
        )
        os.rename(config.app_path, displaced_app)

    config.app_path.parent.mkdir(parents=True, exist_ok=True)
    # Record both copies again right before moving backup_app into place so a
    # crash during or after this rename always finds every copy on disk.
    _write_pending_install(
        pending_file,
        phase="rolling_back",
        dest=config.app_path,
        backup_dir=str(backup_dir) if backup_dir is not None else "",
        backup_app=str(backup_app),
        stage_app="",
        old_rev=old_rev,
        target_rev=old_rev,
        displaced_dir=str(displaced_dir) if displaced_dir is not None else "",
        displaced_app=str(displaced_app) if displaced_app is not None else "",
        failed_target_rev=failed_target_rev,
    )
    os.rename(backup_app, config.app_path)
    if backup_dir is not None:
        with contextlib.suppress(OSError):
            backup_dir.rmdir()

    displaced_exists = displaced_app is not None and (
        displaced_app.exists() or displaced_app.is_symlink()
    )
    displaced_startable = displaced_app is not None and _is_bundle_startable(displaced_app)
    if displaced_startable and displaced_app is not None:
        # Both copies have now been selected once; keep displaced_app named as
        # backup_app until the restored app survives launch.
        _write_pending_install(
            pending_file,
            phase="rolling_back",
            dest=config.app_path,
            backup_dir=str(displaced_dir) if displaced_dir is not None else "",
            backup_app=str(displaced_app),
            stage_app="",
            old_rev=old_rev,
            target_rev=old_rev,
            tried_both=True,
            failed_target_rev=failed_target_rev,
        )
    elif displaced_exists and displaced_app is not None:
        # Keep the unstartable displaced copy named until the restored app survives.
        _write_pending_install(
            pending_file,
            phase="rolling_back",
            dest=config.app_path,
            backup_dir="",
            backup_app="",
            stage_app="",
            old_rev=old_rev,
            target_rev=old_rev,
            displaced_dir=str(displaced_dir) if displaced_dir is not None else "",
            displaced_app=str(displaced_app),
            tried_both=True,
            failed_target_rev=failed_target_rev,
        )
    else:
        _write_pending_install(
            pending_file,
            phase="rolling_back",
            dest=config.app_path,
            backup_dir="",
            backup_app="",
            stage_app="",
            old_rev=old_rev,
            target_rev=old_rev,
            failed_target_rev=failed_target_rev,
        )

    survived = _launch_and_confirm_app(config, run)
    if survived:
        if displaced_dir is not None:
            _cleanup_displaced_dir(displaced_dir, backup_root)
        return True, False

    if displaced_startable:
        # Leave the startable displaced copy on disk and named in pending_file.
        return False, True

    if displaced_dir is not None and displaced_exists:
        _cleanup_displaced_dir(displaced_dir, backup_root)
        _write_pending_install(
            pending_file,
            phase="rolling_back",
            dest=config.app_path,
            backup_dir="",
            backup_app="",
            stage_app="",
            old_rev=old_rev,
            target_rev=old_rev,
            tried_both=True,
            failed_target_rev=failed_target_rev,
        )
    return False, False


@dataclasses.dataclass(frozen=True)
class _RecoveryResult:
    status: dict[str, Any]
    allow_newer_release: bool = False
    interrupted_target: str | None = None
    failed_target_rev: str | None = None


def _revs_match(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return a.startswith(b) or b.startswith(a)


def _recover_pending_install(
    config: UpdaterConfig,
    pending_file: Path,
    internal: dict[str, Any],
    run: CommandRunner,
    *,
    now: float,
    checked_at: str,
    clicked_rev: str | None,
) -> _RecoveryResult | None:
    _check_not_symlink(pending_file)
    try:
        os.lstat(pending_file)
    except FileNotFoundError:
        return None

    pending = _read_json_dict(pending_file)
    raw_target = pending.get("target_rev") if pending else None
    target_rev = (
        raw_target.strip().lower()
        if isinstance(raw_target, str) and HEX_REV_RE.match(raw_target.strip().lower())
        else internal.get("target_sha")
    )

    def busy_result() -> _RecoveryResult:
        err_code = "prompt_running" if _matches_ready_rev(clicked_rev, target_rev) else None
        reason = "Waiting for the current task to finish."
        installed_rev = read_bundle_revision(config.app_path)
        return _RecoveryResult(
            status=_write_status(
                config,
                state="ready",
                installed=installed_rev,
                available=target_rev,
                build_kind=internal.get("ready_build_kind"),
                last_error=err_code,
                reason=reason,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
        )

    if _is_prompt_or_worker_running(config, run) is not None:
        return busy_result()

    backup_root = config.support_dir / "install-backups"
    stage_root = config.state_dir / "stage"

    def invalid_pending(msg: str) -> _RecoveryResult:
        installed_rev = read_bundle_revision(config.app_path)
        internal.update(last_error="install_interrupted", reason=msg)
        _save_state(config, internal)
        return _RecoveryResult(
            status=_write_status(
                config,
                state="blocked",
                installed=installed_rev,
                available=target_rev,
                build_kind=internal.get("ready_build_kind"),
                last_error="install_interrupted",
                reason=msg,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
        )

    if pending is None:
        return invalid_pending(
            "Pending install record is unreadable; leaving files untouched so nothing is overwritten without a backup."
        )

    dest_raw = pending.get("dest")
    if not isinstance(dest_raw, str) or Path(dest_raw) != config.app_path:
        return invalid_pending(
            "Pending install record does not match the installed app path; leaving files untouched so nothing is overwritten without a backup."
        )

    backup_app: Path | None = None
    backup_app_raw = pending.get("backup_app")
    if isinstance(backup_app_raw, str) and backup_app_raw:
        candidate = Path(backup_app_raw)
        if not _is_within_dir(candidate, backup_root):
            return invalid_pending(
                "Pending install backup path is outside install-backups; leaving files untouched so nothing is overwritten without a backup."
            )
        backup_app = candidate

    backup_dir: Path | None = None
    backup_dir_raw = pending.get("backup_dir")
    if isinstance(backup_dir_raw, str) and backup_dir_raw:
        candidate_dir = Path(backup_dir_raw)
        if not _is_within_dir(candidate_dir, backup_root):
            return invalid_pending(
                "Pending install backup directory is outside install-backups; leaving files untouched so nothing is overwritten without a backup."
            )
        backup_dir = candidate_dir

    displaced_app: Path | None = None
    displaced_app_raw = pending.get("displaced_app")
    if isinstance(displaced_app_raw, str) and displaced_app_raw:
        candidate_disp = Path(displaced_app_raw)
        if not _is_within_dir(candidate_disp, backup_root):
            return invalid_pending(
                "Pending install displaced app path is outside install-backups; leaving files untouched so nothing is overwritten without a backup."
            )
        displaced_app = candidate_disp

    displaced_dir: Path | None = None
    displaced_dir_raw = pending.get("displaced_dir")
    if isinstance(displaced_dir_raw, str) and displaced_dir_raw:
        candidate_disp_dir = Path(displaced_dir_raw)
        if not _is_within_dir(candidate_disp_dir, backup_root):
            return invalid_pending(
                "Pending install displaced directory is outside install-backups; leaving files untouched so nothing is overwritten without a backup."
            )
        displaced_dir = candidate_disp_dir

    stage_app_raw = pending.get("stage_app")
    if (
        isinstance(stage_app_raw, str)
        and stage_app_raw
        and not _is_within_dir(Path(stage_app_raw), stage_root)
    ):
        return invalid_pending(
            "Pending install stage path is outside updater stage folder; leaving files untouched so nothing is overwritten without a backup."
        )

    phase = str(pending.get("phase") or "")
    old_rev = str(pending.get("old_rev") or "")
    tried_both = bool(pending.get("tried_both"))
    raw_failed_target = pending.get("failed_target_rev")
    failed_target_rev = (
        raw_failed_target.strip().lower()
        if isinstance(raw_failed_target, str)
        and HEX_REV_RE.match(raw_failed_target.strip().lower())
        else ""
    )
    interrupted_target = (
        raw_target.strip().lower()
        if isinstance(raw_target, str) and HEX_REV_RE.match(raw_target.strip().lower())
        else None
    )
    rollback_failed_target = failed_target_rev or (
        interrupted_target if interrupted_target and interrupted_target != old_rev else ""
    )
    has_app = config.app_path.exists() or config.app_path.is_symlink()
    # The backup is the app that ran before this install. A failed or timed-out
    # signature check must not discard the only copy that can still start.
    has_backup = backup_app is not None and _is_bundle_startable(backup_app)
    has_displaced = displaced_app is not None and _is_bundle_startable(displaced_app)
    if not has_backup and has_displaced:
        # Crashed after moving backup_app into dest and before updating the record:
        # displaced_app is the remaining startable copy.
        backup_app = displaced_app
        backup_dir = displaced_dir
        displaced_app = None
        displaced_dir = None
        has_backup = True
        has_displaced = False
        tried_both = True

    def clear_pending_and_temp() -> None:
        if displaced_dir is not None:
            _cleanup_displaced_dir(displaced_dir, backup_root)
        if phase == "rolling_back":
            _cleanup_displaced_dir(backup_dir, backup_root)
        with contextlib.suppress(OSError):
            pending_file.unlink()
        _remove_tree(config.state_dir / "build")
        _remove_tree(config.state_dir / "stage")
        internal["recovery_attempts"] = 0
        internal["recovery_next_retry_at"] = None
        internal["recovery_hold_kind"] = None
        internal["recovery_unknown_attempts"] = 0
        internal["recovery_error_attempts"] = 0
        internal["recovery_tried_backups"] = []

    def _load_tried_backups() -> list[str]:
        raw_list = internal.get("recovery_tried_backups")
        if not isinstance(raw_list, list):
            return []
        return [item for item in raw_list if isinstance(item, str) and item]

    def _try_fallback_backup() -> tuple[bool, bool, bool]:
        """Try newest untried good copy in install-backups.

        Returns ``(attempted, restored_ok, kept_displaced)``.
        """
        tried_list = _load_tried_backups()
        found = _find_fallback_backup(config, backup_root, set(tried_list), run)
        if found is None:
            return False, False, False
        fb_dir, fb_app, fb_key = found
        live_pid = _find_app_pid(config, run)
        if live_pid is not None and (
            _is_prompt_or_worker_running(config, run) is not None
            or not _stop_app_process(config, live_pid, run)
        ):
            return False, False, False
        tried_list.append(fb_key)
        internal["recovery_tried_backups"] = tried_list
        _save_state(config, internal)
        fb_ok, fb_kept = _restore_backup_app(
            config,
            pending_file,
            fb_app,
            fb_dir,
            old_rev,
            run,
            backup_root=backup_root,
            existing_displaced_app=displaced_app,
            existing_displaced_dir=displaced_dir,
            failed_target_rev=rollback_failed_target,
        )
        if not fb_ok and fb_kept:
            # Record the displaced copy that just failed in dest so fallback
            # does not swap the same two failing copies back and forth.
            updated = _read_json_dict(pending_file)
            disp_raw = updated.get("backup_app") if updated else None
            if isinstance(disp_raw, str) and disp_raw:
                disp_key = _backup_try_key(Path(disp_raw))
                if disp_key not in tried_list:
                    tried_list.append(disp_key)
                    internal["recovery_tried_backups"] = tried_list
                    _save_state(config, internal)
        return True, fb_ok, fb_kept

    def recovery_backoff_fail(
        code: str,
        reason: str,
        *,
        allow_newer_release: bool,
        hold_kind: RecoveryHoldKind = "relaunch",
    ) -> _RecoveryResult:
        # Dedicated recovery backoff: never uses up update attempts, is not
        # stopped by a blocked update, and never ends in a permanent block.
        attempts = int(internal.get("recovery_attempts") or 0) + 1
        idx = min(attempts - 1, len(config.retry_backoff_seconds) - 1)
        backoff = config.retry_backoff_seconds[idx] if config.retry_backoff_seconds else 900.0
        next_retry = now + backoff
        internal["recovery_attempts"] = attempts
        internal["recovery_next_retry_at"] = next_retry
        internal["recovery_hold_kind"] = hold_kind
        _save_state(config, internal)
        return _RecoveryResult(
            status=_write_status(
                config,
                state="failed",
                installed=read_bundle_revision(config.app_path),
                available=target_rev,
                build_kind=internal.get("ready_build_kind"),
                last_error=code,
                reason=reason,
                attempts=attempts,
                next_retry_at=next_retry,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            ),
            allow_newer_release=allow_newer_release,
            interrupted_target=interrupted_target,
            failed_target_rev=rollback_failed_target or None,
        )

    def clear_and_report_restored(code: str, reason: str) -> _RecoveryResult:
        clear_pending_and_temp()
        _save_state(config, internal)
        return _RecoveryResult(
            status=_write_status(
                config,
                state="failed",
                installed=read_bundle_revision(config.app_path),
                available=target_rev,
                build_kind=internal.get("ready_build_kind"),
                last_error=code,
                reason=reason,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
        )

    # Nothing to recover in the record: before treating this as a first install,
    # check for any unnamed good copy in install-backups.
    if not has_app and not has_backup:
        fb_tried, fb_ok, fb_kept = _try_fallback_backup()
        if fb_tried:
            if not fb_ok:
                msg = (
                    "Previous install was interrupted; restored fallback backup but it did not stay running; keeping other copy and will retry launching."
                    if fb_kept
                    else "Previous install was interrupted; restored fallback backup but it did not stay running; will retry launching."
                )
                internal.update(last_error="install_failed", reason=msg)
                return recovery_backoff_fail("install_failed", msg, allow_newer_release=True)
            return clear_and_report_restored(
                "install_interrupted",
                "Previous install was interrupted; restored previous app.",
            )
        clear_pending_and_temp()
        _save_state(config, internal)
        return None

    # Relaunch backoff applies only when there is no usable backup (or both
    # copies were already tried once). When a usable backup exists and hasn't
    # been tried, recover it first before waiting or allowing a newer release.
    # For verify_unknown and term_failed backoffs (while dest still exists),
    # wait without stopping/replacing the app or allowing a newer release.
    recovery_next_retry = internal.get("recovery_next_retry_at")
    hold_kind = internal.get("recovery_hold_kind")
    backoff_active = isinstance(recovery_next_retry, (int, float)) and now < float(
        recovery_next_retry
    )
    if backoff_active and has_app:
        assert isinstance(recovery_next_retry, (int, float))
        if hold_kind == "verify_unknown" or (hold_kind == "term_failed" and has_backup):
            allow_newer_hold = hold_kind == "verify_unknown" and (
                int(internal.get("recovery_unknown_attempts") or 0)
                >= RECOVERY_ERRORS_BEFORE_NEWER_RELEASE
                or int(internal.get("recovery_error_attempts") or 0)
                >= RECOVERY_ERRORS_BEFORE_NEWER_RELEASE
            )
            return _RecoveryResult(
                status=_write_status(
                    config,
                    state="failed",
                    installed=read_bundle_revision(config.app_path),
                    available=target_rev,
                    build_kind=internal.get("ready_build_kind"),
                    last_error=internal.get("last_error") or "install_interrupted",
                    reason=internal.get("reason")
                    or "Waiting to retry interrupted install recovery.",
                    attempts=int(internal.get("recovery_attempts") or 0),
                    next_retry_at=float(recovery_next_retry),
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                ),
                allow_newer_release=allow_newer_hold,
                interrupted_target=interrupted_target,
                failed_target_rev=rollback_failed_target or None,
            )
        if not has_backup or tried_both:
            return _RecoveryResult(
                status=_write_status(
                    config,
                    state="failed",
                    installed=read_bundle_revision(config.app_path),
                    available=target_rev,
                    build_kind=internal.get("ready_build_kind"),
                    last_error=internal.get("last_error") or "install_interrupted",
                    reason=internal.get("reason")
                    or "Waiting to retry interrupted install recovery.",
                    attempts=int(internal.get("recovery_attempts") or 0),
                    next_retry_at=float(recovery_next_retry),
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                ),
                allow_newer_release=True,
                interrupted_target=interrupted_target,
                failed_target_rev=rollback_failed_target or None,
            )

    if not has_app:
        internal["recovery_unknown_attempts"] = 0
        assert backup_app is not None
        restored_ok, kept_displaced = _restore_backup_app(
            config,
            pending_file,
            backup_app,
            backup_dir,
            old_rev,
            run,
            backup_root=backup_root,
            existing_displaced_app=displaced_app,
            existing_displaced_dir=displaced_dir,
            failed_target_rev=rollback_failed_target,
        )
        if not restored_ok:
            msg = (
                "Previous install was interrupted; restored previous app but it did not stay running; keeping other copy and will retry launching."
                if kept_displaced
                else "Previous install was interrupted; restored previous app but it did not stay running; will retry launching."
            )
            internal.update(last_error="install_failed", reason=msg)
            return recovery_backoff_fail("install_failed", msg, allow_newer_release=True)
        return clear_and_report_restored(
            "install_interrupted",
            "Previous install was interrupted; restored previous app.",
        )

    # Destination exists: verify the bundle on disk FIRST (three-valued so a
    # timeout or missing codesign never destroys a healthy app), then check or
    # launch the process so PID survival is the very last check before clearing
    # the pending record.
    installed_now = read_bundle_revision(config.app_path)
    target_matched = (
        isinstance(target_rev, str)
        and installed_now is not None
        and (target_rev.startswith(installed_now) or installed_now.startswith(target_rev))
    )
    is_new_app = phase != "rolling_back" and target_matched

    bundle_health = _check_bundle_health(config, config.app_path, run)
    if bundle_health == "unknown":
        unknown_attempts = int(internal.get("recovery_unknown_attempts") or 0) + 1
        internal["recovery_unknown_attempts"] = unknown_attempts
        msg = "Could not verify the installed app bundle signature (timed out or codesign unavailable); leaving app and pending record intact to retry."
        internal.update(last_error="install_interrupted", reason=msg)
        return recovery_backoff_fail(
            "install_interrupted",
            msg,
            allow_newer_release=(
                unknown_attempts >= RECOVERY_ERRORS_BEFORE_NEWER_RELEASE
                and config.app_path.is_dir()
            ),
            hold_kind="verify_unknown",
        )
    internal["recovery_unknown_attempts"] = 0

    if bundle_health == "broken":
        running = False
    else:
        existing_pid = _find_app_pid(config, run)
        if existing_pid is not None:
            running = _confirm_pid_survives(config, run, existing_pid)
        else:
            running = _launch_and_confirm_app(config, run)

    if not running:
        if has_backup and not tried_both:
            assert backup_app is not None
            live_pid = _find_app_pid(config, run)
            if live_pid is not None:
                if _is_prompt_or_worker_running(config, run) is not None:
                    return busy_result()
                if not _stop_app_process(config, live_pid, run):
                    msg = "Interrupted install bundle is invalid and its running process did not exit; keeping backup to retry."
                    internal.update(last_error="install_failed", reason=msg)
                    return recovery_backoff_fail(
                        "install_failed",
                        msg,
                        allow_newer_release=False,
                        hold_kind="term_failed",
                    )
            restored_ok, kept_displaced = _restore_backup_app(
                config,
                pending_file,
                backup_app,
                backup_dir,
                old_rev,
                run,
                backup_root=backup_root,
                existing_displaced_app=displaced_app,
                existing_displaced_dir=displaced_dir,
                failed_target_rev=rollback_failed_target,
            )
            if not restored_ok:
                msg = (
                    "Interrupted install failed to start; restored previous app but it did not stay running; keeping other copy and will retry launching."
                    if kept_displaced
                    else "Interrupted install failed to start; restored previous app but it did not stay running; will retry launching."
                )
                internal.update(last_error="install_failed", reason=msg)
                return recovery_backoff_fail("install_failed", msg, allow_newer_release=True)
            retry_target = (
                target_rev
                if isinstance(target_rev, str) and FULL_SHA_RE.match(target_rev)
                else internal.get("target_sha")
            )
            clear_pending_and_temp()
            if is_new_app and isinstance(retry_target, str) and FULL_SHA_RE.match(retry_target):
                return _RecoveryResult(
                    status=_record_retryable_failure(
                        config,
                        internal,
                        installed=read_bundle_revision(config.app_path),
                        target_sha=retry_target,
                        build_kind=internal.get("ready_build_kind"),
                        code="install_failed",
                        reason="Interrupted install failed to start; restored previous app.",
                        now=now,
                        checked_at=checked_at,
                    )
                )
            return clear_and_report_restored(
                "install_failed",
                "Interrupted install failed to start; restored previous app.",
            )
        # Last resort: no usable untried backup is named in the record, so look
        # for another good, owned, non-symlink copy in install-backups.
        if bundle_health == "broken" or _find_app_pid(config, run) is None:
            fb_tried, fb_ok, fb_kept = _try_fallback_backup()
            if fb_tried:
                if not fb_ok:
                    msg = (
                        "Interrupted install failed to start; restored fallback backup but it did not stay running; keeping other copy and will retry launching."
                        if fb_kept
                        else "Interrupted install failed to start; restored fallback backup but it did not stay running; will retry launching."
                    )
                    internal.update(last_error="install_failed", reason=msg)
                    return recovery_backoff_fail("install_failed", msg, allow_newer_release=True)
                return clear_and_report_restored(
                    "install_failed",
                    "Interrupted install failed to start; restored previous app.",
                )
        # Keep pending record and retry with recovery backoff (never blocks forever).
        msg = (
            "Both installed and backup apps failed to start; keeping backup and will retry launching."
            if (has_backup and tried_both)
            else (
                "Interrupted install did not start and no backup was found; will retry launching."
                if is_new_app
                else "Previous app did not stay running after interrupted install; will retry launching."
            )
        )
        internal.update(last_error="install_interrupted", reason=msg)
        return recovery_backoff_fail("install_interrupted", msg, allow_newer_release=True)

    clear_pending_and_temp()
    if is_new_app:
        _clear_ready_cache(config.state_dir)
        internal.update(
            ready_sha=None,
            ready_base_sha=None,
            ready_build_kind=None,
            blocked_sha=None,
            blocked_error=None,
            blocked_reason=None,
            install_requested_sha=None,
            attempts=0,
            next_retry_at=None,
            last_error=None,
            reason=None,
            last_installed_at=_iso_utc(now),
        )
        _save_state(config, internal)
        return _RecoveryResult(
            status=_write_status(
                config,
                state="up_to_date",
                installed=installed_now,
                available=None,
                build_kind=None,
                last_error=None,
                reason="Finished starting app after interrupted install.",
                attempts=0,
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
        )
    if phase == "stopping":
        return clear_and_report_restored(
            "install_interrupted",
            "Previous install was interrupted while stopping the app; restarted previous app.",
        )
    return clear_and_report_restored(
        "install_interrupted",
        "Previous install was interrupted; previous app is running.",
    )


def _install_ready_app(
    config: UpdaterConfig,
    checkout_dir: Path,
    ready_app: Path,
    target_sha: str,
    run: CommandRunner,
    *,
    manual_request: bool,
) -> Literal[
    "installed", "deferred_busy", "deferred_cooldown", "deferred_locked", "deferred_input"
]:
    busy_reason = _is_prompt_or_worker_running(config, run)
    if busy_reason is not None:
        return "deferred_busy"
    if not manual_request:
        now = config.clock()
        since = _seconds_since_last_run(config, now)
        if since is not None and since < config.cooldown_seconds:
            return "deferred_cooldown"
        if not _is_screen_unlocked(run):
            return "deferred_locked"
        idle_s = _hid_idle_seconds(run)
        if idle_s is None or idle_s < config.hid_idle_seconds:
            return "deferred_input"

    stage_dir = config.state_dir / "stage"
    backup_dir = config.support_dir / "install-backups"
    install_script = checkout_dir / "packaging" / "macos" / "dev_install.sh"
    if not install_script.is_file():
        raise UpdaterBlocked("missing_install_script", "Missing packaging/macos/dev_install.sh.")
    _check_same_volume(config)

    env = _base_env()
    env["DESKAGENT_APP_DEST"] = str(config.app_path)
    env["DESKAGENT_BUILD_APP"] = str(ready_app)
    env["DESKAGENT_SUPPORT_DIR"] = str(config.support_dir)
    env["DESKAGENT_STAGE_DIR"] = str(stage_dir)
    env["DESKAGENT_BACKUP_DIR"] = str(backup_dir)
    env["DESKAGENT_PENDING_INSTALL_FILE"] = str(config.state_dir / PENDING_INSTALL_FILENAME)
    env["DESKAGENT_TARGET_REV"] = target_sha
    env["DESKAGENT_DEV_SIGN"] = "identity"

    res = run(["bash", str(install_script)], checkout_dir, env, INSTALL_TIMEOUT_SECONDS)
    _remove_tree(stage_dir)
    if res.returncode == 0:
        _clear_ready_cache(config.state_dir)
        return "installed"

    combined = (res.stderr + "\n" + res.stdout).lower()
    if any(marker in combined for marker in _BUSY_INSTALL_MARKERS):
        return "deferred_busy"

    _clear_ready_cache(config.state_dir)
    if "cross_volume" in combined:
        raise UpdaterBlocked(
            "cross_volume",
            _brief_error(
                res,
                "App folder, install-backups, and stage folder must be on the same volume.",
            ),
        )
    if "requirement_mismatch" in combined:
        raise UpdaterBlocked(
            "requirement_mismatch",
            _brief_error(
                res, "Staged app does not satisfy the installed app's designated requirement."
            ),
        )
    raise UpdaterRetryableError(
        "install_failed", _brief_error(res, "dev_install.sh failed; backup retained.")
    )


def _write_status(
    config: UpdaterConfig,
    *,
    state: UpdaterState,
    installed: str | None,
    available: str | None,
    build_kind: BuildKind | None,
    last_error: str | None,
    reason: str | None,
    attempts: int,
    next_retry_at: float | None,
    last_checked_at: str | None,
    last_installed_at: str | None,
    now: float,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "v": STATUS_VERSION,
        "state": state,
        "installed": _short_rev(installed),
        "available": _short_rev(available),
        "build_kind": build_kind,
        "last_error": last_error,
        "reason": reason[:200] if isinstance(reason, str) else None,
        "attempts": attempts,
        "next_retry_at": _iso_utc(next_retry_at) if next_retry_at is not None else None,
        "last_checked_at": last_checked_at,
        "last_updated_at": _iso_utc(now),
        "last_installed_at": last_installed_at,
    }
    _atomic_write_json(config.state_dir / STATUS_FILENAME, payload)
    return payload


def _save_state(config: UpdaterConfig, state: Mapping[str, Any]) -> None:
    _atomic_write_json(config.state_dir / STATE_FILENAME, state)


def _open_lock(state_dir: Path) -> int | None:
    lock_path = state_dir / LOCK_FILENAME
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise


def _record_retryable_failure(
    config: UpdaterConfig,
    internal: dict[str, Any],
    *,
    installed: str | None,
    target_sha: str,
    build_kind: BuildKind | None,
    code: str,
    reason: str,
    now: float,
    checked_at: str,
) -> dict[str, Any]:
    attempts = int(internal.get("attempts") or 0) + 1
    internal["target_sha"] = target_sha
    internal["attempts"] = attempts
    _clear_ready_cache(config.state_dir)
    internal["ready_sha"] = None
    internal["ready_base_sha"] = None
    internal["ready_build_kind"] = None
    internal["last_error"] = code
    internal["reason"] = reason
    if attempts >= config.max_attempts:
        block_reason = f"Stopped after {attempts} attempts ({code}): {reason}"
        internal["blocked_sha"] = target_sha
        internal["blocked_error"] = "retry_limit_reached"
        internal["blocked_reason"] = block_reason
        internal["last_error"] = "retry_limit_reached"
        internal["reason"] = block_reason
        internal["next_retry_at"] = None
        _save_state(config, internal)
        return _write_status(
            config,
            state="blocked",
            installed=installed,
            available=target_sha,
            build_kind=build_kind,
            last_error="retry_limit_reached",
            reason=block_reason,
            attempts=attempts,
            next_retry_at=None,
            last_checked_at=checked_at,
            last_installed_at=internal.get("last_installed_at"),
            now=now,
        )
    idx = min(attempts - 1, len(config.retry_backoff_seconds) - 1)
    backoff = config.retry_backoff_seconds[idx] if config.retry_backoff_seconds else 900.0
    next_retry = now + backoff
    internal["next_retry_at"] = next_retry
    _save_state(config, internal)
    return _write_status(
        config,
        state="failed",
        installed=installed,
        available=target_sha,
        build_kind=build_kind,
        last_error=code,
        reason=reason,
        attempts=attempts,
        next_retry_at=next_retry,
        last_checked_at=checked_at,
        last_installed_at=internal.get("last_installed_at"),
        now=now,
    )


def run_update(config: UpdaterConfig) -> dict[str, Any]:
    """Run one locked fetch/check/build/install cycle and return the status dict."""
    _ensure_owner_dir(config.state_dir)
    lock_fd = _open_lock(config.state_dir)
    if lock_fd is None:
        return {"locked_out": True}

    run = config.runner or _default_runner
    now = config.clock()
    checked_at = _iso_utc(now)
    clicked_rev = _consume_install_request(config.state_dir)
    settings = _load_settings(config.state_dir)
    internal: dict[str, Any] = _read_json_dict(config.state_dir / STATE_FILENAME) or {}
    pending_file = config.state_dir / PENDING_INSTALL_FILENAME

    failed_with_exception = False
    try:
        # Finish or undo any interrupted swap before cleaning staging or trusting
        # the installed revision stamp.
        recovered = _recover_pending_install(
            config,
            pending_file,
            internal,
            run,
            now=now,
            checked_at=checked_at,
            clicked_rev=clicked_rev,
        )
    except Exception as exc:
        failed_with_exception = True
        attempts = int(internal.get("recovery_attempts") or 0) + 1
        error_attempts = int(internal.get("recovery_error_attempts") or 0) + 1
        idx = min(attempts - 1, len(config.retry_backoff_seconds) - 1)
        backoff = config.retry_backoff_seconds[idx] if config.retry_backoff_seconds else 900.0
        next_retry = now + backoff
        msg = f"Unexpected error during install recovery: {exc}"[:200]
        internal.update(
            recovery_attempts=attempts,
            recovery_error_attempts=error_attempts,
            recovery_unknown_attempts=0,
            recovery_next_retry_at=next_retry,
            recovery_hold_kind="verify_unknown",
            last_error="install_interrupted",
            reason=msg,
        )
        with contextlib.suppress(OSError):
            _save_state(config, internal)
        try:
            installed_safe = read_bundle_revision(config.app_path)
        except Exception:
            installed_safe = None
        interrupted: str | None = None
        with contextlib.suppress(Exception):
            raw_target = (_read_json_dict(pending_file) or {}).get("target_rev")
            interrupted = raw_target if isinstance(raw_target, str) else None
        try:
            # An error that keeps coming back must not hold up later releases for
            # good. The installer backs up the app in place before replacing it.
            recovered = _RecoveryResult(
                status=_write_status(
                    config,
                    state="failed",
                    installed=installed_safe,
                    available=internal.get("target_sha"),
                    build_kind=internal.get("ready_build_kind"),
                    last_error="install_interrupted",
                    reason=msg,
                    attempts=attempts,
                    next_retry_at=next_retry,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                ),
                allow_newer_release=(
                    error_attempts >= RECOVERY_ERRORS_BEFORE_NEWER_RELEASE
                    and config.app_path.is_dir()
                ),
                interrupted_target=interrupted,
            )
        except Exception:
            os.close(lock_fd)
            raise
    if not failed_with_exception and internal.get("recovery_error_attempts"):
        internal["recovery_error_attempts"] = 0
        with contextlib.suppress(OSError):
            _save_state(config, internal)
    open_recovery: _RecoveryResult | None = None
    if recovered is not None:
        if not recovered.allow_newer_release:
            os.close(lock_fd)
            return recovered.status
        open_recovery = recovered

    installed = read_bundle_revision(config.app_path)

    # Recover cleanly from any interrupted previous build/stage run, unless an
    # open install recovery is still active (keep its state until replaced).
    if open_recovery is None:
        _remove_tree(config.state_dir / "build")
        _remove_tree(config.state_dir / "stage")

    def emit(
        state: UpdaterState,
        *,
        available: str | None = None,
        build_kind: BuildKind | None = None,
        last_error: str | None = None,
        reason: str | None = None,
        attempts: int | None = None,
        next_retry_at: float | None = None,
        installed_rev: str | None = None,
        save: bool = True,
        ts: float | None = None,
    ) -> dict[str, Any]:
        if save:
            _save_state(config, internal)
        return _write_status(
            config,
            state=state,
            installed=installed if installed_rev is None else installed_rev,
            available=available,
            build_kind=build_kind,
            last_error=last_error,
            reason=reason,
            attempts=int(internal.get("attempts") or 0) if attempts is None else attempts,
            next_retry_at=next_retry_at,
            last_checked_at=checked_at,
            last_installed_at=internal.get("last_installed_at"),
            now=now if ts is None else ts,
        )

    def reset_ready(reason: str | None = None, *, clear_block: bool = False) -> None:
        _clear_ready_cache(config.state_dir)
        internal["ready_sha"] = None
        internal["ready_base_sha"] = None
        internal["ready_build_kind"] = None
        internal["last_error"] = None
        internal["reason"] = reason
        internal["install_requested_sha"] = None
        if clear_block:
            internal["blocked_sha"] = None
            internal["blocked_error"] = None
            internal["blocked_reason"] = None

    def retry_fail(
        exc: _UpdaterError, target_sha: str, build_kind: BuildKind | None
    ) -> dict[str, Any]:
        return _record_retryable_failure(
            config,
            internal,
            installed=installed,
            target_sha=target_sha,
            build_kind=build_kind,
            code=exc.code,
            reason=exc.reason,
            now=now,
            checked_at=checked_at,
        )

    reason_map = {
        "deferred_busy": "Waiting for the current task to finish.",
        "deferred_cooldown": "Waiting 5 minutes after the last task.",
        "deferred_locked": "Waiting for the screen to unlock.",
        "deferred_input": "Waiting for 3 minutes without keyboard or mouse input.",
    }

    try:
        try:
            target_sha = _ensure_clone_and_fetch(config, run)
        except (UpdaterBlocked, UpdaterRetryableError) as exc:
            if open_recovery is not None:
                _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                return open_recovery.status
            if _matches_ready_rev(clicked_rev, internal.get("ready_sha")):
                internal["install_requested_sha"] = internal.get("ready_sha")
            internal.update(last_error=exc.code, reason=exc.reason, last_checked_at=checked_at)
            state: UpdaterState = "blocked" if isinstance(exc, UpdaterBlocked) else "failed"
            return emit(
                state, available=internal.get("target_sha"), last_error=exc.code, reason=exc.reason
            )

        previous_ready_sha = internal.get("ready_sha")
        if internal.get("target_sha") != target_sha:
            if previous_ready_sha != target_sha:
                _clear_ready_cache(config.state_dir)
            internal.update(
                target_sha=target_sha,
                attempts=0,
                next_retry_at=None,
                blocked_sha=None,
                blocked_error=None,
                blocked_reason=None,
                last_error=None,
                reason=None,
                ready_sha=None,
                ready_base_sha=None,
                ready_build_kind=None,
                install_requested_sha=None,
            )
        if clicked_rev is not None:
            # Accept Install Now only when it matches the revision that was
            # ready when clicked and still matches the current target.
            if previous_ready_sha == target_sha and _matches_ready_rev(
                clicked_rev, previous_ready_sha
            ):
                internal["install_requested_sha"] = target_sha
            else:
                internal["install_requested_sha"] = None
        manual_request = internal.get("install_requested_sha") == target_sha
        internal["last_checked_at"] = checked_at

        if open_recovery is not None:
            same_as_interrupted = _revs_match(
                target_sha, open_recovery.interrupted_target
            ) or _revs_match(target_sha, open_recovery.failed_target_rev)
            same_as_installed = _revs_match(target_sha, installed)
            if same_as_interrupted or same_as_installed:
                _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                return open_recovery.status

        if installed is not None and target_sha.startswith(installed):
            reset_ready(clear_block=True)
            return emit("up_to_date", attempts=0)

        # Apply commit-block and retry-backoff gates before revision and diff work.
        blocked_error = internal.get("blocked_error") or internal.get("last_error")
        if internal.get("blocked_sha") == target_sha and blocked_error in _COMMIT_BLOCK_CODES:
            if open_recovery is not None:
                _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                return open_recovery.status
            blocked_reason = internal.get("blocked_reason") or internal.get("reason")
            return emit(
                "blocked",
                available=target_sha,
                build_kind=internal.get("ready_build_kind"),
                last_error=str(blocked_error),
                reason=blocked_reason,
                save=False,
            )
        next_retry_at = internal.get("next_retry_at")
        if isinstance(next_retry_at, (int, float)) and now < float(next_retry_at):
            if open_recovery is not None:
                _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                return open_recovery.status
            return emit(
                "failed",
                available=target_sha,
                build_kind=internal.get("ready_build_kind"),
                last_error=internal.get("last_error"),
                reason=internal.get("reason"),
                next_retry_at=float(next_retry_at),
                save=False,
            )

        build_kind: BuildKind
        installed_full: str | None = None
        if installed is not None:
            installed_full = _resolve_commit_in_repo(config, installed, run)
            if installed_full is None:
                msg = "Installed build is not in release history; leaving it untouched."
                reset_ready(msg)
                internal.update(
                    blocked_sha=target_sha,
                    blocked_error="installed_revision_missing_in_repo",
                    blocked_reason=msg,
                    last_error="installed_revision_missing_in_repo",
                )
                return emit(
                    "blocked",
                    available=target_sha,
                    last_error="installed_revision_missing_in_repo",
                    reason=msg,
                    attempts=0,
                )
            if installed_full == target_sha:
                if open_recovery is not None:
                    _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                    return open_recovery.status
                reset_ready(clear_block=True)
                return emit("up_to_date", attempts=0)
            if _is_ancestor(config, target_sha, installed_full, run) is True:
                if open_recovery is not None:
                    _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                    return open_recovery.status
                msg = "Installed build already includes the latest release."
                reset_ready(msg)
                return emit("up_to_date", reason=msg, attempts=0)
            if _is_ancestor(config, installed_full, target_sha, run) is not True:
                msg = "Release does not contain the installed build; leaving it untouched."
                reset_ready(msg)
                internal.update(
                    blocked_sha=target_sha,
                    blocked_error="unrelated_history",
                    blocked_reason=msg,
                    last_error="unrelated_history",
                )
                return emit(
                    "blocked",
                    available=target_sha,
                    last_error="unrelated_history",
                    reason=msg,
                    attempts=0,
                )
            try:
                changed = _diff_changed_paths(config, installed_full, target_sha, run)
            except UpdaterRetryableError as exc:
                return retry_fail(exc, target_sha, None)
            build_kind = classify_changed_paths(changed)
            if build_kind == "none":
                if open_recovery is not None:
                    _atomic_write_json(config.state_dir / STATUS_FILENAME, open_recovery.status)
                    return open_recovery.status
                msg = "No app files changed in release."
                reset_ready(msg)
                return emit("up_to_date", build_kind="none", reason=msg, attempts=0)
        else:
            # Unknown installed revision: build a complete bundle to stay consistent.
            build_kind = "complete"

        base_key = installed_full if installed_full is not None else "unknown"
        ready_app = config.state_dir / "ready" / "DeskAgent.app"
        manifest_path = config.state_dir / READY_MANIFEST_FILENAME
        defer_outcome: str | None = None
        for rebuild_attempt in range(2):
            have_ready = (
                internal.get("ready_sha") == target_sha
                and internal.get("ready_base_sha") == base_key
                and internal.get("ready_build_kind") == build_kind
                and ready_app.is_dir()
                and (ready_app / "Contents" / "MacOS" / "DeskAgent").is_file()
                and manifest_path.is_file()
            )
            if not have_ready:
                _clear_ready_cache(config.state_dir)
                emit("building", available=target_sha, build_kind=build_kind, save=False)
                try:
                    checkout_dir = _prepare_clean_checkout(config, target_sha, run)
                    ready_app = _build_and_verify(
                        config, checkout_dir, target_sha, build_kind, settings, run
                    )
                except UpdaterBlocked as exc:
                    if exc.code in _COMMIT_BLOCK_CODES:
                        internal.update(
                            blocked_sha=target_sha,
                            blocked_error=exc.code,
                            blocked_reason=exc.reason,
                        )
                    internal.update(last_error=exc.code, reason=exc.reason, next_retry_at=None)
                    return emit(
                        "blocked",
                        available=target_sha,
                        build_kind=build_kind,
                        last_error=exc.code,
                        reason=exc.reason,
                    )
                except UpdaterRetryableError as exc:
                    return retry_fail(exc, target_sha, build_kind)
                internal.update(
                    ready_sha=target_sha,
                    ready_base_sha=base_key,
                    ready_build_kind=build_kind,
                    last_error=None,
                    reason=None,
                )
                _save_state(config, internal)

            checkout_dir = config.state_dir / "checkout"
            if not (checkout_dir / "packaging" / "macos" / "dev_install.sh").is_file():
                try:
                    checkout_dir = _prepare_clean_checkout(config, target_sha, run)
                except UpdaterRetryableError as exc:
                    return retry_fail(exc, target_sha, build_kind)

            defer_outcome = None
            if _is_prompt_or_worker_running(config, run) is not None:
                defer_outcome = "deferred_busy"
            elif not manual_request:
                since = _seconds_since_last_run(config, now)
                if since is not None and since < config.cooldown_seconds:
                    defer_outcome = "deferred_cooldown"
                elif not _is_screen_unlocked(run):
                    defer_outcome = "deferred_locked"
                else:
                    idle_s = _hid_idle_seconds(run)
                    if idle_s is None or idle_s < config.hid_idle_seconds:
                        defer_outcome = "deferred_input"

            if defer_outcome is not None:
                break

            if not _verify_bundle_manifest(
                manifest_path, ready_app, target_sha=target_sha, build_kind=build_kind
            ):
                _clear_ready_cache(config.state_dir)
                internal.update(
                    ready_sha=None,
                    ready_base_sha=None,
                    ready_build_kind=None,
                )
                if rebuild_attempt == 0:
                    continue
                return retry_fail(
                    UpdaterRetryableError(
                        "cache_corrupted",
                        "Cached app bundle failed integrity verification after rebuild.",
                    ),
                    target_sha,
                    build_kind,
                )

            try:
                _verify_clean_checkout(config, checkout_dir, target_sha, run)
                _verify_app_bundle(
                    config,
                    ready_app,
                    target_sha,
                    build_kind,
                    run,
                    installed_has_local_speech=_has_local_speech(config.app_path),
                )
            except UpdaterBlocked as exc:
                reset_ready(exc.reason)
                if exc.code in _COMMIT_BLOCK_CODES:
                    internal.update(
                        blocked_sha=target_sha, blocked_error=exc.code, blocked_reason=exc.reason
                    )
                internal.update(last_error=exc.code, reason=exc.reason, next_retry_at=None)
                return emit(
                    "blocked",
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=exc.code,
                    reason=exc.reason,
                )
            except UpdaterRetryableError as exc:
                return retry_fail(exc, target_sha, build_kind)
            break

        if defer_outcome is None:
            emit("installing", available=target_sha, build_kind=build_kind, save=False)
            try:
                outcome = _install_ready_app(
                    config, checkout_dir, ready_app, target_sha, run, manual_request=manual_request
                )
            except UpdaterBlocked as exc:
                if exc.code in _COMMIT_BLOCK_CODES:
                    internal.update(
                        blocked_sha=target_sha, blocked_error=exc.code, blocked_reason=exc.reason
                    )
                internal.update(last_error=exc.code, reason=exc.reason, next_retry_at=None)
                return emit(
                    "blocked",
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=exc.code,
                    reason=exc.reason,
                )
            except UpdaterRetryableError as exc:
                return retry_fail(exc, target_sha, build_kind)
            if outcome == "installed":
                installed_now = read_bundle_revision(config.app_path) or target_sha
                done_now = config.clock()
                internal.update(
                    ready_sha=None,
                    ready_base_sha=None,
                    ready_build_kind=None,
                    blocked_sha=None,
                    blocked_error=None,
                    blocked_reason=None,
                    install_requested_sha=None,
                    recovery_attempts=0,
                    recovery_next_retry_at=None,
                    recovery_hold_kind=None,
                    recovery_unknown_attempts=0,
                    recovery_error_attempts=0,
                    recovery_tried_backups=[],
                    attempts=0,
                    next_retry_at=None,
                    last_error=None,
                    reason=None,
                    last_installed_at=_iso_utc(done_now),
                )
                return emit("up_to_date", installed_rev=installed_now, attempts=0, ts=done_now)
            defer_outcome = outcome

        err_code = (
            "prompt_running" if (manual_request and defer_outcome == "deferred_busy") else None
        )
        internal.update(last_error=err_code, reason=reason_map[defer_outcome])
        return emit(
            "ready",
            available=target_sha,
            build_kind=build_kind,
            last_error=err_code,
            reason=reason_map[defer_outcome],
        )
    finally:
        os.close(lock_fd)


def _default_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "DeskAgent"


def _default_app_path() -> Path:
    return Path.home() / "Applications" / "DeskAgent.app"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe DeskAgent macOS release updater.")
    parser.add_argument("action", nargs="?", default="once", choices=("once", "status"))
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--app-path", type=Path, default=None)
    parser.add_argument("--support-dir", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    support_dir = (args.support_dir or _default_support_dir()).expanduser()
    state_dir = (args.state_dir or (support_dir / "updater")).expanduser()
    app_path = (args.app_path or _default_app_path()).expanduser()

    if args.action == "status":
        status = _read_json_dict(state_dir / STATUS_FILENAME)
        if status is None:
            print(json.dumps({"installed": False}, sort_keys=True))
            return 1
        print(json.dumps(status, sort_keys=True))
        return 0

    config = UpdaterConfig(
        state_dir=state_dir,
        app_path=app_path,
        support_dir=support_dir,
    )
    result = run_update(config)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
