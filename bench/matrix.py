"""Frozen release matrix, build freeze and host environment metadata.

Local absolute paths, credentials, raw images and customer data are never
recorded.  Missing environment measurements (for example network RTT on an
offline host) stay ``None`` with an explicit evidence note.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import locale
import os
import platform
import random
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from .cases import MANIFEST_DIR, REPO_ROOT, Case, load_manifest, verify_split_manifest

__all__ = [
    "BUILD_METADATA_FORMAT",
    "BUNDLED_BUILD_METADATA_PATH",
    "RELEASE_MANIFEST_PATH",
    "attempt_plan",
    "collect_build_freeze",
    "collect_environment",
    "load_release_manifest",
    "stage_build_bundle",
    "validate_live_build_provenance",
    "verify_frozen_pins",
]

RELEASE_MANIFEST_PATH = MANIFEST_DIR / "release.json"
BUNDLED_BUILD_METADATA_PATH = Path("bench/build_metadata.json")
BUILD_METADATA_FORMAT = "deskagent.build.freeze.v1"


def load_release_manifest(path: str | Path | None = None) -> dict[str, Any]:
    manifest_path = Path(path) if path is not None else RELEASE_MANIFEST_PATH
    raw = cast(Any, json.loads(manifest_path.read_text(encoding="utf-8")))
    if not isinstance(raw, dict):
        raise ValueError("release manifest must be a JSON object")
    if raw.get("v") != 1 or raw.get("format") != "deskagent.release.matrix.v1":
        raise ValueError("release manifest has an unsupported version/format")
    if raw.get("frozen") is not True:
        raise ValueError("release manifest must be frozen")
    matrix = raw.get("matrix")
    if not isinstance(matrix, dict):
        raise ValueError("release manifest missing matrix")
    if matrix.get("task_count") != 30 or matrix.get("attempts_per_platform") != 180:
        raise ValueError("release matrix must declare 30 cases x 3 seeds x 2 configurations = 180")
    if matrix.get("platforms") != ["linux", "macos"]:
        raise ValueError("release matrix must include linux and macos")
    return raw


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_info(root: Path) -> dict[str, Any]:
    empty = {
        "commit": None,
        "short_commit": None,
        "dirty": None,
        "clean": False,
        "worktree_status_sha256": None,
    }

    def _run(args: list[str]) -> str | None:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    top = _run(["rev-parse", "--show-toplevel"])
    if top is None:
        return empty
    try:
        if Path(top).resolve() != root.resolve():
            return empty
    except OSError:
        return empty
    commit = _run(["rev-parse", "HEAD"])
    short = _run(["rev-parse", "--short", "HEAD"])
    # Generated reports are release outputs, not source changes: exclude them
    # so writing reports never dirties the subsequent code-freeze identity.
    status = _run(["status", "--porcelain", "--", ".", ":(exclude)reports"])
    dirty = bool(status) if status is not None else None
    return {
        "commit": commit,
        "short_commit": short,
        "dirty": dirty,
        "clean": dirty is False,
        "worktree_status_sha256": (hashlib.sha256(status.encode()).hexdigest() if status else None),
    }


def verify_frozen_pins(manifest: Mapping[str, Any], root: Path | None = None) -> list[str]:
    target_root = REPO_ROOT if root is None else Path(root)
    errors: list[str] = []
    pins = manifest.get("pins")
    sha_pins = pins.get("sha256") if isinstance(pins, Mapping) else None
    if not isinstance(sha_pins, Mapping) or not sha_pins:
        return ["release manifest has no frozen sha256 pins"]
    for relative, expected in sorted(sha_pins.items()):
        path = target_root / str(relative)
        if not path.is_file():
            errors.append(f"missing frozen input: {relative}")
            continue
        actual = _sha256_file(path)
        if actual != expected:
            errors.append(f"frozen input digest differs: {relative}")
    split_problems = verify_split_manifest()
    errors.extend(f"split manifest: {problem}" for problem in split_problems)
    return errors


def _load_bundled_build_metadata(root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    path = root / BUNDLED_BUILD_METADATA_PATH
    if not path.is_file():
        return None, ["bundled_build_metadata_missing"]
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, ["bundled_build_metadata_invalid"]
    if (
        not isinstance(raw, Mapping)
        or raw.get("v") != 1
        or raw.get("format") != BUILD_METADATA_FORMAT
    ):
        return None, ["bundled_build_metadata_invalid"]
    metadata = dict(raw)
    errors: list[str] = []
    git = metadata.get("git")
    if not isinstance(git, Mapping):
        errors.append("bundled_build_metadata_invalid")
        return metadata, errors
    commit = git.get("commit")
    short = git.get("short_commit")
    if not isinstance(commit, str) or not commit or not isinstance(short, str) or not short:
        errors.append("bundled_build_metadata_invalid")
    build_id = metadata.get("build_id")
    if (
        not isinstance(build_id, str)
        or not build_id
        or build_id.endswith("-dirty")
        or build_id == "unknown"
        or (isinstance(short, str) and build_id != short)
    ):
        errors.append("bundled_build_metadata_identity_mismatch")
    if git.get("dirty") is not False or git.get("clean") is not True:
        errors.append("bundled_build_metadata_dirty")
    return metadata, errors


def collect_build_freeze(
    manifest: Mapping[str, Any] | None = None,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    target_root = REPO_ROOT if root is None else Path(root)
    frozen = manifest if manifest is not None else load_release_manifest()
    build = frozen.get("build", {})
    build_map = build if isinstance(build, Mapping) else {}
    pins = frozen.get("pins", {})
    sha_pins = pins.get("sha256", {}) if isinstance(pins, Mapping) else {}
    actual_pins: dict[str, str] = {}
    if isinstance(sha_pins, Mapping):
        for relative in sorted(sha_pins):
            path = target_root / str(relative)
            if path.is_file():
                actual_pins[str(relative)] = _sha256_file(path)
    pin_errors = verify_frozen_pins(frozen, root=target_root)
    provenance_errors: list[str] = []
    git_info = _git_info(target_root)
    if git_info.get("commit"):
        commit = git_info.get("short_commit") or "unknown"
        dirty = git_info.get("dirty")
        build_id = f"{commit}-dirty" if dirty else str(commit)
        if dirty is not False:
            provenance_errors.append("source_tree_dirty")
    else:
        metadata, metadata_errors = _load_bundled_build_metadata(target_root)
        provenance_errors.extend(metadata_errors)
        if metadata is not None:
            meta_git_raw = metadata.get("git")
            meta_git = dict(meta_git_raw) if isinstance(meta_git_raw, Mapping) else {}
            git_info = {
                "commit": meta_git.get("commit"),
                "short_commit": meta_git.get("short_commit"),
                "dirty": meta_git.get("dirty"),
                "clean": meta_git.get("clean") is True,
                "worktree_status_sha256": meta_git.get("worktree_status_sha256"),
            }
            build_id = str(metadata.get("build_id") or "unknown")
            metadata_pins = metadata.get("pins_sha256")
            expected_pins = (
                {str(key): str(value) for key, value in sha_pins.items()}
                if isinstance(sha_pins, Mapping)
                else {}
            )
            if not isinstance(metadata_pins, Mapping) or dict(metadata_pins) != expected_pins:
                provenance_errors.append("bundled_build_metadata_pin_mismatch")
                pin_errors.append("bundled build metadata pins differ from frozen manifest")
            manifest_path = target_root / "bench" / "manifests" / "release.json"
            if manifest_path.is_file():
                expected_manifest_sha = _sha256_file(manifest_path)
                if metadata.get("manifest_sha256") != expected_manifest_sha:
                    provenance_errors.append("bundled_build_metadata_manifest_mismatch")
                    pin_errors.append("bundled build metadata manifest digest differs")
        else:
            build_id = "unknown"
    return {
        "build_id": build_id,
        "git": git_info,
        "model_id": build_map.get("model_id"),
        "api_base_url": build_map.get("api_base_url"),
        "api_effort": build_map.get("api_effort"),
        "max_tokens": build_map.get("max_tokens"),
        "pricing_date": build_map.get("pricing_date"),
        "pricing_rate_rev": build_map.get("pricing_rate_rev"),
        "lockfile_sha256": actual_pins.get("uv.lock"),
        "prompt_sha256": actual_pins.get("prompts/v1.txt"),
        "fixture_checksums": {
            key: value for key, value in actual_pins.items() if key.startswith("bench/manifests/")
        },
        "policy_digests": {
            key: value for key, value in actual_pins.items() if key.startswith("profiles/")
        },
        "approved_skill_digests": {
            key: value for key, value in actual_pins.items() if key.startswith("skills/builtin/")
        },
        "frozen_pin_errors": pin_errors,
        "build_provenance_errors": sorted(set(provenance_errors)),
    }


def validate_live_build_provenance(
    manifest: Mapping[str, Any] | None = None,
    *,
    root: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Validate pins and clean staged/git build identity before any live spend."""
    build = collect_build_freeze(manifest, root=root)
    errors: list[str] = []
    errors.extend(str(item) for item in build.get("frozen_pin_errors", ()))
    errors.extend(str(item) for item in build.get("build_provenance_errors", ()))
    if not build.get("build_id") or str(build.get("build_id")) in ("unknown", "unknown-dirty"):
        errors.append("missing_build_id")
    return build, list(dict.fromkeys(errors))


