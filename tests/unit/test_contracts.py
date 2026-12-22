"""Ticket 01 contract tests.

Covers the canonical wire objects, strict JSON envelope, proposal schema and
local cross-field rules, intent resolution authority fields, error vocabulary,
time/UUID helpers, in-memory fakes and a deterministic 1,000-case fuzzer.
"""

from __future__ import annotations

import copy
import json
import math
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from pydantic import ValidationError

from deskagent.contracts import (
    MAX_ARGS,
    MAX_DEPTH,
    MAX_REQUEST_BYTES,
    MAX_STEPS,
    MAX_STRING_BYTES,
    PROTOCOL_VERSION,
    Check,
    CheckOp,
    Clock,
    ContractError,
    ContractValidationError,
    DepthExceededError,
    DeskAgentError,
    Driver,
    DuplicateKeyError,
    Effect,
    ErrorCode,
    FakeClock,
    FakeDriver,
    FakePlanner,
    FakeRegistry,
    FakeStopToken,
    Frame,
    Intent,
    InvalidJsonError,
    InvalidProposalError,
    Lane,
    MismatchError,
    Mode,
    Node,
    NonFiniteNumberError,
    NullByteError,
    Observation,
    PayloadTooLargeError,
    Planner,
    Proposal,
    Recorder,
    RegisteredSpec,
    Registry,
    Result,
    ResultEffect,
    ResultStatus,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    StaleObservationError,
    Step,
    StepOp,
    StopRequested,
    StopToken,
    StringTooLongError,
    Task,
    TaskNotVerifiableError,
    UnavailableError,
    UnknownVersionError,
    Verdict,
    VerdictState,
    default_effect_for_op,
    format_rfc3339_utc,
    new_uuid4,
    parse_check,
    parse_frame,
    parse_intent,
    parse_observation,
    parse_proposal,
    parse_result,
    parse_rfc3339_utc,
    parse_scope,
    parse_slot,
    parse_task,
    parse_verdict,
    resolve_intent,
    strict_json_loads,
    task_allows_writes,
    validate_proposal_for,
    validate_rfc3339_utc,
    validate_step_context,
)
from deskagent.contracts.export import build_schemas, check_schemas
from deskagent.contracts.types import (
    WireModel,
    is_opaque_id,
    is_resource_ref,
    is_secret_ref,
    parse_wire,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "schemas" / "v1"
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "proposal_fill.json"

TASK_ID = "11111111-1111-4111-8111-111111111111"
SCOPE_ID = "22222222-2222-4222-a222-222222222222"
RUN_ID = "33333333-3333-4333-9333-333333333333"
ACTION_ID = "44444444-4444-4444-b444-444444444444"
OTHER_ID = "55555555-5555-4555-9555-555555555555"


# ---------------------------------------------------------------------------
# Schema and fixture helpers
# ---------------------------------------------------------------------------


def _load_schema(name: str) -> dict[str, Any]:
    raw: Any = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
    return cast(dict[str, Any], raw)


def _schema_errors(schema: dict[str, Any], instance: Any) -> list[str]:
    validator = Draft202012Validator(schema)
    return [error.message for error in validator.iter_errors(instance)]


def _assert_schema_valid(schema: dict[str, Any], instance: Any) -> None:
    errors = _schema_errors(schema, instance)
    assert errors == [], errors


def _assert_schema_invalid(schema: dict[str, Any], instance: Any) -> None:
    assert _schema_errors(schema, instance), f"schema unexpectedly accepted {instance!r}"


def _json(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Canonical example builders
# ---------------------------------------------------------------------------


def _slot_text() -> dict[str, Any]:
    return {"kind": "text", "value": "hello", "origin": "user"}


def _slot_int() -> dict[str, Any]:
    return {"kind": "int", "value": 3, "origin": "user"}


def _slot_bool() -> dict[str, Any]:
    return {"kind": "bool", "value": True, "origin": "trusted_read"}


def _slot_resource() -> dict[str, Any]:
    return {"kind": "resource", "value": "doc:1", "origin": "trusted_read"}


def _slot_secret_ref() -> dict[str, Any]:
    return {"kind": "secret_ref", "value": "vault:item-1", "origin": "trusted_read"}


def _check_eq() -> dict[str, Any]:
    return {
        "reader": "reader1",
        "subject": "doc:1",
        "field": "title",
        "op": "eq",
        "expected_slot": "query",
    }


def _check_exists() -> dict[str, Any]:
    return {
        "reader": "reader1",
        "subject": "doc:1",
        "field": "title",
        "op": "exists",
        "expected_slot": None,
    }


def _node() -> dict[str, Any]:
    return {
        "ref": "n4",
        "role": "button",
        "label": "Submit",
        "enabled": True,
        "visible": True,
        "bounds": [10, 20, 100, 30],
        "actions": ["click"],
    }


def _frame() -> dict[str, Any]:
    return {
        "v": 1,
        "id": "f1",
        "encoded_width": 800,
        "encoded_height": 600,
        "crop_origin": [0, 0],
        "source_width": 1920,
        "source_height": 1080,
        "window_id": "win:1",
        "scale": 1.5,
    }


def _observation() -> dict[str, Any]:
    return {
        "v": 1,
        "id": "o7",
        "run_id": RUN_ID,
        "lane": "browser",
        "scope_id": SCOPE_ID,
        "surface": "page",
        "revision": 3,
        "observed_ns": 1000,
        "nodes": [_node()],
        "facts": {
            "title": "Hello",
            "count": 2,
            "ok": True,
            "ratio": 1.5,
            "empty": None,
        },
        "frame_id": "f1",
    }


def _scope() -> dict[str, Any]:
    return {
        "v": 1,
        "id": SCOPE_ID,
        "account": "acct-1",
        "roots": ["/work"],
        "origins": ["https://example.com"],
        "windows": ["win:1"],
        "policy_rev": 1,
    }


def _task() -> dict[str, Any]:
    return {
        "v": 1,
        "id": TASK_ID,
        "profile": "default",
        "goal": "Fill the form",
        "scope_id": SCOPE_ID,
        "slots": {"query": _slot_text()},
        "checks": [_check_eq()],
        "allow": ["op1", "skill1"],
        "deadline_ms": 5000,
    }


def _verdict() -> dict[str, Any]:
    return {
        "state": "pass",
        "check_id": "c1",
        "evidence_ref": "evidence:1",
        "observed_ns": 1234,
    }


def _intent() -> dict[str, Any]:
    return {
        "run_id": RUN_ID,
        "action_id": ACTION_ID,
        "epoch": 2,
        "lane": "browser",
        "op": "fill",
        "target": "n4",
        "bindings": {"value": "hello"},
        "scope_id": SCOPE_ID,
        "revision": 3,
        "before": [_check_eq()],
        "after": [_check_exists()],
        "effect": "draft",
        "deadline_ns": 9_000_000,
    }


def _result() -> dict[str, Any]:
    return {
        "action_id": ACTION_ID,
        "status": "ok",
        "code": "OK",
        "effect": "confirmed",
        "evidence_ref": "evidence:1",
    }


def _step_click(target: str = "n4") -> dict[str, Any]:
    return {"op": "click", "target": target, "args": [], "x": None, "y": None}


def _step_fill(target: str = "n4", slot: str = "query", name: str = "value") -> dict[str, Any]:
    return {
        "op": "fill",
        "target": target,
        "args": [{"name": name, "slot": slot}],
        "x": None,
        "y": None,
    }


def _step_press(target: str = "n4", slot: str = "key_tab") -> dict[str, Any]:
    return {
        "op": "press",
        "target": target,
        "args": [{"name": "key", "slot": slot}],
        "x": None,
        "y": None,
    }


def _step_scroll(target: str = "n4", slot: str = "delta_pos1") -> dict[str, Any]:
    return {
        "op": "scroll",
        "target": target,
        "args": [{"name": "delta", "slot": slot}],
        "x": None,
        "y": None,
    }


def _step_point(target: str = "f1", x: Any = 10, y: Any = 20) -> dict[str, Any]:
    return {"op": "point", "target": target, "args": [], "x": x, "y": y}


def _step_invoke(
    target: str = "op1",
    args: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "op": "invoke",
        "target": target,
        "args": [] if args is None else args,
        "x": None,
        "y": None,
    }


def _step_inspect(target: str = "n4") -> dict[str, Any]:
    return {"op": "inspect", "target": target, "args": [], "x": None, "y": None}


def _step_run_skill(
    target: str = "skill1",
    args: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "op": "run_skill",
        "target": target,
        "args": [] if args is None else args,
        "x": None,
        "y": None,
    }


def _proposal(
    mode: str,
    steps: list[dict[str, Any]],
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "v": 1,
        "observation": "o7",
        "mode": mode,
        "message": message,
        "steps": steps,
    }


def _proposal_act_fill() -> dict[str, Any]:
    return _proposal("act", [_step_fill()])


def _proposal_act_click() -> dict[str, Any]:
    return _proposal("act", [_step_click()])


def _proposal_act_press() -> dict[str, Any]:
    return _proposal("act", [_step_press()])


def _proposal_act_scroll() -> dict[str, Any]:
    return _proposal("act", [_step_scroll()])


def _proposal_act_point() -> dict[str, Any]:
    return _proposal("act", [_step_point()])


def _proposal_act_invoke() -> dict[str, Any]:
    args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    return _proposal("act", [_step_invoke("op1", args)])


def _proposal_observe() -> dict[str, Any]:
    return _proposal("observe", [_step_inspect()])


def _proposal_skill() -> dict[str, Any]:
    args = [{"name": "p", "slot": "slot_p"}, {"name": "q", "slot": "slot_q"}]
    return _proposal("skill", [_step_run_skill("skill1", args)])


def _proposal_clarify() -> dict[str, Any]:
    return _proposal("clarify", [], "Which account?")


def _proposal_finish() -> dict[str, Any]:
    return _proposal("finish", [], "All done")


def _proposal_finish_null() -> dict[str, Any]:
    return _proposal("finish", [], None)


def _parse_node(payload: str | bytes | bytearray) -> Node:
    return parse_wire(Node, payload)


PROPOSAL_FACTORIES: tuple[tuple[str, Callable[[], dict[str, Any]]], ...] = (
    ("act-fill", _proposal_act_fill),
    ("act-click", _proposal_act_click),
    ("act-press", _proposal_act_press),
    ("act-scroll", _proposal_act_scroll),
    ("act-point", _proposal_act_point),
    ("act-invoke", _proposal_act_invoke),
    ("observe", _proposal_observe),
    ("skill", _proposal_skill),
    ("clarify", _proposal_clarify),
    ("finish", _proposal_finish),
    ("finish-null", _proposal_finish_null),
)


@dataclass(frozen=True)
class WireCase:
    filename: str
    factory: Callable[[], dict[str, Any]]
    model: type[WireModel]
    parser: Callable[[str | bytes | bytearray], WireModel]


WIRE_CASES: tuple[WireCase, ...] = (
    WireCase("task.json", _task, Task, parse_task),
    WireCase("slot.json", _slot_text, Slot, parse_slot),
    WireCase("check.json", _check_eq, Check, parse_check),
    WireCase("node.json", _node, Node, _parse_node),
    WireCase("frame.json", _frame, Frame, parse_frame),
    WireCase("observation.json", _observation, Observation, parse_observation),
    WireCase("scope.json", _scope, Scope, parse_scope),
    WireCase("verdict.json", _verdict, Verdict, parse_verdict),
    WireCase("proposal.json", _proposal_act_fill, Proposal, parse_proposal),
    WireCase("intent.json", _intent, Intent, parse_intent),
    WireCase("result.json", _result, Result, parse_result),
)

VERSIONED_FILENAMES = {
    "task.json",
    "observation.json",
    "frame.json",
    "scope.json",
    "proposal.json",
}
VERSIONED_CASES: tuple[WireCase, ...] = tuple(
    case for case in WIRE_CASES if case.filename in VERSIONED_FILENAMES
)


def _assert_model_rejected(
    model: type[WireModel],
    parser: Callable[[str | bytes | bytearray], WireModel],
    obj: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(obj)
    with pytest.raises(ContractError):
        parser(_json(obj))


def _assert_proposal_rejected(obj: dict[str, Any], *, schema_should_reject: bool = False) -> None:
    if schema_should_reject:
        _assert_schema_invalid(_load_schema("proposal.json"), obj)
    with pytest.raises(ValidationError):
        Proposal.model_validate(obj)
    with pytest.raises(InvalidProposalError):
        parse_proposal(_json(obj))


def _assert_wire_model_rejected(case: WireCase, obj: dict[str, Any]) -> None:
    _assert_model_rejected(case.model, case.parser, obj)


# ---------------------------------------------------------------------------
# Schema artifacts and round-trips
# ---------------------------------------------------------------------------


def test_schema_artifacts_are_valid_2020_12_and_current() -> None:
    expected = build_schemas()
    assert check_schemas() == []
    assert build_schemas() == expected
    for filename, text in expected.items():
        path = SCHEMA_DIR / filename
        assert path.read_text(encoding="utf-8") == text
        schema: Any = json.loads(text)
        assert isinstance(schema, dict)
        checked_schema = (
            cast(dict[str, Any], schema["input_schema"])
            if filename == "propose.tool.json"
            else schema
        )
        assert checked_schema.get("$schema") == "https://json-schema.org/draft/2020-12/schema"
        Draft202012Validator.check_schema(checked_schema)
    tool = _load_schema("propose.tool.json")
    assert tool["name"] == "propose"
    assert tool["input_schema"] == _load_schema("proposal.json")


def test_contract_constants() -> None:
    assert PROTOCOL_VERSION == 1
    assert MAX_REQUEST_BYTES == 64 * 1024
    assert MAX_STRING_BYTES == 4096
    assert MAX_DEPTH == 12
    assert MAX_STEPS == 3
    assert MAX_ARGS == 12


def test_ticket_fixture_roundtrip() -> None:
    payload = FIXTURE_PATH.read_bytes()
    raw: Any = json.loads(payload)
    expected = {
        "v": 1,
        "observation": "o7",
        "mode": "act",
        "message": None,
        "steps": [
            {
                "op": "fill",
                "target": "n4",
                "args": [{"name": "value", "slot": "query"}],
                "x": None,
                "y": None,
            }
        ],
    }
    assert raw == expected
    proposal_schema = _load_schema("proposal.json")
    tool = _load_schema("propose.tool.json")
    _assert_schema_valid(proposal_schema, raw)
    _assert_schema_valid(cast(dict[str, Any], tool["input_schema"]), raw)
    parsed = parse_proposal(payload)
    model = Proposal.model_validate(expected)
    assert parsed == model
    assert parsed.model_dump(mode="json") == expected
    assert Proposal.model_validate_json(payload) == model
    assert parsed.tool_name == "propose"


@pytest.mark.parametrize(("case", "factory"), PROPOSAL_FACTORIES)
def test_proposal_schema_and_pydantic_roundtrip(
    case: str,
    factory: Callable[[], dict[str, Any]],
) -> None:
    del case
    obj = factory()
    proposal_schema = _load_schema("proposal.json")
    tool = _load_schema("propose.tool.json")
    _assert_schema_valid(proposal_schema, obj)
    _assert_schema_valid(cast(dict[str, Any], tool["input_schema"]), obj)
    model = Proposal.model_validate(obj)
    assert model.model_dump(mode="json") == obj
    encoded = _json(obj)
    assert parse_proposal(encoded) == model
    assert Proposal.model_validate_json(encoded) == model
    assert Proposal.model_validate_json(encoded.encode("utf-8")) == model


@pytest.mark.parametrize("case", WIRE_CASES, ids=lambda item: item.filename)
def test_wire_model_schema_and_pydantic_roundtrip(case: WireCase) -> None:
    obj = case.factory()
    schema = _load_schema(case.filename)
    _assert_schema_valid(schema, obj)
    model = case.model.model_validate(obj)
    assert model.model_dump(mode="json") == obj
    encoded = _json(obj)
    assert case.parser(encoded) == model
    assert case.model.model_validate_json(encoded) == model
    assert case.model.model_validate_json(encoded.encode("utf-8")) == model


# ---------------------------------------------------------------------------
# Version, duplicate key, extra key, missing field and envelope rejections
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", VERSIONED_CASES, ids=lambda item: item.filename)
def test_stale_or_unknown_versions_rejected(case: WireCase) -> None:
    schema = _load_schema(case.filename)
    for bad in (0, 2, 3, "1", None, True, False):
        obj = case.factory()
        obj["v"] = bad
        _assert_schema_invalid(schema, obj)
        with pytest.raises(ValidationError):
            case.model.model_validate(obj)
        payload = _json(obj)
        with pytest.raises(UnknownVersionError):
            case.parser(payload)
        with pytest.raises(UnknownVersionError):
            case.model.model_validate_json(payload)
    # JSON Schema treats 1.0 as integer 1; strict layers still reject it.
    float_obj = case.factory()
    float_obj["v"] = 1.0
    with pytest.raises(ValidationError):
        case.model.model_validate(float_obj)
    with pytest.raises(UnknownVersionError):
        case.parser(_json(float_obj))
    with pytest.raises(UnknownVersionError):
        case.model.model_validate_json(_json(float_obj))


def test_duplicate_step_arg_names_rejected() -> None:
    duplicate_invoke = _step_invoke(
        "op1",
        [{"name": "a", "slot": "slot_a"}, {"name": "a", "slot": "slot_b"}],
    )
    _assert_proposal_rejected(_proposal("act", [duplicate_invoke]))
    duplicate_fill = {
        "op": "fill",
        "target": "n4",
        "args": [{"name": "value", "slot": "query"}, {"name": "value", "slot": "query"}],
        "x": None,
        "y": None,
    }
    _assert_proposal_rejected(_proposal("act", [duplicate_fill]))
    duplicate_skill = _step_run_skill(
        "skill1",
        [{"name": "p", "slot": "slot_p"}, {"name": "p", "slot": "slot_q"}],
    )
    _assert_proposal_rejected(_proposal("skill", [duplicate_skill]))


def test_duplicate_json_keys_rejected() -> None:
    payloads = [
        '{"v":1,"v":1,"observation":"o7","mode":"finish","message":null,"steps":[]}',
        (
            '{"v":1,"observation":"o7","mode":"act","message":null,"steps":'
            '[{"op":"click","target":"n4","args":[],"x":null,"y":null,"x":null}]}'
        ),
        (
            '{"v":1,"observation":"o7","mode":"act","message":null,"steps":'
            '[{"op":"click","target":"n4","args":[{"name":"value","name":"value",'
            '"slot":"query"}],"x":null,"y":null}]}'
        ),
    ]
    for payload in payloads:
        with pytest.raises(DuplicateKeyError):
            strict_json_loads(payload)
        with pytest.raises(DuplicateKeyError):
            parse_proposal(payload)
        with pytest.raises(DuplicateKeyError):
            Proposal.model_validate_json(payload)


@pytest.mark.parametrize("case", WIRE_CASES, ids=lambda item: item.filename)
def test_extra_keys_rejected(case: WireCase) -> None:
    obj = case.factory()
    obj["unexpected"] = "nope"
    _assert_schema_invalid(_load_schema(case.filename), obj)
    _assert_wire_model_rejected(case, obj)


@pytest.mark.parametrize(
    "key",
    [
        "risk",
        "check",
        "authorization",
        "identity",
        "run_id",
        "action_id",
        "epoch",
        "lane",
        "scope_id",
        "revision",
        "before",
        "after",
        "effect",
        "deadline_ns",
    ],
)
def test_proposal_rejects_claims_and_authority_fields(key: str) -> None:
    obj = _proposal_act_fill()
    obj[key] = "forged"
    _assert_proposal_rejected(obj, schema_should_reject=True)


def test_nested_extra_keys_rejected() -> None:
    step_extra = _proposal_act_fill()
    step_extra["steps"][0]["extra"] = True
    _assert_proposal_rejected(step_extra, schema_should_reject=True)
    arg_extra = _proposal_act_fill()
    arg_extra["steps"][0]["args"][0]["extra"] = True
    _assert_proposal_rejected(arg_extra, schema_should_reject=True)
    observation = _observation()
    observation["nodes"][0]["extra"] = 1
    _assert_schema_invalid(_load_schema("observation.json"), observation)
    _assert_model_rejected(Observation, parse_observation, observation)
    task = _task()
    task["slots"]["query"]["extra"] = 1
    _assert_schema_invalid(_load_schema("task.json"), task)
    _assert_model_rejected(Task, parse_task, task)
    check = _check_eq()
    check["extra"] = 1
    _assert_schema_invalid(_load_schema("check.json"), check)
    _assert_model_rejected(Check, parse_check, check)


@pytest.mark.parametrize("case", WIRE_CASES, ids=lambda item: item.filename)
def test_missing_required_fields_rejected(case: WireCase) -> None:
    obj = case.factory()
    schema = _load_schema(case.filename)
    required: Any = schema.get("required", [])
    assert isinstance(required, list)
    for field in required:
        mutated = copy.deepcopy(obj)
        del mutated[field]
        _assert_schema_invalid(schema, mutated)
        with pytest.raises(ValidationError):
            case.model.model_validate(mutated)
        with pytest.raises(ContractError):
            case.parser(_json(mutated))


def test_explicit_nullable_fields_required_in_nested_objects() -> None:
    proposal_schema = _load_schema("proposal.json")
    base = _proposal_act_fill()
    for field in ("x", "y", "args", "op", "target"):
        obj = copy.deepcopy(base)
        del obj["steps"][0][field]
        _assert_schema_invalid(proposal_schema, obj)
        _assert_proposal_rejected(obj)
    for field in ("name", "slot"):
        obj = copy.deepcopy(base)
        del obj["steps"][0]["args"][0][field]
        _assert_schema_invalid(proposal_schema, obj)
        _assert_proposal_rejected(obj)

    check = _check_eq()
    del check["expected_slot"]
    _assert_schema_invalid(_load_schema("check.json"), check)
    _assert_model_rejected(Check, parse_check, check)

    node = _node()
    del node["bounds"]
    _assert_schema_invalid(_load_schema("node.json"), node)
    _assert_model_rejected(Node, _parse_node, node)

    observation = _observation()
    del observation["frame_id"]
    _assert_schema_invalid(_load_schema("observation.json"), observation)
    _assert_model_rejected(Observation, parse_observation, observation)

    verdict = _verdict()
    del verdict["evidence_ref"]
    _assert_schema_invalid(_load_schema("verdict.json"), verdict)
    _assert_model_rejected(Verdict, parse_verdict, verdict)

    result = _result()
    del result["evidence_ref"]
    _assert_schema_invalid(_load_schema("result.json"), result)
    _assert_model_rejected(Result, parse_result, result)


@pytest.mark.parametrize("x,y", [(True, 0), (0, False), (True, True), (False, False)])
def test_booleans_rejected_as_point_coordinates(x: Any, y: Any) -> None:
    obj = _proposal("act", [_step_point(x=x, y=y)])
    _assert_schema_invalid(_load_schema("proposal.json"), obj)
    _assert_proposal_rejected(obj)


def test_booleans_rejected_in_integer_positions() -> None:
    node = _node()
    node["bounds"] = [True, 0, 10, 10]
    _assert_schema_invalid(_load_schema("node.json"), node)
    _assert_model_rejected(Node, _parse_node, node)

    frame = _frame()
    frame["crop_origin"] = [True, 0]
    _assert_schema_invalid(_load_schema("frame.json"), frame)
    _assert_model_rejected(Frame, parse_frame, frame)

    frame_width = _frame()
    frame_width["encoded_width"] = True
    _assert_schema_invalid(_load_schema("frame.json"), frame_width)
    _assert_model_rejected(Frame, parse_frame, frame_width)

    task = _task()
    task["deadline_ms"] = True
    _assert_schema_invalid(_load_schema("task.json"), task)
    _assert_model_rejected(Task, parse_task, task)

    observation = _observation()
    observation["revision"] = True
    _assert_schema_invalid(_load_schema("observation.json"), observation)
    _assert_model_rejected(Observation, parse_observation, observation)

    intent = _intent()
    intent["epoch"] = True
    _assert_schema_invalid(_load_schema("intent.json"), intent)
    _assert_model_rejected(Intent, parse_intent, intent)

    intent_deadline = _intent()
    intent_deadline["deadline_ns"] = False
    _assert_schema_invalid(_load_schema("intent.json"), intent_deadline)
    _assert_model_rejected(Intent, parse_intent, intent_deadline)


BAD_PATH_LIKE_VALUES = (
    "/etc/passwd",
    "../escape",
    "C:\\Windows\\system32",
    "https://example.com",
    "http://localhost:8080/x",
    "#submit",
    "[data-testid=go]",
    "button > span",
    "a b",
    "..",
    ".",
)


@pytest.mark.parametrize("bad", BAD_PATH_LIKE_VALUES)
def test_path_literals_urls_and_selectors_rejected_in_target_and_observation(bad: str) -> None:
    proposal_schema = _load_schema("proposal.json")
    target_obj = _proposal("act", [_step_click(target=bad)])
    _assert_schema_invalid(proposal_schema, target_obj)
    _assert_proposal_rejected(target_obj)
    observation_obj = _proposal_act_fill()
    observation_obj["observation"] = bad
    _assert_schema_invalid(proposal_schema, observation_obj)
    _assert_proposal_rejected(observation_obj)


def test_dotdot_inside_opaque_ids_rejected_by_strict_layers() -> None:
    target_obj = _proposal("act", [_step_click(target="n..4")])
    with pytest.raises(ValidationError):
        Proposal.model_validate(target_obj)
    with pytest.raises(InvalidProposalError):
        parse_proposal(_json(target_obj))
    observation_obj = _proposal_act_fill()
    observation_obj["observation"] = "o..7"
    with pytest.raises(ValidationError):
        Proposal.model_validate(observation_obj)
    with pytest.raises(InvalidProposalError):
        parse_proposal(_json(observation_obj))


def test_opaque_identifier_helpers() -> None:
    for good in ("n4", "o7", "page", "a.b", "A-1", "x" * 64):
        assert is_opaque_id(good) is True
    for bad in ("", "../x", "a..b", "https://x", "#id", "a b", "x" * 65, ".hidden", "-bad"):
        assert is_opaque_id(bad) is False
    for good in ("doc:1", "evidence:1", "a.b-c_d"):
        assert is_resource_ref(good) is True
    for bad in ("", "../x", "a..b", "https://example.com", "a/b", "a b", "x" * 129):
        assert is_resource_ref(bad) is False
    for good in ("vault:item-1", "secret.ref"):
        assert is_secret_ref(good) is True
    for bad in ("", "../x", "a..b", "https://example.com", "a b", "x" * 129):
        assert is_secret_ref(bad) is False


def test_payload_over_64kib_rejected() -> None:
    over = '{"x":"' + "a" * MAX_REQUEST_BYTES + '"}'
    with pytest.raises(PayloadTooLargeError):
        strict_json_loads(over)
    with pytest.raises(PayloadTooLargeError):
        strict_json_loads(over.encode("utf-8"))
    with pytest.raises(PayloadTooLargeError):
        strict_json_loads(bytearray(over.encode("utf-8")))

    exact = '{"x":1}' + " " * (MAX_REQUEST_BYTES - len('{"x":1}'))
    assert len(exact.encode("utf-8")) == MAX_REQUEST_BYTES
    assert strict_json_loads(exact) == {"x": 1}
    with pytest.raises(PayloadTooLargeError):
        strict_json_loads(exact + " ")

    multibyte = '{"x":"' + "é" * 40000 + '"}'
    assert len(multibyte) < MAX_REQUEST_BYTES
    assert len(multibyte.encode("utf-8")) > MAX_REQUEST_BYTES
    with pytest.raises(PayloadTooLargeError):
        strict_json_loads(multibyte)

    huge_proposal = _json(_proposal("finish", [], "x" * (MAX_REQUEST_BYTES + 1)))
    with pytest.raises(PayloadTooLargeError):
        parse_proposal(huge_proposal)
    with pytest.raises(PayloadTooLargeError):
        Proposal.model_validate_json(huge_proposal)


def test_serialized_object_over_64kib_rejected() -> None:
    obj = _observation()
    obj["nodes"] = [
        {
            "ref": f"n{index}",
            "role": "button",
            "label": "x" * 4000,
            "enabled": True,
            "visible": True,
            "bounds": None,
            "actions": [],
        }
        for index in range(20)
    ]
    payload = _json(obj)
    assert len(payload.encode("utf-8")) > MAX_REQUEST_BYTES
    with pytest.raises(ValidationError):
        Observation.model_validate(obj)
    with pytest.raises(PayloadTooLargeError):
        parse_observation(payload)
    with pytest.raises(PayloadTooLargeError):
        Observation.model_validate_json(payload)


def test_string_over_4096_utf8_bytes_rejected() -> None:
    ok = "é" * 2048
    assert len(ok.encode("utf-8")) == MAX_STRING_BYTES
    assert strict_json_loads(json.dumps({"x": ok})) == {"x": ok}

    too_long = "é" * 2049
    assert len(too_long.encode("utf-8")) > MAX_STRING_BYTES
    with pytest.raises(StringTooLongError):
        strict_json_loads(json.dumps({"x": too_long}))
    with pytest.raises(StringTooLongError):
        strict_json_loads(json.dumps({"x": "a" * (MAX_STRING_BYTES + 1)}))
    with pytest.raises(StringTooLongError):
        strict_json_loads('{"' + "k" * (MAX_STRING_BYTES + 1) + '":1}')

    obj = _proposal("finish", [], too_long)
    with pytest.raises(ValidationError):
        Proposal.model_validate(obj)
    payload = _json(obj)
    with pytest.raises(StringTooLongError):
        parse_proposal(payload)
    with pytest.raises(StringTooLongError):
        Proposal.model_validate_json(payload)


def test_depth_over_12_rejected() -> None:
    ok_lists = "[" * MAX_DEPTH + "1" + "]" * MAX_DEPTH
    assert isinstance(strict_json_loads(ok_lists), list)
    too_deep_lists = "[" * (MAX_DEPTH + 1) + "1" + "]" * (MAX_DEPTH + 1)
    with pytest.raises(DepthExceededError):
        strict_json_loads(too_deep_lists)

    def nested_dicts(depth: int) -> str:
        return '{"a":' * depth + "1" + "}" * depth

    assert isinstance(strict_json_loads(nested_dicts(MAX_DEPTH)), dict)
    with pytest.raises(DepthExceededError):
        strict_json_loads(nested_dicts(MAX_DEPTH + 1))

    deep = "[" * (MAX_DEPTH + 1) + "]" * (MAX_DEPTH + 1)
    payload = (
        '{"v":1,"observation":"o7","mode":"finish","message":null,"steps":[],"extra":' + deep + "}"
    )
    with pytest.raises(DepthExceededError):
        parse_proposal(payload)
    with pytest.raises(DepthExceededError):
        Proposal.model_validate_json(payload)


def test_nul_rejected() -> None:
    with pytest.raises(NullByteError):
        strict_json_loads('{"x":"a\x00b"}')
    with pytest.raises(NullByteError):
        strict_json_loads('{"x":"a\\u0000b"}')
    with pytest.raises(NullByteError):
        strict_json_loads('{"a\x00b":1}')

    obj = _proposal("finish", [], "bad\x00text")
    with pytest.raises(ValidationError):
        Proposal.model_validate(obj)
    literal_payload = (
        '{"v":1,"observation":"o7","mode":"finish","message":"bad\x00text","steps":[]}'
    )
    escaped_payload = (
        '{"v":1,"observation":"o7","mode":"finish","message":"bad\\u0000text","steps":[]}'
    )
    for payload in (literal_payload, escaped_payload):
        with pytest.raises(NullByteError):
            parse_proposal(payload)
        with pytest.raises(NullByteError):
            Proposal.model_validate_json(payload)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
def test_non_finite_numbers_rejected(token: str) -> None:
    payload = (
        '{"v":1,"observation":"o7","mode":"finish","message":null,"steps":[],"x":' + token + "}"
    )
    with pytest.raises(NonFiniteNumberError):
        strict_json_loads(payload)
    with pytest.raises(NonFiniteNumberError):
        parse_proposal(payload)
    with pytest.raises(NonFiniteNumberError):
        Proposal.model_validate_json(payload)


def test_non_finite_floats_rejected_in_models() -> None:
    for bad in (float("nan"), float("inf"), float("-inf")):
        observation = _observation()
        observation["facts"]["ratio"] = bad
        with pytest.raises(ValidationError):
            Observation.model_validate(observation)
        with pytest.raises(NonFiniteNumberError):
            parse_observation(_json(observation))
        frame = _frame()
        frame["scale"] = bad
        with pytest.raises(ValidationError):
            Frame.model_validate(frame)
        with pytest.raises(NonFiniteNumberError):
            parse_frame(_json(frame))


def test_invalid_json_and_utf8_rejected() -> None:
    for payload in ("{", "[]", "null", "123", '"text"'):
        with pytest.raises(InvalidJsonError):
            parse_proposal(payload)
    with pytest.raises(InvalidJsonError):
        strict_json_loads(b"\xff")
    with pytest.raises(InvalidJsonError):
        parse_proposal(b"\xff")
    with pytest.raises(InvalidJsonError):
        Proposal.model_validate_json("{")
    with pytest.raises(InvalidJsonError):
        Proposal.model_validate_json(b"\xff")


# ---------------------------------------------------------------------------
# Proposal mode, step shape and local context checks
# ---------------------------------------------------------------------------


def test_proposal_mode_step_message_rules() -> None:
    schema = _load_schema("proposal.json")
    valid_cases = [
        _proposal("act", [_step_click()]),
        _proposal("act", [_step_click(), _step_fill(), _step_point()]),
        _proposal("observe", [_step_inspect()]),
        _proposal("skill", [_step_run_skill()]),
        _proposal("clarify", [], "Which account?"),
        _proposal("finish", [], None),
        _proposal("finish", [], "Done"),
    ]
    for obj in valid_cases:
        _assert_schema_valid(schema, obj)
        model = Proposal.model_validate(obj)
        assert parse_proposal(_json(obj)) == model

    invalid_cases = [
        _proposal("act", []),
        _proposal("act", [_step_click(), _step_click(), _step_click(), _step_click()]),
        _proposal("act", [_step_inspect()]),
        _proposal("act", [_step_run_skill()]),
        _proposal("act", [_step_click()], "not allowed"),
        _proposal("observe", []),
        _proposal("observe", [_step_click()]),
        _proposal("observe", [_step_inspect(), _step_inspect()]),
        _proposal("observe", [_step_inspect()], "not allowed"),
        _proposal("skill", []),
        _proposal("skill", [_step_inspect()]),
        _proposal("skill", [_step_run_skill(), _step_run_skill()]),
        _proposal("skill", [_step_run_skill()], "not allowed"),
        _proposal("clarify", [_step_inspect()], "question"),
        _proposal("clarify", [], None),
        _proposal("clarify", [], ""),
        _proposal("clarify", [], "   "),
        _proposal("finish", [_step_click()], "done"),
        _proposal("finish", [_step_click()], None),
    ]
    for obj in invalid_cases:
        _assert_proposal_rejected(obj)

    for bad_mode in ("bogus", "ACT", "", None, 1):
        obj = _proposal_act_fill()
        obj["mode"] = bad_mode
        _assert_schema_invalid(schema, obj)
        _assert_proposal_rejected(obj)

    assert Mode.ACT.value == "act"
    assert Mode.OBSERVE.value == "observe"
    assert Mode.SKILL.value == "skill"
    assert Mode.CLARIFY.value == "clarify"
    assert Mode.FINISH.value == "finish"


def _mode_for_op(op: str) -> str:
    if op == "inspect":
        return "observe"
    if op == "run_skill":
        return "skill"
    return "act"


def test_proposal_step_shape_rules() -> None:
    schema = _load_schema("proposal.json")
    valid_steps = [
        _step_click(),
        _step_fill(),
        _step_press(),
        _step_scroll(),
        _step_point(),
        _step_invoke(),
        _step_inspect(),
        _step_run_skill(),
        _step_point(x=0, y=0),
    ]
    for step in valid_steps:
        obj = _proposal(_mode_for_op(str(step["op"])), [step])
        _assert_schema_valid(schema, obj)
        assert parse_proposal(_json(obj)) == Proposal.model_validate(obj)

    invalid_steps: list[dict[str, Any]] = [
        {
            "op": "click",
            "target": "n4",
            "args": [{"name": "x", "slot": "query"}],
            "x": None,
            "y": None,
        },
        {"op": "click", "target": "n4", "args": [], "x": 1, "y": None},
        {"op": "click", "target": "n4", "args": [], "x": None, "y": 0},
        {
            "op": "inspect",
            "target": "n4",
            "args": [{"name": "x", "slot": "query"}],
            "x": None,
            "y": None,
        },
        {"op": "inspect", "target": "n4", "args": [], "x": 1, "y": None},
        {"op": "point", "target": "f1", "args": [{"name": "x", "slot": "query"}], "x": 1, "y": 1},
        {"op": "point", "target": "f1", "args": [], "x": None, "y": 1},
        {"op": "point", "target": "f1", "args": [], "x": 1, "y": None},
        {"op": "point", "target": "f1", "args": [], "x": -1, "y": 0},
        {"op": "point", "target": "f1", "args": [], "x": True, "y": 0},
        {"op": "point", "target": "f1", "args": [], "x": 0, "y": False},
        {"op": "point", "target": "f1", "args": [], "x": 1.0, "y": 0},
        {"op": "fill", "target": "n4", "args": [], "x": None, "y": None},
        {
            "op": "fill",
            "target": "n4",
            "args": [{"name": "other", "slot": "query"}],
            "x": None,
            "y": None,
        },
        {
            "op": "fill",
            "target": "n4",
            "args": [{"name": "value", "slot": "query"}, {"name": "extra", "slot": "query"}],
            "x": None,
            "y": None,
        },
        {
            "op": "fill",
            "target": "n4",
            "args": [{"name": "value", "slot": "query"}],
            "x": 1,
            "y": None,
        },
        {
            "op": "press",
            "target": "n4",
            "args": [{"name": "value", "slot": "query"}],
            "x": None,
            "y": None,
        },
        {"op": "press", "target": "n4", "args": [], "x": None, "y": None},
        {
            "op": "press",
            "target": "n4",
            "args": [{"name": "key", "slot": "key_slot"}],
            "x": None,
            "y": 1,
        },
        {
            "op": "scroll",
            "target": "n4",
            "args": [{"name": "key", "slot": "delta_slot"}],
            "x": None,
            "y": None,
        },
        {"op": "scroll", "target": "n4", "args": [], "x": None, "y": None},
        {
            "op": "scroll",
            "target": "n4",
            "args": [{"name": "delta", "slot": "delta_slot"}],
            "x": 0,
            "y": None,
        },
        {"op": "invoke", "target": "op1", "args": [], "x": 1, "y": None},
        {
            "op": "invoke",
            "target": "op1",
            "args": [{"name": "a", "slot": "slot_a"}, {"name": "a", "slot": "slot_b"}],
            "x": None,
            "y": None,
        },
        {"op": "run_skill", "target": "skill1", "args": [], "x": None, "y": 1},
    ]
    for step in invalid_steps:
        obj = _proposal(_mode_for_op(str(step["op"])), [step])
        _assert_proposal_rejected(obj)

    many_args = [{"name": f"a{index}", "slot": "slot_a"} for index in range(MAX_ARGS + 1)]
    _assert_proposal_rejected(_proposal("act", [_step_invoke("op1", many_args)]))
    ok_args = many_args[:MAX_ARGS]
    ok_obj = _proposal("act", [_step_invoke("op1", ok_args)])
    _assert_schema_valid(schema, ok_obj)
    ok_proposal = Proposal.model_validate(ok_obj)
    assert len(ok_proposal.steps[0].args) == MAX_ARGS


def test_step_arg_opaque_fields_reject_paths() -> None:
    proposal_schema = _load_schema("proposal.json")
    for field in ("name", "slot"):
        obj = _proposal_act_fill()
        obj["steps"][0]["args"][0][field] = "../x"
        _assert_schema_invalid(proposal_schema, obj)
        _assert_proposal_rejected(obj)


def _task_with_slots(*, checks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    task = _task()
    task["slots"] = {
        "query": {"kind": "text", "value": "hello", "origin": "user"},
        "key_tab": {"kind": "text", "value": "Tab", "origin": "user"},
        "key_escape": {"kind": "text", "value": "Escape", "origin": "user"},
        "key_enter": {"kind": "text", "value": "Enter", "origin": "user"},
        "key_bad": {"kind": "text", "value": "Space", "origin": "user"},
        "key_int": {"kind": "int", "value": 1, "origin": "user"},
        "delta_neg5": {"kind": "int", "value": -5, "origin": "user"},
        "delta_pos5": {"kind": "int", "value": 5, "origin": "user"},
        "delta_neg1": {"kind": "int", "value": -1, "origin": "user"},
        "delta_pos1": {"kind": "int", "value": 1, "origin": "user"},
        "delta_zero": {"kind": "int", "value": 0, "origin": "user"},
        "delta_out_pos": {"kind": "int", "value": 6, "origin": "user"},
        "delta_out_neg": {"kind": "int", "value": -6, "origin": "user"},
        "delta_text": {"kind": "text", "value": "2", "origin": "user"},
        "flag": {"kind": "bool", "value": True, "origin": "trusted_read"},
        "resource": {"kind": "resource", "value": "doc:1", "origin": "trusted_read"},
        "secret": {"kind": "secret_ref", "value": "vault:item-1", "origin": "trusted_read"},
        "slot_a": {"kind": "text", "value": "alpha", "origin": "user"},
        "slot_b": {"kind": "int", "value": 7, "origin": "user"},
        "slot_p": {"kind": "text", "value": "param", "origin": "user"},
        "slot_q": {"kind": "bool", "value": False, "origin": "user"},
    }
    if checks is not None:
        task["checks"] = checks
    return task


def _obs_model() -> Observation:
    return Observation.model_validate(_observation())


def _frame_model() -> Frame:
    return Frame.model_validate(_frame())


def _task_model(*, checks: list[dict[str, Any]] | None = None) -> Task:
    return Task.model_validate(_task_with_slots(checks=checks))


def _scope_model() -> Scope:
    return Scope.model_validate(_scope())


def _validate_step(
    step_dict: dict[str, Any],
    *,
    task: Task | None = None,
    observation: Observation | None = None,
    registry: Registry | None = None,
    frame: Frame | None = None,
) -> None:
    step = Step.model_validate(step_dict)
    obs = observation if observation is not None else _obs_model()
    t = task if task is not None else _task_model()
    validate_step_context(step, obs, t, registry, frame)


@pytest.mark.parametrize("slot_name", ["query", "key_tab", "delta_text", "slot_a", "slot_p"])
def test_fill_accepts_text_slots(slot_name: str) -> None:
    _validate_step(_step_fill(slot=slot_name))


@pytest.mark.parametrize(
    "slot_name",
    ["missing", "key_int", "delta_pos1", "flag", "resource", "secret"],
)
def test_fill_rejects_non_text_or_missing_slots(slot_name: str) -> None:
    with pytest.raises(ContractError):
        _validate_step(_step_fill(slot=slot_name))


@pytest.mark.parametrize("slot_name", ["key_tab", "key_escape", "key_enter"])
def test_press_accepts_allowed_keys(slot_name: str) -> None:
    _validate_step(_step_press(slot=slot_name))


@pytest.mark.parametrize("slot_name", ["key_bad", "key_int", "delta_pos1", "query", "missing"])
def test_press_rejects_invalid_keys(slot_name: str) -> None:
    with pytest.raises(ContractError):
        _validate_step(_step_press(slot=slot_name))


@pytest.mark.parametrize("slot_name", ["delta_neg5", "delta_neg1", "delta_pos1", "delta_pos5"])
def test_scroll_accepts_signed_lines(slot_name: str) -> None:
    _validate_step(_step_scroll(slot=slot_name))


@pytest.mark.parametrize(
    "slot_name",
    [
        "delta_zero",
        "delta_out_pos",
        "delta_out_neg",
        "delta_text",
        "flag",
        "missing",
    ],
)
def test_scroll_rejects_out_of_range_or_non_int_slots(slot_name: str) -> None:
    with pytest.raises(ContractError):
        _validate_step(_step_scroll(slot=slot_name))


@pytest.mark.parametrize("target", ["page", "n4", "f1"])
def test_issued_targets_accepted(target: str) -> None:
    _validate_step(_step_click(target=target))


def test_unissued_target_rejected() -> None:
    with pytest.raises(ContractError):
        _validate_step(_step_click(target="n999"))


def test_frame_target_rejected_when_observation_has_no_frame() -> None:
    observation = _observation()
    observation["frame_id"] = None
    obs = Observation.model_validate(observation)
    with pytest.raises(ContractError):
        _validate_step(_step_point(target="f1"), observation=obs)


def test_point_coordinates_validated_against_issued_frame() -> None:
    obs = _obs_model()
    frame = _frame_model()
    task = _task_model()

    corner = Step.model_validate(_step_point(x=799, y=599))
    validate_step_context(corner, obs, task, frame=frame)
    intent = resolve_intent(
        corner,
        obs,
        task,
        registry=None,
        epoch=0,
        action_id=ACTION_ID,
        deadline_ns=0,
        frame=frame,
    )
    assert intent.bindings == {}
    assert intent.target == "f1"
    proposal = parse_proposal(_json(_proposal("act", [_step_point(x=0, y=0)])))
    validate_proposal_for(proposal, observation=obs, task=task, frame=frame)

    missing_frame_step = Step.model_validate(_step_point())
    with pytest.raises(ContractError):
        validate_step_context(missing_frame_step, obs, task)
    with pytest.raises(ContractError):
        resolve_intent(
            missing_frame_step,
            obs,
            task,
            registry=None,
            epoch=0,
            action_id=ACTION_ID,
            deadline_ns=0,
        )
    exact_proposal = parse_proposal(_json(_proposal("act", [_step_point(x=0, y=0)])))
    with pytest.raises(ContractError):
        validate_proposal_for(exact_proposal, observation=obs, task=task)

    for wrong_target in ("page", "n4"):
        wrong_step = Step.model_validate(_step_point(target=wrong_target))
        with pytest.raises(MismatchError) as target_exc:
            validate_step_context(wrong_step, obs, task, frame=frame)
        assert target_exc.value.code == ErrorCode.MISMATCH
        with pytest.raises(MismatchError) as resolve_exc:
            resolve_intent(
                wrong_step,
                obs,
                task,
                registry=None,
                epoch=0,
                action_id=ACTION_ID,
                deadline_ns=0,
                frame=frame,
            )
        assert resolve_exc.value.code == ErrorCode.MISMATCH

    wrong_target_proposal = parse_proposal(_json(_proposal("act", [_step_point(target="page")])))
    with pytest.raises(MismatchError):
        validate_proposal_for(wrong_target_proposal, observation=obs, task=task, frame=frame)

    for bad_x, bad_y in ((800, 0), (0, 600), (800, 600), (5000, 1)):
        step = Step.model_validate(_step_point(x=bad_x, y=bad_y))
        with pytest.raises(ContractError):
            validate_step_context(step, obs, task, frame=frame)
        with pytest.raises(ContractError):
            resolve_intent(
                step,
                obs,
                task,
                registry=None,
                epoch=0,
                action_id=ACTION_ID,
                deadline_ns=0,
                frame=frame,
            )

    out_of_bounds_proposal = parse_proposal(_json(_proposal("act", [_step_point(x=800, y=0)])))
    with pytest.raises(ContractError):
        validate_proposal_for(out_of_bounds_proposal, observation=obs, task=task, frame=frame)

    other_frame = Frame.model_validate({**_frame(), "id": "f2"})
    with pytest.raises(MismatchError) as exc:
        validate_step_context(Step.model_validate(_step_point()), obs, task, frame=other_frame)
    assert exc.value.code == ErrorCode.MISMATCH

    no_frame_obs = Observation.model_validate({**_observation(), "frame_id": None})
    with pytest.raises(ContractError):
        validate_step_context(
            Step.model_validate(_step_point(target="page")),
            no_frame_obs,
            task,
            frame=frame,
        )


async def test_fake_driver_point_frame_bounds_and_frame_mismatch() -> None:
    obs = _obs_model()
    task = _task_model()
    scope = _scope_model()
    frame = _frame_model()
    driver = FakeDriver(observation=obs, frame=frame)
    assert await driver.observe(scope, 0) == obs
    intent = await driver.resolve(
        Step.model_validate(_step_point(x=799, y=599)),
        obs,
        task,
    )
    assert intent.target == "f1"
    assert intent.bindings == {}

    no_frame_driver = FakeDriver(observation=obs)
    with pytest.raises(ContractError):
        await no_frame_driver.resolve(Step.model_validate(_step_point()), obs, task)

    wrong_target = Step.model_validate(_step_point(target="page"))
    with pytest.raises(MismatchError) as target_exc:
        await driver.resolve(wrong_target, obs, task)
    assert target_exc.value.code == ErrorCode.MISMATCH

    out_of_bounds = Step.model_validate(_step_point(x=800, y=0))
    with pytest.raises(ContractError):
        await driver.resolve(out_of_bounds, obs, task)

    mismatched = FakeDriver(
        observation=obs,
        frame=Frame.model_validate({**_frame(), "id": "f2"}),
    )
    with pytest.raises(MismatchError) as exc:
        await mismatched.observe(scope, 0)
    assert exc.value.code == ErrorCode.MISMATCH


def test_scope_mismatch_rejected() -> None:
    observation = _observation()
    observation["scope_id"] = OTHER_ID
    obs = Observation.model_validate(observation)
    with pytest.raises(MismatchError) as exc:
        _validate_step(_step_click(), observation=obs)
    assert exc.value.code == ErrorCode.MISMATCH


def _registry_with_specs() -> FakeRegistry:
    registry = FakeRegistry()
    registry.register_operation("op1", ("a", "b"))
    registry.register_operation("op_none")
    registry.register_skill("skill1", ("p", "q"))
    registry.register_skill("skill_none")
    return registry


def test_invoke_exact_registered_params() -> None:
    registry = _registry_with_specs()
    args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    _validate_step(_step_invoke("op1", args), registry=registry)
    _validate_step(_step_invoke("op1", list(reversed(args))), registry=registry)
    _validate_step(_step_invoke("op_none", []), registry=registry)


@pytest.mark.parametrize(
    ("target", "args"),
    [
        ("op1", []),
        ("op1", [{"name": "a", "slot": "slot_a"}]),
        (
            "op1",
            [
                {"name": "a", "slot": "slot_a"},
                {"name": "b", "slot": "slot_b"},
                {"name": "c", "slot": "slot_a"},
            ],
        ),
        ("op1", [{"name": "a", "slot": "slot_a"}, {"name": "c", "slot": "slot_b"}]),
        ("op_none", [{"name": "a", "slot": "slot_a"}]),
        ("unknown_op", []),
        ("op1", [{"name": "a", "slot": "missing"}, {"name": "b", "slot": "slot_b"}]),
    ],
)
def test_invoke_rejects_wrong_or_unregistered_params(
    target: str,
    args: list[dict[str, Any]],
) -> None:
    registry = _registry_with_specs()
    with pytest.raises(ContractError):
        _validate_step(_step_invoke(target, args), registry=registry)


def test_invoke_requires_registry() -> None:
    args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    with pytest.raises(ContractError):
        _validate_step(_step_invoke("op1", args))


def test_run_skill_exact_registered_params() -> None:
    registry = _registry_with_specs()
    args = [{"name": "p", "slot": "slot_p"}, {"name": "q", "slot": "slot_q"}]
    _validate_step(_step_run_skill("skill1", args), registry=registry)
    _validate_step(_step_run_skill("skill1", list(reversed(args))), registry=registry)
    _validate_step(_step_run_skill("skill_none", []), registry=registry)


@pytest.mark.parametrize(
    ("target", "args"),
    [
        ("skill1", []),
        ("skill1", [{"name": "p", "slot": "slot_p"}]),
        (
            "skill1",
            [
                {"name": "p", "slot": "slot_p"},
                {"name": "q", "slot": "slot_q"},
                {"name": "r", "slot": "slot_a"},
            ],
        ),
        ("skill1", [{"name": "p", "slot": "slot_p"}, {"name": "r", "slot": "slot_q"}]),
        ("skill_none", [{"name": "p", "slot": "slot_p"}]),
        ("unknown_skill", []),
        ("skill1", [{"name": "p", "slot": "missing"}, {"name": "q", "slot": "slot_q"}]),
    ],
)
def test_run_skill_rejects_wrong_or_unregistered_params(
    target: str,
    args: list[dict[str, Any]],
) -> None:
    registry = _registry_with_specs()
    with pytest.raises(ContractError):
        _validate_step(_step_run_skill(target, args), registry=registry)


def test_run_skill_requires_registry() -> None:
    args = [{"name": "p", "slot": "slot_p"}, {"name": "q", "slot": "slot_q"}]
    with pytest.raises(ContractError):
        _validate_step(_step_run_skill("skill1", args))


def test_validate_proposal_for_accepts_matching_context() -> None:
    proposal = parse_proposal(_json(_proposal_act_fill()))
    validate_proposal_for(proposal, observation=_obs_model(), task=_task_model())


def test_validate_proposal_for_stale_observation_handle() -> None:
    stale_obj = _proposal_act_fill()
    stale_obj["observation"] = "o8"
    stale = parse_proposal(_json(stale_obj))
    with pytest.raises(StaleObservationError) as exc:
        validate_proposal_for(stale, observation=_obs_model(), task=_task_model())
    assert exc.value.code == ErrorCode.STALE


def test_validate_proposal_for_scope_mismatch() -> None:
    proposal = parse_proposal(_json(_proposal_act_fill()))
    observation = _observation()
    observation["scope_id"] = OTHER_ID
    obs = Observation.model_validate(observation)
    with pytest.raises(MismatchError):
        validate_proposal_for(proposal, observation=obs, task=_task_model())


def test_task_without_checks_permits_observe_and_clarify_only() -> None:
    task = _task_model(checks=[])
    assert task_allows_writes(task) is False
    assert task_allows_writes(_task_model()) is True
    obs = _obs_model()
    observe = parse_proposal(_json(_proposal("observe", [_step_inspect()])))
    clarify = parse_proposal(_json(_proposal("clarify", [], "Which account?")))
    validate_proposal_for(observe, observation=obs, task=task)
    validate_proposal_for(clarify, observation=obs, task=task)

    registry = _registry_with_specs()
    rejected = [
        _proposal("act", [_step_fill()]),
        _proposal(
            "skill",
            [
                _step_run_skill(
                    "skill1",
                    [{"name": "p", "slot": "slot_p"}, {"name": "q", "slot": "slot_q"}],
                )
            ],
        ),
        _proposal("finish", [], "done"),
    ]
    for raw in rejected:
        with pytest.raises(TaskNotVerifiableError) as exc:
            validate_proposal_for(
                parse_proposal(_json(raw)),
                observation=obs,
                task=task,
                registry=registry,
            )
        assert exc.value.code == ErrorCode.REFUSAL


def test_resolve_intent_without_checks_rejects_non_inspect() -> None:
    task = _task_model(checks=[])
    obs = _obs_model()
    inspect_intent = resolve_intent(
        Step.model_validate(_step_inspect()),
        obs,
        task,
        registry=None,
        epoch=0,
        action_id=ACTION_ID,
        deadline_ns=0,
    )
    assert inspect_intent.op == StepOp.INSPECT
    assert inspect_intent.effect == Effect.READ

    registry = _registry_with_specs()
    invoke_args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    skill_args = [{"name": "p", "slot": "slot_p"}, {"name": "q", "slot": "slot_q"}]
    steps = [
        _step_click(),
        _step_fill(),
        _step_press(slot="key_enter"),
        _step_scroll(slot="delta_pos1"),
        _step_point(),
        _step_invoke("op1", invoke_args),
        _step_run_skill("skill1", skill_args),
    ]
    for step_dict in steps:
        with pytest.raises(TaskNotVerifiableError) as exc:
            resolve_intent(
                Step.model_validate(step_dict),
                obs,
                task,
                registry=registry,
                epoch=0,
                action_id=ACTION_ID,
                deadline_ns=0,
            )
        assert exc.value.code == ErrorCode.REFUSAL


# ---------------------------------------------------------------------------
# Intent resolution authority fields
# ---------------------------------------------------------------------------


def test_resolve_intent_computes_authority_fields_locally() -> None:
    obs = _obs_model()
    task = _task_model()
    before = [Check.model_validate(_check_eq())]
    after = [Check.model_validate(_check_exists())]
    step = Step.model_validate(_step_fill())
    intent = resolve_intent(
        step,
        obs,
        task,
        registry=None,
        epoch=7,
        action_id=ACTION_ID,
        deadline_ns=123_456_789,
        before=before,
        after=after,
    )
    assert intent.run_id == RUN_ID
    assert intent.action_id == ACTION_ID
    assert intent.epoch == 7
    assert intent.lane == Lane.BROWSER
    assert intent.op == StepOp.FILL
    assert intent.target == "n4"
    assert intent.bindings == {"value": "hello"}
    assert intent.scope_id == SCOPE_ID
    assert intent.revision == 3
    assert intent.before == before
    assert intent.after == after
    assert intent.effect == Effect.DRAFT
    assert intent.deadline_ns == 123_456_789

    before.append(Check.model_validate(_check_exists()))
    assert len(intent.before) == 1


def test_default_effect_for_op_matches_contract() -> None:
    assert default_effect_for_op(StepOp.INSPECT) == Effect.READ
    assert default_effect_for_op(StepOp.FILL) == Effect.DRAFT
    for op in (
        StepOp.CLICK,
        StepOp.PRESS,
        StepOp.SCROLL,
        StepOp.POINT,
        StepOp.INVOKE,
        StepOp.RUN_SKILL,
    ):
        assert default_effect_for_op(op) == Effect.COMMIT


def test_resolve_intent_default_and_override_effects() -> None:
    obs = _obs_model()
    task = _task_model()
    registry = _registry_with_specs()
    invoke_args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    skill_args = [{"name": "p", "slot": "slot_p"}, {"name": "q", "slot": "slot_q"}]
    cases = [
        (_step_inspect(), Effect.READ),
        (_step_fill(), Effect.DRAFT),
        (_step_click(), Effect.COMMIT),
        (_step_press(slot="key_enter"), Effect.COMMIT),
        (_step_scroll(slot="delta_pos1"), Effect.COMMIT),
        (_step_point(), Effect.COMMIT),
        (_step_invoke("op1", invoke_args), Effect.COMMIT),
        (_step_run_skill("skill1", skill_args), Effect.COMMIT),
    ]
    for step_dict, expected in cases:
        intent = resolve_intent(
            Step.model_validate(step_dict),
            obs,
            task,
            registry=registry,
            epoch=1,
            action_id=ACTION_ID,
            deadline_ns=10,
            frame=_frame_model(),
        )
        assert intent.effect == expected
    fill_intent = resolve_intent(
        Step.model_validate(_step_fill()),
        obs,
        task,
        registry=None,
        epoch=1,
        action_id=ACTION_ID,
        deadline_ns=10,
        effect=Effect.DENY,
    )
    assert fill_intent.effect == Effect.DENY


def test_resolve_intent_bindings_preserve_slot_values() -> None:
    obs = _obs_model()
    task = _task_model()
    registry = _registry_with_specs()
    args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    intent = resolve_intent(
        Step.model_validate(_step_invoke("op1", args)),
        obs,
        task,
        registry=registry,
        epoch=0,
        action_id=ACTION_ID,
        deadline_ns=0,
    )
    assert intent.bindings == {"a": "alpha", "b": 7}


def test_intent_rejects_invalid_authority_values() -> None:
    schema = _load_schema("intent.json")
    for field, bad in [
        ("effect", "write"),
        ("op", "delete"),
        ("lane", "network"),
        ("epoch", -1),
        ("epoch", True),
        ("revision", -1),
        ("deadline_ns", -1),
        ("deadline_ns", True),
        ("target", "../x"),
    ]:
        obj = _intent()
        obj[field] = bad
        if not (type(bad) is int and bad < 0):
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Intent, parse_intent, obj)
    for bad_bindings in (
        {"bad/key": "x"},
        {"a..b": "x"},
        {"value": [1]},
        {"value": {"nested": 1}},
    ):
        obj = _intent()
        obj["bindings"] = bad_bindings
        with pytest.raises(ValidationError):
            Intent.model_validate(obj)
        with pytest.raises(ContractError):
            parse_intent(_json(obj))


# ---------------------------------------------------------------------------
# Result, errors, time/UUID helpers and secret references
# ---------------------------------------------------------------------------


def test_error_code_vocabulary() -> None:
    expected = {
        "OK",
        "INVALID",
        "STALE",
        "AMBIGUOUS",
        "BLOCKED",
        "UNAVAILABLE",
        "TIMEOUT",
        "INTERRUPTED",
        "MISMATCH",
        "UNCERTAIN",
        "BUDGET",
        "REFUSAL",
    }
    assert {code.value for code in ErrorCode} == expected
    assert len(ErrorCode) == 12


@pytest.mark.parametrize(
    ("exc_type", "expected_code"),
    [
        (ContractError, ErrorCode.INVALID),
        (ContractValidationError, ErrorCode.INVALID),
        (InvalidJsonError, ErrorCode.INVALID),
        (DuplicateKeyError, ErrorCode.INVALID),
        (NonFiniteNumberError, ErrorCode.INVALID),
        (NullByteError, ErrorCode.INVALID),
        (StringTooLongError, ErrorCode.INVALID),
        (DepthExceededError, ErrorCode.INVALID),
        (PayloadTooLargeError, ErrorCode.INVALID),
        (UnknownVersionError, ErrorCode.INVALID),
        (InvalidProposalError, ErrorCode.INVALID),
        (StaleObservationError, ErrorCode.STALE),
        (MismatchError, ErrorCode.MISMATCH),
        (TaskNotVerifiableError, ErrorCode.REFUSAL),
        (StopRequested, ErrorCode.INTERRUPTED),
        (UnavailableError, ErrorCode.UNAVAILABLE),
    ],
)
def test_exception_error_codes(exc_type: type[DeskAgentError], expected_code: ErrorCode) -> None:
    err = exc_type("problem")
    assert isinstance(err, DeskAgentError)
    assert err.code == expected_code
    assert DeskAgentError("custom", code=ErrorCode.TIMEOUT).code == ErrorCode.TIMEOUT


def test_result_roundtrip_all_vocabulary_values() -> None:
    schema = _load_schema("result.json")
    for code in ErrorCode:
        for status in ResultStatus:
            for effect in ResultEffect:
                obj = _result()
                obj["code"] = code.value
                obj["status"] = status.value
                obj["effect"] = effect.value
                _assert_schema_valid(schema, obj)
                model = Result.model_validate(obj)
                assert model.model_dump(mode="json") == obj
                assert parse_result(_json(obj)) == model
    null_evidence = _result()
    null_evidence["evidence_ref"] = None
    _assert_schema_valid(schema, null_evidence)
    assert Result.model_validate(null_evidence).evidence_ref is None
    assert parse_result(_json(null_evidence)) == Result.model_validate(null_evidence)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("code", "ok"),
        ("code", "NOPE"),
        ("code", None),
        ("status", "success"),
        ("status", None),
        ("effect", "none?"),
        ("effect", "completed"),
        ("action_id", "bad"),
        ("evidence_ref", "https://example.com"),
        ("evidence_ref", "../x"),
    ],
)
def test_result_rejects_invalid_values(field: str, bad: Any) -> None:
    obj = _result()
    obj[field] = bad
    _assert_schema_invalid(_load_schema("result.json"), obj)
    _assert_model_rejected(Result, parse_result, obj)


def test_new_uuid4_is_canonical_v4_and_unique() -> None:
    values = [new_uuid4() for _ in range(20)]
    assert len(set(values)) == len(values)
    for value in values:
        assert value == value.lower()
        parsed = uuid.UUID(value)
        assert parsed.version == 4
        assert parsed.variant == uuid.RFC_4122
        assert str(parsed) == value


BAD_UUIDS = (
    "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
    "886313e1-3b8a-5372-9b90-0c9aee199e5d",
    "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa".upper(),
    "11111111-1111-4111-c111-111111111111",
    "11111111-1111-4111-8111-11111111111",
    "not-a-uuid",
    "",
)


def test_uuidv4_fields_reject_non_v4() -> None:
    task_schema = _load_schema("task.json")
    result_schema = _load_schema("result.json")
    for bad in BAD_UUIDS:
        task = _task()
        task["id"] = bad
        _assert_schema_invalid(task_schema, task)
        _assert_model_rejected(Task, parse_task, task)
        task_scope = _task()
        task_scope["scope_id"] = bad
        _assert_schema_invalid(task_schema, task_scope)
        _assert_model_rejected(Task, parse_task, task_scope)

        observation = _observation()
        observation["run_id"] = bad
        _assert_model_rejected(Observation, parse_observation, observation)
        observation_scope = _observation()
        observation_scope["scope_id"] = bad
        _assert_model_rejected(Observation, parse_observation, observation_scope)

        scope = _scope()
        scope["id"] = bad
        _assert_model_rejected(Scope, parse_scope, scope)

        intent = _intent()
        intent["action_id"] = bad
        _assert_model_rejected(Intent, parse_intent, intent)
        intent_run = _intent()
        intent_run["run_id"] = bad
        _assert_model_rejected(Intent, parse_intent, intent_run)
        intent_scope = _intent()
        intent_scope["scope_id"] = bad
        _assert_model_rejected(Intent, parse_intent, intent_scope)

        result = _result()
        result["action_id"] = bad
        _assert_schema_invalid(result_schema, result)
        _assert_model_rejected(Result, parse_result, result)


def test_rfc3339_utc_helpers() -> None:
    assert parse_rfc3339_utc("2026-12-21T12:34:56Z") == datetime(
        2026, 12, 21, 12, 34, 56, tzinfo=UTC
    )
    parsed = parse_rfc3339_utc("2026-12-21T12:34:56.123456Z")
    assert parsed.microsecond == 123456
    assert parsed.tzinfo == UTC
    assert validate_rfc3339_utc("2026-12-21T12:34:56Z") == "2026-12-21T12:34:56Z"
    assert (
        format_rfc3339_utc(datetime(2026, 12, 21, 12, 34, 56, tzinfo=UTC))
        == "2026-12-21T12:34:56.000000Z"
    )
    assert format_rfc3339_utc(parsed) == "2026-12-21T12:34:56.123456Z"
    assert parse_rfc3339_utc(format_rfc3339_utc(parsed)) == parsed


@pytest.mark.parametrize(
    "bad",
    [
        "2026-12-21T12:34:56+00:00",
        "2026-12-21T12:34:56",
        "2026-12-21t12:34:56z",
        "2026-12-21 12:34:56Z",
        "2026-13-40T99:99:99Z",
        "2026-02-30T12:00:00Z",
        "",
        "not-a-time",
    ],
)
def test_rfc3339_utc_rejects_invalid_strings(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_rfc3339_utc(bad)
    with pytest.raises(ValueError):
        validate_rfc3339_utc(bad)


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 12, 21, 12, 0, 0),
        datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone(timedelta(hours=2))),
        datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone(timedelta(hours=-5))),
    ],
)
def test_format_rfc3339_utc_requires_utc(value: datetime) -> None:
    with pytest.raises(ValueError):
        format_rfc3339_utc(value)


