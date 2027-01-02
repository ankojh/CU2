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
import dataclasses
import errno
import fcntl
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

REPO_URL = "https://github.com/ankojh/CU2.git"
RELEASE_BRANCH = "release"
STATUS_VERSION = 1

DEFAULT_COOLDOWN_SECONDS = 300.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (900.0, 3600.0)

MAX_JSON_BYTES = 65536
LOCAL_SPEECH_MARKER = b"ParakeetTranscriber"
DEV_HARNESS_MARKER = b"DESKAGENT_DEV_HARNESS_BUILD"

FETCH_TIMEOUT_SECONDS = 120.0
BUILD_TIMEOUT_SECONDS = 1800.0
INSTALL_TIMEOUT_SECONDS = 180.0
CMD_TIMEOUT_SECONDS = 15.0

STATUS_FILENAME = "status.json"
STATE_FILENAME = "state.json"
SETTINGS_FILENAME = "settings.json"
LOCK_FILENAME = "updater.lock"
INSTALL_NOW_FILENAME = "install-now"

HEX_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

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
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _remove_tree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    shutil.rmtree(path, ignore_errors=True)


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


def read_bundle_revision(app_path: Path) -> str | None:
    """Return validated lowercase hex ``DeskAgentSourceRevision`` or ``None``."""
    plist_path = app_path / "Contents" / "Info.plist"
    raw = _read_regular_bytes(plist_path, max_bytes=256 * 1024)
    if raw is None:
        return None
    try:
        info = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ValueError, TypeError):
        return None
    if not isinstance(info, dict):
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
    env.setdefault("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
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
            raise UpdaterRetryableError("fetch_failed", _brief_error(cloned, "Could not clone release branch."))
    else:
        _check_not_symlink(repo_dir)
        remote = run(_git_cmd(repo_dir, "remote", "get-url", "origin"), None, env, CMD_TIMEOUT_SECONDS)
        if remote.returncode != 0 or remote.stdout.strip() != config.repo_url:
            raise UpdaterBlocked("unexpected_remote_url", "Updater clone origin does not match the official repository.")
        fetched = run(
            _git_cmd(
                repo_dir,
                "fetch",
                "--prune",
                "origin",
                f"+refs/heads/{RELEASE_BRANCH}:refs/remotes/origin/{RELEASE_BRANCH}",
            ),
            None,
            env,
            FETCH_TIMEOUT_SECONDS,
        )
        if fetched.returncode != 0:
            raise UpdaterRetryableError("fetch_failed", _brief_error(fetched, "Could not fetch release branch."))
    resolved = run(
        _git_cmd(repo_dir, "rev-parse", "--verify", f"refs/remotes/origin/{RELEASE_BRANCH}^{{commit}}"),
        None,
        env,
        CMD_TIMEOUT_SECONDS,
    )
    sha = resolved.stdout.strip().lower()
    if resolved.returncode != 0 or not FULL_SHA_RE.match(sha):
        raise UpdaterRetryableError("fetch_failed", "Could not resolve origin/release commit SHA.")
    return sha


def _brief_error(res: CommandResult, fallback: str) -> str:
    text = (res.stderr or res.stdout or "").strip()
    if not text:
        return fallback
    last_line = text.splitlines()[-1].strip()
    return last_line[:160] if last_line else fallback


def _resolve_commit_in_repo(config: UpdaterConfig, rev: str, run: CommandRunner) -> str | None:
    repo_dir = config.state_dir / "repo"
    res = run(_git_cmd(repo_dir, "rev-parse", "--verify", f"{rev}^{{commit}}"), None, _git_env(config), CMD_TIMEOUT_SECONDS)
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


def _diff_changed_paths(config: UpdaterConfig, base_sha: str, target_sha: str, run: CommandRunner) -> list[str]:
    repo_dir = config.state_dir / "repo"
    res = run(
        _git_cmd(repo_dir, "diff", "--name-only", base_sha, target_sha),
        None,
        _git_env(config),
        CMD_TIMEOUT_SECONDS,
    )
    if res.returncode != 0:
        raise UpdaterRetryableError("diff_failed", _brief_error(res, "Could not compare installed and release commits."))
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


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
        co = run(_git_cmd(checkout_dir, "checkout", "--detach", "--force", target_sha), None, env, FETCH_TIMEOUT_SECONDS)
        if co.returncode == 0:
            clean = run(_git_cmd(checkout_dir, "clean", "-fdx"), None, env, CMD_TIMEOUT_SECONDS)
            head = run(_git_cmd(checkout_dir, "rev-parse", "HEAD"), None, env, CMD_TIMEOUT_SECONDS)
            dirty = run(_git_cmd(checkout_dir, "status", "--porcelain"), None, env, CMD_TIMEOUT_SECONDS)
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
        raise UpdaterRetryableError("checkout_failed", _brief_error(add, "Could not prepare clean checkout."))
    head = run(_git_cmd(checkout_dir, "rev-parse", "HEAD"), None, env, CMD_TIMEOUT_SECONDS)
    if head.returncode != 0 or head.stdout.strip().lower() != target_sha:
        raise UpdaterRetryableError("checkout_failed", "Checkout HEAD does not match release commit.")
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

    executable = built_app / "Contents" / "MacOS" / "DeskAgent"
    if not built_app.is_dir() or not executable.is_file() or not os.access(executable, os.X_OK):
        _remove_tree(build_dir)
        raise UpdaterRetryableError("build_missing_app", "Build completed without a runnable DeskAgent.app.")

    if _has_dev_harness_marker(built_app):
        _remove_tree(build_dir)
        raise UpdaterBlocked("dev_harness_build", "Refusing a dev-harness build.")

    built_rev = read_bundle_revision(built_app)
    if built_rev is None:
        _remove_tree(build_dir)
        raise UpdaterBlocked(
            "missing_source_revision",
            "Built app is missing DeskAgentSourceRevision in Info.plist.",
        )
    if not target_sha.startswith(built_rev):
        _remove_tree(build_dir)
        raise UpdaterBlocked(
            "source_revision_mismatch",
            f"Built revision {built_rev[:12]} does not match release {target_sha[:12]}.",
        )

    if installed_has_local_speech and not _has_local_speech(built_app):
        _remove_tree(build_dir)
        raise UpdaterBlocked(
            "local_speech_lost",
            "Built app lost LocalSpeech; Xcode is required to build updates.",
        )

    if build_kind == "complete":
        res_dir = built_app / "Contents" / "Resources"
        if not (
            _is_valid_python_root(res_dir / "python")
            and (res_dir / "browser").is_dir()
            and (res_dir / "site-packages").is_dir()
        ):
            _remove_tree(build_dir)
            raise UpdaterBlocked("incomplete_bundle", "Complete bundle is missing Python, site-packages, or browser resources.")
    else:
        verify = run(["codesign", "--verify", "--deep", "--strict", str(built_app)], None, _base_env(), CMD_TIMEOUT_SECONDS)
        if verify.returncode != 0:
            _remove_tree(build_dir)
            raise UpdaterRetryableError("signature_invalid", "Built app failed codesign verification.")
        req = run(["codesign", "-d", "-r-", str(built_app)], None, _base_env(), CMD_TIMEOUT_SECONDS)
        if req.returncode != 0:
            _remove_tree(build_dir)
            raise UpdaterRetryableError("signature_invalid", "Could not inspect designated requirement of built app.")
        if "cdhash" in (req.stdout + "\n" + req.stderr).lower():
            _remove_tree(build_dir)
            raise UpdaterBlocked("signature_cdhash", "Built app has a cdhash-based requirement; refusing to preserve permissions.")

    _remove_tree(ready_dir)
    _ensure_owner_dir(ready_dir)
    shutil.move(str(built_app), str(ready_app))
    _remove_tree(build_dir)
    return ready_app


def _is_prompt_or_worker_running(config: UpdaterConfig, run: CommandRunner) -> str | None:
    env = _base_env()
    app_exec = str(config.app_path / "Contents" / "MacOS" / "DeskAgent")
    run_dir = config.support_dir / "run"
    if run_dir.is_dir() and not run_dir.is_symlink():
        for entry in sorted(run_dir.glob("prompt-state-*.json")):
            name = entry.name
            pid_str = name.removeprefix("prompt-state-").removesuffix(".json")
            pid_part = pid_str.split("-", 1)[0]
            if not pid_part.isdigit():
                continue
            pid = int(pid_part)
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
    try:
        parsed = plistlib.loads(res.stdout.encode("utf-8"))
    except (plistlib.InvalidFileException, ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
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


def _consume_install_request(state_dir: Path) -> bool:
    req_path = state_dir / INSTALL_NOW_FILENAME
    try:
        st = os.lstat(req_path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        try:
            req_path.unlink()
        except OSError:
            pass
        return False
    try:
        req_path.unlink()
    except FileNotFoundError:
        return False
    return True


def _install_ready_app(
    config: UpdaterConfig,
    checkout_dir: Path,
    ready_app: Path,
    run: CommandRunner,
    *,
    manual_request: bool,
) -> Literal["installed", "deferred_busy", "deferred_cooldown", "deferred_locked"]:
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

    stage_dir = config.state_dir / "stage"
    backup_dir = config.support_dir / "install-backups"
    install_script = checkout_dir / "packaging" / "macos" / "dev_install.sh"
    if not install_script.is_file():
        raise UpdaterBlocked("missing_install_script", "Missing packaging/macos/dev_install.sh.")

    env = _base_env()
    env["DESKAGENT_APP_DEST"] = str(config.app_path)
    env["DESKAGENT_BUILD_APP"] = str(ready_app)
    env["DESKAGENT_SUPPORT_DIR"] = str(config.support_dir)
    env["DESKAGENT_STAGE_DIR"] = str(stage_dir)
    env["DESKAGENT_BACKUP_DIR"] = str(backup_dir)
    env["DESKAGENT_DEV_SIGN"] = "identity"

    res = run(["bash", str(install_script)], checkout_dir, env, INSTALL_TIMEOUT_SECONDS)
    _remove_tree(stage_dir)
    if res.returncode == 0:
        _remove_tree(config.state_dir / "ready")
        return "installed"

    combined = (res.stderr + "\n" + res.stdout).lower()
    if any(marker in combined for marker in _BUSY_INSTALL_MARKERS):
        return "deferred_busy"

    _remove_tree(config.state_dir / "ready")
    raise UpdaterRetryableError("install_failed", _brief_error(res, "dev_install.sh failed; backup retained."))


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
    internal["ready_sha"] = None
    internal["ready_build_kind"] = None
    internal["last_error"] = code
    internal["reason"] = reason
    if attempts >= config.max_attempts:
        internal["blocked_sha"] = target_sha
        internal["last_error"] = "retry_limit_reached"
        internal["next_retry_at"] = None
        _save_state(config, internal)
        return _write_status(
            config,
            state="blocked",
            installed=installed,
            available=target_sha,
            build_kind=build_kind,
            last_error="retry_limit_reached",
            reason=f"Stopped after {attempts} attempts ({code}): {reason}",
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
    manual_request = _consume_install_request(config.state_dir)
    settings = _load_settings(config.state_dir)
    internal: dict[str, Any] = _read_json_dict(config.state_dir / STATE_FILENAME) or {}
    installed = read_bundle_revision(config.app_path)

    # Recover cleanly from any interrupted previous run (SIGKILL / crash).
    _remove_tree(config.state_dir / "build")
    _remove_tree(config.state_dir / "stage")

    try:
        try:
            target_sha = _ensure_clone_and_fetch(config, run)
        except UpdaterBlocked as exc:
            internal["last_error"] = exc.code
            internal["reason"] = exc.reason
            internal["last_checked_at"] = checked_at
            _save_state(config, internal)
            return _write_status(
                config,
                state="blocked",
                installed=installed,
                available=internal.get("target_sha"),
                build_kind=None,
                last_error=exc.code,
                reason=exc.reason,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
        except UpdaterRetryableError as exc:
            internal["last_error"] = exc.code
            internal["reason"] = exc.reason
            internal["last_checked_at"] = checked_at
            _save_state(config, internal)
            return _write_status(
                config,
                state="failed",
                installed=installed,
                available=internal.get("target_sha"),
                build_kind=None,
                last_error=exc.code,
                reason=exc.reason,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )

        if internal.get("target_sha") != target_sha:
            if internal.get("ready_sha") != target_sha:
                _remove_tree(config.state_dir / "ready")
            internal["target_sha"] = target_sha
            internal["attempts"] = 0
            internal["next_retry_at"] = None
            internal["blocked_sha"] = None
            internal["last_error"] = None
            internal["reason"] = None
            internal["ready_sha"] = None
            internal["ready_build_kind"] = None
        internal["last_checked_at"] = checked_at

        build_kind: BuildKind
        if installed is not None:
            installed_full = _resolve_commit_in_repo(config, installed, run)
            if installed_full is None:
                internal["blocked_sha"] = target_sha
                internal["last_error"] = "installed_revision_missing_in_repo"
                internal["reason"] = "Installed build is not in release history; leaving it untouched."
                _remove_tree(config.state_dir / "ready")
                internal["ready_sha"] = None
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="blocked",
                    installed=installed,
                    available=target_sha,
                    build_kind=None,
                    last_error="installed_revision_missing_in_repo",
                    reason=str(internal["reason"]),
                    attempts=0,
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            if installed_full == target_sha:
                _remove_tree(config.state_dir / "ready")
                internal["ready_sha"] = None
                internal["ready_build_kind"] = None
                internal["blocked_sha"] = None
                internal["last_error"] = None
                internal["reason"] = None
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="up_to_date",
                    installed=installed,
                    available=None,
                    build_kind=None,
                    last_error=None,
                    reason=None,
                    attempts=0,
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            release_older = _is_ancestor(config, target_sha, installed_full, run)
            if release_older is True:
                _remove_tree(config.state_dir / "ready")
                internal["ready_sha"] = None
                internal["ready_build_kind"] = None
                internal["last_error"] = None
                internal["reason"] = "Installed build already includes the latest release."
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="up_to_date",
                    installed=installed,
                    available=None,
                    build_kind=None,
                    last_error=None,
                    reason=str(internal["reason"]),
                    attempts=0,
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            release_newer = _is_ancestor(config, installed_full, target_sha, run)
            if release_newer is not True:
                _remove_tree(config.state_dir / "ready")
                internal["ready_sha"] = None
                internal["blocked_sha"] = target_sha
                internal["last_error"] = "unrelated_history"
                internal["reason"] = "Release does not contain the installed build; leaving it untouched."
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="blocked",
                    installed=installed,
                    available=target_sha,
                    build_kind=None,
                    last_error="unrelated_history",
                    reason=str(internal["reason"]),
                    attempts=0,
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            try:
                changed = _diff_changed_paths(config, installed_full, target_sha, run)
            except UpdaterRetryableError as exc:
                return _record_retryable_failure(
                    config,
                    internal,
                    installed=installed,
                    target_sha=target_sha,
                    build_kind=None,
                    code=exc.code,
                    reason=exc.reason,
                    now=now,
                    checked_at=checked_at,
                )
            build_kind = classify_changed_paths(changed)
            if build_kind == "none":
                _remove_tree(config.state_dir / "ready")
                internal["ready_sha"] = None
                internal["ready_build_kind"] = None
                internal["last_error"] = None
                internal["reason"] = "No app files changed in release."
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="up_to_date",
                    installed=installed,
                    available=None,
                    build_kind="none",
                    last_error=None,
                    reason=str(internal["reason"]),
                    attempts=0,
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
        else:
            # Installed revision is unknown: rebuild a complete bundle so Python
            # and resources stay consistent with the native executable.
            build_kind = "complete"

        ready_app = config.state_dir / "ready" / "DeskAgent.app"
        have_ready = (
            internal.get("ready_sha") == target_sha
            and ready_app.is_dir()
            and (ready_app / "Contents" / "MacOS" / "DeskAgent").is_file()
        )
        if not have_ready:
            if internal.get("blocked_sha") == target_sha and internal.get("last_error") in _COMMIT_BLOCK_CODES:
                return _write_status(
                    config,
                    state="blocked",
                    installed=installed,
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=str(internal.get("last_error")),
                    reason=internal.get("reason"),
                    attempts=int(internal.get("attempts") or 0),
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            next_retry_at = internal.get("next_retry_at")
            if isinstance(next_retry_at, (int, float)) and now < float(next_retry_at):
                return _write_status(
                    config,
                    state="failed",
                    installed=installed,
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=internal.get("last_error"),
                    reason=internal.get("reason"),
                    attempts=int(internal.get("attempts") or 0),
                    next_retry_at=float(next_retry_at),
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            _write_status(
                config,
                state="building",
                installed=installed,
                available=target_sha,
                build_kind=build_kind,
                last_error=None,
                reason=None,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
            try:
                checkout_dir = _prepare_clean_checkout(config, target_sha, run)
                ready_app = _build_and_verify(config, checkout_dir, target_sha, build_kind, settings, run)
            except UpdaterBlocked as exc:
                if exc.code in _COMMIT_BLOCK_CODES:
                    internal["blocked_sha"] = target_sha
                internal["last_error"] = exc.code
                internal["reason"] = exc.reason
                internal["next_retry_at"] = None
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="blocked",
                    installed=installed,
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=exc.code,
                    reason=exc.reason,
                    attempts=int(internal.get("attempts") or 0),
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            except UpdaterRetryableError as exc:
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
            internal["ready_sha"] = target_sha
            internal["ready_build_kind"] = build_kind
            internal["last_error"] = None
            internal["reason"] = None
            _save_state(config, internal)

        checkout_dir = config.state_dir / "checkout"
        if not (checkout_dir / "packaging" / "macos" / "dev_install.sh").is_file():
            try:
                checkout_dir = _prepare_clean_checkout(config, target_sha, run)
            except UpdaterRetryableError as exc:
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

        # Decide whether to install right now or leave the verified build ready.
        busy_reason = _is_prompt_or_worker_running(config, run)
        if busy_reason is not None:
            internal["last_error"] = busy_reason if manual_request else None
            internal["reason"] = "Waiting for the current task to finish."
            _save_state(config, internal)
            return _write_status(
                config,
                state="ready",
                installed=installed,
                available=target_sha,
                build_kind=build_kind,
                last_error=internal["last_error"],
                reason=str(internal["reason"]),
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )

        if not manual_request:
            since = _seconds_since_last_run(config, now)
            if since is not None and since < config.cooldown_seconds:
                internal["last_error"] = None
                internal["reason"] = "Waiting 5 minutes after the last task."
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="ready",
                    installed=installed,
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=None,
                    reason=str(internal["reason"]),
                    attempts=int(internal.get("attempts") or 0),
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )
            if not _is_screen_unlocked(run):
                internal["last_error"] = None
                internal["reason"] = "Waiting for the screen to unlock."
                _save_state(config, internal)
                return _write_status(
                    config,
                    state="ready",
                    installed=installed,
                    available=target_sha,
                    build_kind=build_kind,
                    last_error=None,
                    reason=str(internal["reason"]),
                    attempts=int(internal.get("attempts") or 0),
                    next_retry_at=None,
                    last_checked_at=checked_at,
                    last_installed_at=internal.get("last_installed_at"),
                    now=now,
                )

        _write_status(
            config,
            state="installing",
            installed=installed,
            available=target_sha,
            build_kind=build_kind,
            last_error=None,
            reason=None,
            attempts=int(internal.get("attempts") or 0),
            next_retry_at=None,
            last_checked_at=checked_at,
            last_installed_at=internal.get("last_installed_at"),
            now=now,
        )
        try:
            outcome = _install_ready_app(
                config,
                checkout_dir,
                ready_app,
                run,
                manual_request=manual_request,
            )
        except UpdaterBlocked as exc:
            internal["last_error"] = exc.code
            internal["reason"] = exc.reason
            _save_state(config, internal)
            return _write_status(
                config,
                state="blocked",
                installed=installed,
                available=target_sha,
                build_kind=build_kind,
                last_error=exc.code,
                reason=exc.reason,
                attempts=int(internal.get("attempts") or 0),
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal.get("last_installed_at"),
                now=now,
            )
        except UpdaterRetryableError as exc:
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

        if outcome == "installed":
            installed_now = read_bundle_revision(config.app_path) or target_sha
            internal["ready_sha"] = None
            internal["ready_build_kind"] = None
            internal["blocked_sha"] = None
            internal["attempts"] = 0
            internal["next_retry_at"] = None
            internal["last_error"] = None
            internal["reason"] = None
            internal["last_installed_at"] = _iso_utc(config.clock())
            _save_state(config, internal)
            return _write_status(
                config,
                state="up_to_date",
                installed=installed_now,
                available=None,
                build_kind=None,
                last_error=None,
                reason=None,
                attempts=0,
                next_retry_at=None,
                last_checked_at=checked_at,
                last_installed_at=internal["last_installed_at"],
                now=config.clock(),
            )

        reason_map = {
            "deferred_busy": "Waiting for the current task to finish.",
            "deferred_cooldown": "Waiting 5 minutes after the last task.",
            "deferred_locked": "Waiting for the screen to unlock.",
        }
        internal["last_error"] = "prompt_running" if (manual_request and outcome == "deferred_busy") else None
        internal["reason"] = reason_map[outcome]
        _save_state(config, internal)
        return _write_status(
            config,
            state="ready",
            installed=installed,
            available=target_sha,
            build_kind=build_kind,
            last_error=internal["last_error"],
            reason=str(internal["reason"]),
            attempts=int(internal.get("attempts") or 0),
            next_retry_at=None,
            last_checked_at=checked_at,
            last_installed_at=internal.get("last_installed_at"),
            now=config.clock(),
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
