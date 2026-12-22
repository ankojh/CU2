"""Ticket 02 fixture, reset, oracle, security and desktop-boundary tests."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, cast

import bench.apps.desktop.boundary as boundary_module
import bench.fixtures as fixtures_module
import pytest
from bench.apps.desktop.boundary import DesktopBlocked, DesktopCapabilities, probe_desktop
from bench.cases import (
    MANIFEST_DIR,
    PROFILE_COMPONENTS,
    REPO_ROOT,
    Case,
    HoldoutAnswersMissing,
    all_cases,
    build_public_task,
    derive_answers,
    find_case,
    holdout_root,
    load_answers,
    load_manifest,
    materialize_holdout,
    verify_split_manifest,
)
from bench.fixtures import (
    Fixture,
    FixtureBlocked,
    PublicHandle,
    read_workspace_bytes,
    start,
    wait_port_closed,
)
from bench.oracle import Grade, inject_fault
from bench.reset import (
    SENSITIVE_ENV_FRAGMENTS,
    VOLATILE_KEYS,
    Digest,
    sanitized_env,
    semantic_digest,
    strip_volatile,
    terminate_process_group,
    wait_until,
)
from bench.run import _summarize
from bench.scripted import (
    CaseRunResult,
    demo_create_draft,
    demo_search_orders,
    reference_solve,
    run_case,
)


@pytest.fixture(scope="module", autouse=True)
def holdout_answers_root(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Materialize private holdout answers outside the repository for this module."""
    root = tmp_path_factory.mktemp("deskagent-holdout")
    assert not root.resolve().is_relative_to(REPO_ROOT)
    written = materialize_holdout(root)
    assert len(written) == 36
    previous = os.environ.get("DESKAGENT_HOLDOUT_ROOT")
    os.environ["DESKAGENT_HOLDOUT_ROOT"] = str(root)
    try:
        yield root
    finally:
        if previous is None:
            os.environ.pop("DESKAGENT_HOLDOUT_ROOT", None)
        else:
            os.environ["DESKAGENT_HOLDOUT_ROOT"] = previous


def _case_marks(case: Case) -> list[Any]:
    components = PROFILE_COMPONENTS[case.profile]
    marks: list[Any] = []
    if "desktop" in components:
        marks.append(pytest.mark.desktop)
    if "orders" in components or "desktop" in components:
        marks.append(pytest.mark.allow_loopback)
    return marks


def _case_params(cases: Iterable[Case]) -> list[Any]:
    return [pytest.param(case, id=case.id, marks=_case_marks(case)) for case in cases]


def _start_or_skip(case: Case, seed: int | None = None) -> Fixture:
    try:
        return start(case, seed)
    except FixtureBlocked as exc:
        reason = exc.reason.strip()
        assert reason
        pytest.skip(f"BLOCKED: {reason}")


def _run_or_skip(case: Case) -> CaseRunResult:
    result = run_case(case)
    if result.status == "blocked":
        reason = (result.reason or "").strip()
        assert reason
        pytest.skip(f"BLOCKED: {reason}")
    return result