def test_secret_ref_slot_roundtrip_and_opaque_only() -> None:
    slot = Slot.model_validate(_slot_secret_ref())
    assert slot.kind == SlotKind.SECRET_REF
    assert slot.value == "vault:item-1"
    assert slot.origin == SlotOrigin.TRUSTED_READ
    _assert_schema_valid(_load_schema("slot.json"), _slot_secret_ref())
    assert parse_slot(_json(_slot_secret_ref())) == slot
    assert is_secret_ref("vault:item-1") is True
    for bad in [
        "https://vault/item",
        "/etc/passwd",
        "../secret",
        "my secret",
        "secret://item",
        "a..b",
        "x" * 129,
        "",
    ]:
        assert is_secret_ref(bad) is False
        obj = {"kind": "secret_ref", "value": bad, "origin": "trusted_read"}
        with pytest.raises(ValidationError):
            Slot.model_validate(obj)
        with pytest.raises(ContractError):
            parse_slot(_json(obj))


def test_slot_all_kinds_roundtrip() -> None:
    schema = _load_schema("slot.json")
    for factory in (_slot_text, _slot_int, _slot_bool, _slot_resource, _slot_secret_ref):
        obj = factory()
        _assert_schema_valid(schema, obj)
        model = Slot.model_validate(obj)
        assert model.model_dump(mode="json") == obj
        assert parse_slot(_json(obj)) == model


