"""Unit tests for the CU-07 typed command envelope parser and validator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from deskagent.contracts import (
    MAX_BATCH_STEPS,
    MAX_COORDINATE,
    MAX_DEPTH,
    MAX_DRAW_STROKES,
    MAX_REQUEST_BYTES,
    MAX_STRING_BYTES,
    CommandEnvelope,
    CommandEnvelopeError,
    CommandEnvelopeErrorCode,
    CommandVerb,
    parse_command_envelope,
)
from deskagent.contracts.export import SCHEMA_MODELS, check_schemas

REPO_ROOT = Path(__file__).resolve().parents[2]
VECTORS_PATH = REPO_ROOT / "tests" / "fixtures" / "command_envelope_vectors.json"


def _load_vectors() -> list[dict[str, Any]]:
    data = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
    assert data["v"] == 1
    cases: list[dict[str, Any]] = data["cases"]
    assert cases
    return cases


def _base_envelope(**overrides: Any) -> dict[str, Any]:
    env: dict[str, Any] = {
        "v": 1,
        "request": "req-prog",
        "branch": "main",
        "generation": 1,
        "target": {
            "kind": "window",
            "pid": 100,
            "window_id": 101,
            "element_token": None,
            "frame_id": None,
            "bundle_id": None,
            "tab_id": None,
        },
        "revision": 1,
        "verb": "click",
        "args": {"x": 10, "y": 20},
        "expected_change": None,
        "deadline_ms": 5000,
        "idempotency_key": "idem-prog-1",
    }
    env.update(overrides)
    return env


@pytest.mark.parametrize("case", _load_vectors(), ids=lambda c: str(c["name"]))
def test_shared_command_envelope_vectors(case: dict[str, Any]) -> None:
    raw_json = case["raw_json"]
    if case["expect"] == "accept":
        envelope = parse_command_envelope(raw_json)
        assert isinstance(envelope, CommandEnvelope)
        assert envelope.verb.value == case["expected_verb"]
        assert envelope.target.kind.value == case["expected_target_kind"]
    else:
        with pytest.raises(CommandEnvelopeError) as exc_info:
            parse_command_envelope(raw_json)
        assert exc_info.value.envelope_code.value == case["error_code"]


def test_shared_vectors_cover_required_categories() -> None:
    cases = _load_vectors()
    accepted = [c for c in cases if c["expect"] == "accept"]
    rejected = [c for c in cases if c["expect"] == "reject"]
    assert len(accepted) >= 5
    codes = {c["error_code"] for c in rejected}
    assert {
        "unknown_verb",
        "coordinate_out_of_range",
        "duplicate_key",
        "batch_too_large",
        "invalid_json",
        "non_finite_number",
        "unknown_version",
        "null_byte",
    }.issubset(codes)


def test_payload_too_large_rejected() -> None:
    padding = "a" * (MAX_REQUEST_BYTES + 1)
    raw = json.dumps(_base_envelope(verb="type_text", args={"text": padding}))
    assert len(raw.encode("utf-8")) > MAX_REQUEST_BYTES
    with pytest.raises(CommandEnvelopeError) as exc_info:
        parse_command_envelope(raw)
    assert exc_info.value.envelope_code == CommandEnvelopeErrorCode.PAYLOAD_TOO_LARGE


def test_string_too_long_rejected() -> None:
    long_text = "x" * (MAX_STRING_BYTES + 1)
    raw = json.dumps(_base_envelope(verb="type_text", args={"text": long_text}))
    assert len(raw.encode("utf-8")) <= MAX_REQUEST_BYTES
    with pytest.raises(CommandEnvelopeError) as exc_info:
        parse_command_envelope(raw)
    assert exc_info.value.envelope_code == CommandEnvelopeErrorCode.STRING_TOO_LONG


def test_depth_exceeded_rejected() -> None:
    nested: Any = 1
    for _ in range(MAX_DEPTH + 1):
        nested = [nested]
    raw = json.dumps(_base_envelope(verb="click", args={"name": nested}))
    with pytest.raises(CommandEnvelopeError) as exc_info:
        parse_command_envelope(raw)
    assert exc_info.value.envelope_code == CommandEnvelopeErrorCode.DEPTH_EXCEEDED


def test_draw_stroke_limit_boundary() -> None:
    ok_strokes = [{"path": "M 0 0 L 1 1"} for _ in range(MAX_DRAW_STROKES)]
    env = parse_command_envelope(
        json.dumps(_base_envelope(verb="draw", args={"strokes": ok_strokes}))
    )
    assert env.verb == CommandVerb.DRAW
    assert len(env.args["strokes"]) == MAX_DRAW_STROKES

    too_many = [{"path": "M 0 0 L 1 1"} for _ in range(MAX_DRAW_STROKES + 1)]
    with pytest.raises(CommandEnvelopeError) as exc_info:
        parse_command_envelope(json.dumps(_base_envelope(verb="draw", args={"strokes": too_many})))
    assert exc_info.value.envelope_code == CommandEnvelopeErrorCode.BATCH_TOO_LARGE


def test_coordinate_and_batch_constants_match_contract() -> None:
    assert MAX_BATCH_STEPS == 6
    assert MAX_DRAW_STROKES == 400
    assert MAX_COORDINATE == 16_384.0
    assert len(CommandVerb) == 16


def test_summary_excludes_raw_typed_text_and_args() -> None:
    sentinel = "SUPER_SECRET_PASSWORD_12345"
    env = parse_command_envelope(
        json.dumps(_base_envelope(verb="type_text", args={"text": sentinel}))
    )
    summary = env.summary()
    assert set(summary.keys()) == {
        "v",
        "request",
        "branch",
        "generation",
        "revision",
        "verb",
        "target_kind",
        "deadline_ms",
        "idempotency_key",
    }
    assert sentinel not in json.dumps(summary)
    assert "args" not in summary


def test_v1_schemas_unchanged_and_separate() -> None:
    assert check_schemas() == []
    assert not any("command_envelope" in name for name in SCHEMA_MODELS)


def test_canonical_args_preserved_and_desktop_frame() -> None:
    click_env = parse_command_envelope(
        json.dumps(
            _base_envelope(
                verb="click",
                args={
                    "x": -100,
                    "y": 20,
                    "count": 2,
                    "modifiers": ["cmd"],
                    "role": "button",
                    "name": "Save",
                    "ref": "e12",
                    "coordinate_frame": "desktop",
                },
            )
        )
    )
    assert click_env.args["x"] == -100
    assert click_env.args["count"] == 2
    assert click_env.args["modifiers"] == ["cmd"]
    assert click_env.args["role"] == "button"
    assert click_env.args["name"] == "Save"
    assert click_env.args["ref"] == "e12"
    assert click_env.args["coordinate_frame"] == "desktop"

    # Window-frame negative x is still rejected.
    with pytest.raises(CommandEnvelopeError) as exc_info:
        parse_command_envelope(json.dumps(_base_envelope(verb="click", args={"x": -100, "y": 20})))
    assert exc_info.value.envelope_code == CommandEnvelopeErrorCode.COORDINATE_OUT_OF_RANGE

    scroll_env = parse_command_envelope(
        json.dumps(
            _base_envelope(verb="scroll", args={"direction": "down", "amount": 1, "by": "page"})
        )
    )
    assert scroll_env.args["by"] == "page"

    zoom_env = parse_command_envelope(
        json.dumps(
            _base_envelope(
                verb="observe",
                args={
                    "x1": 0,
                    "y1": 0,
                    "x2": 200,
                    "y2": 200,
                    "max_image_dimension": 0,
                    "source_tool": "zoom",
                },
            )
        )
    )
    assert zoom_env.args["x2"] == 200
    assert zoom_env.args["max_image_dimension"] == 0
