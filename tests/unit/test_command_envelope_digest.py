"""Unit tests for CU-08 canonical command envelope digests and batch step expansion."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from deskagent.contracts.command_envelope import (
    canonical_args_digest,
    canonical_value_bytes,
    command_envelope_digest,
    expand_batch_steps,
    parse_command_envelope,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "command_envelope_digest_vectors.json"
APPROVAL_VECTOR_PATH = REPO_ROOT / "tests" / "fixtures" / "approval_display_vector.json"


def _base_envelope() -> dict[str, Any]:
    return {
        "v": 1,
        "request": "req-auth-1",
        "branch": "main",
        "generation": 2,
        "target": {
            "kind": "node",
            "pid": 100,
            "window_id": 101,
            "element_token": "snap1:1",
            "frame_id": "frame-1",
            "bundle_id": "com.example.App",
            "tab_id": "tab-1",
        },
        "revision": 3,
        "verb": "click",
        "args": {"name": "Next", "role": "AXButton"},
        "expected_change": {"kind": "state_change", "summary": "page advances"},
        "deadline_ms": 5000,
        "idempotency_key": "idem-auth-1",
    }


def _digest(obj: dict[str, Any]) -> str:
    env = parse_command_envelope(json.dumps(obj, separators=(",", ":"), ensure_ascii=False))
    return command_envelope_digest(env)


def test_shared_digest_vectors_fixture() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert fixture["v"] == 1
    assert len(fixture["cases"]) >= 6

    digests_by_name: dict[str, str] = {}
    for case in fixture["cases"]:
        env = parse_command_envelope(case["raw_json"])
        env_digest = command_envelope_digest(env)
        args_digest = canonical_args_digest(env.args)
        assert env_digest == case["envelope_sha256"], case["name"]
        assert args_digest == case["args_sha256"], case["name"]
        assert env.canonical_digest() == env_digest
        assert len(env_digest) == 64
        digests_by_name[case["name"]] = env_digest
        if "step_digests" in case:
            steps = expand_batch_steps(env)
            assert [command_envelope_digest(s) for s in steps] == case["step_digests"]

    # Integral floats and -0.0 normalize identically to ints across Python/Swift.
    assert digests_by_name["drag_int_coords"] == digests_by_name["drag_normalized_float_coords"]


def test_canonical_encoding_matches_approval_display_vector() -> None:
    import hashlib

    fixture = json.loads(APPROVAL_VECTOR_PATH.read_text(encoding="utf-8"))
    encoded = canonical_value_bytes(fixture["display"])
    assert hashlib.sha256(encoded).hexdigest() == fixture["display_sha256"]


@pytest.mark.parametrize(
    "mutator",
    [
        lambda o: o.update(request="req-auth-2"),
        lambda o: o.update(branch="alt"),
        lambda o: o.update(generation=9),
        lambda o: o.update(revision=4),
        lambda o: o.update(verb="double_click"),
        lambda o: o.update(args={"name": "Send", "role": "AXButton"}),
        lambda o: o.update(args={"name": "Next", "role": "AXLink"}),
        lambda o: o["target"].update(kind="window"),
        lambda o: o["target"].update(pid=200),
        lambda o: o["target"].update(window_id=202),
        lambda o: o["target"].update(element_token="snap1:2"),
        lambda o: o["target"].update(frame_id="frame-2"),
        lambda o: o["target"].update(bundle_id="com.example.Other"),
        lambda o: o["target"].update(tab_id="tab-2"),
        lambda o: o.update(expected_change=None),
        lambda o: o.update(expected_change={"kind": "state_change", "summary": "other"}),
        lambda o: o.update(deadline_ms=6000),
        lambda o: o.update(idempotency_key="idem-auth-2"),
    ],
)
def test_digest_changes_on_every_envelope_field_mutation(mutator: Any) -> None:
    base = _base_envelope()
    base_digest = _digest(base)
    mutated = copy.deepcopy(base)
    mutator(mutated)
    assert _digest(mutated) != base_digest


def test_summary_does_not_leak_arguments_or_typed_text() -> None:
    raw = _base_envelope()
    raw["verb"] = "type_text"
    raw["args"] = {"text": "SECRET_CANARY_RECIPIENT@example.com"}
    env = parse_command_envelope(json.dumps(raw))
    summary = json.dumps(env.summary())
    assert "SECRET_CANARY" not in summary
    assert "example.com" not in summary


def test_expand_batch_steps_inherits_target_only_when_none_and_bounds_idempotency_key() -> None:
    base = _base_envelope()
    base["verb"] = "batch"
    base["idempotency_key"] = "k" * 125
    base["args"] = {
        "steps": [
            {
                "verb": "scroll",
                "target": {
                    "kind": "none",
                    "pid": None,
                    "window_id": None,
                    "element_token": None,
                    "frame_id": None,
                    "bundle_id": None,
                    "tab_id": None,
                },
                "args": {"direction": "down"},
            },
            {
                "verb": "click",
                "target": {
                    "kind": "node",
                    "pid": 200,
                    "window_id": 202,
                    "element_token": "snap2:5",
                    "frame_id": None,
                    "bundle_id": "com.example.Mail",
                    "tab_id": None,
                },
                "args": {"name": "Send", "role": "AXButton"},
            },
        ]
    }
    env = parse_command_envelope(json.dumps(base))
    steps = expand_batch_steps(env)
    assert len(steps) == 2
    # Step 0 inherits batch target; step 1 keeps its own target.
    assert steps[0].target == env.target
    assert steps[1].target.pid == 200
    assert steps[1].target.window_id == 202
    assert steps[1].target.bundle_id == "com.example.Mail"
    # Long parent key hashes deterministically within 128 bytes.
    assert len(steps[0].idempotency_key) <= 128
    assert steps[0].idempotency_key != steps[1].idempotency_key
    assert steps[0].canonical_digest() != env.canonical_digest()
    assert steps[1].canonical_digest() != env.canonical_digest()
    assert steps[0].canonical_digest() != steps[1].canonical_digest()


def test_canonical_key_order_is_independent_of_insertion_order() -> None:
    a = {"b": 1, "a": 2, "café": True}
    b = {"café": True, "a": 2, "b": 1}
    assert canonical_value_bytes(a) == canonical_value_bytes(b)
    assert canonical_args_digest(a) == canonical_args_digest(b)


def test_expand_batch_steps_rejects_invalid_step_instead_of_skipping() -> None:
    from deskagent.contracts.command_envelope import (
        CommandEnvelope,
        CommandEnvelopeError,
        CommandTarget,
        CommandTargetKind,
        CommandVerb,
    )

    valid_step = {
        "verb": "scroll",
        "target": {
            "kind": "window",
            "pid": 100,
            "window_id": 101,
            "element_token": None,
            "frame_id": None,
            "bundle_id": "com.example.App",
            "tab_id": None,
        },
        "args": {"direction": "down"},
    }
    env = CommandEnvelope(
        v=1,
        request="req-bad-batch",
        branch="main",
        generation=1,
        target=CommandTarget(
            kind=CommandTargetKind.WINDOW,
            pid=100,
            window_id=101,
            element_token=None,
            frame_id=None,
            bundle_id=None,
            tab_id=None,
        ),
        revision=1,
        verb=CommandVerb.BATCH,
        args={"steps": ["not-an-object", valid_step]},
        expected_change=None,
        deadline_ms=5000,
        idempotency_key="idem-bad-batch",
    )
    with pytest.raises(CommandEnvelopeError):
        expand_batch_steps(env)

    missing_field = CommandEnvelope(
        v=1,
        request="req-bad-batch-2",
        branch="main",
        generation=1,
        target=CommandTarget(
            kind=CommandTargetKind.WINDOW,
            pid=100,
            window_id=101,
            element_token=None,
            frame_id=None,
            bundle_id=None,
            tab_id=None,
        ),
        revision=1,
        verb=CommandVerb.BATCH,
        args={"steps": [{"verb": "scroll", "args": {"direction": "down"}}]},
        expected_change=None,
        deadline_ms=5000,
        idempotency_key="idem-bad-batch-2",
    )
    with pytest.raises(CommandEnvelopeError):
        expand_batch_steps(missing_field)