@pytest.mark.parametrize(
    ("kind", "value", "valid"),
    [
        ("text", "hello", True),
        ("text", 1, False),
        ("text", True, False),
        ("text", None, False),
        ("int", 5, True),
        ("int", True, False),
        ("int", 1.0, False),
        ("int", "5", False),
        ("bool", True, True),
        ("bool", False, True),
        ("bool", 1, False),
        ("bool", "true", False),
        ("resource", "doc:1", True),
        ("resource", "https://example.com", False),
        ("resource", "/etc/passwd", False),
        ("resource", "a..b", False),
        ("secret_ref", "vault:item-1", True),
        ("secret_ref", "https://vault/x", False),
        ("secret_ref", "a..b", False),
    ],
)
def test_slot_kind_value_matrix(kind: str, value: Any, valid: bool) -> None:
    obj = {"kind": kind, "value": value, "origin": "user"}
    if valid:
        model = Slot.model_validate(obj)
        assert model.model_dump(mode="json") == obj
        assert parse_slot(_json(obj)) == model
        _assert_schema_valid(_load_schema("slot.json"), obj)
    else:
        with pytest.raises(ValidationError):
            Slot.model_validate(obj)
        with pytest.raises(ContractError):
            parse_slot(_json(obj))


def test_slot_origins_and_invalid_enum_values() -> None:
    schema = _load_schema("slot.json")
    for origin in ("user", "trusted_read", "untrusted"):
        obj = _slot_text()
        obj["origin"] = origin
        _assert_schema_valid(schema, obj)
        assert Slot.model_validate(obj).origin == SlotOrigin(origin)
        assert parse_slot(_json(obj)) == Slot.model_validate(obj)
    for field, bad in (("kind", "json"), ("origin", "planner"), ("origin", None)):
        obj = _slot_text()
        obj[field] = bad
        _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Slot, parse_slot, obj)