def stage_build_bundle(
    manifest: Mapping[str, Any] | None = None,
    *,
    source_root: Path | None = None,
    destination_root: Path,
) -> dict[str, Any]:
    """Stage all manifest-pinned inputs and clean source identity for a bundle."""
    source = REPO_ROOT if source_root is None else Path(source_root)
    frozen = (
        manifest
        if manifest is not None
        else load_release_manifest(source / "bench" / "manifests" / "release.json")
    )
    git_info = _git_info(source)
    if not git_info.get("commit") or git_info.get("dirty") is not False:
        raise ValueError("source tree must be a clean git checkout to stage a release bundle")
    pin_errors = verify_frozen_pins(frozen, root=source)
    if pin_errors:
        raise ValueError("; ".join(pin_errors))
    pins = frozen.get("pins", {})
    sha_pins = pins.get("sha256", {}) if isinstance(pins, Mapping) else {}
    if not isinstance(sha_pins, Mapping) or not sha_pins:
        raise ValueError("release manifest has no frozen sha256 pins")
    destination = Path(destination_root)
    destination.mkdir(parents=True, exist_ok=True)
    actual_pins: dict[str, str] = {}
    for relative, expected in sorted(sha_pins.items()):
        source_path = source / str(relative)
        if not source_path.is_file():
            raise ValueError(f"missing frozen input: {relative}")
        digest = _sha256_file(source_path)
        if digest != str(expected):
            raise ValueError(f"frozen input digest differs: {relative}")
        target = destination / str(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target)
        actual_pins[str(relative)] = digest
    manifest_source = source / "bench" / "manifests" / "release.json"
    manifest_target = destination / "bench" / "manifests" / "release.json"
    manifest_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(manifest_source, manifest_target)
    metadata: dict[str, Any] = {
        "v": 1,
        "format": BUILD_METADATA_FORMAT,
        "build_id": str(git_info["short_commit"]),
        "git": git_info,
        "manifest_sha256": _sha256_file(manifest_source),
        "pins_sha256": actual_pins,
    }
    metadata_path = destination / BUNDLED_BUILD_METADATA_PATH
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return metadata