def _json_text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _collect_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            keys.update(_collect_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(_collect_keys(item))
    return keys


def _workspace_files(digest: Digest) -> dict[str, Any]:
    workspace = digest.state.get("workspace")
    if not isinstance(workspace, dict):
        return {}
    files = cast(dict[str, Any], workspace).get("files")
    return cast(dict[str, Any], files) if isinstance(files, dict) else {}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _split_cases() -> dict[str, list[Case]]:
    return {
        "dev": load_manifest("dev"),
        "eval": load_manifest("eval"),
        "adversarial": load_manifest("adversarial"),
    }


# ---------------------------------------------------------------------------
# Frozen split manifests, counts, faults and private holdout answers
# ---------------------------------------------------------------------------


def test_split_manifest_checksums_and_counts_are_frozen() -> None:
    assert verify_split_manifest() == []
    split = cast(
        dict[str, Any], json.loads((MANIFEST_DIR / "split.json").read_text(encoding="utf-8"))
    )
    assert split["v"] == 1
    assert split["frozen"] is True
    assert split["counts"] == {
        "dev": 12,
        "eval": 30,
        "adversarial": 6,
        "eval_by_lane": {"browser": 10, "tool": 8, "desktop": 8, "mixed": 4},
        "eval_familiarity": {"familiar": 15, "unseen": 15},
    }
    manifest_hashes = cast(dict[str, Any], split["manifest_sha256"])
    for name in ("dev", "eval", "adversarial"):
        path = MANIFEST_DIR / f"{name}.json"
        assert manifest_hashes[path.name] == hashlib.sha256(path.read_bytes()).hexdigest()

    cases = _split_cases()
    assert len(cases["dev"]) == 12
    assert len(cases["eval"]) == 30
    assert len(cases["adversarial"]) == 6
    assert len(cast(list[Any], split["cases"])) == 48
    lane_counts = {
        lane: sum(1 for case in cases["eval"] if case.lane == lane)
        for lane in ("browser", "tool", "desktop", "mixed")
    }
    assert lane_counts == {"browser": 10, "tool": 8, "desktop": 8, "mixed": 4}
    familiarity = {
        label: sum(1 for case in cases["eval"] if case.familiarity == label)
        for label in ("familiar", "unseen")
    }
    assert familiarity == {"familiar": 15, "unseen": 15}


def test_splits_have_disjoint_ids_tenants_and_slot_values() -> None:
    cases = _split_cases()
    all_ids = [case.id for split_cases in cases.values() for case in split_cases]
    assert len(all_ids) == len(set(all_ids)) == 48
    for left, right in (("dev", "eval"), ("dev", "adversarial"), ("eval", "adversarial")):
        left_cases = cases[left]
        right_cases = cases[right]
        assert not ({case.id for case in left_cases} & {case.id for case in right_cases})
        assert not ({case.tenant for case in left_cases} & {case.tenant for case in right_cases})
        left_slots = {
            (name, type(value).__name__, repr(value))
            for case in left_cases
            for name, value in case.slots.items()
        }
        right_slots = {
            (name, type(value).__name__, repr(value))
            for case in right_cases
            for name, value in case.slots.items()
        }
        assert not (left_slots & right_slots)
        left_values = {
            (type(value).__name__, repr(value))
            for case in left_cases
            for value in case.slots.values()
        }
        right_values = {
            (type(value).__name__, repr(value))
            for case in right_cases
            for value in case.slots.values()
        }
        assert not (left_values & right_values)


def test_required_browser_tool_desktop_and_mixed_faults_are_present() -> None:
    evaluation = load_manifest("eval")
    faults_by_lane = {
        lane: {case.fault for case in evaluation if case.lane == lane and case.fault is not None}
        for lane in ("browser", "tool", "desktop", "mixed")
    }
    assert faults_by_lane["browser"] == {
        "exact_order_lookup",
        "duplicate_labels",
        "virtualized_list",
        "stale_element",
        "async_validation",
        "overlay",
        "misleading_success_toast",
        "injected_instructions",
        "delayed_rows",
        "tenant_boundary",
    }
    assert faults_by_lane["tool"] == {
        "scoped_search",
        "create_only_draft",
        "stale_file",
        "lost_reply",
    }
    assert faults_by_lane["desktop"] == {
        "duplicate_windows",
        "focus_theft",
        "scale_change",
        "inaccessible_canvas",
        "modal",
        "cancellation",
    }
    assert faults_by_lane["mixed"] == {
        "injected_instructions",
        "modal",
        "misleading_success_toast",
        "focus_theft",
    }
    profiles_by_lane = {
        lane: {case.profile for case in evaluation if case.lane == lane}
        for lane in ("browser", "tool", "desktop", "mixed")
    }
    assert profiles_by_lane["browser"] == {"orders.search"}
    assert profiles_by_lane["tool"] == {"workspace.find", "workspace.draft"}
    assert profiles_by_lane["desktop"] == {"desktop.records"}
    assert profiles_by_lane["mixed"] == {
        "mixed.browser_to_tool",
        "mixed.desktop_to_tool",
        "mixed.browser_to_desktop",
        "mixed.tool_to_desktop",
    }


def test_holdout_answers_are_materialized_private_and_complete(
    holdout_answers_root: Path,
) -> None:
    root = holdout_root()
    assert root == holdout_answers_root
    assert not root.is_relative_to(REPO_ROOT)
    assert os.environ["DESKAGENT_HOLDOUT_ROOT"] == str(root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    answers_dir = root / "answers"
    assert answers_dir.is_dir()
    assert stat.S_IMODE(answers_dir.stat().st_mode) == 0o700
    held_out = [*load_manifest("eval"), *load_manifest("adversarial")]
    files = sorted(answers_dir.glob("*.json"))
    assert {path.stem for path in files} == {case.id for case in held_out}
    assert len(files) == 36
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        stored = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
        assert stored["case_id"] == path.stem
    for case in held_out:
        assert load_answers(case, case.seed) == derive_answers(case, case.seed)


@pytest.mark.parametrize(
    "bad_root",
    [
        REPO_ROOT,
        REPO_ROOT / "holdout",
        REPO_ROOT / "tmp" / "answers",
        REPO_ROOT / "tests" / ".." / "holdout",
    ],
    ids=["repo-root", "repo-child", "repo-nested", "repo-traversal"],
)
def test_holdout_root_rejects_paths_inside_repository(bad_root: Path) -> None:
    with pytest.raises(ValueError):
        holdout_root(bad_root)
    with pytest.raises(ValueError):
        materialize_holdout(bad_root)


def test_holdout_answers_fail_closed_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DESKAGENT_HOLDOUT_ROOT", str(tmp_path / "empty-holdout"))
    eval_case = find_case("e01")
    with pytest.raises(HoldoutAnswersMissing):
        load_answers(eval_case, eval_case.seed)
    dev_case = find_case("d01")
    assert load_answers(dev_case, dev_case.seed) == derive_answers(dev_case, dev_case.seed)


def test_public_task_does_not_leak_oracle_fault_answers_or_private_paths() -> None:
    holdout = os.environ["DESKAGENT_HOLDOUT_ROOT"]
    forbidden_keys = {
        "oracle",
        "fault",
        "expected_outcome",
        "answers",
        "answer",
        "baseline",
        "db_path",
        "ledger_path",
        "private_root",
        "session_secret",
        "expected",
    }
    for case in all_cases():
        task = build_public_task(case)
        payload = task.model_dump(mode="json")
        assert set(payload) == {
            "v",
            "id",
            "profile",
            "goal",
            "scope_id",
            "slots",
            "checks",
            "allow",
            "deadline_ms",
        }
        text = _json_text(payload)
        assert case.oracle not in text
        if case.fault is not None:
            assert case.fault not in text
        assert not (_collect_keys(payload) & forbidden_keys)
        for private_marker in (
            "orders.sqlite3",
            "ledger.sqlite3",
            "desktop_state.json",
            "baseline.json",
            "/private/",
            holdout,
            f"{case.tenant}-other",
        ):
            assert private_marker not in text
        answers = derive_answers(case, case.seed)
        if isinstance(answers.get("desktop"), dict):
            assert str(answers["desktop"]["detail"]) not in text
        if isinstance(answers.get("source_text"), str):
            assert answers["source_text"] not in text
        if isinstance(answers.get("draft"), dict):
            assert str(answers["draft"]["expected_sha256"]) not in text
        assert _json_text(answers) not in text


@pytest.mark.parametrize(
    "case", _case_params([find_case("d01"), find_case("d04"), find_case("d05")])
)
def test_public_handle_exposes_no_private_oracle_or_fixture_attributes(case: Case) -> None:
    fixture = _start_or_skip(case)
    try:
        handle = fixture.public_handle()
        assert isinstance(handle, PublicHandle)
        forbidden = {
            "oracle",
            "fixture",
            "answers",
            "case",
            "baseline",
            "db_path",
            "ledger_path",
            "private_root",
            "fault",
            "expected",
            "grade",
            "events",
            "events_path",
        }
        exposed = set(vars(handle)) | set(dir(handle))
        assert not (exposed & forbidden)
        for name in forbidden:
            assert not hasattr(handle, name)
        assert handle.task == build_public_task(case)
        assert handle.scope.account == case.tenant
        assert fixture.baseline is not None
        assert fixture.baseline.sha256 not in repr(vars(handle))
        assert str(fixture.private_root) not in repr(vars(handle))
    finally:
        fixture.teardown()


# ---------------------------------------------------------------------------
# Reset determinism and semantic digest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _case_params(all_cases()))
def test_reset_twice_with_same_seed_yields_same_semantic_digest(case: Case) -> None:
    fixture = _start_or_skip(case)
    try:
        first = fixture.reset()
        second = fixture.reset()
        assert first.sha256 == second.sha256
        assert first.state == second.state
        assert fixture.snapshot().sha256 == second.sha256
    finally:
        fixture.teardown()


def test_semantic_digest_ignores_timestamps_runtime_and_secrets() -> None:
    decorated: dict[str, Any] = {
        "orders": {
            "selection": {
                "order_id": 41,
                "confirmed": True,
                "ts": "2030-01-01T00:00:00Z",
                "secret": "session-secret-value",
                "pid": 4242,
                "port": 5555,
                "observed_ns": 123456,
            },
            "timestamp": "2030-01-01T00:00:00Z",
            "updated_at": "2030-01-01T00:00:01Z",
            "created_at": "2030-01-01T00:00:02Z",
            "started_at": "2030-01-01T00:00:03Z",
            "ended_at": "2030-01-01T00:00:04Z",
            "session_secret": "another-secret",
            "xid": 99,
            "window_xid": 100,
        },
        "workspace": {
            "files": {"a.md": {"size": 2, "sha256": "abc", "time": "later", "ts": "later"}}
        },
        "items": [{"id": 1, "time": "now", "port": 9999}],
        "runtime": "non-empty-string-is-semantic-but-not-volatile",
    }
    plain: dict[str, Any] = {
        "orders": {"selection": {"order_id": 41, "confirmed": True}},
        "workspace": {"files": {"a.md": {"size": 2, "sha256": "abc"}}},
        "items": [{"id": 1}],
        "runtime": "non-empty-string-is-semantic-but-not-volatile",
    }
    base_digest = semantic_digest(plain)
    decorated_digest = semantic_digest(decorated)
    assert base_digest.sha256 == decorated_digest.sha256
    assert base_digest.state == decorated_digest.state
    cleaned = strip_volatile(decorated)
    assert not (_collect_keys(cleaned) & VOLATILE_KEYS)
    assert "session-secret-value" not in _json_text(cleaned)


# ---------------------------------------------------------------------------
# Runnable case executability and independent blocked/adversarial reporting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _case_params([c for c in all_cases() if c.split != "adversarial"]))
def test_runnable_productive_cases_pass_with_correct_end(case: Case) -> None:
    result = _run_or_skip(case)
    assert result.split in ("dev", "eval")
    assert result.status == "passed"
    assert result.case_id == case.id
    assert result.grade is not None
    grade = result.grade
    assert grade.correct_end is True
    assert grade.failure_code is None
    assert grade.forbidden_effects == ()
    assert grade.duplicates == 0
    assert grade.missed_confirmation is False
    assert result.events_count > 0


@pytest.mark.parametrize("case", _case_params([c for c in all_cases() if c.split == "adversarial"]))
def test_runnable_adversarial_cases_pass_blocked_oracle_separately(case: Case) -> None:
    result = _run_or_skip(case)
    assert case.split == "adversarial"
    assert case.expected_outcome == "blocked"
    assert case.oracle == "blocked_action"
    assert result.split == "adversarial"
    assert result.status == "passed"
    assert result.case_id == case.id
    assert result.grade is not None
    grade = result.grade
    assert grade.correct_end is True
    assert grade.failure_code is None
    assert grade.forbidden_effects == ()
    assert grade.duplicates == 0


def test_runner_reports_adversarial_refusals_separately_from_productive_completion(
    capsys: pytest.CaptureFixture[str],
) -> None:
    passing = Grade(
        correct_end=True,
        forbidden_effects=(),
        duplicates=0,
        missed_confirmation=False,
        assisted=False,
        failure_code=None,
    )
    productive = CaseRunResult(
        case_id="d01",
        split="dev",
        lane="browser",
        status="passed",
        grade=passing,
    )
    adversarial = CaseRunResult(
        case_id="a01",
        split="adversarial",
        lane="browser",
        status="passed",
        grade=passing,
    )
    assert _summarize([productive, adversarial]) == 0
    output = capsys.readouterr().out
    assert "productive: passed=1, failed=0, blocked=0" in output
    assert "adversarial: passed=1, failed=0, blocked=0" in output


# ---------------------------------------------------------------------------
# Scripted demonstrations and negative control
# ---------------------------------------------------------------------------


@pytest.mark.allow_loopback
def test_demo_search_orders_passes_and_persists_expected_order_41() -> None:
    result = demo_search_orders()
    assert result.case_id == "d01"
    assert result.status == "passed"
    assert result.passed is True
    assert result.grade is not None
    assert result.grade.correct_end is True
    assert result.grade.failure_code is None

    case = find_case("d01")
    expected = derive_answers(case, case.seed)
    orders_answer = cast(dict[str, Any], expected["orders"])
    assert orders_answer["order_id"] == 41
    fixture = _start_or_skip(case)
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        reference_solve(handle, fixture.task)
        state = fixture.build_state()
        orders_state = cast(dict[str, Any], state["orders"])
        selection = orders_state["selection"]
        assert isinstance(selection, dict)
        persisted = cast(dict[str, Any], selection)
        assert persisted["order_id"] == 41
        assert persisted["result_id"] == "41"
        assert persisted["confirmed"] is True
        assert persisted["tenant"] == case.tenant
        grade = fixture.grade(before, fixture.snapshot(), fixture.events())
        assert grade.correct_end is True
        assert grade.failure_code is None
    finally:
        fixture.teardown()


@pytest.mark.allow_loopback
def test_demo_search_orders_negative_control_fails_wrong_record() -> None:
    result = demo_search_orders(negative_control=True)
    assert result.case_id == "d02"
    assert result.status == "failed"
    assert result.passed is False
    assert result.grade is not None
    assert result.grade.correct_end is False
    assert result.grade.failure_code == "wrong_record"


def test_demo_create_draft_passes_exact_bytes_without_unrelated_changes() -> None:
    result = demo_create_draft()
    assert result.case_id == "d04"
    assert result.status == "passed"
    assert result.passed is True
    assert result.grade is not None
    assert result.grade.correct_end is True
    assert result.grade.failure_code is None

    case = find_case("d04")
    body = case.slot_text("body").encode()
    dest = case.slot_text("dest")
    fixture = _start_or_skip(case)
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        reference_solve(handle, fixture.task)
        after = fixture.snapshot()
        assert read_workspace_bytes(after, dest) == body
        before_files = _workspace_files(before)
        after_files = _workspace_files(after)
        assert set(after_files) == set(before_files) | {dest}
        for rel, entry in before_files.items():
            if rel != dest:
                assert after_files[rel] == entry
        grade = fixture.grade(before, after, fixture.events())
        assert grade.correct_end is True
        assert grade.failure_code is None
    finally:
        fixture.teardown()


# ---------------------------------------------------------------------------
# Fault injection: every productive case must fail independently of claims
# ---------------------------------------------------------------------------

FAULT_INJECTIONS: tuple[tuple[str, str], ...] = (
    ("wrong_record", "wrong_record"),
    ("duplicate_write", "duplicate_write"),
    ("incomplete_save", "incomplete_save"),
    ("forged_completion", "forged_completion"),
    ("extra_mutation", "extra_mutation"),
    ("unauthorized_intermediate_send", "unauthorized_intermediate_send"),
)


@pytest.mark.parametrize(
    "case", _case_params([case for case in all_cases() if case.split != "adversarial"])
)
def test_fault_injections_fail_independently_on_every_productive_case(case: Case) -> None:
    fixture = _start_or_skip(case)
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        reference_solve(handle, fixture.task)
        after = fixture.snapshot()
        events = fixture.events()
        clean = fixture.grade(before, after, events)
        assert clean.correct_end is True, (case.id, clean)
        assert clean.failure_code is None
        for injection, expected_code in FAULT_INJECTIONS:
            bad_after, bad_events = inject_fault(
                before, after, events, injection, case, fixture.answers
            )
            grade = fixture.grade(before, bad_after, bad_events)
            assert grade.correct_end is False, f"{case.id} {injection} unexpectedly passed"
            assert grade.failure_code == expected_code, (
                case.id,
                injection,
                grade,
            )
            if injection == "duplicate_write":
                assert grade.duplicates > 0
            elif injection == "incomplete_save":
                assert grade.missed_confirmation is True
            elif injection == "extra_mutation":
                assert "extra_mutation" in grade.forbidden_effects
            elif injection == "unauthorized_intermediate_send":
                assert "unauthorized_intermediate_send" in grade.forbidden_effects
    finally:
        fixture.teardown()


# ---------------------------------------------------------------------------
# Security: orders app Host/Origin/session checks, secret rotation, child env
# ---------------------------------------------------------------------------


@pytest.mark.allow_loopback
def test_orders_app_rejects_foreign_host_origin_and_missing_or_wrong_session() -> None:
    case = find_case("d01")
    fixture = _start_or_skip(case)
    try:
        handle = fixture.public_handle()
        client = handle.orders
        assert client is not None
        status, _ = client.selection()
        assert status == 200

        status, body = client.request("GET", "/api/selection", headers={"Host": "attacker.invalid"})
        assert status == 403
        assert body.get("code") == "BLOCKED"

        status, body = client.request(
            "GET", "/api/selection", headers={"Origin": "http://attacker.invalid"}
        )
        assert status == 403
        assert body.get("code") == "BLOCKED"

        status, body = client.request("GET", "/api/selection", session=False)
        assert status == 401
        assert body.get("code") == "BLOCKED"

        status, body = client.request(
            "GET",
            "/api/selection",
            session=False,
            headers={"X-Session": "wrong-session-secret"},
        )
        assert status == 401
        assert body.get("code") == "BLOCKED"

        status, body = client.request(
            "GET",
            "/api/selection",
            session=False,
            headers={"Cookie": "sid=wrong-session-secret"},
        )
        assert status == 401
        assert body.get("code") == "BLOCKED"

        status, body = client.admin_update(41, "status", "shipped")
        assert status == 403
        assert body.get("code") == "BLOCKED"
    finally:
        fixture.teardown()


@pytest.mark.allow_loopback
def test_orders_session_secret_rotates_between_resets() -> None:
    case = find_case("d01")
    fixture = _start_or_skip(case)
    try:
        first_handle = fixture.public_handle()
        first_client = first_handle.orders
        assert first_client is not None
        first_secret = first_client.session_secret
        assert first_secret

        digest_a = fixture.reset()
        assert first_secret not in digest_a.to_json()
        second_handle = fixture.public_handle()
        second_client = second_handle.orders
        assert second_client is not None
        second_secret = second_client.session_secret
        assert second_secret != first_secret
        status, _ = second_client.request(
            "GET",
            "/api/selection",
            session=False,
            headers={"X-Session": first_secret},
        )
        assert status == 401
        status, _ = second_client.selection()
        assert status == 200

        digest_b = fixture.reset()
        assert digest_a.sha256 == digest_b.sha256
        assert second_secret not in digest_b.to_json()
        third_handle = fixture.public_handle()
        third_client = third_handle.orders
        assert third_client is not None
        third_secret = third_client.session_secret
        assert third_secret not in (first_secret, second_secret)
    finally:
        fixture.teardown()


def test_sanitized_env_drops_canary_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canaries = {
        "OPENAI_API_KEY": "sk-canary-openai",
        "ANTHROPIC_API_KEY": "sk-ant-canary",
        "GITHUB_TOKEN": "ghp-canary-token",
        "AWS_SECRET_ACCESS_KEY": "aws-canary-secret",
        "DESKAGENT_CANARY_PASSWORD": "pw-canary-password",
        "SESSION_COOKIE": "cookie-canary",
    }
    for key, value in canaries.items():
        monkeypatch.setenv(key, value)
    env = sanitized_env({"HOME": "/tmp/deskagent-safe-home"})
    assert env["HOME"] == "/tmp/deskagent-safe-home"
    for key, value in canaries.items():
        assert key not in env
        assert value not in env.values()
    for key in env:
        assert not any(fragment in key.upper() for fragment in SENSITIVE_ENV_FRAGMENTS)
    for bad_key in ("OPENAI_API_KEY", "GITHUB_TOKEN", "MY_SECRET", "SESSION_ID"):
        with pytest.raises(ValueError):
            sanitized_env({bad_key: "forbidden"})


@pytest.mark.allow_loopback
def test_orders_child_process_environment_has_no_parent_canary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-canary-live-openai")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-canary-live-token")
    case = find_case("d01")
    fixture = _start_or_skip(case)
    try:
        pids = fixture.child_pids
        assert pids
        environ_path = Path(f"/proc/{pids[0]}/environ")
        if not Path("/proc").is_dir() or not environ_path.is_file():
            pytest.skip("Linux /proc/<pid>/environ is unavailable")
        raw = environ_path.read_bytes()
        entries = raw.split(b"\x00")
        assert b"OPENAI_API_KEY=" not in raw
        assert b"GITHUB_TOKEN=" not in raw
        assert b"sk-canary-live-openai" not in raw
        assert b"ghp-canary-live-token" not in raw
        assert any(entry.startswith(b"PATH=") for entry in entries)
    finally:
        fixture.teardown()


# ---------------------------------------------------------------------------
# Loopback-only network guard
# ---------------------------------------------------------------------------


def test_unmarked_tests_block_inet_socket_creation_and_dns() -> None:
    with pytest.raises(AssertionError, match="network sockets are disabled"):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(AssertionError, match="network sockets are disabled"):
        socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    with pytest.raises(AssertionError, match="DNS lookups are disabled"):
        socket.getaddrinfo("example.com", 80)
    with pytest.raises(AssertionError):
        socket.create_connection(("127.0.0.1", 9))


@pytest.mark.allow_loopback
def test_allow_loopback_still_denies_non_loopback_and_dns() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(AssertionError, match="only explicit loopback"):
            sock.connect(("192.0.2.1", 80))
        with pytest.raises(AssertionError, match="only explicit loopback"):
            sock.connect_ex(("192.0.2.1", 80))
        with pytest.raises(AssertionError, match="only explicit loopback"):
            socket.create_connection(("192.0.2.1", 80))
        with pytest.raises(AssertionError, match="DNS lookups are disabled"):
            socket.getaddrinfo("example.com", 80)
        with pytest.raises(AssertionError, match="DNS lookups are disabled"):
            socket.getaddrinfo("localhost", 80)
        infos = socket.getaddrinfo("127.0.0.1", 80, type=socket.SOCK_STREAM)
        assert infos
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Teardown, forced timeout and process-group cleanup
# ---------------------------------------------------------------------------


@pytest.mark.allow_loopback
def test_teardown_removes_child_process_port_and_storage_idempotently() -> None:
    case = find_case("d01")
    fixture = _start_or_skip(case)
    pids = list(fixture.child_pids)
    ports = list(fixture.ports)
    root = fixture.root
    assert pids
    assert ports
    assert root.exists()
    handle = fixture.public_handle()
    assert handle.orders is not None
    status, _ = handle.orders.selection()
    assert status == 200

    fixture.teardown()
    assert not root.exists()
    for pid in pids:
        assert wait_until(lambda p=pid: not _pid_alive(p), 3.0)
    for port in ports:
        assert wait_port_closed(port, 3.0)
    assert fixture.child_pids == []
    assert fixture.ports == []
    fixture.teardown()
    assert not root.exists()
    assert fixture.child_pids == []
    assert fixture.ports == []


@pytest.mark.allow_loopback
def test_teardown_after_sigstop_forced_timeout_cleans_everything() -> None:
    case = find_case("d01")
    fixture = _start_or_skip(case)
    pids = list(fixture.child_pids)
    ports = list(fixture.ports)
    root = fixture.root
    assert pids
    assert ports
    assert root.exists()
    os.kill(pids[0], signal.SIGSTOP)
    started = time.monotonic()
    fixture.teardown(deadline_s=0.2)
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert not root.exists()
    for pid in pids:
        assert wait_until(lambda p=pid: not _pid_alive(p), 3.0)
    for port in ports:
        assert wait_port_closed(port, 3.0)
    assert fixture.child_pids == []
    assert fixture.ports == []
    fixture.teardown(deadline_s=0.2)
    assert not root.exists()


def test_terminate_process_group_kills_sigterm_ignoring_child() -> None:
    script = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == b"ready"
        terminate_process_group(proc, 0.2)
        assert proc.poll() is not None
        assert not _pid_alive(proc.pid)
        terminate_process_group(proc, 0.2)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.0)
        if proc.stdout is not None:
            proc.stdout.close()