@pytest.mark.parametrize("op", ["eq", "contains"])
def test_check_requires_expected_slot_for_value_ops(op: str) -> None:
    obj = _check_eq()
    obj["op"] = op
    _assert_schema_valid(_load_schema("check.json"), obj)
    model = Check.model_validate(obj)
    assert model.op == CheckOp(op)
    assert parse_check(_json(obj)) == model
    obj_none = dict(obj)
    obj_none["expected_slot"] = None
    with pytest.raises(ValidationError):
        Check.model_validate(obj_none)
    with pytest.raises(ContractError):
        parse_check(_json(obj_none))


@pytest.mark.parametrize("op", ["exists", "absent"])
def test_check_forbids_expected_slot_for_presence_ops(op: str) -> None:
    obj = _check_exists()
    obj["op"] = op
    _assert_schema_valid(_load_schema("check.json"), obj)
    model = Check.model_validate(obj)
    assert model.op == CheckOp(op)
    assert parse_check(_json(obj)) == model
    obj_slot = dict(obj)
    obj_slot["expected_slot"] = "query"
    with pytest.raises(ValidationError):
        Check.model_validate(obj_slot)
    with pytest.raises(ContractError):
        parse_check(_json(obj_slot))


@pytest.mark.parametrize("field", ["reader", "field", "expected_slot"])
def test_check_opaque_fields_reject_paths(field: str) -> None:
    obj = _check_eq()
    obj[field] = "../x"
    _assert_schema_invalid(_load_schema("check.json"), obj)
    _assert_model_rejected(Check, parse_check, obj)