def _cpu_model() -> str:
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return platform.processor() or "unknown"
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "model name" and value.strip():
            return value.strip()[:128]
    if platform.machine().startswith("arm") or platform.machine() == "aarch64":
        return f"Apple silicon ({platform.machine()})"
    return platform.processor() or platform.machine() or "unknown"


def _browser_metadata() -> dict[str, Any]:
    try:
        version = importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        version = None
    revision: str | None = None
    try:
        from deskagent.drivers.browser.session import load_site_profile  # noqa: F401
        from deskagent.operator.status import PINNED_CHROMIUM_REVISION

        revision = PINNED_CHROMIUM_REVISION
    except Exception:
        revision = None
    return {
        "playwright": version,
        "chromium_revision": revision,
        "evidence": "package metadata and pinned profile; actual launch evidence is recorded separately",
    }


def _cua_metadata() -> dict[str, Any]:
    try:
        from deskagent.drivers.desktop import PINNED_CUA_DRIVER_VERSION, load_desktop_profile

        profile = load_desktop_profile()
        return {
            "driver": profile.manifest.name,
            "version": PINNED_CUA_DRIVER_VERSION,
            "release_tag": profile.manifest.release_tag,
            "executable_sha256": profile.manifest.executable_sha256,
            "evidence": "reviewed desktop profile pin; binary identity is re-verified by desktop tests",
        }
    except Exception:
        return {"driver": None, "version": None, "evidence": "desktop profile unavailable"}


