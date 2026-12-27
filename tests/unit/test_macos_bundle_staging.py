"""Provider-free regression for staged macOS bench bundle metadata and pins."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from bench import evaluate
from bench.matrix import (
    BUILD_METADATA_FORMAT,
    BUNDLED_BUILD_METADATA_PATH,
    load_release_manifest,
    stage_build_bundle,
    validate_live_build_provenance,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(source: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(source), check=True, capture_output=True, text=True)


def _make_clean_source_repo(tmp_path: Path) -> tuple[Path, dict[str, Any], Path]:
    source = tmp_path / "source"
    source.mkdir()
    files = {
        "uv.lock": "version = 1\n",
        "profiles/base.json": '{"policy_revision": 1}\n',
        "prompts/v1.txt": "frozen prompt\n",
        "skills/builtin/orders.search/skill.json": '{"id": "orders.search"}\n',
    }
    for relative, content in files.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    manifest = copy.deepcopy(load_release_manifest())
    manifest["pins"]["sha256"] = {relative: _sha(source / relative) for relative in sorted(files)}
    manifest_path = source / "bench" / "manifests" / "release.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    _git(source, "init", "-q")
    _git(source, "config", "user.email", "test@example.invalid")
    _git(source, "config", "user.name", "Test")
    _git(source, "add", ".")
    _git(source, "commit", "-q", "-m", "frozen source")
    short = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(source),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return source, manifest, tmp_path / short


def test_staged_bundle_metadata_and_pins_validate_cleanly(tmp_path: Path) -> None:
    source, manifest, _ = _make_clean_source_repo(tmp_path)
    staged = tmp_path / "site-packages"
    metadata = stage_build_bundle(manifest, source_root=source, destination_root=staged)
    assert metadata["format"] == BUILD_METADATA_FORMAT
    assert metadata["v"] == 1
    assert metadata["git"]["clean"] is True
    assert metadata["git"]["dirty"] is False
    assert metadata["build_id"] == metadata["git"]["short_commit"]
    assert metadata["build_id"] != "unknown"
    assert metadata["pins_sha256"] == manifest["pins"]["sha256"]
    assert (staged / BUNDLED_BUILD_METADATA_PATH).is_file()
    for relative in manifest["pins"]["sha256"]:
        assert (staged / relative).is_file()
    assert (staged / "bench" / "manifests" / "release.json").is_file()

    build, errors = validate_live_build_provenance(manifest, root=staged)
    assert errors == []
    assert build["build_id"] == metadata["build_id"]
    assert build["git"]["clean"] is True
    assert build["frozen_pin_errors"] == []
    assert build["build_provenance_errors"] == []
    assert build["lockfile_sha256"] == manifest["pins"]["sha256"]["uv.lock"]
    assert build["prompt_sha256"] == manifest["pins"]["sha256"]["prompts/v1.txt"]


def test_missing_dirty_or_mismatched_staged_metadata_is_rejected_before_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, manifest, _ = _make_clean_source_repo(tmp_path)
    staged = tmp_path / "site-packages"
    stage_build_bundle(manifest, source_root=source, destination_root=staged)
    metadata_path = staged / BUNDLED_BUILD_METADATA_PATH

    # Missing metadata is rejected in an installed bundle without git.
    good_metadata = metadata_path.read_text(encoding="utf-8")
    metadata_path.unlink()
    build, errors = validate_live_build_provenance(manifest, root=staged)
    assert "bundled_build_metadata_missing" in errors
    assert build["build_provenance_errors"]

    # Dirty staged identity is rejected.
    dirty = json.loads(good_metadata)
    dirty["git"]["dirty"] = True
    dirty["git"]["clean"] = False
    dirty["build_id"] = f"{dirty['git']['short_commit']}-dirty"
    metadata_path.write_text(json.dumps(dirty, sort_keys=True) + "\n", encoding="utf-8")
    _, dirty_errors = validate_live_build_provenance(manifest, root=staged)
    assert "bundled_build_metadata_dirty" in dirty_errors
    assert "bundled_build_metadata_identity_mismatch" in dirty_errors

    # Metadata pinned digests that disagree with the frozen manifest are rejected.
    mismatch = json.loads(good_metadata)
    key = next(iter(mismatch["pins_sha256"]))
    mismatch["pins_sha256"][key] = "0" * 64
    metadata_path.write_text(json.dumps(mismatch, sort_keys=True) + "\n", encoding="utf-8")
    _, pin_errors = validate_live_build_provenance(manifest, root=staged)
    assert "bundled_build_metadata_pin_mismatch" in pin_errors

    # A tampered staged frozen input is rejected by the frozen pin verification.
    metadata_path.write_text(good_metadata, encoding="utf-8")
    (staged / "profiles" / "base.json").write_text('{"policy_revision": 9}\n', encoding="utf-8")
    _, input_errors = validate_live_build_provenance(manifest, root=staged)
    assert any("frozen input digest differs: profiles/base.json" in item for item in input_errors)

    # run_live rejects invalid build provenance before prerequisites/spend/state.
    monkeypatch.setattr(evaluate, "load_release_manifest", lambda: manifest)
    prereq_calls = {"count": 0}

    def forbidden_prereqs(*args: Any, **kwargs: Any) -> list[str]:
        del args, kwargs
        prereq_calls["count"] += 1
        raise AssertionError("platform prerequisites must not run for invalid build")

    monkeypatch.setattr(evaluate, "_live_platform_prerequisites", forbidden_prereqs)
    state_root = tmp_path / "spend-state"
    result = evaluate.run_live(
        platform_name="macos",
        live=True,
        spend_cap_usd=1.0,
        out_root=tmp_path / "reports",
        state_root=state_root,
        dependencies=evaluate.LiveAttemptDependencies(
            platform_name="macos",
            build_root=staged,
            bridge=object(),
        ),
    )
    assert result["status"] == "BLOCKED"
    assert result["reason"].startswith("build_provenance_invalid:")
    assert "frozen input digest differs: profiles/base.json" in result["reason"]
    assert result["provider_calls"] == 0
    assert prereq_calls["count"] == 0
    assert not state_root.exists()


def test_staged_site_packages_worker_dispatch_uses_bundled_metadata(tmp_path: Path) -> None:
    manifest = load_release_manifest()
    staged = tmp_path / "site-packages"
    staged.mkdir()
    shutil.copytree(
        REPO_ROOT / "bench",
        staged / "bench",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        REPO_ROOT / "src" / "deskagent",
        staged / "deskagent",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    # Populate the wheel-equivalent bundled _resources directory.
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for source_rel, target_rel in force_include.items():
        source_file = REPO_ROOT / source_rel
        target_file = staged / target_rel
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_file, target_file)
    actual_pins: dict[str, str] = {}
    for relative in manifest["pins"]["sha256"]:
        source_file = REPO_ROOT / relative
        target_file = staged / relative
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_file, target_file)
        actual_pins[relative] = _sha(target_file)
    metadata = {
        "v": 1,
        "format": BUILD_METADATA_FORMAT,
        "build_id": "abcdef1",
        "git": {
            "commit": "a" * 40,
            "short_commit": "abcdef1",
            "dirty": False,
            "clean": True,
            "worktree_status_sha256": hashlib.sha256(b"").hexdigest(),
        },
        "manifest_sha256": _sha(staged / "bench" / "manifests" / "release.json"),
        "pins_sha256": actual_pins,
    }
    metadata_path = staged / BUNDLED_BUILD_METADATA_PATH
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(json.dumps(metadata, sort_keys=True) + "\n", encoding="utf-8")

    script = r"""