@pytest.mark.parametrize(
    "bad_subject", ["https://example.com", "/etc/passwd", "doc://x", "a..b", ""]
)
def test_check_subject_must_be_resource_ref(bad_subject: str) -> None:
    obj = _check_eq()
    obj["subject"] = bad_subject
    if bad_subject != "a..b":
        _assert_schema_invalid(_load_schema("check.json"), obj)
    _assert_model_rejected(Check, parse_check, obj)


@pytest.mark.parametrize(
    "bounds",
    [
        [1, 2, 3],
        [1, 2, 3, 4, 5],
        [0, 0, -1, 10],
        [0, 0, 10, -1],
        [True, 0, 10, 10],
        [0, 0, 10.5, 10],
    ],
)
def test_node_invalid_bounds_rejected(bounds: Any) -> None:
    obj = _node()
    obj["bounds"] = bounds
    _assert_model_rejected(Node, _parse_node, obj)


def test_node_valid_bounds_variants_roundtrip() -> None:
    schema = _load_schema("node.json")
    for bounds in (None, [0, 0, 0, 0], [1, 2, 30, 40]):
        obj = _node()
        obj["bounds"] = bounds
        _assert_schema_valid(schema, obj)
        model = Node.model_validate(obj)
        assert model.bounds == bounds
        assert _parse_node(_json(obj)) == model