def collect_environment(
    *,
    platform_name: str | None = None,
    offline: bool = True,
) -> dict[str, Any]:
    system = platform.system()
    machine = platform.machine()
    target = platform_name or ("macos" if system == "Darwin" else "linux")
    try:
        loc = locale.getlocale()
        locale_name = "-".join(part for part in loc if part) or os.environ.get("LANG") or "C"
    except Exception:
        locale_name = os.environ.get("LANG") or "C"
    display_scale: float | None = None
    display_note = "not measured on this host"
    if system == "Linux" and os.environ.get("DISPLAY"):
        try:
            result = subprocess.run(
                ["xrdb", "-query"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            for line in result.stdout.splitlines():
                if "Xft.dpi" in line:
                    dpi = float(line.split(":", 1)[1].strip())
                    display_scale = dpi / 96.0
                    display_note = "measured from Xft.dpi"
                    break
        except Exception:
            pass
    return {
        "platform": target,
        "os": system,
        "os_version": platform.release(),
        "os_platform": platform.platform(),
        "machine": machine,
        "hardware": _cpu_model(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "locale": locale_name,
        "display_scale": display_scale,
        "display_scale_evidence": display_note,
        "network_region": os.environ.get("DESKAGENT_NETWORK_REGION")
        or "unknown (not recorded offline)",
        "aggregate_rtt_ms": None,
        "aggregate_rtt_evidence": "not measured (offline harness performs no external network calls)",
        "browser": _browser_metadata(),
        "cua": _cua_metadata(),
        "offline": bool(offline),
        "secrets_recorded": False,
        "raw_images_recorded": False,
        "local_paths_recorded": False,
    }


def attempt_plan(
    manifest: Mapping[str, Any] | None = None,
    *,
    platform_name: str = "linux",
    extra_seed_offset: int = 0,
) -> list[dict[str, Any]]:
    """Return the ordered 180-attempt plan with randomized config order per seed."""
    frozen = manifest if manifest is not None else load_release_manifest()
    matrix = frozen.get("matrix")
    if not isinstance(matrix, Mapping):
        raise ValueError("release manifest matrix missing")
    seeds = matrix.get("seeds")
    configurations = matrix.get("configurations")
    if not isinstance(seeds, list) or len(seeds) != 3:
        raise ValueError("release matrix requires exactly three seeds")
    if configurations != ["skills_disabled", "skills_enabled"]:
        raise ValueError("release matrix configurations are fixed")
    cases: list[Case] = load_manifest("eval")
    if len(cases) != 30:
        raise ValueError("release matrix requires 30 frozen eval cases")
    bootstrap_seed = int(matrix.get("bootstrap_seed", 20261222))
    plan: list[dict[str, Any]] = []
    for seed_value in seeds:
        if type(seed_value) is not int:
            raise ValueError("seed must be an integer")
        seed = seed_value + extra_seed_offset
        configs = list(configurations)
        for case_index, case in enumerate(cases):
            rng = random.Random(f"{bootstrap_seed}:{platform_name}:{seed}:{case_index}")
            if matrix.get("randomize_configuration_order_per_seed", True):
                rng.shuffle(configs)
            order = list(configs)
            for config in order:
                plan.append(
                    {
                        "attempt_id": f"{platform_name}:{case.id}:s{seed}:{config}",
                        "platform": platform_name,
                        "case_id": case.id,
                        "seed": seed,
                        "base_seed": seed_value,
                        "configuration": config,
                        "lane": case.lane,
                        "family": case.family,
                        "familiarity": case.familiarity,
                        "profile": case.profile,
                        "task_sha256": hashlib.sha256(
                            f"{case.id}:{case.tenant}:{seed}".encode()
                        ).hexdigest(),
                    }
                )
    expected = int(cast(int, matrix["attempts_per_platform"]))
    if len(plan) != expected:
        raise ValueError(f"release plan produced {len(plan)} attempts, expected {expected}")
    return plan