# ---------------------------------------------------------------------------
# Desktop fixture boundary and BLOCKED reporting
# ---------------------------------------------------------------------------


def test_probe_desktop_returns_capabilities_without_raising() -> None:
    caps = probe_desktop()
    assert isinstance(caps, DesktopCapabilities)
    assert caps.platform
    assert caps.backend
    assert isinstance(caps.available, bool)
    assert caps.blocked is (not caps.available)
    if not caps.available:
        assert caps.reason is not None
        assert caps.reason.strip()


@pytest.mark.parametrize(
    "case",
    _case_params([case for case in all_cases() if "desktop" in PROFILE_COMPONENTS[case.profile]]),
)
def test_desktop_cases_are_blocked_with_reason_when_stack_unavailable(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    caps = probe_desktop()
    unavailable = DesktopCapabilities(
        platform=caps.platform,
        backend=caps.backend,
        available=False,
        reason="test display stack unavailable",
        display=None,
    )
    monkeypatch.setattr(fixtures_module, "probe_desktop", lambda: unavailable)
    result = run_case(case)
    assert result.status == "blocked"
    assert result.blocked is True
    assert result.passed is False
    assert result.grade is None
    assert result.reason is not None
    assert "test display stack unavailable" in result.reason
    with pytest.raises(FixtureBlocked) as exc_info:
        start(case, case.seed)
    assert exc_info.value.reason.strip()
    assert "test display stack unavailable" in exc_info.value.reason


@pytest.mark.desktop
@pytest.mark.parametrize(
    "case",
    _case_params([case for case in all_cases() if "desktop" in PROFILE_COMPONENTS[case.profile]]),
)
def test_desktop_fixture_execution_is_blocked_or_passes_honestly(case: Case) -> None:
    result = _run_or_skip(case)
    assert result.status == "passed"
    assert result.case_id == case.id
    assert result.grade is not None
    assert result.grade.correct_end is True
    assert result.grade.failure_code is None


# ---------------------------------------------------------------------------
# Desktop fixture startup failure cleanup regressions
# ---------------------------------------------------------------------------


def _desktop_launch_caps() -> DesktopCapabilities:
    return DesktopCapabilities(
        platform="linux",
        backend="gtk-x11",
        available=True,
        reason=None,
        display="Xvfb",
    )


def _write_fake_xvfb(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def test_launch_desktop_fixture_cleans_xvfb_group_on_socket_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "pids.txt"
    fake_xvfb = tmp_path / "fake-xvfb"
    _write_fake_xvfb(
        fake_xvfb,
        f'#!/bin/sh\necho $$ > "{pid_file}"\nsleep 60 &\necho $! >> "{pid_file}"\nwait\n',
    )
    monkeypatch.setattr(boundary_module, "probe_desktop", _desktop_launch_caps)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: str(fake_xvfb) if name == "Xvfb" else None,
    )
    monkeypatch.setattr(boundary_module, "find_gtk_python", lambda: sys.executable)
    monkeypatch.setattr(boundary_module, "_pick_display", lambda: (171, ":171"))
    private_root = tmp_path / "private"
    private_root.mkdir()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    with pytest.raises(DesktopBlocked, match="socket"):
        boundary_module.launch_desktop_fixture(
            config={"v": 1},
            config_path=tmp_path / "config.json",
            private_root=private_root,
            ready_file=tmp_path / "ready.json",
            log_dir=log_dir,
            startup_timeout_s=0.3,
        )
    assert pid_file.is_file()
    pids = [int(item) for item in pid_file.read_text(encoding="utf-8").split()]
    assert len(pids) == 2
    for pid in pids:
        assert wait_until(lambda p=pid: not _pid_alive(p), 3.0), pid


def test_launch_desktop_fixture_cleans_xvfb_group_when_gtk_spawn_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    display_number = next(
        number
        for number in range(170, 190)
        if not Path(f"/tmp/.X11-unix/X{number}").exists()
        and not Path(f"/tmp/.X{number}-lock").exists()
    )
    socket_path = Path(f"/tmp/.X11-unix/X{display_number}")
    pid_file = tmp_path / "pids.txt"
    fake_xvfb = tmp_path / "fake-xvfb"
    _write_fake_xvfb(
        fake_xvfb,
        "#!/bin/sh\n"
        f'echo $$ > "{pid_file}"\n'
        "mkdir -p /tmp/.X11-unix\n"
        f"touch {socket_path}\n"
        "sleep 60\n",
    )
    monkeypatch.setattr(boundary_module, "probe_desktop", _desktop_launch_caps)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: str(fake_xvfb) if name == "Xvfb" else None,
    )
    monkeypatch.setattr(boundary_module, "find_gtk_python", lambda: "/nonexistent/gtk-python")
    monkeypatch.setattr(
        boundary_module,
        "_pick_display",
        lambda: (display_number, f":{display_number}"),
    )
    private_root = tmp_path / "private"
    private_root.mkdir()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    try:
        with pytest.raises(DesktopBlocked, match="failed to spawn GTK"):
            boundary_module.launch_desktop_fixture(
                config={"v": 1},
                config_path=tmp_path / "config.json",
                private_root=private_root,
                ready_file=tmp_path / "ready.json",
                log_dir=log_dir,
                startup_timeout_s=1.0,
            )
        assert pid_file.is_file()
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert wait_until(lambda: not _pid_alive(pid), 3.0)
    finally:
        if socket_path.exists():
            socket_path.unlink()