def test_node_actions_must_be_unique() -> None:
    obj = _node()
    obj["actions"] = ["click", "click"]
    with pytest.raises(ValidationError):
        Node.model_validate(obj)
    with pytest.raises(ContractError):
        _parse_node(_json(obj))


@pytest.mark.parametrize("field", ["ref", "role"])
def test_node_opaque_fields_reject_paths(field: str) -> None:
    obj = _node()
    obj[field] = "../x"
    _assert_schema_invalid(_load_schema("node.json"), obj)
    _assert_model_rejected(Node, _parse_node, obj)


def test_node_actions_reject_paths() -> None:
    obj = _node()
    obj["actions"] = ["#click"]
    _assert_schema_invalid(_load_schema("node.json"), obj)
    _assert_model_rejected(Node, _parse_node, obj)


def test_frame_validation_boundaries() -> None:
    schema = _load_schema("frame.json")
    valid = _frame()
    _assert_schema_valid(schema, valid)
    assert parse_frame(_json(valid)) == Frame.model_validate(valid)

    for bad_origin in ([0], [0, 0, 0], [-1, 0], [0, -1], [True, 0]):
        obj = _frame()
        obj["crop_origin"] = bad_origin
        if bad_origin == [True, 0]:
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Frame, parse_frame, obj)

    for field in ("encoded_width", "encoded_height", "source_width", "source_height"):
        for bad in (0, -1, True):
            obj = _frame()
            obj[field] = bad
            if bad is True:
                _assert_schema_invalid(schema, obj)
            _assert_model_rejected(Frame, parse_frame, obj)

    for bad_scale in (0, -1, True):
        obj = _frame()
        obj["scale"] = bad_scale
        if bad_scale is True:
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Frame, parse_frame, obj)
    for bad_scale_float in (float("nan"), float("inf")):
        obj = _frame()
        obj["scale"] = bad_scale_float
        with pytest.raises(ValidationError):
            Frame.model_validate(obj)
        with pytest.raises(NonFiniteNumberError):
            parse_frame(_json(obj))
    assert math.isfinite(Frame.model_validate(_frame()).scale)


@pytest.mark.parametrize("field", ["id", "window_id"])
def test_frame_opaque_ids_reject_paths(field: str) -> None:
    obj = _frame()
    obj[field] = "../x"
    _assert_schema_invalid(_load_schema("frame.json"), obj)
    _assert_model_rejected(Frame, parse_frame, obj)


def test_observation_cross_field_and_values() -> None:
    schema = _load_schema("observation.json")
    valid = _observation()
    _assert_schema_valid(schema, valid)
    assert parse_observation(_json(valid)) == Observation.model_validate(valid)

    duplicate_nodes = _observation()
    duplicate_nodes["nodes"] = [_node(), _node()]
    with pytest.raises(ValidationError):
        Observation.model_validate(duplicate_nodes)
    with pytest.raises(ContractError):
        parse_observation(_json(duplicate_nodes))

    for bad_fact in ([1], {"nested": 1}):
        obj = _observation()
        obj["facts"]["bad"] = bad_fact
        _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Observation, parse_observation, obj)

    bad_lane = _observation()
    bad_lane["lane"] = "terminal"
    _assert_schema_invalid(schema, bad_lane)
    _assert_model_rejected(Observation, parse_observation, bad_lane)

    for field in ("revision", "observed_ns"):
        for bad in (-1, True):
            obj = _observation()
            obj[field] = bad
            if bad is True:
                _assert_schema_invalid(schema, obj)
            _assert_model_rejected(Observation, parse_observation, obj)

    for bad_surface in ("../x", "https://example.com", "#id"):
        obj = _observation()
        obj["surface"] = bad_surface
        _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Observation, parse_observation, obj)

    no_frame = _observation()
    no_frame["frame_id"] = None
    _assert_schema_valid(schema, no_frame)
    assert Observation.model_validate(no_frame).frame_id is None
    assert Lane.BROWSER.value == "browser"


def test_scope_cross_field_and_values() -> None:
    schema = _load_schema("scope.json")
    valid = _scope()
    _assert_schema_valid(schema, valid)
    assert parse_scope(_json(valid)) == Scope.model_validate(valid)

    for field in ("roots", "origins", "windows"):
        obj = _scope()
        existing = obj[field][0]
        obj[field] = [existing, existing]
        with pytest.raises(ValidationError):
            Scope.model_validate(obj)
        with pytest.raises(ContractError):
            parse_scope(_json(obj))

    blank_account = _scope()
    blank_account["account"] = "   "
    with pytest.raises(ValidationError):
        Scope.model_validate(blank_account)
    with pytest.raises(ContractError):
        parse_scope(_json(blank_account))

    for bad in (-1, True):
        obj = _scope()
        obj["policy_rev"] = bad
        if bad is True:
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Scope, parse_scope, obj)

    for bad_window in ("https://example.com", "/win/1", "a..b", "#w"):
        obj = _scope()
        obj["windows"] = [bad_window]
        if bad_window != "a..b":
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Scope, parse_scope, obj)


def test_task_cross_field_and_values() -> None:
    schema = _load_schema("task.json")
    valid = _task()
    _assert_schema_valid(schema, valid)
    assert parse_task(_json(valid)) == Task.model_validate(valid)

    duplicate_allow = _task()
    duplicate_allow["allow"] = ["op1", "op1"]
    with pytest.raises(ValidationError):
        Task.model_validate(duplicate_allow)
    with pytest.raises(ContractError):
        parse_task(_json(duplicate_allow))

    bad_allow = _task()
    bad_allow["allow"] = ["../op"]
    _assert_schema_invalid(schema, bad_allow)
    _assert_model_rejected(Task, parse_task, bad_allow)

    for bad in (0, True):
        obj = _task()
        obj["deadline_ms"] = bad
        if bad is True:
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Task, parse_task, obj)

    bad_profile = _task()
    bad_profile["profile"] = "bad/profile"
    _assert_schema_invalid(schema, bad_profile)
    _assert_model_rejected(Task, parse_task, bad_profile)

    for bad_key in ("bad/key", "a..b", "", "has space"):
        obj = _task()
        obj["slots"] = {bad_key: _slot_text()}
        with pytest.raises(ValidationError):
            Task.model_validate(obj)
        with pytest.raises(ContractError):
            parse_task(_json(obj))

    bad_slot = _task()
    bad_slot["slots"]["query"] = {"kind": "text", "value": 1, "origin": "user"}
    with pytest.raises(ValidationError):
        Task.model_validate(bad_slot)
    with pytest.raises(ContractError):
        parse_task(_json(bad_slot))


def test_verdict_cross_field_and_values() -> None:
    schema = _load_schema("verdict.json")
    for state in ("pass", "fail", "unknown"):
        obj = _verdict()
        obj["state"] = state
        _assert_schema_valid(schema, obj)
        assert Verdict.model_validate(obj).state == VerdictState(state)
        assert parse_verdict(_json(obj)) == Verdict.model_validate(obj)

    null_evidence = _verdict()
    null_evidence["evidence_ref"] = None
    _assert_schema_valid(schema, null_evidence)
    assert Verdict.model_validate(null_evidence).evidence_ref is None

    for field, bad in (("state", "maybe"), ("observed_ns", -1), ("observed_ns", True)):
        obj = _verdict()
        obj[field] = bad
        if not (type(bad) is int and bad < 0):
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Verdict, parse_verdict, obj)

    for bad_evidence in ("https://example.com", "/etc/passwd", "a..b", "#ev"):
        obj = _verdict()
        obj["evidence_ref"] = bad_evidence
        if bad_evidence != "a..b":
            _assert_schema_invalid(schema, obj)
        _assert_model_rejected(Verdict, parse_verdict, obj)