import json
import pathlib
import sys
from types import SimpleNamespace

root = pathlib.Path(sys.argv[1]).resolve()
state = pathlib.Path(sys.argv[2]).resolve()
import bench.matrix as matrix
assert pathlib.Path(matrix.__file__).resolve().parent.parent == root
manifest = matrix.load_release_manifest()
build, errors = matrix.validate_live_build_provenance(manifest)
assert errors == [], errors
assert build["build_id"] == "abcdef1"
assert build["frozen_pin_errors"] == []
assert build["build_provenance_errors"] == []

from deskagent.operator.config import resolve_operator_paths
from deskagent.operator.live_eval import parse_live_eval_intent, run_worker_live_eval

class Bridge:
    def call(self, kind, body, *, timeout_s=None):
        del kind, body, timeout_s
        return {"ok": False}

    def read_control_credential(self, timeout_s=0.0):
        del timeout_s
        return None

intent = parse_live_eval_intent({
    "v": 1,
    "purpose": "live_eval",
    "action": "run",
    "platform": "macos",
    "spend_cap_usd": 1.0,
})
paths = resolve_operator_paths(state_root=state)
events = []
result = run_worker_live_eval(
    intent=intent,
    bridge=Bridge(),
    paths=paths,
    notify=lambda kind, body: events.append((kind, dict(body))),
)
reason = str(result.get("reason", ""))
assert result["status"] == "BLOCKED", result
assert "live_eval_failed" not in reason, result
assert "build_provenance_invalid" not in reason, result
assert "missing frozen input" not in reason, result
assert "bundled_build_metadata" not in reason, result
if sys.platform == "darwin":
    assert "provider credential is unavailable" in reason, result
else:
    assert "physical macOS 14+" in reason, result
assert events and events[-1][1]["type"] == "live_eval_result"
print(json.dumps({"build_id": build["build_id"], "reason": reason}, sort_keys=True))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(staged)
    env.pop("DESKAGENT_RELEASE_STATE_ROOT", None)
    completed = subprocess.run(
        [sys.executable, "-c", script, str(staged), str(tmp_path / "worker-state")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["build_id"] == "abcdef1"
    assert "build_provenance_invalid" not in payload["reason"]