def test_schema_numeric_bounds_are_enforced() -> None:
    proposal_schema = _load_schema("proposal.json")
    for x, y in ((-1, 0), (0, -1), (-5, -5)):
        obj = _proposal("act", [_step_point(x=x, y=y)])
        _assert_schema_invalid(proposal_schema, obj)
    _assert_schema_valid(proposal_schema, _proposal("act", [_step_point(x=0, y=0)]))

    task_schema = _load_schema("task.json")
    for bad in (0, -1):
        obj = _task()
        obj["deadline_ms"] = bad
        _assert_schema_invalid(task_schema, obj)
    boundary_task = _task()
    boundary_task["deadline_ms"] = 1
    _assert_schema_valid(task_schema, boundary_task)

    observation_schema = _load_schema("observation.json")
    for field in ("revision", "observed_ns"):
        obj = _observation()
        obj[field] = -1
        _assert_schema_invalid(observation_schema, obj)
        boundary_obs = _observation()
        boundary_obs[field] = 0
        _assert_schema_valid(observation_schema, boundary_obs)

    scope_schema = _load_schema("scope.json")
    obj = _scope()
    obj["policy_rev"] = -1
    _assert_schema_invalid(scope_schema, obj)
    boundary_scope = _scope()
    boundary_scope["policy_rev"] = 0
    _assert_schema_valid(scope_schema, boundary_scope)

    verdict_schema = _load_schema("verdict.json")
    obj = _verdict()
    obj["observed_ns"] = -1
    _assert_schema_invalid(verdict_schema, obj)
    boundary_verdict = _verdict()
    boundary_verdict["observed_ns"] = 0
    _assert_schema_valid(verdict_schema, boundary_verdict)

    intent_schema = _load_schema("intent.json")
    for field in ("epoch", "revision", "deadline_ns"):
        obj = _intent()
        obj[field] = -1
        _assert_schema_invalid(intent_schema, obj)
        boundary_intent = _intent()
        boundary_intent[field] = 0
        _assert_schema_valid(intent_schema, boundary_intent)

    frame_schema = _load_schema("frame.json")
    for bad_origin in ([-1, 0], [0, -1]):
        obj = _frame()
        obj["crop_origin"] = bad_origin
        _assert_schema_invalid(frame_schema, obj)
    for field in ("encoded_width", "encoded_height", "source_width", "source_height"):
        obj = _frame()
        obj[field] = 0
        _assert_schema_invalid(frame_schema, obj)
    for bad_scale in (0, -1):
        obj = _frame()
        obj["scale"] = bad_scale
        _assert_schema_invalid(frame_schema, obj)
    boundary_frame = _frame()
    boundary_frame["crop_origin"] = [0, 0]
    boundary_frame["encoded_width"] = 1
    boundary_frame["encoded_height"] = 1
    boundary_frame["source_width"] = 1
    boundary_frame["source_height"] = 1
    boundary_frame["scale"] = 0.01
    _assert_schema_valid(frame_schema, boundary_frame)


def test_schema_map_keys_enforce_patterns_and_closed_maps() -> None:
    task_schema = _load_schema("task.json")
    for bad_key in ("bad/key", "a..b", "", "has space", "https:example"):
        obj = _task()
        obj["slots"] = {bad_key: _slot_text()}
        _assert_schema_invalid(task_schema, obj)
    _assert_schema_valid(task_schema, _task())

    intent_schema = _load_schema("intent.json")
    for bad_key in ("bad/key", "a..b", "", "has space", "https:example"):
        obj = _intent()
        obj["bindings"] = {bad_key: "x"}
        _assert_schema_invalid(intent_schema, obj)
    _assert_schema_valid(intent_schema, _intent())


# ---------------------------------------------------------------------------
# Deterministic fuzzing
# ---------------------------------------------------------------------------


def _mutate_proposal(rng: random.Random, base: dict[str, Any]) -> dict[str, Any]:
    obj = copy.deepcopy(base)
    operations = rng.randint(1, 3)
    for _ in range(operations):
        choice = rng.randrange(12)
        if choice == 0:
            obj["v"] = rng.choice([0, 2, "1", True, None, 1.0, 3])
        elif choice == 1:
            obj["mode"] = rng.choice(
                ["act", "observe", "skill", "clarify", "finish", "bogus", "ACT", "", None]
            )
        elif choice == 2:
            obj["observation"] = rng.choice(
                ["o8", "", "../x", "https://example.com", "#id", "o..7", 7, None]
            )
        elif choice == 3:
            obj["message"] = rng.choice(
                [None, "hello", "   ", "", 1, True, ["x"], "x" * 5000, "bad\x00text"]
            )
        elif choice == 4:
            obj["steps"] = rng.choice(
                [
                    [],
                    [_step_click(), _step_click(), _step_click(), _step_click()],
                    [_step_click()],
                    [_step_inspect()],
                    [_step_run_skill()],
                    "not-a-list",
                ]
            )
        elif choice == 5:
            steps = obj.get("steps")
            if isinstance(steps, list) and steps and isinstance(steps[0], dict):
                steps[0]["op"] = rng.choice(
                    [
                        "click",
                        "fill",
                        "press",
                        "scroll",
                        "point",
                        "invoke",
                        "inspect",
                        "run_skill",
                        "delete",
                        "",
                        None,
                    ]
                )
        elif choice == 6:
            steps = obj.get("steps")
            if isinstance(steps, list) and steps and isinstance(steps[0], dict):
                steps[0]["target"] = rng.choice(
                    [
                        "n4",
                        "f1",
                        "page",
                        "../x",
                        "https://example.com",
                        "#id",
                        "n..4",
                        "",
                        4,
                        None,
                    ]
                )
        elif choice == 7:
            steps = obj.get("steps")
            if isinstance(steps, list) and steps and isinstance(steps[0], dict):
                steps[0]["args"] = rng.choice(
                    [
                        [],
                        [{"name": "value", "slot": "query"}],
                        [
                            {"name": "value", "slot": "query"},
                            {"name": "value", "slot": "query"},
                        ],
                        [
                            {"name": "a", "slot": "slot_a"},
                            {"name": "b", "slot": "slot_b"},
                        ],
                        [
                            {"name": "a", "slot": "slot_a"},
                            {"name": "a", "slot": "slot_b"},
                        ],
                        [{"name": f"a{index}", "slot": "slot_a"} for index in range(13)],
                        [{"name": "value", "slot": "../x"}],
                        [{"name": "value", "slot": "query", "extra": 1}],
                        [{"name": "value"}],
                        "not-a-list",
                    ]
                )
        elif choice == 8:
            steps = obj.get("steps")
            if isinstance(steps, list) and steps and isinstance(steps[0], dict):
                steps[0]["x"] = rng.choice([None, 0, 10, -1, True, False, 1.0, "1", [1]])
                steps[0]["y"] = rng.choice([None, 0, 20, -1, True, False, 2.5, "2", {"v": 1}])
        elif choice == 9:
            key = rng.choice(["risk", "run_id", "effect", "authorization", "check", "extra"])
            obj[key] = rng.choice([True, "x", 1, None, {"nested": 1}])
        elif choice == 10:
            steps = obj.get("steps")
            if isinstance(steps, list) and steps and isinstance(steps[0], dict):
                key = rng.choice(["x", "y", "args", "op", "target"])
                steps[0].pop(key, None)
        else:
            key = rng.choice(["v", "observation", "mode", "message", "steps"])
            obj.pop(key, None)
    return obj


def _fuzz_outcomes(seed: int, iterations: int = 1000) -> list[tuple[bool, bool, bool]]:
    rng = random.Random(seed)
    validator = Draft202012Validator(_load_schema("proposal.json"))
    raw_fixture: Any = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw_fixture, dict)
    fixture = cast(dict[str, Any], raw_fixture)
    baselines = [factory() for _, factory in PROPOSAL_FACTORIES]
    baselines.append(fixture)
    outcomes: list[tuple[bool, bool, bool]] = []
    for index in range(iterations):
        mutated = (
            copy.deepcopy(fixture) if index == 0 else _mutate_proposal(rng, rng.choice(baselines))
        )
        schema_valid = validator.is_valid(mutated)
        model: Proposal | None = None
        model_valid = True
        try:
            model = Proposal.model_validate(mutated)
        except ValidationError:
            model_valid = False
        parsed: Proposal | None = None
        parse_valid = True
        try:
            parsed = parse_proposal(_json(mutated))
        except ContractError:
            parse_valid = False
        assert model_valid == parse_valid, mutated
        if parse_valid:
            assert schema_valid, mutated
            assert model is not None
            assert parsed is not None
            assert parsed == model
            assert parsed.model_dump(mode="json") == mutated
        if not schema_valid:
            assert not model_valid
            assert not parse_valid
        outcomes.append((schema_valid, model_valid, parse_valid))
    return outcomes


def test_fuzz_1000_mutations_fixed_seed() -> None:
    seed = 20261221
    outcomes = _fuzz_outcomes(seed)
    assert len(outcomes) == 1000
    assert outcomes[0] == (True, True, True)
    assert any(accepted for _, _, accepted in outcomes)
    assert any(not accepted for _, _, accepted in outcomes)
    assert _fuzz_outcomes(seed) == outcomes
    fixture = parse_proposal(FIXTURE_PATH.read_bytes())
    assert fixture.model_dump(mode="json") == _proposal_act_fill()


# ---------------------------------------------------------------------------
# Ports and deterministic in-memory fakes
# ---------------------------------------------------------------------------


def test_fakes_satisfy_protocols() -> None:
    assert isinstance(FakeRegistry(), Registry)
    assert isinstance(FakeClock(), Clock)
    assert isinstance(FakeStopToken(), StopToken)
    assert isinstance(FakePlanner(), Planner)
    assert isinstance(FakeDriver(), Driver)


def test_fake_registry_registration_and_lookup() -> None:
    recorder = Recorder()
    registry = FakeRegistry(recorder=recorder)
    registry.register_operation("op1", ["a", "b"])
    registry.register_skill("skill1", ["p"])
    registry.register_reader("reader1", ["title", "status"])
    registry.register_field("extra_field")

    assert registry.get_operation("op1") == RegisteredSpec(id="op1", params=("a", "b"))
    assert registry.get_operation("missing") is None
    assert registry.get_skill("skill1") == RegisteredSpec(id="skill1", params=("p",))
    assert registry.get_skill("missing") is None
    assert registry.get_reader("reader1") == RegisteredSpec(
        id="reader1", fields=("title", "status")
    )
    assert registry.get_reader("missing") is None
    assert registry.has_field("title") is True
    assert registry.has_field("extra_field") is True
    assert registry.has_field("missing") is False

    assert recorder.names == [
        "registry.register_operation",
        "registry.register_skill",
        "registry.register_reader",
        "registry.register_field",
        "registry.get_operation",
        "registry.get_operation",
        "registry.get_skill",
        "registry.get_skill",
        "registry.get_reader",
        "registry.get_reader",
        "registry.has_field",
        "registry.has_field",
        "registry.has_field",
    ]
    assert recorder.entries[0].args == ("op1", ("a", "b"))
    assert registry.calls == recorder.entries
    assert registry.call_names == recorder.names


@pytest.mark.parametrize("bad_id", ["", "../x", "has space", "a..b", "x" * 65, "#id"])
def test_fake_registry_rejects_invalid_ids(bad_id: str) -> None:
    registry = FakeRegistry()
    for method in (
        registry.register_operation,
        registry.register_skill,
        registry.register_reader,
    ):
        with pytest.raises(ContractError):
            method(bad_id)
    with pytest.raises(ContractError):
        registry.register_field(bad_id)


def test_fake_registry_rejects_duplicate_or_invalid_params() -> None:
    recorder = Recorder()
    registry = FakeRegistry(recorder=recorder)
    with pytest.raises(ContractError):
        registry.register_operation("op1", ["a", "a"])
    with pytest.raises(ContractError):
        registry.register_skill("skill1", ["p", "../q"])
    with pytest.raises(ContractError):
        registry.register_reader("reader1", ["f", "f"])
    with pytest.raises(ContractError):
        registry.register_reader("reader1", ["bad field"])
    assert registry.get_operation("op1") is None
    assert registry.get_skill("skill1") is None
    assert registry.get_reader("reader1") is None
    assert recorder.names == [
        "registry.get_operation",
        "registry.get_skill",
        "registry.get_reader",
    ]


def test_fake_clock_behavior() -> None:
    recorder = Recorder()
    clock = FakeClock(recorder=recorder)
    assert clock.now_ns() == 0
    assert clock.advance(5) == 5
    assert clock.now_ns() == 5
    assert clock.set(100) == 100
    assert clock.now_ns() == 100
    assert recorder.names == [
        "clock.now_ns",
        "clock.advance",
        "clock.now_ns",
        "clock.set",
        "clock.now_ns",
    ]
    with pytest.raises(ValueError):
        FakeClock(-1)
    with pytest.raises(ValueError):
        FakeClock(True)
    with pytest.raises(ValueError):
        clock.advance(-1)
    with pytest.raises(ValueError):
        clock.advance(True)
    with pytest.raises(ValueError):
        clock.set(-1)
    with pytest.raises(ValueError):
        clock.set(False)


def _flag(value: bool) -> bool:
    return value


def test_fake_stop_token_behavior() -> None:
    recorder = Recorder()
    token = FakeStopToken(epoch=2, recorder=recorder)
    assert token.epoch == 2
    assert _flag(token.stopped) is False
    token.check(2)
    with pytest.raises(StopRequested) as exc:
        token.check(1)
    assert exc.value.code == ErrorCode.INTERRUPTED
    assert token.trip() == 3
    assert token.epoch == 3
    assert _flag(token.stopped) is True
    with pytest.raises(StopRequested):
        token.check(3)
    assert token.resume() == 4
    assert token.epoch == 4
    assert _flag(token.stopped) is False
    token.check(4)
    with pytest.raises(ValueError):
        token.resume(4)
    with pytest.raises(ValueError):
        token.resume(3)
    with pytest.raises(ValueError):
        token.resume(True)
    assert token.resume(10) == 10
    token.check(10)
    assert recorder.names == [
        "stop.check",
        "stop.check",
        "stop.trip",
        "stop.check",
        "stop.resume",
        "stop.check",
        "stop.resume",
        "stop.check",
    ]
    with pytest.raises(ValueError):
        FakeStopToken(-1)
    with pytest.raises(ValueError):
        FakeStopToken(True)


async def test_fake_planner_behavior() -> None:
    recorder = Recorder()
    first = parse_proposal(_json(_proposal("finish", [], "one")))
    second = parse_proposal(_json(_proposal("finish", [], "two")))
    default = parse_proposal(_json(_proposal("finish", [], "default")))
    planner = FakePlanner([first], default=default, recorder=recorder)
    ctx: object = {"step": 1}
    assert await planner.decide(ctx, 100) == first
    assert await planner.decide(ctx, 200) == default
    planner.enqueue(second)
    assert await planner.decide(ctx, 300) == second
    assert await planner.decide(ctx, 400) == default
    assert planner.contexts == [(ctx, 100), (ctx, 200), (ctx, 300), (ctx, 400)]
    assert recorder.names == ["planner.decide"] * 4
    assert recorder.entries[0].args == (ctx, 100)
    with pytest.raises(ValueError):
        await planner.decide(ctx, -1)
    with pytest.raises(ValueError):
        await planner.decide(ctx, True)
    assert recorder.names == ["planner.decide"] * 4


async def test_fake_planner_raises_unavailable_without_script() -> None:
    planner = FakePlanner()
    with pytest.raises(UnavailableError) as exc:
        await planner.decide(object(), 0)
    assert exc.value.code == ErrorCode.UNAVAILABLE


async def test_fake_driver_observe_and_errors() -> None:
    recorder = Recorder()
    obs = _obs_model()
    scope = _scope_model()
    driver = FakeDriver(observation=obs, recorder=recorder)
    assert await driver.observe(scope, 50) == obs
    assert recorder.names == ["driver.observe"]
    other_scope = Scope.model_validate({**_scope(), "id": OTHER_ID})
    with pytest.raises(MismatchError) as exc:
        await driver.observe(other_scope, 50)
    assert exc.value.code == ErrorCode.MISMATCH
    with pytest.raises(ValueError):
        await driver.observe(scope, -1)
    with pytest.raises(ValueError):
        await driver.observe(scope, True)
    empty = FakeDriver()
    with pytest.raises(UnavailableError) as exc2:
        await empty.observe(scope, 0)
    assert exc2.value.code == ErrorCode.UNAVAILABLE


async def test_fake_driver_resolve_authority_and_purity() -> None:
    recorder = Recorder()
    clock = FakeClock(now_ns=1000, recorder=recorder)
    registry = FakeRegistry(recorder=recorder)
    registry.register_operation("op1", ("a", "b"))
    recorder.clear()
    obs = _obs_model()
    task = _task_model()
    before = [Check.model_validate(_check_eq())]
    after = [Check.model_validate(_check_exists())]
    driver = FakeDriver(
        observation=obs,
        registry=registry,
        clock=clock,
        epoch=5,
        recorder=recorder,
        before=before,
        after=after,
    )
    task_before = task.model_dump(mode="json")
    obs_before = obs.model_dump(mode="json")
    step = Step.model_validate(_step_fill())
    intent1 = await driver.resolve(step, obs, task)
    intent2 = await driver.resolve(step, obs, task)
    assert task.model_dump(mode="json") == task_before
    assert obs.model_dump(mode="json") == obs_before
    assert driver.observation == obs
    assert intent1.run_id == RUN_ID
    assert intent1.epoch == 5
    assert intent1.scope_id == SCOPE_ID
    assert intent1.revision == 3
    assert intent1.bindings == {"value": "hello"}
    assert intent1.effect == Effect.DRAFT
    assert intent1.deadline_ns == 1000 + task.deadline_ms * 1_000_000
    assert intent1.before == before
    assert intent1.after == after
    assert intent1.action_id != intent2.action_id
    for intent in (intent1, intent2):
        parsed = uuid.UUID(intent.action_id)
        assert parsed.version == 4
        assert parsed.variant == uuid.RFC_4122
    assert recorder.names == [
        "driver.resolve",
        "clock.now_ns",
        "driver.resolve",
        "clock.now_ns",
    ]


async def test_fake_driver_resolve_uses_registry_without_mutation() -> None:
    recorder = Recorder()
    registry = FakeRegistry(recorder=recorder)
    registry.register_operation("op1", ("a", "b"))
    spec_before = registry.get_operation("op1")
    recorder.clear()
    obs = _obs_model()
    task = _task_model()
    driver = FakeDriver(
        observation=obs,
        registry=registry,
        clock=FakeClock(recorder=recorder),
        epoch=3,
        recorder=recorder,
    )
    args = [{"name": "a", "slot": "slot_a"}, {"name": "b", "slot": "slot_b"}]
    step = Step.model_validate(_step_invoke("op1", args))
    task_before = task.model_dump(mode="json")
    obs_before = obs.model_dump(mode="json")
    intent = await driver.resolve(step, obs, task)
    assert intent.bindings == {"a": "alpha", "b": 7}
    assert task.model_dump(mode="json") == task_before
    assert obs.model_dump(mode="json") == obs_before
    assert registry.get_operation("op1") == spec_before
    assert recorder.names == [
        "driver.resolve",
        "clock.now_ns",
        "registry.get_operation",
        "registry.get_operation",
    ]


async def test_fake_driver_resolve_effect_overrides() -> None:
    driver = FakeDriver(
        observation=_obs_model(),
        registry=_registry_with_specs(),
        epoch=1,
        effect_overrides={StepOp.FILL: Effect.DENY},
    )
    intent = await driver.resolve(Step.model_validate(_step_fill()), _obs_model(), _task_model())
    assert intent.effect == Effect.DENY


async def test_fake_driver_dispatch_scripted_and_default() -> None:
    recorder = Recorder()
    obs = _obs_model()
    task = _task_model()
    fill_intent = resolve_intent(
        Step.model_validate(_step_fill()),
        obs,
        task,
        registry=None,
        epoch=0,
        action_id=ACTION_ID,
        deadline_ns=10,
    )
    inspect_intent = resolve_intent(
        Step.model_validate(_step_inspect()),
        obs,
        task,
        registry=None,
        epoch=0,
        action_id=OTHER_ID,
        deadline_ns=10,
    )
    scripted = Result.model_validate(
        {
            "action_id": ACTION_ID,
            "status": "refused",
            "code": "REFUSAL",
            "effect": "none",
            "evidence_ref": None,
        }
    )
    driver = FakeDriver(observation=obs, recorder=recorder, results=[scripted])
    permit = object()
    result1 = await driver.dispatch(fill_intent, permit)
    assert result1 == scripted
    default_write = await driver.dispatch(fill_intent, permit)
    assert default_write.action_id == ACTION_ID
    assert default_write.status == ResultStatus.OK
    assert default_write.code == ErrorCode.OK
    assert default_write.effect == ResultEffect.CONFIRMED
    assert default_write.evidence_ref is None
    default_read = await driver.dispatch(inspect_intent, permit)
    assert default_read.action_id == OTHER_ID
    assert default_read.effect == ResultEffect.NONE
    assert recorder.names == ["driver.dispatch", "driver.dispatch", "driver.dispatch"]
    assert recorder.entries[0].args == (fill_intent, permit)
    driver.enqueue_result(scripted)
    assert await driver.dispatch(fill_intent, permit) == scripted


async def test_fake_driver_read_registry_and_scripted_verdicts() -> None:
    recorder = Recorder()
    registry = FakeRegistry(recorder=recorder)
    registry.register_reader("reader1", ("title",))
    recorder.clear()
    check = Check.model_validate(_check_eq())
    check_before = check.model_dump(mode="json")
    verdict = Verdict.model_validate(_verdict())
    default = Verdict.model_validate(
        {"state": "unknown", "check_id": "c1", "evidence_ref": None, "observed_ns": 5}
    )
    driver = FakeDriver(
        observation=_obs_model(),
        registry=registry,
        verdicts=[verdict],
        default_verdict=default,
        recorder=recorder,
    )
    assert await driver.read(check, 100) == verdict
    assert await driver.read(check, 100) == default
    assert check.model_dump(mode="json") == check_before
    assert registry.get_reader("reader1") == RegisteredSpec(id="reader1", fields=("title",))
    assert recorder.names == [
        "driver.read",
        "registry.get_reader",
        "driver.read",
        "registry.get_reader",
        "registry.get_reader",
    ]


async def test_fake_driver_read_refuses_unregistered_reader_or_field() -> None:
    registry = FakeRegistry()
    registry.register_reader("reader1", ("title",))
    driver = FakeDriver(
        observation=_obs_model(),
        registry=registry,
        default_verdict=Verdict.model_validate(_verdict()),
    )
    bad_reader = Check.model_validate({**_check_eq(), "reader": "reader2"})
    with pytest.raises(ContractError):
        await driver.read(bad_reader, 0)
    bad_field = Check.model_validate({**_check_eq(), "field": "body"})
    with pytest.raises(ContractError):
        await driver.read(bad_field, 0)
    good = Check.model_validate(_check_eq())
    assert await driver.read(good, 0) == Verdict.model_validate(_verdict())


async def test_fake_driver_read_requires_verdict_and_valid_deadline() -> None:
    driver = FakeDriver(observation=_obs_model())
    check = Check.model_validate(_check_eq())
    with pytest.raises(UnavailableError) as exc:
        await driver.read(check, 0)
    assert exc.value.code == ErrorCode.UNAVAILABLE
    with pytest.raises(ValueError):
        await driver.read(check, -1)
    with pytest.raises(ValueError):
        await driver.read(check, True)


async def test_fake_driver_close_blocks_operations() -> None:
    recorder = Recorder()
    obs = _obs_model()
    task = _task_model()
    scope = _scope_model()
    driver = FakeDriver(observation=obs, recorder=recorder)
    step = Step.model_validate(_step_click())
    intent = resolve_intent(
        step,
        obs,
        task,
        registry=None,
        epoch=0,
        action_id=ACTION_ID,
        deadline_ns=0,
    )
    await driver.close()
    assert driver.closed is True
    assert recorder.names == ["driver.close"]
    check = Check.model_validate(_check_eq())
    with pytest.raises(UnavailableError) as exc:
        await driver.observe(scope, 0)
    assert exc.value.code == ErrorCode.UNAVAILABLE
    with pytest.raises(UnavailableError):
        await driver.resolve(step, obs, task)
    with pytest.raises(UnavailableError):
        await driver.dispatch(intent, object())
    with pytest.raises(UnavailableError):
        await driver.read(check, 0)
    await driver.close()
    assert driver.closed is True


async def test_shared_recorder_orders_cross_component_calls() -> None:
    recorder = Recorder()
    clock = FakeClock(now_ns=0, recorder=recorder)
    stop = FakeStopToken(epoch=0, recorder=recorder)
    registry = FakeRegistry(recorder=recorder)
    registry.register_operation("op1", ("a", "b"))
    registry.register_reader("reader1", ("title",))
    obs = _obs_model()
    task = _task_model()
    scope = _scope_model()
    proposal = parse_proposal(_json(_proposal("observe", [_step_inspect()])))
    planner = FakePlanner([proposal], recorder=recorder)
    driver = FakeDriver(
        observation=obs,
        registry=registry,
        clock=clock,
        stop=stop,
        epoch=0,
        default_verdict=Verdict.model_validate(_verdict()),
        recorder=recorder,
    )
    recorder.clear()

    stop.check(0)
    deadline = clock.now_ns() + 1_000
    decided = await planner.decide({"obs": obs.id}, deadline)
    assert decided == proposal
    assert await driver.observe(scope, deadline) == obs
    step = Step.model_validate(_step_click())
    intent = await driver.resolve(step, obs, task)
    result = await driver.dispatch(intent, object())
    assert result.code == ErrorCode.OK
    verdict = await driver.read(Check.model_validate(_check_eq()), 0)
    assert verdict == Verdict.model_validate(_verdict())
    await driver.close()

    expected_names = [
        "stop.check",
        "clock.now_ns",
        "planner.decide",
        "driver.observe",
        "driver.resolve",
        "clock.now_ns",
        "driver.dispatch",
        "driver.read",
        "registry.get_reader",
        "driver.close",
    ]
    assert recorder.names == expected_names
    assert clock.call_names == recorder.names
    assert stop.call_names == recorder.names
    assert registry.call_names == recorder.names
    assert planner.call_names == recorder.names
    assert driver.call_names == recorder.names
