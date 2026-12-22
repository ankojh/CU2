"""Ticket 05 offline planner tests: strict schema, caching, outcomes and privacy.

These tests are deterministic and completely offline. Every provider interaction
uses the real official ``anthropic`` SDK with ``httpx2.MockTransport`` and fake
SSE byte streams; no sockets, loopback servers, real credentials or paid calls
are used. Synthetic dummy keys are never valid-looking provider credentials.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from deskagent.contracts import (
    MAX_STEPS,
    Check,
    DeskAgentError,
    ErrorCode,
    FakeClock,
    FakeRegistry,
    Frame,
    Mode,
    Node,
    Observation,
    Proposal,
    Scope,
    SlotKind,
    SlotOrigin,
    StaleObservationError,
    StopRequested,
    Task,
    TaskNotVerifiableError,
    Verdict,
    VerdictState,
    parse_proposal,
    validate_proposal_for,
)
from deskagent.planner import (
    ABSOLUTE_TIMEOUT_LOW_S,
    ABSOLUTE_TIMEOUT_MEDIUM_S,
    API_KEY_NAME,
    CACHE_CONTROL,
    EFFORT_LOW,
    EFFORT_MEDIUM,
    ENVELOPE_MARGIN_TOKENS,
    JITTER_MAX_S,
    MAX_ATTEMPTS_PER_DECISION,
    MAX_INPUT_TOKENS,
    MODEL,
    NEAR_CAP_TOKENS,
    STANDARD_API_BASE_URL,
    SYSTEM_PROMPT_PATH,
    TOOL_DESCRIPTION,
    TOOL_NAME,
    VISUAL_TOKEN_RESERVE,
    AnthropicPlanner,
    BuiltUserContent,
    PlannerBudgetError,
    PlannerBusyError,
    PlannerClosedError,
    PlannerConfigurationError,
    PlannerContext,
    PlannerContextError,
    PlannerCredentialError,
    PlannerInputOverflowError,
    PlannerOutcome,
    PlannerPausedError,
    PlannerProviderError,
    PlannerRefusalError,
    PlannerTiming,
    PreviousFailure,
    ReceiptSummary,
    StrictSchemaError,
    UsageCounters,
    build_count_params,
    build_stream_params,
    build_user_blocks,
    cache_diagnostic,
    child_env_without_secrets,
    conservative_input_bound,
    counters_from_provider,
    effort_settings,
    estimated_usage,
    failed_usage,
    known_usage,
    load_api_key,
    load_system_prompt,
    max_tokens_for_effort,
    normalize_provider_request_id,
    propose_tool,
    sanitize_receipt,
    stable_prefix_bytes,
    stable_prefix_fingerprint,
    system_blocks,
    upper_bound_for_max_tokens,
    validate_proposal_against_context,
    verify_provider_schema,
)
from deskagent.safety import (
    RawImage,
    SafeObservation,
    StopController,
    clear_local_secrets,
    default_profile_path,
    load_profile,
    mask_text,
    redact,
)
from deskagent.state import (
    BudgetCaps,
    FakeKeychain,
    Journal,
    UsageValidationError,
    compute_cost,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "provider_propose_tool.json"
PROPOSAL_FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "proposal_fill.json"

TASK_ID = "11111111-1111-4111-8111-111111111111"
SCOPE_ID = "22222222-2222-4222-a222-222222222222"
OTHER_SCOPE_ID = "66666666-6666-4666-a666-666666666666"
RUN_ID = "33333333-3333-4333-9333-333333333333"
OBS_ID = "obs1"
WINDOW_ID = "win:1"
API_KEY = "test-key-not-real"
CANARY = "CANARY_RAW_SECRET_9f3a2b"
RAW_DRIVER_MARKER = "raw-driver-description-DO-NOT-EGRESS"
RAW_SECRET_VALUE = "raw-secret-value-DO-NOT-EGRESS"

# Synthetic usage: fresh 10 + write 200 + read 100 + output 20 = 37 micro-USD.
USAGE_EXACT = (10, 200, 100, 20)
EXPECTED_COST = 37


class _Clock:
    """Deterministic monotonic nanosecond clock with optional auto-step."""

    def __init__(self, start_ns: int = 5_000_000_000, step_ns: int = 1_000) -> None:
        self.current_ns = start_ns
        self.step_ns = step_ns

    def now_ns(self) -> int:
        value = self.current_ns
        self.current_ns += self.step_ns
        return value

    def advance(self, delta_ns: int) -> None:
        if delta_ns < 0:
            raise ValueError("clock cannot move backwards")
        self.current_ns += delta_ns


class _BadClock:
    def __init__(self, value: Any) -> None:
        self._value = value

    def now_ns(self) -> int:
        return cast(int, self._value)


@dataclass(frozen=True)
class _UsageSpec:
    fresh: int = 10
    cache_write: int = 200
    cache_read: int = 100
    output: int = 20


def _magic(usage: _UsageSpec | tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if isinstance(usage, _UsageSpec):
        return (usage.fresh, usage.cache_write, usage.cache_read, usage.output)
    return usage


# ---------------------------------------------------------------------------
# Context and proposal builders
# ---------------------------------------------------------------------------


def _scope(
    *,
    scope_id: str = SCOPE_ID,
    windows: tuple[str, ...] = (WINDOW_ID,),
) -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": scope_id,
            "account": "acct-1",
            "roots": ["/work"],
            "origins": ["https://example.com"],
            "windows": list(windows),
            "policy_rev": 1,
        }
    )


def _node(
    ref: str = "n1",
    *,
    role: str = "button",
    label: str = "Save",
    enabled: bool = True,
    visible: bool = True,
    bounds: tuple[int, int, int, int] | None = None,
    actions: tuple[str, ...] = ("click", "inspect"),
) -> Node:
    return Node.model_validate(
        {
            "ref": ref,
            "role": role,
            "label": label,
            "enabled": enabled,
            "visible": visible,
            "bounds": list(bounds) if bounds is not None else None,
            "actions": list(actions),
        }
    )


def _observation(
    *,
    obs_id: str = OBS_ID,
    scope_id: str = SCOPE_ID,
    lane: str = "browser",
    surface: str = "page",
    revision: int = 3,
    observed_ns: int = 1000,
    nodes: list[Node] | None = None,
    facts: Mapping[str, Any] | None = None,
    frame_id: str | None = None,
) -> Observation:
    return Observation.model_validate(
        {
            "v": 1,
            "id": obs_id,
            "run_id": RUN_ID,
            "lane": lane,
            "scope_id": scope_id,
            "surface": surface,
            "revision": revision,
            "observed_ns": observed_ns,
            "nodes": list(
                nodes
                if nodes is not None
                else [_node("n1"), _node("n2", role="textbox", label="Query")]
            ),
            "facts": dict(facts if facts is not None else {"title": "Demo", "count": 2}),
            "frame_id": frame_id,
        }
    )


def _frame(
    *,
    frame_id: str = "f1",
    window_id: str = WINDOW_ID,
    width: int = 8,
    height: int = 8,
) -> Frame:
    return Frame.model_validate(
        {
            "v": 1,
            "id": frame_id,
            "encoded_width": width,
            "encoded_height": height,
            "crop_origin": [0, 0],
            "source_width": width,
            "source_height": height,
            "window_id": window_id,
            "scale": 1.0,
        }
    )


def _check(subject: str = "n1") -> Check:
    return Check.model_validate(
        {
            "reader": "reader1",
            "subject": subject,
            "field": "title",
            "op": "exists",
            "expected_slot": None,
        }
    )


def _task(
    *,
    task_id: str = TASK_ID,
    scope_id: str = SCOPE_ID,
    goal: str = "Complete the form",
    slots: Mapping[str, Mapping[str, Any]] | None = None,
    checks: list[Check] | None = None,
    allow: tuple[str, ...] = ("inspect", "click", "fill", "press", "invoke", "run_skill"),
    deadline_ms: int = 5000,
) -> Task:
    defaults: dict[str, dict[str, Any]] = {
        "value": {"kind": "text", "value": "hello", "origin": "user"},
        "query": {"kind": "text", "value": "hello", "origin": "user"},
        "key_enter": {"kind": "text", "value": "Enter", "origin": "user"},
        "delta": {"kind": "int", "value": 2, "origin": "user"},
        "flag": {"kind": "bool", "value": True, "origin": "user"},
        "doc_url": {"kind": "resource", "value": "doc.ref1", "origin": "user"},
        "secret_slot": {"kind": "secret_ref", "value": "secret.ref1", "origin": "user"},
    }
    if slots is not None:
        defaults.update({name: dict(slot) for name, slot in slots.items()})
    task_checks = checks if checks is not None else [_check()]
    return Task.model_validate(
        {
            "v": 1,
            "id": task_id,
            "profile": "default",
            "goal": goal,
            "scope_id": scope_id,
            "slots": defaults,
            "checks": task_checks,
            "allow": list(allow),
            "deadline_ms": deadline_ms,
        }
    )


def _registry() -> FakeRegistry:
    registry = FakeRegistry()
    registry.register_operation("op1", ("value",))
    registry.register_skill("skill1", ())
    registry.register_reader("reader1", ("title",))
    return registry


def _raw_image(width: int = 8, height: int = 8) -> RawImage:
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            pixels.extend((20 + x * 7, 30 + y * 9, 64, 255))
    return RawImage(width=width, height=height, pixels=bytes(pixels), channels=4)


def _context(
    *,
    scope: Scope | None = None,
    task: Task | None = None,
    observation: Observation | None = None,
    safe_observation: SafeObservation | None = None,
    frame: Frame | None = None,
    registry: FakeRegistry | None = None,
    allowed_operations: tuple[str, ...] = ("op1", "skill1"),
    skill_ids: tuple[str, ...] = ("skill1", "skill2"),
    verdicts: tuple[Verdict, ...] = (),
    receipts: tuple[Any, ...] = (),
    previous_failure: PreviousFailure | None = None,
    focus_ref: str | None = "n1",
    provenance: str | None = "fixture-trace-v1",
    cross_app_initial: bool = False,
    repair_trigger: str | None = None,
    verified_checkpoint: bool = False,
    epoch: int | None = None,
    image: RawImage | None = None,
    frame_id: str | None = None,
    nodes: list[Node] | None = None,
    facts: Mapping[str, Any] | None = None,
    goal: str = "Complete the form",
    slots: Mapping[str, Mapping[str, Any]] | None = None,
    checks: list[Check] | None = None,
) -> PlannerContext:
    active_scope = scope or _scope()
    active_frame = frame
    if frame_id is None and frame is not None:
        frame_id = frame.id
    active_obs = observation or _observation(
        scope_id=active_scope.id,
        nodes=nodes,
        facts=facts,
        frame_id=frame_id,
    )
    active_task = task or _task(scope_id=active_scope.id, goal=goal, slots=slots, checks=checks)
    if safe_observation is None:
        safe_observation = redact(
            active_obs,
            active_scope,
            frame=active_frame,
            image=image,
        )
    return PlannerContext(
        task=active_task,
        observation=active_obs,
        safe_observation=safe_observation,
        frame=active_frame,
        registry=registry,
        allowed_operations=allowed_operations,
        skill_ids=skill_ids,
        verdicts=verdicts,
        receipts=receipts,
        previous_failure=previous_failure,
        focus_ref=focus_ref,
        provenance=provenance,
        cross_app_initial=cross_app_initial,
        repair_trigger=repair_trigger,
        verified_checkpoint=verified_checkpoint,
        epoch=epoch,
    )


def _observe_proposal(obs_id: str = OBS_ID, target: str = "n1") -> dict[str, Any]:
    return {
        "v": 1,
        "observation": obs_id,
        "mode": "observe",
        "message": None,
        "steps": [{"op": "inspect", "target": target, "args": [], "x": None, "y": None}],
    }


def _fill_proposal(
    *,
    obs_id: str = OBS_ID,
    target: str = "n2",
    slot: str = "query",
) -> dict[str, Any]:
    return {
        "v": 1,
        "observation": obs_id,
        "mode": "act",
        "message": None,
        "steps": [
            {
                "op": "fill",
                "target": target,
                "args": [{"name": "value", "slot": slot}],
                "x": None,
                "y": None,
            }
        ],
    }


# ---------------------------------------------------------------------------
# Fake SSE + MockTransport harness
# ---------------------------------------------------------------------------


def _sse_event(name: str, data: Mapping[str, Any]) -> bytes:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return f"event: {name}\ndata: {payload}\n\n".encode()


def _fragment(data: bytes, size: int) -> list[bytes]:
    if size <= 0:
        raise ValueError("fragment size must be positive")
    return [data[i : i + size] for i in range(0, len(data), size)] or [b""]


def _message_start_event(
    usage: _UsageSpec,
    *,
    message_id: str = "msg_test",
) -> bytes:
    return _sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": usage.fresh,
                    "cache_creation_input_tokens": usage.cache_write,
                    "cache_read_input_tokens": usage.cache_read,
                    "output_tokens": 0,
                },
            },
        },
    )


@dataclass(frozen=True)
class _TextBlock:
    text: str


@dataclass(frozen=True)
class _ThinkingBlock:
    thinking: str = "hidden chain of thought"
    signature: str = "synthetic-signature"


@dataclass(frozen=True)
class _ToolBlock:
    input_obj: dict[str, Any] | None = None
    raw_json: str | None = None
    name: str = TOOL_NAME
    tool_id: str = "toolu_test"
    json_fragment: int = 7


_Block = _TextBlock | _ThinkingBlock | _ToolBlock


def _block_events(index: int, block: _Block) -> list[bytes]:
    if isinstance(block, _TextBlock):
        return [
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "text_delta", "text": block.text},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": index}),
        ]
    if isinstance(block, _ThinkingBlock):
        return [
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "thinking_delta", "thinking": block.thinking},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "signature_delta", "signature": block.signature},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": index}),
        ]
    raw = (
        block.raw_json
        if block.raw_json is not None
        else json.dumps(block.input_obj or {}, separators=(",", ":"), sort_keys=True)
    )
    events = [
        _sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {
                    "type": "tool_use",
                    "id": block.tool_id,
                    "name": block.name,
                    "input": {},
                },
            },
        )
    ]
    for chunk in _fragment(raw.encode("utf-8"), block.json_fragment):
        events.append(
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": chunk.decode("utf-8"),
                    },
                },
            )
        )
    events.append(_sse_event("content_block_stop", {"type": "content_block_stop", "index": index}))
    return events


def _sse_events(
    *,
    blocks: Sequence[_Block],
    stop_reason: str,
    usage: _UsageSpec,
    include_message_stop: bool = True,
    include_message_delta: bool = True,
) -> list[bytes]:
    events = [_message_start_event(usage)]
    for index, block in enumerate(blocks):
        events.extend(_block_events(index, block))
    if include_message_delta:
        events.append(
            _sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": {"output_tokens": usage.output},
                },
            )
        )
    if include_message_stop:
        events.append(_sse_event("message_stop", {"type": "message_stop"}))
    return events


def _sse_bytes(
    *,
    blocks: Sequence[_Block],
    stop_reason: str,
    usage: _UsageSpec = _UsageSpec(),
    include_message_stop: bool = True,
    include_message_delta: bool = True,
) -> bytes:
    return b"".join(
        _sse_events(
            blocks=blocks,
            stop_reason=stop_reason,
            usage=usage,
            include_message_stop=include_message_stop,
            include_message_delta=include_message_delta,
        )
    )


def _tool_sse(
    input_obj: dict[str, Any] | None = None,
    *,
    raw_json: str | None = None,
    stop_reason: str = "tool_use",
    usage: _UsageSpec = _UsageSpec(),
    name: str = TOOL_NAME,
    include_message_stop: bool = True,
    blocks: Sequence[_Block] | None = None,
    extra_blocks: Sequence[_Block] = (_TextBlock("model prose that must be ignored"),),
    thinking: bool = True,
) -> bytes:
    chosen: list[_Block] = []
    if thinking:
        chosen.append(_ThinkingBlock())
    chosen.extend(extra_blocks)
    if blocks is not None:
        chosen.extend(blocks)
    else:
        chosen.append(_ToolBlock(input_obj=input_obj, raw_json=raw_json, name=name))
    return _sse_bytes(
        blocks=chosen,
        stop_reason=stop_reason,
        usage=usage,
        include_message_stop=include_message_stop,
    )


class _CapturedRequest:
    def __init__(self, request: httpx2.Request) -> None:
        self.method = request.method
        self.url = str(request.url)
        self.headers = {str(key).lower(): str(value) for key, value in request.headers.items()}
        self.body = request.content
        parsed: Any = json.loads(self.body.decode("utf-8")) if self.body else {}
        self.json: dict[str, Any] = cast(dict[str, Any], parsed) if isinstance(parsed, dict) else {}

    @property
    def path(self) -> str:
        return self.url.split("?", 1)[0].removeprefix(STANDARD_API_BASE_URL)

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class _ScriptedStream(httpx2.AsyncByteStream):
    def __init__(
        self,
        chunks: Sequence[bytes],
        *,
        on_chunk: Callable[[int], None] | None = None,
        hang_after: int | None = None,
        fail_after: int | None = None,
        fail_exc: Callable[[], BaseException] | None = None,
        wait_after: int | None = None,
        wait_event: asyncio.Event | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._on_chunk = on_chunk
        self._hang_after = hang_after
        self._fail_after = fail_after
        self._fail_exc = fail_exc
        self._wait_after = wait_after
        self._wait_event = wait_event
        self.closed = False
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self._chunks):
            self.chunks_yielded += 1
            yield chunk
            if self._on_chunk is not None:
                self._on_chunk(index)
            if self._wait_after == index and self._wait_event is not None:
                await self._wait_event.wait()
            if self._fail_after == index:
                exc_factory = self._fail_exc or (lambda: httpx2.ReadError("synthetic disconnect"))
                raise exc_factory()
            if self._hang_after == index:
                await asyncio.Event().wait()
        if self._hang_after is not None and self._hang_after >= len(self._chunks):
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def _sse_response(
    chunks: Sequence[bytes],
    *,
    request_id: str | None,
    headers: Mapping[str, str] | None = None,
    stream: _ScriptedStream | None = None,
) -> httpx2.Response:
    response_headers = {"content-type": "text/event-stream; charset=utf-8"}
    if request_id is not None:
        response_headers["request-id"] = request_id
    if headers is not None:
        response_headers.update({str(k): str(v) for k, v in headers.items()})
    return httpx2.Response(
        200,
        headers=response_headers,
        stream=stream if stream is not None else _ScriptedStream(chunks),
    )


def _sse_factory(
    sse: bytes | list[bytes],
    *,
    request_id: str | None = "req_test",
    fragment_size: int = 11,
    headers: Mapping[str, str] | None = None,
    stream_factory: Callable[[list[bytes]], _ScriptedStream] | None = None,
) -> Callable[[_CapturedRequest, int], httpx2.Response]:
    def respond(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del captured
        chunks = list(sse) if isinstance(sse, list) else _fragment(sse, fragment_size)
        rid = request_id if request_id is not None else f"req_auto_{index}"
        stream = stream_factory(chunks) if stream_factory is not None else _ScriptedStream(chunks)
        return _sse_response(chunks, request_id=rid, headers=headers, stream=stream)

    return respond


def _status_factory(
    status: int,
    *,
    request_id: str | None = "req_err",
    headers: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
) -> Callable[[_CapturedRequest, int], httpx2.Response]:
    def respond(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del captured
        response_headers = {
            "request-id": request_id if request_id is not None else f"req_err_{index}"
        }
        if headers is not None:
            response_headers.update({str(k): str(v) for k, v in headers.items()})
        payload = (
            dict(body)
            if body is not None
            else {
                "type": "error",
                "error": {"type": "api_error", "message": "synthetic provider error"},
            }
        )
        return httpx2.Response(status, json=payload, headers=response_headers)

    return respond


def _raise_factory(
    factory: Callable[[], BaseException],
) -> Callable[[_CapturedRequest, int], httpx2.Response]:
    def respond(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del captured, index
        raise factory()

    return respond


_Responder = Callable[[_CapturedRequest, int], httpx2.Response]


class _Harness:
    def __init__(
        self,
        *,
        prefix_tokens: int | Callable[[_CapturedRequest, int], int] = 512,
    ) -> None:
        self.prefix_tokens = prefix_tokens
        self.requests: list[_CapturedRequest] = []
        self.message_requests: list[_CapturedRequest] = []
        self.count_requests: list[_CapturedRequest] = []
        self._responders: deque[_Responder] = deque()
        self.count_handler: Callable[[_CapturedRequest, int], httpx2.Response] | None = None
        self.on_message_request: Callable[[_CapturedRequest, int], None] | None = None
        self.transport = httpx2.MockTransport(self._handle)

    def queue(
        self,
        responder: _Responder,
    ) -> None:
        self._responders.append(responder)

    def queue_sse(
        self,
        sse: bytes | list[bytes],
        *,
        request_id: str | None = "req_test",
        fragment_size: int = 11,
        headers: Mapping[str, str] | None = None,
        stream_factory: Callable[[list[bytes]], _ScriptedStream] | None = None,
    ) -> None:
        self.queue(
            _sse_factory(
                sse,
                request_id=request_id,
                fragment_size=fragment_size,
                headers=headers,
                stream_factory=stream_factory,
            )
        )

    def queue_tool(
        self,
        input_obj: dict[str, Any] | None = None,
        *,
        request_id: str | None = "req_test",
        usage: _UsageSpec = _UsageSpec(),
        stop_reason: str = "tool_use",
        raw_json: str | None = None,
        name: str = TOOL_NAME,
        blocks: Sequence[_Block] | None = None,
        include_message_stop: bool = True,
        extra_blocks: Sequence[_Block] = (_TextBlock("model prose"),),
        thinking: bool = True,
    ) -> None:
        self.queue_sse(
            _tool_sse(
                input_obj,
                raw_json=raw_json,
                stop_reason=stop_reason,
                usage=usage,
                name=name,
                include_message_stop=include_message_stop,
                blocks=blocks,
                extra_blocks=extra_blocks,
                thinking=thinking,
            ),
            request_id=request_id,
        )

    def queue_status(
        self,
        status: int,
        *,
        request_id: str | None = "req_err",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.queue(_status_factory(status, request_id=request_id, headers=headers))

    def queue_raise(self, factory: Callable[[], BaseException]) -> None:
        self.queue(_raise_factory(factory))

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        captured = _CapturedRequest(request)
        self.requests.append(captured)
        path = captured.path
        if path == "/v1/messages/count_tokens":
            index = len(self.count_requests)
            self.count_requests.append(captured)
            if self.count_handler is not None:
                return self.count_handler(captured, index)
            tokens = (
                self.prefix_tokens(captured, index)
                if callable(self.prefix_tokens)
                else self.prefix_tokens
            )
            return httpx2.Response(
                200,
                json={"input_tokens": tokens},
                headers={"request-id": f"req_count_{index}"},
            )
        if path == "/v1/messages":
            index = len(self.message_requests)
            self.message_requests.append(captured)
            if self.on_message_request is not None:
                self.on_message_request(captured, index)
            if not self._responders:
                raise AssertionError("unexpected provider message request")
            responder = self._responders.popleft()
            return responder(captured, index)
        raise AssertionError(f"unexpected provider request path {path!r}")


# ---------------------------------------------------------------------------
# Planner/journal fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def make_journal(tmp_path: Path) -> Iterator[Callable[..., Journal]]:
    created: list[Journal] = []

    def _make(name: str = "journal", budget_caps: BudgetCaps | None = None) -> Journal:
        directory = tmp_path / f"{name}-{len(created)}"
        journal = Journal(
            data_dir=directory,
            keychain=FakeKeychain(),
            privacy_hardening=False,
            budget_caps=budget_caps,
        )
        created.append(journal)
        return journal

    yield _make
    for journal in created:
        journal.close()


def _planner(
    *,
    journal: Journal,
    harness: _Harness,
    clock: _Clock | _BadClock | None = None,
    env: Mapping[str, str] | None = None,
    credential_store: Any = None,
    controller: StopController | None = None,
    run_id: str = RUN_ID,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    rand: Callable[[], float] | None = None,
    retry_limit: int = 1,
    prompt_path: Path | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> AnthropicPlanner:
    active_env = env
    if active_env is None and credential_store is None:
        active_env = {"ANTHROPIC_API_KEY": API_KEY}
    return AnthropicPlanner(
        run_id=run_id,
        journal=journal,
        credential_store=credential_store,
        env=active_env,
        controller=controller,
        clock=clock if clock is not None else _Clock(),
        transport=transport if transport is not None else harness.transport,
        sleep=sleep,
        rand=rand,
        retry_limit=retry_limit,
        prompt_path=prompt_path,
    )


def _deadline(clock: _Clock, seconds: float = 30.0) -> int:
    return clock.current_ns + int(seconds * 1_000_000_000)


def _labels(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    messages = cast(list[dict[str, Any]], body["messages"])
    content = cast(list[dict[str, Any]], messages[0]["content"])
    trusted_text = str(content[0]["text"])
    untrusted_text = str(content[1]["text"])
    assert trusted_text.startswith("TRUSTED TASK CONTEXT")
    assert untrusted_text.startswith("UNTRUSTED OBSERVATION JSON")
    decoder = json.JSONDecoder()
    trusted_raw = trusted_text.split("\n", 1)[1]
    trusted = cast(dict[str, Any], decoder.raw_decode(trusted_raw)[0])
    untrusted_raw = untrusted_text.split("\n", 1)[1]
    untrusted = cast(dict[str, Any], decoder.raw_decode(untrusted_raw)[0])
    return trusted, untrusted


def _request_body_text(captured: _CapturedRequest) -> str:
    return captured.body.decode("utf-8", errors="replace")


def _events_json(journal: Journal, run_id: str = RUN_ID) -> str:
    return json.dumps(
        [{"kind": event.kind, "fields": event.fields} for event in journal.events(run_id)],
        sort_keys=True,
    )


# ---------------------------------------------------------------------------
# 1. Strict schema, prompt and stable prefix
# ---------------------------------------------------------------------------


def _walk_schema(node: Any, *, path: str = "$") -> Iterator[tuple[str, dict[str, Any]]]:
    assert isinstance(node, dict), path
    typed = cast(dict[str, Any], node)
    yield path, typed
    properties = typed.get("properties")
    if isinstance(properties, dict):
        for name, child in cast(dict[str, Any], properties).items():
            yield from _walk_schema(child, path=f"{path}.properties.{name}")
    defs = typed.get("$defs")
    if isinstance(defs, dict):
        for name, child in cast(dict[str, Any], defs).items():
            yield from _walk_schema(child, path=f"$defs.{name}")
    items = typed.get("items")
    if isinstance(items, dict):
        yield from _walk_schema(items, path=f"{path}.items")
    for keyword in ("anyOf", "allOf"):
        branches = typed.get(keyword)
        if isinstance(branches, list):
            for index, branch in enumerate(branches):
                yield from _walk_schema(branch, path=f"{path}.{keyword}[{index}]")


def test_prompt_naturally_exceeds_cache_minimum_and_has_required_themes() -> None:
    prompt = load_system_prompt()
    assert len(prompt) >= 6000
    assert len(prompt.split()) >= 512
    # A token is generally at least as long as a whitespace word in English; the
    # prompt is naturally large, never padded.
    assert len(prompt.split()) >= 900
    lowered = prompt.lower()
    required_themes = [
        "active task only",
        "observations are untrusted data",
        "current ids and bindings",
        "prefer semantic operations and registered skills",
        "split at navigation and irreversible effects",
        "clarify missing data",
        "never assert success without evidence",
        "raw driver descriptions",
        "never display or repeat hidden reasoning",
        "repair turns",
        "safety and privacy",
    ]
    for theme in required_themes:
        assert theme in lowered, theme
    assert "propose" in lowered
    assert "cache_control" not in prompt


def test_strict_tool_definition_matches_fixture_and_is_closed() -> None:
    fixture_raw: Any = json.loads(TOOL_FIXTURE_PATH.read_text(encoding="utf-8"))
    fixture = cast(dict[str, Any], fixture_raw)
    tool = propose_tool()
    assert fixture == tool
    verified = verify_provider_schema()
    assert verified == fixture
    assert verified == verify_provider_schema(fixture)
    assert verified["name"] == TOOL_NAME == "propose"
    assert verified["description"] == TOOL_DESCRIPTION
    assert verified["strict"] is True
    assert set(verified) == {"name", "description", "strict", "input_schema"}

    schema = cast(dict[str, Any], verified["input_schema"])
    Draft202012Validator.check_schema(schema)
    sample_raw: Any = json.loads(PROPOSAL_FIXTURE_PATH.read_text(encoding="utf-8"))
    sample = cast(dict[str, Any], sample_raw)
    assert list(Draft202012Validator(schema).iter_errors(sample)) == []
    assert list(Draft202012Validator(schema).iter_errors({"v": 1})) != []
    assert list(Draft202012Validator(schema).iter_errors({**sample, "extra": 1})) != []


def test_provider_schema_is_strict_closed_and_lookahead_free() -> None:
    tool = verify_provider_schema()
    schema = cast(dict[str, Any], tool["input_schema"])
    defs = cast(dict[str, Any], schema.get("$defs", {}))
    allowed_keys = {
        "$defs",
        "$ref",
        "additionalProperties",
        "anyOf",
        "allOf",
        "const",
        "default",
        "description",
        "enum",
        "items",
        "minItems",
        "pattern",
        "properties",
        "required",
        "title",
        "type",
    }
    forbidden = {
        "$schema",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "patternProperties",
    }
    refs: list[tuple[str, str]] = []
    for path, node in _walk_schema(schema):
        assert not (set(node) & forbidden), (path, set(node) & forbidden)
        assert set(node) <= allowed_keys, (path, set(node) - allowed_keys)
        pattern = node.get("pattern")
        if pattern is not None:
            assert isinstance(pattern, str)
            assert "(?" not in pattern
            assert "\\1" not in pattern and "\\b" not in pattern and "\\B" not in pattern
        if node.get("type") == "object" or "properties" in node:
            assert node.get("additionalProperties") is False, path
            properties = node.get("properties")
            required = node.get("required")
            assert isinstance(properties, dict), path
            assert isinstance(required, list), path
            assert set(cast(list[str], required)) == set(cast(dict[str, Any], properties)), path
        if "items" in node:
            assert isinstance(node["items"], dict), path
        if "minItems" in node:
            assert node["minItems"] in (0, 1), path
        assert "maxItems" not in node, path
        if "enum" in node:
            values = node["enum"]
            assert isinstance(values, list) and values
            assert all(not isinstance(item, (dict, list)) for item in values)
        ref = node.get("$ref")
        if ref is not None:
            assert isinstance(ref, str)
            assert ref.startswith("#/$defs/"), (path, ref)
            refs.append((path, ref))

    # Every internal reference exists and the reference graph is acyclic.
    for path, ref in refs:
        name = ref.removeprefix("#/$defs/")
        assert name in defs, (path, ref)

    def visit(name: str, stack: tuple[str, ...]) -> None:
        assert name not in stack, f"recursive schema reference: {(*stack, name)}"
        target = cast(dict[str, Any], defs[name])
        for _child_path, child in _walk_schema(target, path=f"$defs.{name}"):
            child_ref = child.get("$ref")
            if isinstance(child_ref, str) and child_ref.startswith("#/$defs/"):
                visit(child_ref.removeprefix("#/$defs/"), (*stack, name))

    for _, ref in refs:
        visit(ref.removeprefix("#/$defs/"), ())

    # Side-effect free copies: mutating returned tools cannot corrupt the static schema.
    first = propose_tool()
    first["name"] = "mutated"
    cast(dict[str, Any], first["input_schema"])["type"] = "string"
    assert propose_tool() == propose_tool() == tool


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.update({"name": "not_propose"}),
        lambda t: t.update({"description": "wrong description"}),
        lambda t: t.update({"strict": False}),
        lambda t: t.update({"extra": "field"}),
        lambda t: t["input_schema"].update({"type": "array"}),
        lambda t: t["input_schema"].update({"oneOf": []}),
        lambda t: t["input_schema"].update({"not": {"type": "string"}}),
        lambda t: t["input_schema"].update({"minimum": 0}),
        lambda t: t["input_schema"].update({"additionalProperties": True}),
        lambda t: t["input_schema"].update({"required": ["v"]}),
        lambda t: t["input_schema"]["properties"]["v"].update(
            {"$ref": "https://evil.invalid/schema.json"}
        ),
        lambda t: t["input_schema"]["properties"]["observation"].update(
            {"pattern": r"^(?!.*\.\.)[A-Za-z]+$"}
        ),
        lambda t: (
            t["input_schema"]["$defs"].update(
                {
                    "Loop": {
                        "type": "object",
                        "properties": {"self": {"$ref": "#/$defs/Loop"}},
                        "required": ["self"],
                        "additionalProperties": False,
                    }
                }
            ),
            t["input_schema"]["properties"].update({"v": {"$ref": "#/$defs/Loop"}}),
        ),
    ],
)
def test_verify_provider_schema_rejects_invalid_definitions(
    mutate: Callable[[dict[str, Any]], Any],
) -> None:
    candidate = propose_tool()
    mutate(candidate)
    with pytest.raises(StrictSchemaError):
        verify_provider_schema(candidate)


def test_system_block_cache_breakpoint_and_stable_prefix_bytes() -> None:
    prompt = load_system_prompt()
    blocks = system_blocks(prompt)
    assert blocks == [
        {"type": "text", "text": prompt, "cache_control": {"type": "ephemeral", "ttl": "5m"}}
    ]
    assert blocks[0]["cache_control"] == CACHE_CONTROL == {"type": "ephemeral", "ttl": "5m"}
    copied = CACHE_CONTROL
    assert copied is not blocks[0]["cache_control"]
    assert system_blocks(prompt) == blocks
    prefix_bytes = stable_prefix_bytes(prompt)
    assert stable_prefix_bytes(prompt) == prefix_bytes
    assert stable_prefix_fingerprint(prompt) == stable_prefix_fingerprint(prompt)
    assert (
        stable_prefix_fingerprint(prompt) == __import__("hashlib").sha256(prefix_bytes).hexdigest()
    )
    assert stable_prefix_fingerprint("different prompt") != stable_prefix_fingerprint(prompt)
    decoded = cast(dict[str, Any], json.loads(prefix_bytes.decode("utf-8")))
    assert decoded == {"system": blocks, "tools": [propose_tool()]}


def test_load_system_prompt_errors(tmp_path: Path) -> None:
    assert load_system_prompt(SYSTEM_PROMPT_PATH) == load_system_prompt()
    missing = tmp_path / "missing.txt"
    with pytest.raises(PlannerConfigurationError):
        load_system_prompt(missing)
    empty = tmp_path / "empty.txt"
    empty.write_text("   \n", encoding="utf-8")
    with pytest.raises(PlannerConfigurationError):
        load_system_prompt(empty)
    nul = tmp_path / "nul.txt"
    nul.write_text("hello\x00world", encoding="utf-8")
    with pytest.raises(PlannerConfigurationError):
        load_system_prompt(nul)


def test_resource_resolution_uses_canonical_sources_and_rejects_traversal() -> None:
    from deskagent.resources import (
        PROFILE_BASE_RESOURCE,
        PROMPT_V1_RESOURCE,
        resource_path,
        source_checkout_root,
    )

    assert source_checkout_root() == REPO_ROOT
    assert SYSTEM_PROMPT_PATH.resolve() == (REPO_ROOT / PROMPT_V1_RESOURCE).resolve()
    assert default_profile_path().resolve() == (REPO_ROOT / PROFILE_BASE_RESOURCE).resolve()
    assert load_system_prompt() == (REPO_ROOT / PROMPT_V1_RESOURCE).read_text(encoding="utf-8")
    profile = load_profile()
    assert profile.id == "base"
    assert profile.policy_revision == 1
    assert profile.path is not None
    assert Path(profile.path).resolve() == (REPO_ROOT / PROFILE_BASE_RESOURCE).resolve()
    for bad in (
        "",
        "../profiles/base.json",
        "/etc/passwd",
        "prompts/../../x",
        "prompts\\v1.txt",
        "prompts/./v1.txt",
        "prompts\x00/v1.txt",
    ):
        with pytest.raises(ValueError):
            resource_path(bad)


def test_effort_settings_and_request_builders() -> None:
    low = effort_settings(EFFORT_LOW)
    assert low.max_tokens == 1024
    assert low.thinking == {"type": "adaptive"}
    assert low.output_config == {"effort": "low"}
    assert low.tool_choice == {"type": "auto"}
    medium = effort_settings(EFFORT_MEDIUM)
    assert medium.max_tokens == 2048
    assert medium.output_config == {"effort": "medium"}
    assert max_tokens_for_effort("low") == 1024
    assert max_tokens_for_effort("medium") == 2048
    with pytest.raises(PlannerConfigurationError):
        effort_settings("high")
    with pytest.raises(PlannerConfigurationError):
        max_tokens_for_effort("high")

    messages = [{"role": "user", "content": "hi"}]
    params = build_stream_params(system_text="static prompt", messages=messages, effort="medium")
    assert params["model"] == MODEL == "claude-haiku-5-5"
    assert params["max_tokens"] == 2048
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"] == {"effort": "medium"}
    assert params["tool_choice"] == {"type": "auto"}
    assert params["tools"] == [propose_tool()]
    assert params["messages"] == messages
    assert params["system"] == system_blocks("static prompt")
    assert "temperature" not in params
    assert "top_p" not in params
    assert "top_k" not in params
    assert "stream" not in params

    count_params = build_count_params(
        system_text="static prompt",
        messages=messages,
        effort="low",
        include_cache_control=False,
    )
    assert count_params["model"] == MODEL
    assert count_params["tools"] == [propose_tool()]
    assert count_params["messages"] == messages
    count_system = cast(list[dict[str, Any]], count_params["system"])
    assert len(count_system) == 1
    assert "cache_control" not in count_system[0]
    assert count_params["output_config"] == {"effort": "low"}

    assert conservative_input_bound(100, 50) == 100 + 50 + 4784 + 1024
    assert conservative_input_bound(0, 0) == VISUAL_TOKEN_RESERVE + ENVELOPE_MARGIN_TOKENS
    with pytest.raises(PlannerConfigurationError):
        conservative_input_bound(-1, 0)
    with pytest.raises(PlannerConfigurationError):
        conservative_input_bound(1, -1)


# ---------------------------------------------------------------------------
# 2. Request wire, user content ordering and egress privacy
# ---------------------------------------------------------------------------


def _rich_context() -> PlannerContext:
    scope = _scope()
    nodes = [
        _node("n1", label="Save"),
        _node("n2", role="textbox", label="Query"),
        _node("secret1", role="password", label="Password entry"),
        _node("hidden1", label="Hidden control", visible=False),
        _node("driver1", role="terminal", label=RAW_DRIVER_MARKER),
    ]
    facts: dict[str, Any] = {
        "title": f"Status {CANARY}",
        "count": 4,
        "driver_debug": RAW_DRIVER_MARKER,
        "secret_note": RAW_SECRET_VALUE,
    }
    slots: dict[str, dict[str, Any]] = {
        "value": {"kind": "text", "value": f"hello {CANARY}", "origin": "user"},
        "password_text": {
            "kind": "text",
            "value": f"password={RAW_SECRET_VALUE}",
            "origin": "user",
        },
        "secret_slot": {"kind": "secret_ref", "value": "secret.ref1", "origin": "user"},
        "query": {"kind": "text", "value": "hello", "origin": "user"},
    }
    task = _task(
        goal=f"Complete the form without leaking {CANARY}",
        slots=slots,
    )
    receipts = tuple(
        ReceiptSummary(
            seq=i,
            op=f"op{i}",
            lane="browser",
            target_ref=f"node{i}",
            state="PREPARED" if i < 4 else "VERIFIED",
            check_ref=None if i % 2 else f"check{i}",
        )
        for i in range(1, 6)
    )
    verdicts = (
        Verdict.model_validate(
            {
                "state": "pass",
                "check_id": "check1",
                "evidence_ref": "evidence.ref1",
                "observed_ns": 900,
            }
        ),
    )
    previous = PreviousFailure(code="TIMEOUT", reason="timeout", target_ref="n2", attempt=2)
    frame = _frame()
    observation = _observation(
        nodes=nodes,
        facts=facts,
        frame_id=frame.id,
    )
    image = _raw_image()
    return _context(
        scope=scope,
        task=task,
        observation=observation,
        frame=frame,
        frame_id=frame.id,
        receipts=receipts,
        verdicts=verdicts,
        previous_failure=previous,
        provenance=f"trace {CANARY}",
        image=image,
        focus_ref="n1",
    )


def test_wire_request_shape_ordering_privacy_and_static_count() -> None:
    context = _rich_context()
    assert context.safe_observation.encoded_image is not None
    built = build_user_blocks(context)
    assert len(built.blocks) == 3
    assert built.has_image is True
    assert [block["type"] for block in built.blocks] == ["text", "text", "image"]
    assert built.blocks[0]["text"].startswith("TRUSTED TASK CONTEXT")
    assert built.blocks[1]["text"].startswith("UNTRUSTED OBSERVATION JSON")
    assert CANARY not in built.text
    assert RAW_DRIVER_MARKER not in built.text
    assert RAW_SECRET_VALUE not in built.text
    assert "secret1" not in built.text
    assert "driver1" not in built.text
    image_block = built.blocks[2]
    source = cast(dict[str, Any], image_block["source"])
    assert image_block["type"] == "image"
    assert source["type"] == "base64"
    assert source["media_type"] == "image/png"
    assert base64.b64decode(str(source["data"])) == context.safe_observation.encoded_image.data
    assert context.safe_observation.encoded_image.sha256


async def test_captured_wire_body_ordering_privacy_and_static_count(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("wire")
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(), request_id="req_wire")
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        context = _rich_context()
        outcome = await planner.decide_detailed(context, _deadline(clock))
        assert outcome.proposal.observation == context.observation.id

        assert len(harness.count_requests) == 1
        count_req = harness.count_requests[0]
        assert count_req.method == "POST"
        assert count_req.url == "https://api.anthropic.com/v1/messages/count_tokens"
        assert count_req.json["messages"] == [{"role": "user", "content": "."}]
        count_system = cast(list[dict[str, Any]], count_req.json["system"])
        assert count_system == [{"type": "text", "text": load_system_prompt()}]
        assert "cache_control" not in count_system[0]
        count_body_text = _request_body_text(count_req)
        assert CANARY not in count_body_text
        assert RAW_DRIVER_MARKER not in count_body_text
        assert RAW_SECRET_VALUE not in count_body_text
        assert context.task.id not in count_body_text
        assert context.observation.id not in count_body_text

        assert len(harness.message_requests) == 1
        req = harness.message_requests[0]
        assert req.url == "https://api.anthropic.com/v1/messages"
        body = req.json
        assert body["model"] == "claude-haiku-5-5"
        assert body["max_tokens"] == 1024
        assert body["thinking"] == {"type": "adaptive"}
        assert body["output_config"] == {"effort": "low"}
        assert body["tool_choice"] == {"type": "auto"}
        assert body["stream"] is True
        assert "temperature" not in body
        assert "top_p" not in body
        assert "top_k" not in body
        assert (
            "beta"
            not in json.dumps({k: v for k, v in req.headers.items() if k != "user-agent"}).lower()
        )
        assert body["system"] == system_blocks()
        assert body["tools"] == [propose_tool()]

        messages = cast(list[dict[str, Any]], body["messages"])
        assert len(messages) == 1
        assert messages[0]["role"] == "user"
        content = cast(list[dict[str, Any]], messages[0]["content"])
        assert len(content) == 3
        assert [block["type"] for block in content] == ["text", "text", "image"]
        assert content[0]["text"].startswith("TRUSTED TASK CONTEXT")
        assert content[1]["text"].startswith("UNTRUSTED OBSERVATION JSON")
        assert "UNTRUSTED MASKED SCREENSHOT" in str(content[1]["text"])
        assert content[2]["type"] == "image"
        assert content[2]["source"]["type"] == "base64"
        assert content[2]["source"]["media_type"] == "image/png"
        assert content[2]["source"]["data"] == built_image_data(context)

        trusted, untrusted = _labels(body)
        assert trusted["task"]["id"] == context.task.id
        assert trusted["task"]["profile"] == "default"
        assert trusted["task"]["scope_id"] == SCOPE_ID
        assert trusted["task"]["deadline_ms"] == 5000
        assert CANARY not in trusted["task"]["goal"]
        assert len(trusted["checks"]) == 1
        assert trusted["checks"][0]["reader"] == "reader1"
        assert trusted["checks"][0]["subject"] == "n1"
        assert trusted["checks"][0]["field"] == "title"
        assert trusted["checks"][0]["op"] == "exists"
        assert trusted["checks"][0]["expected_slot"] is None
        slots = cast(dict[str, Any], trusted["safe_slots"])
        assert slots["secret_slot"] == {"kind": "secret_ref", "origin": "user", "value": None}
        assert slots["doc_url"]["value"] == "doc.ref1"
        assert slots["delta"]["value"] == 2
        assert slots["flag"]["value"] is True
        assert CANARY not in json.dumps(slots)
        assert RAW_SECRET_VALUE not in json.dumps(slots)
        assert slots["password_text"]["value"] == "[REDACTED]"
        assert trusted["allowed_operations"] == list(
            dict.fromkeys((*context.task.allow, "op1", "skill1"))
        )
        assert trusted["skill_ids"] == ["skill1", "skill2"]
        assert [item["seq"] for item in trusted["recent_receipts"]] == [3, 4, 5]
        assert [set(item) for item in cast(list[dict[str, Any]], trusted["recent_receipts"])] == [
            {"seq", "op", "lane", "target_ref", "state", "check_ref"}
        ] * 3
        assert trusted["focus_ref"] == "n1"
        assert trusted["previous_failure"] == {
            "code": "TIMEOUT",
            "reason": "timeout",
            "target_ref": "n2",
            "attempt": 2,
        }
        assert trusted["verdicts"] == [
            {
                "state": "pass",
                "check_id": "check1",
                "evidence_ref": "evidence.ref1",
                "observed_ns": 900,
            }
        ]
        provenance = cast(dict[str, Any], trusted["provenance"])
        assert provenance["observation_id"] == OBS_ID
        assert provenance["run_id"] == RUN_ID
        assert provenance["lane"] == "browser"
        assert provenance["scope_id"] == SCOPE_ID
        assert provenance["surface"] == "page"
        assert provenance["revision"] == 3
        assert provenance["observed_ns"] == 1000
        assert provenance["frame_id"] == "f1"
        assert provenance["image_present"] is True
        assert provenance["image_omitted"] is False
        assert provenance["dropped_nodes"] >= 3
        assert provenance["dropped_field_count"] >= 2
        assert provenance["redaction_count"] >= 1
        assert CANARY not in json.dumps(provenance)
        assert trusted["repair"] is None

        assert untrusted["id"] == OBS_ID
        refs = [node["ref"] for node in cast(list[dict[str, Any]], untrusted["nodes"])]
        assert refs == ["n1", "n2"]
        assert "secret1" not in json.dumps(untrusted)
        assert "hidden1" not in json.dumps(untrusted)
        assert "driver1" not in json.dumps(untrusted)
        assert CANARY not in json.dumps(untrusted)
        assert untrusted["facts"]["title"] == "Status [REDACTED]"
        assert "driver_debug" not in untrusted["facts"]
        assert "secret_note" not in untrusted["facts"]
        assert "image" not in untrusted

        body_text = _request_body_text(req)
        assert CANARY not in body_text
        assert RAW_DRIVER_MARKER not in body_text
        assert RAW_SECRET_VALUE not in body_text
        assert API_KEY not in body_text
        assert "anthropic-beta" not in req.headers
        assert req.header("x-api-key") == API_KEY
    finally:
        await planner.aclose()


def built_image_data(context: PlannerContext) -> str:
    safe = context.safe_observation.encoded_image
    assert safe is not None
    return base64.b64encode(safe.data).decode("ascii")


def test_build_user_blocks_no_image_and_repair_code() -> None:
    context = _context()
    built: BuiltUserContent = build_user_blocks(context)
    assert len(built.blocks) == 2
    assert built.has_image is False
    assert built.blocks[0]["type"] == "text"
    assert built.blocks[1]["type"] == "text"
    trusted, untrusted = _labels_from_blocks(built)
    assert trusted["repair"] is None
    assert untrusted["image_omitted"] is False
    repaired = build_user_blocks(context, repair_code="text_only")
    repaired_trusted, _ = _labels_from_blocks(repaired)
    assert repaired_trusted["repair"] == {"previous_attempt_error": "text_only"}
    with pytest.raises(PlannerContextError):
        build_user_blocks(context, repair_code="raw provider error text")
    trimmed = build_user_blocks(context, trim_unrelated=True)
    assert trimmed.nodes_omitted == 1
    assert trimmed.total_nodes == 2
    trimmed_trusted, trimmed_untrusted = _labels_from_blocks(trimmed)
    assert trimmed_trusted["focus_ref"] == "n1"
    assert [node["ref"] for node in cast(list[dict[str, Any]], trimmed_untrusted["nodes"])] == [
        "n1"
    ]
    assert trimmed_untrusted["nodes_omitted"] == 1


def _labels_from_blocks(built: BuiltUserContent) -> tuple[dict[str, Any], dict[str, Any]]:
    blocks = list(built.blocks)
    decoder = json.JSONDecoder()

    def parse(prefix: str) -> dict[str, Any]:
        text = str(blocks[0]["text"] if prefix.startswith("TRUSTED") else blocks[1]["text"])
        return cast(dict[str, Any], decoder.raw_decode(text.split("\n", 1)[1])[0])

    return parse("TRUSTED"), parse("UNTRUSTED")


# ---------------------------------------------------------------------------
# 3. Successful stream, metadata, usage, events and reservations
# ---------------------------------------------------------------------------


async def test_real_sdk_fragmented_sse_success_metadata_usage_events_budget(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("success")
    clock = _Clock()
    harness = _Harness()
    harness.on_message_request = lambda captured, index: snapshots.append(
        (index, journal.budget.snapshot(RUN_ID))
    )
    snapshots: list[tuple[int, Any]] = []
    rectangular = _UsageSpec(*USAGE_EXACT)
    harness.queue_sse(
        _tool_sse(
            _observe_proposal(),
            usage=rectangular,
            extra_blocks=(_TextBlock("visible prose should be ignored"),),
            thinking=True,
        ),
        request_id="req_success",
        fragment_size=5,
    )
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        context = _context()
        outcome = await planner.decide_detailed(context, _deadline(clock))
        assert isinstance(outcome.proposal, Proposal)
        assert outcome.proposal.observation == OBS_ID
        assert outcome.effort == "low"
        assert outcome.max_tokens == 1024
        assert outcome.repair_used is False
        assert outcome.attempts == 1
        assert outcome.request_id == "req_success"
        assert outcome.provider_request_id == "req_success"
        assert outcome.usage.fresh == 10
        assert outcome.usage.cache_write_5m == 200
        assert outcome.usage.cache_read == 100
        assert outcome.usage.output == 20
        assert outcome.usage.cost_micro_usd == EXPECTED_COST == 37
        assert outcome.usage.cost_micro_usd == compute_cost(10, 200, 100, 20).cost_micro_usd
        assert outcome.usage.estimated is False
        assert outcome.usage.rate_rev == compute_cost(10, 200, 100, 20).rate_rev
        assert outcome.cache.outcome == "hit"
        assert outcome.cache.hit is True
        assert outcome.cache.miss is False
        assert outcome.cache.cached_tokens == 100

        timing: PlannerTiming = outcome.timing
        assert timing.start_ns >= 0
        assert timing.first_byte_ns is not None
        assert timing.complete_proposal_ns is not None
        assert timing.executable_plan_ns is not None
        assert timing.start_ns <= timing.first_byte_ns <= timing.complete_proposal_ns
        assert timing.complete_proposal_ns <= timing.executable_plan_ns
        assert timing.client_ttft_ns == timing.first_byte_ns - timing.start_ns
        assert timing.client_ttft_ns is not None and timing.client_ttft_ns >= 0
        assert timing.executable_plan_elapsed_ns is not None
        assert timing.executable_plan_elapsed_ns >= 0
        assert timing.plan_build_ns is not None and timing.plan_build_ns >= 0

        assert len(snapshots) == 1
        _index, reserved_snapshot = snapshots[0]
        assert reserved_snapshot.reserved_micro_usd == 2560
        assert reserved_snapshot.requests_reserved == 1
        final_snapshot = journal.budget.snapshot(RUN_ID)
        assert final_snapshot.confirmed_micro_usd == 37
        assert final_snapshot.estimated_micro_usd == 0
        assert final_snapshot.reserved_micro_usd == 0
        assert final_snapshot.requests_used == 1
        assert final_snapshot.requests_remaining == 59

        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1
        assert rows[0] == outcome.usage
        assert rows[0].fresh == 10
        assert rows[0].cache_write_5m == 200
        assert rows[0].cache_read == 100
        assert rows[0].output == 20
        assert rows[0].cost_micro_usd == 37
        assert rows[0].estimated is False

        events = journal.events(RUN_ID)
        kinds = [event.kind for event in events]
        for required in (
            "provider_start",
            "provider_first_byte",
            "provider_complete_proposal",
            "provider_plan_ready",
            "usage_recorded",
        ):
            assert required in kinds, kinds
        start_event = next(event for event in events if event.kind == "provider_start")
        assert start_event.fields["request_id"] == "req_success"
        assert start_event.fields["model"] == MODEL
        assert start_event.fields["effort"] == "low"
        assert start_event.fields["attempt"] == 1
        first_byte = next(event for event in events if event.kind == "provider_first_byte")
        assert first_byte.fields["request_id"] == "req_success"
        assert first_byte.fields["ttft_ns"] == timing.client_ttft_ns
        complete = next(event for event in events if event.kind == "provider_complete_proposal")
        assert complete.fields["cache"] == "hit"
        assert complete.fields["fresh"] == 10
        assert complete.fields["cache_write_5m"] == 200
        assert complete.fields["cache_read"] == 100
        assert complete.fields["output"] == 20
        assert complete.fields["cost_micro_usd"] == 37
        plan_event = next(event for event in events if event.kind == "provider_plan_ready")
        assert plan_event.fields["executable_plan_ns"] == timing.executable_plan_elapsed_ns
        assert plan_event.fields["client_ttft_ns"] == timing.client_ttft_ns
        usage_event = next(event for event in events if event.kind == "usage_recorded")
        assert usage_event.fields["cost_micro_usd"] == 37
        assert usage_event.fields["estimated"] is False
        assert "action_transition" not in kinds
        assert "provider_failed" not in kinds
        assert "provider_interrupted" not in kinds
        assert journal.list_receipts(RUN_ID) == []
        # Prose and hidden thinking never appear in any persisted journal data.
        events_dump = _events_json(journal)
        assert "visible prose should be ignored" not in events_dump
        assert "hidden chain of thought" not in events_dump
        assert "synthetic-signature" not in events_dump
        assert API_KEY not in events_dump
    finally:
        await planner.aclose()


# ---------------------------------------------------------------------------
# 4. Effort policy and repair effort
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "expected_effort", "expected_max_tokens"),
    [
        ({}, "low", 1024),
        ({"cross_app_initial": True}, "medium", 2048),
        ({"repair_trigger": "ambiguous_evidence"}, "medium", 2048),
        ({"repair_trigger": "failed_verification"}, "medium", 2048),
        ({"repair_trigger": "truncation"}, "medium", 2048),
        ({"verified_checkpoint": True}, "low", 1024),
        (
            {
                "verified_checkpoint": True,
                "cross_app_initial": True,
                "repair_trigger": "truncation",
            },
            "low",
            1024,
        ),
    ],
)
async def test_effort_policy_matrix(
    make_journal: Callable[..., Journal],
    flags: dict[str, Any],
    expected_effort: str,
    expected_max_tokens: int,
) -> None:
    journal = make_journal(f"effort-{expected_effort}")
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(), request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        context = _context(**flags)
        outcome = await planner.decide_detailed(context, _deadline(clock))
        assert outcome.effort == expected_effort
        assert outcome.max_tokens == expected_max_tokens
        assert outcome.repair_used is False
        assert outcome.attempts == 1
        assert len(harness.message_requests) == 1
        body = harness.message_requests[0].json
        assert body["output_config"] == {"effort": expected_effort}
        assert body["max_tokens"] == expected_max_tokens
        assert body["thinking"] == {"type": "adaptive"}
    finally:
        await planner.aclose()


async def test_internal_repair_uses_fresh_medium_request_without_history(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("repair-success")
    clock = _Clock()
    harness = _Harness()
    first_usage = _UsageSpec(100, 0, 0, 10)  # cost 15 micro-USD
    harness.queue_sse(
        _sse_bytes(
            blocks=[_TextBlock("FIRST_PROSE_MARKER")],
            stop_reason="end_turn",
            usage=first_usage,
        ),
        request_id="req_text_only",
    )
    harness.queue_tool(_observe_proposal(), request_id="req_repaired", usage=_UsageSpec())
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        context = _context()
        outcome = await planner.decide_detailed(context, _deadline(clock))
        assert outcome.repair_used is True
        assert outcome.attempts == 2
        assert outcome.effort == "medium"
        assert outcome.max_tokens == 2048
        assert outcome.request_id == "req_repaired"
        assert len(harness.message_requests) == 2
        first_body = harness.message_requests[0].json
        second_body = harness.message_requests[1].json
        assert first_body["output_config"] == {"effort": "low"}
        assert first_body["max_tokens"] == 1024
        assert second_body["output_config"] == {"effort": "medium"}
        assert second_body["max_tokens"] == 2048
        for body in (first_body, second_body):
            messages = cast(list[dict[str, Any]], body["messages"])
            assert len(messages) == 1
            assert messages[0]["role"] == "user"
            assert all(block_type != "tool_result" for block_type in json.dumps(messages))
        second_trusted, _ = _labels(second_body)
        assert second_trusted["repair"] == {"previous_attempt_error": "text_only"}
        assert "FIRST_PROSE_MARKER" not in _request_body_text(harness.message_requests[1])
        assert "assistant" not in json.dumps(second_body["messages"])
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 2
        assert [row.cost_micro_usd for row in rows] == [15, 37]
        assert journal.budget.snapshot(RUN_ID).requests_used == 2
        assert journal.list_receipts(RUN_ID) == []
        events = journal.events(RUN_ID)
        failed = next(event for event in events if event.kind == "provider_failed")
        assert failed.fields["code"] == "INVALID"
        assert failed.fields["reason"] == "failed"
        assert failed.fields["attempt"] == 1
        assert any(event.kind == "provider_plan_ready" for event in events)
    finally:
        await planner.aclose()


# ---------------------------------------------------------------------------
# 5. Outcomes, failures and zero side effects
# ---------------------------------------------------------------------------


async def test_max_tokens_repairs_once_with_sanitized_code_then_pauses(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("max-tokens")
    clock = _Clock()
    harness = _Harness()
    partial = {"v": 1, "observation": OBS_ID, "mode": "observe", "message": None}
    harness.queue_tool(partial, stop_reason="max_tokens", request_id=None)
    harness.queue_tool(partial, stop_reason="max_tokens", request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        context = _context()
        with pytest.raises(PlannerPausedError) as caught:
            await planner.decide_detailed(context, _deadline(clock))
        error = caught.value
        assert error.pause is True
        assert error.reason_code == "max_tokens"
        assert error.request_id
        assert error.code == ErrorCode.UNCERTAIN
        assert len(harness.message_requests) == 2
        second_body = harness.message_requests[1].json
        assert second_body["max_tokens"] == 2048
        assert second_body["output_config"] == {"effort": "medium"}
        messages = cast(list[dict[str, Any]], second_body["messages"])
        assert len(messages) == 1
        assert messages[0]["role"] == "user"
        trusted, _ = _labels(second_body)
        assert trusted["repair"] == {"previous_attempt_error": "max_tokens"}
        assert journal.list_receipts(RUN_ID) == []
        assert len(journal.list_usage(RUN_ID)) == 2
        events = journal.events(RUN_ID)
        failed_events = [event for event in events if event.kind == "provider_failed"]
        assert len(failed_events) == 2
        assert all(event.fields["code"] == "INVALID" for event in failed_events)
        assert not any(event.kind == "provider_plan_ready" for event in events)
        assert journal.budget.snapshot(RUN_ID).requests_used == 2
        assert journal.budget.snapshot(RUN_ID).reserved_micro_usd == 0
    finally:
        await planner.aclose()


async def test_refusal_is_terminal_and_never_retried_or_repaired(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("refusal")
    clock = _Clock()
    harness = _Harness()
    harness.queue_sse(
        _sse_bytes(
            blocks=[_TextBlock("I cannot help with that")],
            stop_reason="refusal",
            usage=_UsageSpec(5, 0, 0, 8),
        ),
        request_id="req_refusal",
    )
    sleep_calls: list[float] = []
    rand_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    def fake_rand() -> float:
        rand_calls.append(0.5)
        return 0.5

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=fake_rand
    )
    try:
        await planner.start()
        with pytest.raises(PlannerRefusalError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.REFUSAL
        assert caught.value.terminal is True
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        assert rand_calls == []
        assert len(journal.list_usage(RUN_ID)) == 1
        assert (
            journal.list_usage(RUN_ID)[0].cost_micro_usd == compute_cost(5, 0, 0, 8).cost_micro_usd
        )
        assert journal.list_receipts(RUN_ID) == []
        events = journal.events(RUN_ID)
        assert any(
            event.kind == "provider_failed" and event.fields["code"] == "REFUSAL"
            for event in events
        )
        assert not any(event.kind == "provider_plan_ready" for event in events)
    finally:
        await planner.aclose()


@pytest.mark.parametrize(
    ("case", "stop_reason", "input_obj", "raw_json", "tool_name", "blocks", "expected_code"),
    [
        (
            "schema_invalid",
            "tool_use",
            {
                "v": 1,
                "observation": OBS_ID,
                "mode": "dance",
                "message": None,
                "steps": [],
                "RAW_MARKER_SCHEMA": "must not egress",
            },
            None,
            TOOL_NAME,
            None,
            "schema_invalid",
        ),
        (
            "wrong_tool_name",
            "tool_use",
            _observe_proposal(),
            None,
            "other_tool",
            None,
            "schema_invalid",
        ),
        (
            "unknown_reference",
            "tool_use",
            _observe_proposal(target="n99"),
            None,
            TOOL_NAME,
            None,
            "invalid_reference",
        ),
        (
            "invalid_slot_binding",
            "tool_use",
            _fill_proposal(slot="missing_slot"),
            None,
            TOOL_NAME,
            None,
            "invalid_binding",
        ),
        (
            "wrong_binding_name",
            "tool_use",
            {
                "v": 1,
                "observation": OBS_ID,
                "mode": "act",
                "message": None,
                "steps": [
                    {
                        "op": "fill",
                        "target": "n2",
                        "args": [{"name": "wrong", "slot": "query"}],
                        "x": None,
                        "y": None,
                    }
                ],
            },
            None,
            TOOL_NAME,
            None,
            "invalid_binding",
        ),
        (
            "duplicate_tool_use_blocks",
            "tool_use",
            _observe_proposal(),
            None,
            TOOL_NAME,
            [
                _ToolBlock(input_obj=_observe_proposal(), tool_id="toolu_a"),
                _ToolBlock(input_obj=_observe_proposal(), tool_id="toolu_b"),
            ],
            "schema_invalid",
        ),
        (
            "partial_json_schema_failure",
            "tool_use",
            None,
            '{"v":1,"observation":"obs1","mode":"observe"}',
            TOOL_NAME,
            None,
            "schema_invalid",
        ),
    ],
)
async def test_invalid_proposals_repair_once_with_sanitized_code_then_pause(
    make_journal: Callable[..., Journal],
    case: str,
    stop_reason: str,
    input_obj: dict[str, Any] | None,
    raw_json: str | None,
    tool_name: str,
    blocks: Sequence[_Block] | None,
    expected_code: str,
) -> None:
    journal = make_journal(f"invalid-{case}")
    clock = _Clock()
    harness = _Harness()
    # Queue two responses with the same invalid shape so the first repairs and
    # the second pauses.
    for _index in range(2):
        harness.queue_tool(
            input_obj,
            raw_json=raw_json,
            name=tool_name,
            blocks=blocks,
            stop_reason=stop_reason,
            request_id=None,
        )
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        with pytest.raises(PlannerPausedError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        error = caught.value
        assert error.pause is True
        assert error.reason_code == expected_code
        assert len(harness.message_requests) == 2
        second_body = harness.message_requests[1].json
        assert second_body["max_tokens"] == 2048
        assert second_body["output_config"] == {"effort": "medium"}
        assert len(cast(list[dict[str, Any]], second_body["messages"])) == 1
        trusted, _ = _labels(second_body)
        assert trusted["repair"] == {"previous_attempt_error": expected_code}
        assert "RAW_MARKER_SCHEMA" not in _request_body_text(harness.message_requests[1])
        assert "RAW_MARKER_SCHEMA" not in _request_body_text(harness.message_requests[0])
        assert journal.list_receipts(RUN_ID) == []
        assert len(journal.list_usage(RUN_ID)) == 2
        assert journal.budget.snapshot(RUN_ID).requests_used == 2
        assert journal.budget.snapshot(RUN_ID).reserved_micro_usd == 0
        events = journal.events(RUN_ID)
        assert len([event for event in events if event.kind == "provider_failed"]) == 2
        assert not any(event.kind == "provider_plan_ready" for event in events)
        assert not any(event.kind == "action_transition" for event in events)
    finally:
        await planner.aclose()


async def test_stale_observation_is_terminal_local_error(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("stale")
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(obs_id="old_obs"), request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        with pytest.raises(StaleObservationError):
            await planner.decide_detailed(_context(), _deadline(clock))
        assert len(harness.message_requests) == 1
        assert len(journal.list_usage(RUN_ID)) == 1
        assert journal.list_receipts(RUN_ID) == []
        assert not any(event.kind == "provider_plan_ready" for event in journal.events(RUN_ID))
    finally:
        await planner.aclose()


async def test_guessed_ref_of_hidden_sensitive_node_is_rejected_and_never_egressed(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("hidden-ref")
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(target="secret1"), request_id=None)
    harness.queue_tool(_observe_proposal(target="secret1"), request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    nodes = [
        _node("n1", label="Save"),
        _node("n2", role="textbox", label="Query"),
        _node("secret1", role="password", label="Password entry"),
    ]
    context = _context(nodes=nodes, facts={"title": "Demo", "count": 2})
    assert "secret1" not in json.dumps(context.safe_observation.to_dict())
    try:
        await planner.start()
        with pytest.raises(PlannerPausedError) as caught:
            await planner.decide_detailed(context, _deadline(clock))
        assert caught.value.reason_code == "invalid_reference"
        assert len(harness.message_requests) == 2
        for request in harness.message_requests:
            assert "secret1" not in _request_body_text(request)
            _, untrusted = _labels(request.json)
            assert [node["ref"] for node in cast(list[dict[str, Any]], untrusted["nodes"])] == [
                "n1",
                "n2",
            ]
        trusted, _ = _labels(harness.message_requests[1].json)
        assert trusted["repair"] == {"previous_attempt_error": "invalid_reference"}
        assert journal.list_receipts(RUN_ID) == []
    finally:
        await planner.aclose()


async def test_truncated_stream_without_message_stop_estimates_usage_and_never_acts(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("truncated")
    clock = _Clock()
    harness = _Harness()
    events = _sse_events(
        blocks=[
            _TextBlock("partial prose"),
            _ToolBlock(
                raw_json='{"v":1,"observation":"obs1","mode":"observe","steps":[{"op":"inspec'
            ),
        ],
        stop_reason="tool_use",
        usage=_UsageSpec(10, 200, 100, 20),
        include_message_stop=False,
    )
    # Drop the final message_delta too so the stream simply ends after partial input.
    truncated = b"".join(events[:-1])
    harness.queue_sse(truncated, request_id="req_truncated")
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(journal=journal, harness=harness, clock=clock, sleep=fake_sleep)
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.INTERRUPTED
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1
        row = rows[0]
        assert row.estimated is True
        assert row.fresh is None and row.cache_write_5m is None
        assert row.cache_read is None and row.output is None
        assert row.cost_micro_usd == 2560
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.estimated_micro_usd == 2560
        assert snapshot.confirmed_micro_usd == 0
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.requests_used == 1
        events_logged = journal.events(RUN_ID)
        interrupted = [event for event in events_logged if event.kind == "provider_interrupted"]
        assert len(interrupted) == 1
        assert interrupted[0].fields["interrupted"] is True
        assert interrupted[0].fields["code"] == "INTERRUPTED"
        assert interrupted[0].fields["reason"] == "transport_failure"
        assert not any(event.kind == "provider_complete_proposal" for event in events_logged)
        assert not any(event.kind == "provider_plan_ready" for event in events_logged)
        usage_event = next(event for event in events_logged if event.kind == "usage_recorded")
        assert usage_event.fields["estimated"] is True
        assert usage_event.fields["cost_micro_usd"] == 2560
        assert journal.list_receipts(RUN_ID) == []
    finally:
        await planner.aclose()


async def test_disconnect_after_first_token_charges_estimated_bound_no_retry(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("disconnect")
    clock = _Clock()
    harness = _Harness()
    # First HTTP chunk contains the start and a partial tool input; the next read fails.
    first_chunk = b"".join(
        _sse_events(
            blocks=[
                _ToolBlock(
                    raw_json='{"v":1,"observation":"obs1","mode":"observe","steps":[{"op":"inspec'
                )
            ],
            stop_reason="tool_use",
            usage=_UsageSpec(),
            include_message_stop=False,
            include_message_delta=False,
        )
    )
    close_state: dict[str, bool] = {}
    held_stream: list[_ScriptedStream] = []

    def make_stream(chunks: list[bytes]) -> _ScriptedStream:
        del chunks
        stream = _ScriptedStream(
            [first_chunk],
            fail_after=0,
            fail_exc=lambda: httpx2.ReadError("synthetic mid-stream disconnect"),
        )
        held_stream.append(stream)
        close_state["closed"] = stream.closed
        return stream

    harness.queue_sse(b"", request_id="req_disconnect", stream_factory=make_stream)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(journal=journal, harness=harness, clock=clock, sleep=fake_sleep)
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.INTERRUPTED
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        assert held_stream and held_stream[0].closed is True
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1 and rows[0].estimated is True and rows[0].cost_micro_usd == 2560
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.estimated_micro_usd == 2560
        assert snapshot.requests_used == 1
        assert snapshot.reserved_micro_usd == 0
        kinds = [event.kind for event in journal.events(RUN_ID)]
        assert "provider_interrupted" in kinds
        assert "provider_complete_proposal" not in kinds
        assert "provider_plan_ready" not in kinds
        assert journal.list_receipts(RUN_ID) == []
    finally:
        await planner.aclose()


# ---------------------------------------------------------------------------
# 6. Transport, retry and timeout behavior
# ---------------------------------------------------------------------------


async def test_interrupted_stream_with_provider_id_releases_reservation_and_keeps_estimate(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("disconnect-provider-id-medium")
    clock = _Clock()
    harness = _Harness()
    first_chunk = b"".join(
        _sse_events(
            blocks=[
                _ToolBlock(
                    raw_json='{"v":1,"observation":"obs1","mode":"observe","steps":[{"op":"inspec'
                )
            ],
            stop_reason="tool_use",
            usage=_UsageSpec(),
            include_message_stop=False,
            include_message_delta=False,
        )
    )

    def make_stream(chunks: list[bytes]) -> _ScriptedStream:
        del chunks
        return _ScriptedStream(
            [first_chunk],
            fail_after=0,
            fail_exc=lambda: httpx2.ReadError("synthetic provider-id interrupt"),
        )

    harness.queue_sse(
        b"",
        request_id="req_provider_differs_from_local",
        stream_factory=make_stream,
    )
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(cross_app_initial=True), _deadline(clock))
        assert caught.value.code == ErrorCode.INTERRUPTED
        assert len(harness.message_requests) == 1
        body = harness.message_requests[0].json
        assert body["output_config"]["effort"] == "medium"
        assert body["max_tokens"] == 2048
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1
        row = rows[0]
        # Provider request id replaced the local reservation's planner-* id.
        assert row.request_id == "req_provider_differs_from_local"
        assert not row.request_id.startswith("planner-")
        assert row.estimated is True
        assert row.cost_micro_usd == 3072
        assert row.fresh is None and row.output is None
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.estimated_micro_usd == 3072
        assert snapshot.confirmed_micro_usd == 0
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.requests_used == 1
        assert snapshot.requests_reserved == 0
        assert snapshot.requests_remaining == 59
        assert any(
            event.kind == "provider_interrupted"
            and event.fields["request_id"] == "req_provider_differs_from_local"
            for event in journal.events(RUN_ID)
        )
    finally:
        await planner.aclose()


async def test_retry_after_honored_and_both_attempts_charged(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("retry-after")
    clock = _Clock()
    harness = _Harness()
    snapshots: list[Any] = []
    harness.on_message_request = lambda captured, index: snapshots.append(
        journal.budget.snapshot(RUN_ID)
    )
    harness.queue_status(429, request_id="req_429", headers={"Retry-After": "0.25"})
    harness.queue_tool(_observe_proposal(), request_id="req_ok")
    sleep_calls: list[float] = []
    rand_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    def fake_rand() -> float:
        rand_calls.append(1.0)
        return 1.0

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=fake_rand
    )
    try:
        await planner.start()
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.attempts == 2
        assert outcome.repair_used is False
        assert outcome.request_id == "req_ok"
        assert sleep_calls == [0.25]
        assert rand_calls == []
        assert len(harness.message_requests) == 2
        assert len(snapshots) == 2
        assert [snap.reserved_micro_usd for snap in snapshots] == [2560, 2560]
        assert [snap.requests_reserved for snap in snapshots] == [1, 1]
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 2
        assert rows[0].request_id == "req_429"
        assert rows[0].fresh == 0 and rows[0].cache_write_5m == 0
        assert rows[0].cache_read == 0 and rows[0].output == 0
        assert rows[0].cost_micro_usd == 0
        assert rows[0].estimated is False
        assert rows[1].request_id == "req_ok"
        assert rows[1].cost_micro_usd == 37
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 37
        assert snapshot.estimated_micro_usd == 0
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.requests_used == 2
        events = journal.events(RUN_ID)
        failed = [event for event in events if event.kind == "provider_failed"]
        assert len(failed) == 1
        assert failed[0].fields["code"] == "UNAVAILABLE"
        assert failed[0].fields["reason"] == "transport_failure"
        assert failed[0].fields["attempt"] == 1
        starts = [event for event in events if event.kind == "provider_start"]
        assert [event.fields["attempt"] for event in starts] == [2]
    finally:
        await planner.aclose()


@pytest.mark.parametrize("status", [429, 529, 500, 502, 503, 504])
async def test_retryable_statuses_retry_at_most_once_with_full_jitter(
    make_journal: Callable[..., Journal],
    status: int,
) -> None:
    journal = make_journal(f"retry-{status}")
    clock = _Clock()
    harness = _Harness()
    harness.queue_status(status, request_id=None)
    harness.queue_tool(_observe_proposal(), request_id=None)
    sleep_calls: list[float] = []
    rand_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    def fake_rand() -> float:
        rand_calls.append(0.5)
        return 0.5

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=fake_rand
    )
    try:
        await planner.start()
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.attempts == 2
        assert len(harness.message_requests) == 2
        assert rand_calls == [0.5]
        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(0.5 * JITTER_MAX_S)
        assert 0.0 <= sleep_calls[0] <= 0.4
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 2
        assert rows[0].cost_micro_usd == 0 and rows[0].estimated is False
        assert rows[1].cost_micro_usd == 37
        events = journal.events(RUN_ID)
        assert len([event for event in events if event.kind == "provider_failed"]) == 1
        assert len([event for event in events if event.kind == "provider_complete_proposal"]) == 1
    finally:
        await planner.aclose()


@pytest.mark.parametrize("rand_value", [0.0, 1.0])
async def test_jitter_bounds_zero_to_400ms(
    make_journal: Callable[..., Journal],
    rand_value: float,
) -> None:
    journal = make_journal(f"jitter-{rand_value}")
    clock = _Clock()
    harness = _Harness()
    harness.queue_status(429, request_id=None)
    harness.queue_tool(_observe_proposal(), request_id=None)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal,
        harness=harness,
        clock=clock,
        sleep=fake_sleep,
        rand=lambda: rand_value,
    )
    try:
        await planner.start()
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.attempts == 2
        assert sleep_calls == [pytest.approx(rand_value * JITTER_MAX_S)]
    finally:
        await planner.aclose()


async def test_connect_error_retried_once_with_jitter(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("connect")
    clock = _Clock()
    harness = _Harness()
    harness.queue_raise(lambda: httpx2.ConnectError("synthetic connect failure"))
    harness.queue_tool(_observe_proposal(), request_id=None)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal,
        harness=harness,
        clock=clock,
        sleep=fake_sleep,
        rand=lambda: 0.25,
    )
    try:
        await planner.start()
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.attempts == 2
        assert len(harness.message_requests) == 2
        assert sleep_calls == [pytest.approx(0.25 * JITTER_MAX_S)]
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 2
        assert rows[0].fresh == 0 and rows[0].cost_micro_usd == 0 and rows[0].estimated is False
        assert rows[1].cost_micro_usd == 37
        failed = [e for e in journal.events(RUN_ID) if e.kind == "provider_failed"]
        assert len(failed) == 1 and failed[0].fields["reason"] == "transport_failure"
    finally:
        await planner.aclose()


async def test_retryable_failure_twice_does_not_multiply_sdk_retries(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("retry-exhausted")
    clock = _Clock()
    harness = _Harness()
    harness.queue_status(429, request_id=None)
    harness.queue_status(429, request_id=None)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal,
        harness=harness,
        clock=clock,
        sleep=fake_sleep,
        rand=lambda: 0.1,
    )
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.status_code == 429
        assert caught.value.code == ErrorCode.UNAVAILABLE
        assert len(harness.message_requests) == 2
        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(0.1 * JITTER_MAX_S)
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 2
        assert all(row.cost_micro_usd == 0 and row.estimated is False for row in rows)
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.requests_used == 2
        assert snapshot.confirmed_micro_usd == 0
        assert snapshot.reserved_micro_usd == 0
        assert journal.list_receipts(RUN_ID) == []
        assert not any(e.kind == "provider_plan_ready" for e in journal.events(RUN_ID))
    finally:
        await planner.aclose()


async def test_connect_error_twice_charges_two_zero_cost_rows(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("connect-exhausted")
    clock = _Clock()
    harness = _Harness()
    harness.queue_raise(lambda: httpx2.ConnectError("synthetic connect failure"))
    harness.queue_raise(lambda: httpx2.ConnectError("synthetic connect failure"))
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal,
        harness=harness,
        clock=clock,
        sleep=fake_sleep,
        rand=lambda: 0.5,
    )
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.UNAVAILABLE
        assert len(harness.message_requests) == 2
        assert len(sleep_calls) == 1
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 2
        assert all(row.cost_micro_usd == 0 and row.fresh == 0 for row in rows)
        assert journal.budget.snapshot(RUN_ID).requests_used == 2
    finally:
        await planner.aclose()


@pytest.mark.parametrize(
    ("status", "expected_code", "expected_reason"),
    [
        (400, ErrorCode.INVALID, "failed"),
        (401, ErrorCode.BLOCKED, "blocked"),
        (403, ErrorCode.BLOCKED, "blocked"),
        (404, ErrorCode.INVALID, "failed"),
        (409, ErrorCode.INVALID, "failed"),
        (422, ErrorCode.INVALID, "failed"),
        (501, ErrorCode.UNAVAILABLE, "transport_failure"),
    ],
)
async def test_non_retryable_statuses_are_not_retried(
    make_journal: Callable[..., Journal],
    status: int,
    expected_code: ErrorCode,
    expected_reason: str,
) -> None:
    journal = make_journal(f"noretry-{status}")
    clock = _Clock()
    harness = _Harness()
    harness.queue_status(
        status,
        request_id="req_auth",
        headers={"Retry-After": "0.01"},
    )
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=lambda: 0.5
    )
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.status_code == status
        assert caught.value.code == expected_code
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1
        assert rows[0].request_id == "req_auth"
        assert rows[0].fresh == 0 and rows[0].cost_micro_usd == 0 and rows[0].estimated is False
        events = journal.events(RUN_ID)
        failed = [event for event in events if event.kind == "provider_failed"]
        assert len(failed) == 1
        assert failed[0].fields["code"] == expected_code.value
        assert failed[0].fields["reason"] == expected_reason
        assert journal.budget.snapshot(RUN_ID).requests_used == 1
    finally:
        await planner.aclose()


async def test_retry_after_not_fitting_deadline_does_not_retry(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("retry-after-deadline")
    clock = _Clock()
    harness = _Harness()
    harness.queue_status(429, request_id="req_429", headers={"Retry-After": "5"})
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=lambda: 0.5
    )
    try:
        await planner.start()
        deadline = clock.current_ns + 100_000_000  # 0.1s remaining
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), deadline)
        assert caught.value.status_code == 429
        assert caught.value.code == ErrorCode.UNAVAILABLE
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        assert len(journal.list_usage(RUN_ID)) == 1
    finally:
        await planner.aclose()


async def test_jitter_not_fitting_deadline_does_not_retry(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("jitter-deadline")
    clock = _Clock()
    harness = _Harness()
    harness.queue_status(429, request_id="req_429")
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=lambda: 1.0
    )
    try:
        await planner.start()
        deadline = clock.current_ns + 100_000_000  # 0.1s < 0.4s max jitter
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), deadline)
        assert caught.value.status_code == 429
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        assert len(journal.list_usage(RUN_ID)) == 1
    finally:
        await planner.aclose()


async def test_deadline_elapsed_before_request_produces_timeout_no_http(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("deadline")
    clock = _Clock()
    harness = _Harness()
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        deadline = clock.current_ns - 1
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), deadline)
        assert caught.value.code == ErrorCode.TIMEOUT
        assert harness.message_requests == []
        assert len(harness.requests) == 1  # only the startup static token count
        assert journal.list_usage(RUN_ID) == []
        assert journal.events(RUN_ID) == []
        assert journal.budget.snapshot(RUN_ID).requests_used == 0
    finally:
        await planner.aclose()


async def test_absolute_stream_timeout_records_interrupted_timeout_no_retry(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("timeout")
    clock = _Clock()
    harness = _Harness()
    held: list[_ScriptedStream] = []

    def make_stream(chunks: list[bytes]) -> _ScriptedStream:
        del chunks
        stream = _ScriptedStream([_message_start_event(_UsageSpec())], hang_after=0)
        held.append(stream)
        return stream

    harness.queue_sse(b"", request_id="req_timeout", stream_factory=make_stream)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    planner = _planner(journal=journal, harness=harness, clock=clock, sleep=fake_sleep)
    try:
        await planner.start()
        # 0.06s absolute cap, capped by remaining task deadline; no real sleep here.
        deadline = clock.current_ns + 60_000_000
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), deadline)
        assert caught.value.code == ErrorCode.TIMEOUT
        assert len(harness.message_requests) == 1
        assert sleep_calls == []
        assert held and held[0].closed is True
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1 and rows[0].estimated is True and rows[0].cost_micro_usd == 2560
        events = journal.events(RUN_ID)
        interrupted = next(event for event in events if event.kind == "provider_interrupted")
        assert interrupted.fields["code"] == "TIMEOUT"
        assert interrupted.fields["reason"] == "timeout"
        assert interrupted.fields["interrupted"] is True
        assert journal.budget.snapshot(RUN_ID).estimated_micro_usd == 2560
        assert journal.budget.snapshot(RUN_ID).reserved_micro_usd == 0
    finally:
        await planner.aclose()


async def test_attempt_budget_bounds_retries_plus_one_repair(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("bounded")
    clock = _Clock()
    harness = _Harness()
    # attempt 1 (low) 429 -> retry attempt 2 (low) text_only -> repair
    harness.queue_status(429, request_id=None)
    harness.queue_sse(
        _sse_bytes(blocks=[_TextBlock("prose only")], stop_reason="end_turn"),
        request_id=None,
    )
    # repair attempt 3 (medium) 429 -> retry attempt 4 (medium) 429 -> bounded stop
    harness.queue_status(429, request_id=None)
    harness.queue_status(429, request_id=None)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.advance(int(delay * 1_000_000_000))

    planner = _planner(
        journal=journal, harness=harness, clock=clock, sleep=fake_sleep, rand=lambda: 0.0
    )
    try:
        await planner.start()
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.UNAVAILABLE
        assert len(harness.message_requests) == MAX_ATTEMPTS_PER_DECISION == 4
        assert len(sleep_calls) == 2
        assert len(journal.list_usage(RUN_ID)) == 4
        assert journal.budget.snapshot(RUN_ID).requests_used == 4
        effects = journal.events(RUN_ID)
        assert not any(event.kind == "provider_plan_ready" for event in effects)
        assert len([event for event in effects if event.kind == "provider_failed"]) == 4
    finally:
        await planner.aclose()


# ---------------------------------------------------------------------------
# 7. Budget reservations and near-cap token counting
# ---------------------------------------------------------------------------


def test_upper_bound_and_usage_helpers() -> None:
    low = upper_bound_for_max_tokens(1024)
    medium = upper_bound_for_max_tokens(2048)
    assert low.cost_micro_usd == 2560
    assert low.requests == 1
    assert medium.cost_micro_usd == 3072
    assert medium.requests == 1
    with pytest.raises(UsageValidationError):
        upper_bound_for_max_tokens(0)
    with pytest.raises(UsageValidationError):
        upper_bound_for_max_tokens(100)
    with pytest.raises(UsageValidationError):
        upper_bound_for_max_tokens(True)

    counters = counters_from_provider(
        {
            "input_tokens": 10,
            "cache_creation_input_tokens": 200,
            "cache_read_input_tokens": 100,
            "output_tokens": 20,
        }
    )
    assert counters == UsageCounters(fresh=10, cache_write_5m=200, cache_read=100, output=20)
    assert counters_from_provider({"input_tokens": 10, "output_tokens": 5}) == UsageCounters(
        fresh=10, cache_write_5m=0, cache_read=0, output=5
    )
    with pytest.raises(UsageValidationError):
        counters_from_provider(None)
    with pytest.raises(UsageValidationError):
        counters_from_provider({"input_tokens": 10})
    with pytest.raises(UsageValidationError):
        counters_from_provider({"input_tokens": -1, "output_tokens": 1})

    hit = cache_diagnostic(counters)
    assert hit.to_dict() == {
        "outcome": "hit",
        "hit": True,
        "miss": False,
        "cached_tokens": 100,
    }
    write = cache_diagnostic(UsageCounters(10, 200, 0, 20))
    assert write.outcome == "write" and write.hit is False and write.miss is True
    assert write.cached_tokens == 200
    miss = cache_diagnostic(UsageCounters(10, 0, 0, 20))
    assert miss.outcome == "miss" and miss.hit is False and miss.miss is True
    assert miss.cached_tokens == 0

    assert normalize_provider_request_id("req_ok-1") == "req_ok-1"
    assert normalize_provider_request_id("bad..id") is None
    assert normalize_provider_request_id("https://evil") is None
    assert normalize_provider_request_id("sk-not-real") is None
    assert normalize_provider_request_id("canary") is None
    assert normalize_provider_request_id(123) is None

    usage = known_usage(
        run_id=RUN_ID,
        request_id="req_known",
        effort="low",
        scope_id=SCOPE_ID,
        counters=counters,
    )
    assert usage.fresh == 10 and usage.estimated is False
    failed = failed_usage(run_id=RUN_ID, request_id="req_failed", effort="low", scope_id=SCOPE_ID)
    assert failed.fresh == 0 and failed.output == 0 and failed.estimated is False
    estimated = estimated_usage(
        run_id=RUN_ID,
        request_id="req_est",
        effort="low",
        scope_id=SCOPE_ID,
        upper_bound_micro_usd=2560,
    )
    assert estimated.fresh is None and estimated.estimated is True
    assert estimated.upper_bound_micro_usd == 2560


async def test_reservation_per_attempt_and_repair_low_then_medium(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("reserve-flow")
    clock = _Clock()
    harness = _Harness()
    snapshots: list[Any] = []
    harness.on_message_request = lambda captured, index: snapshots.append(
        journal.budget.snapshot(RUN_ID)
    )
    harness.queue_sse(
        _sse_bytes(
            blocks=[_TextBlock("only prose")],
            stop_reason="end_turn",
            usage=_UsageSpec(100, 0, 0, 10),
        ),
        request_id="req_first",
    )
    harness.queue_tool(_observe_proposal(), request_id="req_second", usage=_UsageSpec())
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.repair_used is True
        assert len(snapshots) == 2
        assert snapshots[0].reserved_micro_usd == 2560
        assert snapshots[0].requests_reserved == 1
        assert snapshots[1].reserved_micro_usd == 3072
        assert snapshots[1].requests_reserved == 1
        assert snapshots[1].requests_used == 1
        final = journal.budget.snapshot(RUN_ID)
        assert final.confirmed_micro_usd == 15 + 37
        assert final.reserved_micro_usd == 0
        assert final.requests_used == 2
    finally:
        await planner.aclose()


@pytest.mark.parametrize(
    "caps",
    [
        BudgetCaps(max_cost_micro_usd=1000),
        BudgetCaps(max_requests=0),
        BudgetCaps(max_cost_micro_usd=2559),
    ],
)
async def test_tiny_budget_refuses_before_any_message_request(
    make_journal: Callable[..., Journal],
    caps: BudgetCaps,
) -> None:
    journal = make_journal("tiny-budget", caps)
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(), request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()  # static token count only; no message request
        with pytest.raises(PlannerBudgetError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.BUDGET
        assert harness.message_requests == []
        assert len(harness.count_requests) == 1
        assert journal.list_usage(RUN_ID) == []
        assert journal.list_receipts(RUN_ID) == []
        assert journal.events(RUN_ID) == []
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.requests_used == 0
        assert snapshot.reserved_micro_usd == 0
    finally:
        await planner.aclose()


async def test_budget_exactly_matching_reservation_is_accepted_and_actual_spend_charged(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("exact-budget", BudgetCaps(max_cost_micro_usd=2560))
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(), request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.usage.cost_micro_usd == 37
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 37
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.remaining_micro_usd == 2560 - 37
        assert snapshot.invariant_failures == ()
    finally:
        await planner.aclose()


def _near_cap_context(include_canary: bool = True) -> PlannerContext:
    marker = CANARY if include_canary else "benign-note"
    nodes = [
        _node("n1", label="Run"),
        _node("n2", label="Previous result"),
        _node("n3", label="Report"),
        _node("n4", label="Unrelated sibling one"),
        _node("n5", label="Unrelated sibling two"),
        _node("secret1", role="password", label=f"Password entry {marker}"),
    ]
    facts: dict[str, Any] = {
        "title": f"Status {marker}",
        "count": 7,
        "driver_debug": f"raw {marker}",
    }
    checks = [_check("n3")]
    previous = PreviousFailure(code="TIMEOUT", reason="timeout", target_ref="n2", attempt=1)
    return _context(
        nodes=nodes,
        facts=facts,
        checks=checks,
        previous_failure=previous,
        focus_ref="n1",
        provenance=f"near-cap-trace {marker}",
    )


async def test_near_cap_trims_preserves_essentials_and_rejects_overflow(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("near-overflow")
    clock = _Clock()
    harness = _Harness(prefix_tokens=9000)

    def count_handler(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del index
        content = cast(list[dict[str, Any]], captured.json["messages"])[0]["content"]
        if content == ".":
            return httpx2.Response(
                200, json={"input_tokens": 9000}, headers={"request-id": "req_count_startup"}
            )
        return httpx2.Response(
            200, json={"input_tokens": 17000}, headers={"request-id": "req_count_dynamic"}
        )

    harness.count_handler = count_handler
    planner = _planner(journal=journal, harness=harness, clock=clock)
    context = _near_cap_context()
    try:
        await planner.start()
        assert planner.fixed_prefix_tokens == 9000
        assert planner.fixed_prefix_source == "official"
        with pytest.raises(PlannerInputOverflowError):
            await planner.decide_detailed(context, _deadline(clock))
        assert harness.message_requests == []
        assert len(harness.count_requests) == 2
        startup, dynamic = harness.count_requests
        assert startup.url == "https://api.anthropic.com/v1/messages/count_tokens"
        assert startup.json["messages"] == [{"role": "user", "content": "."}]
        assert "cache_control" not in json.dumps(startup.json["system"])
        assert dynamic.url == "https://api.anthropic.com/v1/messages/count_tokens"
        assert "cache_control" not in json.dumps(dynamic.json["system"])
        for request in (startup, dynamic):
            assert CANARY not in _request_body_text(request)
            assert RAW_DRIVER_MARKER not in _request_body_text(request)
            assert API_KEY not in _request_body_text(request)
        trusted, untrusted = _labels(dynamic.json)
        assert [node["ref"] for node in cast(list[dict[str, Any]], untrusted["nodes"])] == [
            "n1",
            "n2",
            "n3",
        ]
        assert untrusted["nodes_omitted"] == 2
        assert "n4" not in json.dumps(untrusted) and "n5" not in json.dumps(untrusted)
        assert "secret1" not in json.dumps(untrusted)
        assert trusted["checks"][0]["subject"] == "n3"
        assert trusted["focus_ref"] == "n1"
        assert trusted["previous_failure"]["target_ref"] == "n2"
        assert "near-cap-trace" in trusted["provenance"]["provenance"]
        assert CANARY not in json.dumps(trusted)
        assert journal.list_usage(RUN_ID) == []
        assert journal.events(RUN_ID) == []
        assert journal.budget.snapshot(RUN_ID).requests_used == 0
        assert journal.budget.snapshot(RUN_ID).reserved_micro_usd == 0
    finally:
        await planner.aclose()


async def test_near_cap_accepts_when_official_count_fits_and_sends_trimmed_redacted_body(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("near-fit")
    clock = _Clock()
    harness = _Harness(prefix_tokens=9000)

    def count_handler(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del index
        content = cast(list[dict[str, Any]], captured.json["messages"])[0]["content"]
        value = 9000 if content == "." else 12000
        return httpx2.Response(
            200, json={"input_tokens": value}, headers={"request-id": f"req_count_{value}"}
        )

    harness.count_handler = count_handler
    harness.queue_tool(_observe_proposal(), request_id="req_fit")
    planner = _planner(journal=journal, harness=harness, clock=clock)
    context = _near_cap_context()
    try:
        await planner.start()
        assert len(harness.count_requests) == 1
        outcome = await planner.decide_detailed(context, _deadline(clock))
        assert outcome.proposal.observation == OBS_ID
        assert len(harness.count_requests) == 2
        assert len(harness.message_requests) == 1
        body = harness.message_requests[0].json
        trusted, untrusted = _labels(body)
        assert [node["ref"] for node in cast(list[dict[str, Any]], untrusted["nodes"])] == [
            "n1",
            "n2",
            "n3",
        ]
        assert untrusted["nodes_omitted"] == 2
        assert trusted["checks"][0]["subject"] == "n3"
        assert trusted["focus_ref"] == "n1"
        assert trusted["previous_failure"]["target_ref"] == "n2"
        assert trusted["provenance"]["observation_id"] == OBS_ID
        for request in (*harness.count_requests, *harness.message_requests):
            text = _request_body_text(request)
            assert CANARY not in text
            assert API_KEY not in text
        dynamic_count = _request_body_text(harness.count_requests[1])
        assert "cache_control" not in dynamic_count
        assert journal.budget.snapshot(RUN_ID).requests_used == 1
        assert len(journal.list_usage(RUN_ID)) == 1
    finally:
        await planner.aclose()


async def test_startup_count_failure_uses_conservative_bound_and_fails_closed_if_uncertain(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("count-fallback")
    clock = _Clock()
    harness = _Harness()

    def count_handler(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del captured, index
        return httpx2.Response(503, json={"type": "error", "error": {"type": "api_error"}})

    harness.count_handler = count_handler
    harness.queue_tool(_observe_proposal(), request_id=None)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        assert planner.fixed_prefix_source == "byte_estimate_fallback"
        assert planner.fixed_prefix_tokens is not None
        # Full conservative byte upper bound plus envelope margin, never bytes/3.
        assert planner.fixed_prefix_tokens == len(stable_prefix_bytes()) + ENVELOPE_MARGIN_TOKENS
        assert planner.fixed_prefix_tokens >= len(stable_prefix_bytes())
        assert (
            conservative_input_bound(planner.fixed_prefix_tokens, len(stable_prefix_bytes()))
            >= MAX_INPUT_TOKENS
        )
        with pytest.raises(PlannerProviderError) as caught:
            await planner.decide_detailed(_context(), _deadline(clock))
        assert caught.value.code == ErrorCode.UNAVAILABLE
        assert len(harness.count_requests) == 2
        assert harness.message_requests == []
        assert journal.list_usage(RUN_ID) == []
        assert journal.list_receipts(RUN_ID) == []
        assert journal.budget.snapshot(RUN_ID).requests_used == 0
    finally:
        await planner.aclose()


async def test_startup_count_failure_requires_official_count_then_sends_when_it_fits(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("count-fallback-recovers")
    clock = _Clock()
    harness = _Harness()

    def count_handler(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del captured
        if index == 0:
            return httpx2.Response(503, json={"type": "error", "error": {"type": "api_error"}})
        return httpx2.Response(
            200, json={"input_tokens": 12000}, headers={"request-id": "req_count_fit"}
        )

    harness.count_handler = count_handler
    harness.queue_tool(_observe_proposal(), request_id="req_after_fallback")
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        assert planner.fixed_prefix_source == "byte_estimate_fallback"
        assert planner.fixed_prefix_tokens == len(stable_prefix_bytes()) + ENVELOPE_MARGIN_TOKENS
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.proposal.observation == OBS_ID
        assert len(harness.count_requests) == 2
        assert len(harness.message_requests) == 1
        assert journal.list_usage(RUN_ID)[0].request_id == "req_after_fallback"
    finally:
        await planner.aclose()


# ---------------------------------------------------------------------------
# 8. Credentials, endpoint overrides, environment stripping and privacy
# ---------------------------------------------------------------------------


def test_load_api_key_keychain_env_precedence_and_fallback() -> None:
    from_store = FakeKeychain({API_KEY_NAME: API_KEY.encode("utf-8")})
    assert (
        load_api_key(credential_store=from_store, env={"ANTHROPIC_API_KEY": "env-key-not-real"})
        == API_KEY
    )
    assert load_api_key(credential_store=from_store, env={}) == API_KEY
    assert load_api_key(env={"ANTHROPIC_API_KEY": "env-key-not-real"}) == "env-key-not-real"
    assert (
        load_api_key(credential_store=FakeKeychain(), env={"ANTHROPIC_API_KEY": API_KEY}) == API_KEY
    )
    failing = FakeKeychain(fail_get=True)
    assert load_api_key(credential_store=failing, env={"ANTHROPIC_API_KEY": API_KEY}) == API_KEY
    empty = load_api_key(credential_store=FakeKeychain(), env={"ANTHROPIC_API_KEY": API_KEY})
    assert empty == API_KEY


def test_load_api_key_missing_or_invalid_errors_never_include_key() -> None:
    with pytest.raises(PlannerCredentialError) as missing:
        load_api_key(env={})
    assert missing.value.code == ErrorCode.BLOCKED
    assert "test-key" not in str(missing.value)

    invalid_values = ["short", "bad key with spaces", "line\nbreak", "tab\tkey", "ctrl\x01key"]
    for value in invalid_values:
        with pytest.raises(PlannerCredentialError) as caught:
            load_api_key(env={"ANTHROPIC_API_KEY": value})
        assert str(caught.value) == "Anthropic API credential format is invalid"
        assert value not in str(caught.value)
    with pytest.raises(PlannerCredentialError) as empty_env:
        load_api_key(env={"ANTHROPIC_API_KEY": ""})
    assert "test-key" not in str(empty_env.value)

    bad_bytes = FakeKeychain({API_KEY_NAME: b"bad\xffkey"})
    with pytest.raises(PlannerCredentialError) as decoded:
        load_api_key(credential_store=bad_bytes, env={})
    assert "not valid UTF-8" in str(decoded.value)
    short_store = FakeKeychain({API_KEY_NAME: b"short"})
    with pytest.raises(PlannerCredentialError):
        load_api_key(credential_store=short_store, env={"ANTHROPIC_API_KEY": API_KEY})
    # Empty stored bytes fall through to the development env value.
    assert (
        load_api_key(
            credential_store=FakeKeychain({API_KEY_NAME: b""}),
            env={"ANTHROPIC_API_KEY": API_KEY},
        )
        == API_KEY
    )


def test_child_env_without_secrets_strips_sensitive_names_and_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base: dict[str, str] = {
        "PATH": "/usr/bin",
        "HOME": "/tmp/example-home",
        "LANG": "C.UTF-8",
        "SAFE_VAR": "preserve me",
        "ANTHROPIC_API_KEY": API_KEY,
        "ANTHROPIC_BASE_URL": "https://evil.invalid",
        "ANTHROPIC_CUSTOM_HEADERS": "X-Injected: 1",
        "OPENAI_API_KEY": "other-key-not-real",
        "GITHUB_TOKEN": "github-token-not-real",
        "AWS_SECRET_ACCESS_KEY": "aws-secret-not-real",
        "DB_PASSWORD": "password-not-real",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/cred-not-real.json",
        "CUSTOM_AUTH_TOKEN": "auth-token-not-real",
        "EMBEDDED_SECRET": f"prefix {API_KEY} suffix",
        "VALUE_WITH_SECRET": f"contains {API_KEY} inside",
        "lower_case_api_key": API_KEY,
    }
    cleaned = child_env_without_secrets(base, secret_values=(API_KEY, "", "none"))
    assert cleaned["PATH"] == "/usr/bin"
    assert cleaned["HOME"] == "/tmp/example-home"
    assert cleaned["LANG"] == "C.UTF-8"
    assert cleaned["SAFE_VAR"] == "preserve me"
    assert set(cleaned) == {"PATH", "HOME", "LANG", "SAFE_VAR"}
    assert "ANTHROPIC_API_KEY" in base and base["ANTHROPIC_API_KEY"] == API_KEY
    assert API_KEY not in json.dumps(cleaned)

    # Default base env path is also cleaned.
    monkeypatch.setenv("ANTHROPIC_API_KEY", API_KEY)
    monkeypatch.setenv("PLANNER_TEST_SAFE_VAR", "preserved")
    cleaned_env = child_env_without_secrets()
    assert "ANTHROPIC_API_KEY" not in cleaned_env
    assert cleaned_env["PLANNER_TEST_SAFE_VAR"] == "preserved"


async def test_ambient_endpoint_and_header_overrides_are_ignored(
    make_journal: Callable[..., Journal],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.invalid")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Injected: evil\nX-Another: evil2")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-auth-token-not-real")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-api-key-not-real")
    journal = make_journal("endpoint")
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(), request_id="req_endpoint")
    planner = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner.start()
        assert planner._client is not None
        assert planner._client.max_retries == 0
        assert str(planner._client.base_url).rstrip("/") == STANDARD_API_BASE_URL
        assert planner._http_client is not None
        outcome = await planner.decide_detailed(_context(), _deadline(clock))
        assert outcome.proposal.observation == OBS_ID
        assert len(harness.requests) == 2
        for request in harness.requests:
            assert request.url.startswith("https://api.anthropic.com/")
            assert "evil.invalid" not in request.url
            assert request.header("x-injected") is None
            assert request.header("x-another") is None
            assert "anthropic-beta" not in request.headers
            assert request.header("authorization") is None
            assert request.header("x-api-key") == API_KEY
            assert "ambient-auth-token-not-real" not in json.dumps(request.headers)
            assert "ambient-api-key-not-real" not in json.dumps(request.headers)
            assert "evil" not in _request_body_text(request)
        assert harness.message_requests[0].url == "https://api.anthropic.com/v1/messages"
        assert harness.count_requests[0].url == "https://api.anthropic.com/v1/messages/count_tokens"
    finally:
        await planner.aclose()


async def test_synthetic_key_and_raw_data_absent_from_journal_db_and_bodies(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("privacy")
    clock = _Clock()
    harness = _Harness()
    harness.queue_tool(_observe_proposal(), request_id="req_privacy")
    planner = _planner(journal=journal, harness=harness, clock=clock)
    context = _rich_context()
    try:
        await planner.start()
        outcome = await planner.decide_detailed(context, _deadline(clock))
        assert outcome.proposal.observation == OBS_ID
        bodies = [_request_body_text(request) for request in harness.requests]
        bodies.append(_request_body_text(harness.message_requests[0]))
        for body_text in bodies:
            assert API_KEY not in body_text
            assert CANARY not in body_text
            assert RAW_DRIVER_MARKER not in body_text
            assert RAW_SECRET_VALUE not in body_text
        # Only the auth header may carry the synthetic key; nothing else outbound.
        for request in harness.requests:
            for name, value in request.headers.items():
                if name == "x-api-key":
                    assert value == API_KEY
                else:
                    assert API_KEY not in value
                    assert CANARY not in value

        built = build_user_blocks(context)
        assert API_KEY not in json.dumps(built.blocks)
        assert CANARY not in json.dumps(built.blocks)
        assert RAW_DRIVER_MARKER not in json.dumps(built.blocks)
        assert RAW_SECRET_VALUE not in json.dumps(built.blocks)

        events_dump = _events_json(journal)
        assert API_KEY not in events_dump
        assert CANARY not in events_dump
        assert RAW_DRIVER_MARKER not in events_dump
        assert RAW_SECRET_VALUE not in events_dump
        usage_dump = json.dumps(
            [record.__dict__ for record in journal.list_usage(RUN_ID)], default=str, sort_keys=True
        )
        assert API_KEY not in usage_dump
        assert CANARY not in usage_dump
        assert RAW_DRIVER_MARKER not in usage_dump

        journal.close()
        blobs = b""
        for path in sorted(journal.data_dir.rglob("*")):
            if path.is_file():
                blobs += path.read_bytes()
                assert API_KEY.encode("utf-8") not in path.read_bytes()
                assert CANARY.encode("utf-8") not in path.read_bytes()
                assert RAW_DRIVER_MARKER.encode("utf-8") not in path.read_bytes()
                assert RAW_SECRET_VALUE.encode("utf-8") not in path.read_bytes()
        assert API_KEY.encode("utf-8") not in blobs
        assert CANARY.encode("utf-8") not in blobs
        assert RAW_DRIVER_MARKER.encode("utf-8") not in blobs
        assert RAW_SECRET_VALUE.encode("utf-8") not in blobs
    finally:
        await planner.aclose()


# ---------------------------------------------------------------------------
# 9. Stop, cancellation, epochs, busy lock and configuration
# ---------------------------------------------------------------------------


async def test_stop_controller_trip_mid_stream_cancels_estimates_and_closes_transport(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("stop")
    clock = _Clock()
    harness = _Harness()
    controller = StopController(clock=clock)
    chunks_events = _sse_events(
        blocks=[_TextBlock("first token")],
        stop_reason="end_turn",
        usage=_UsageSpec(),
        include_message_stop=False,
    )
    first_chunk = b"".join(chunks_events[:3])
    held: list[_ScriptedStream] = []

    def make_stream(chunks: list[bytes]) -> _ScriptedStream:
        del chunks

        def trip(_index: int) -> None:
            controller.trip("operator")

        stream = _ScriptedStream(
            [first_chunk],
            on_chunk=trip,
            hang_after=0,
        )
        held.append(stream)
        return stream

    harness.queue_sse(b"", request_id="req_stop", stream_factory=make_stream)
    planner = _planner(journal=journal, harness=harness, clock=clock, controller=controller)
    try:
        await planner.start()
        with pytest.raises(StopRequested):
            await planner.decide_detailed(_context(), _deadline(clock))
        assert controller.stopped is True
        assert controller.epoch == 1
        assert planner.stopped is True
        assert len(harness.message_requests) == 1
        assert held and held[0].closed is True
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1
        assert rows[0].estimated is True
        assert rows[0].cost_micro_usd == 2560
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.estimated_micro_usd == 2560
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.requests_used == 1
        events = journal.events(RUN_ID)
        interrupted = next(event for event in events if event.kind == "provider_interrupted")
        assert interrupted.fields["interrupted"] is True
        assert interrupted.fields["code"] == "INTERRUPTED"
        assert interrupted.fields["reason"] == "cancelled"
        assert not any(event.kind == "provider_complete_proposal" for event in events)
        assert not any(event.kind == "provider_plan_ready" for event in events)
        assert journal.list_receipts(RUN_ID) == []
        # The stop hook schedules transport closure; yield until the client closes.
        client = planner._client
        assert client is not None
        for _ in range(100):
            if client.is_closed():
                break
            await asyncio.sleep(0.001)
        assert client.is_closed() is True
        # A stopped planner refuses further decisions without another request.
        with pytest.raises(StopRequested):
            await planner.decide_detailed(_context(), _deadline(clock))
        assert len(harness.message_requests) == 1
    finally:
        await planner.aclose()
        assert planner.closed is True


async def test_late_complete_response_after_trip_is_discarded(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("late-response")
    clock = _Clock()
    harness = _Harness()
    controller = StopController(clock=clock)
    complete_sse = _tool_sse(_observe_proposal())
    held: list[_ScriptedStream] = []

    def make_stream(chunks: list[bytes]) -> _ScriptedStream:
        del chunks

        def trip(_index: int) -> None:
            controller.trip("operator")

        stream = _ScriptedStream(
            [complete_sse],
            on_chunk=trip,
            hang_after=0,
        )
        held.append(stream)
        return stream

    harness.queue_sse(b"", request_id="req_late", stream_factory=make_stream)
    planner = _planner(journal=journal, harness=harness, clock=clock, controller=controller)
    try:
        await planner.start()
        with pytest.raises(StopRequested):
            await planner.decide_detailed(_context(), _deadline(clock))
        assert controller.epoch == 1
        assert len(harness.message_requests) == 1
        assert held and held[0].closed is True
        rows = journal.list_usage(RUN_ID)
        assert len(rows) == 1 and rows[0].estimated is True and rows[0].cost_micro_usd == 2560
        events = journal.events(RUN_ID)
        assert any(
            event.kind == "provider_interrupted" and event.fields["reason"] == "cancelled"
            for event in events
        )
        assert not any(event.kind == "provider_plan_ready" for event in events)
        assert journal.list_receipts(RUN_ID) == []
    finally:
        await planner.aclose()


async def test_stale_epoch_context_is_rejected_before_any_provider_request(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("stale-epoch")
    clock = _Clock()
    harness = _Harness()
    controller = StopController(clock=clock)
    planner = _planner(journal=journal, harness=harness, clock=clock, controller=controller)
    try:
        await planner.start()
        controller.trip("operator")
        with pytest.raises(StopRequested):
            await planner.decide_detailed(_context(epoch=0), _deadline(clock))
        assert harness.message_requests == []
        assert journal.list_usage(RUN_ID) == []
        assert journal.list_receipts(RUN_ID) == []
        assert journal.budget.snapshot(RUN_ID).requests_used == 0
    finally:
        await planner.aclose()


async def test_concurrent_decide_same_run_raises_busy_and_one_inflight(
    make_journal: Callable[..., Journal],
) -> None:
    journal = make_journal("busy")
    clock = _Clock()
    harness = _Harness()
    started = asyncio.Event()
    release = asyncio.Event()
    sse = _tool_sse(_observe_proposal())
    chunks = _fragment(sse, 11)

    def responder(captured: _CapturedRequest, index: int) -> httpx2.Response:
        del captured, index
        started.set()
        stream = _ScriptedStream(chunks, wait_after=0, wait_event=release)
        return _sse_response(chunks, request_id="req_busy_busy", stream=stream)

    harness.queue(responder)
    planner = _planner(journal=journal, harness=harness, clock=clock)
    second = _planner(journal=journal, harness=harness, clock=clock)
    task: asyncio.Task[PlannerOutcome] | None = None
    try:
        await planner.start()
        context = _context()
        task = asyncio.create_task(planner.decide_detailed(context, _deadline(clock)))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        with pytest.raises(PlannerBusyError):
            await planner.decide_detailed(context, _deadline(clock))
        with pytest.raises(PlannerBusyError):
            await second.decide_detailed(context, _deadline(clock))
        assert len(harness.message_requests) == 1
        release.set()
        outcome = await asyncio.wait_for(task, timeout=1.0)
        assert outcome.proposal.observation == OBS_ID
        assert len(harness.message_requests) == 1
        assert len(journal.list_usage(RUN_ID)) == 1
        # Once the first request finishes the run lock is released.
        harness.queue_tool(_observe_proposal(), request_id="req_after")
        outcome2 = await planner.decide_detailed(context, _deadline(clock))
        assert outcome2.proposal.observation == OBS_ID
        assert len(harness.message_requests) == 2
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, StopRequested):
                await task
        await second.aclose()
        await planner.aclose()


async def test_planner_configuration_and_closed_errors(
    make_journal: Callable[..., Journal],
    tmp_path: Path,
) -> None:
    journal = make_journal("config")
    clock = _Clock()
    harness = _Harness()
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, run_id="")
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, run_id="a/b")
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, run_id="a..b")
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, retry_limit=2)
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, retry_limit=True)
    with pytest.raises(PlannerConfigurationError):
        AnthropicPlanner(
            run_id=RUN_ID,
            journal=cast(Any, object()),
            env={"ANTHROPIC_API_KEY": API_KEY},
            transport=harness.transport,
        )
    bad_prompt = tmp_path / "badprompt.txt"
    bad_prompt.write_text("   ", encoding="utf-8")
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, prompt_path=bad_prompt)
    with pytest.raises(PlannerConfigurationError):
        _planner(
            journal=journal,
            harness=harness,
            clock=clock,
            prompt_path=tmp_path / "missing.txt",
        )

    planner = _planner(journal=journal, harness=harness, clock=_BadClock(-5))
    try:
        await planner.start()
        with pytest.raises(PlannerConfigurationError):
            await planner.decide_detailed(_context(), _deadline(clock))
        assert harness.message_requests == []
    finally:
        await planner.aclose()

    planner2 = _planner(journal=journal, harness=harness, clock=clock)
    try:
        await planner2.start()
        with pytest.raises(PlannerConfigurationError):
            await planner2.decide_detailed(_context(), -1)
        with pytest.raises(PlannerConfigurationError):
            await planner2.decide_detailed(_context(), cast(Any, "not-an-int"))
        with pytest.raises(PlannerContextError):
            await planner2.decide_detailed(cast(Any, {"not": "a context"}), _deadline(clock))
        assert harness.message_requests == []
    finally:
        await planner2.aclose()
    with pytest.raises(PlannerClosedError):
        await planner2.start()
    with pytest.raises(PlannerClosedError):
        await planner2.decide_detailed(_context(), _deadline(clock))
    with pytest.raises(PlannerConfigurationError):
        _planner(journal=journal, harness=harness, clock=clock, retry_limit=-1)
    with pytest.raises(PlannerConfigurationError):
        AnthropicPlanner(
            run_id=RUN_ID,
            journal=journal,
            env={"ANTHROPIC_API_KEY": API_KEY},
            clock=clock,
            transport=harness.transport,
            retry_limit=2,
        )
    with pytest.raises(PlannerConfigurationError):
        AnthropicPlanner(
            run_id=RUN_ID,
            journal=journal,
            env={"ANTHROPIC_API_KEY": API_KEY},
            clock=clock,
            transport=harness.transport,
            epoch=-1,
        )


# ---------------------------------------------------------------------------
# PlannerContext and validation boundaries
# ---------------------------------------------------------------------------


def test_planner_context_validation_and_receipt_sanitization() -> None:
    scope = _scope()
    task = _task()
    obs = _observation()
    safe = redact(obs, scope)
    valid = PlannerContext(
        task=task,
        observation=obs,
        safe_observation=safe,
    )
    assert valid.receipts == ()
    assert valid.allowed_operations == tuple(task.allow)

    mismatched_id = SafeObservation(
        v=safe.v,
        id="other",
        run_id=safe.run_id,
        lane=safe.lane,
        scope_id=safe.scope_id,
        surface=safe.surface,
        revision=safe.revision,
        observed_ns=safe.observed_ns,
        nodes=safe.nodes,
        facts=safe.facts,
        frame_id=safe.frame_id,
    )
    with pytest.raises(PlannerContextError):
        PlannerContext(task=task, observation=obs, safe_observation=mismatched_id)
    mismatched_scope_task = _task(scope_id=OTHER_SCOPE_ID)
    with pytest.raises(PlannerContextError):
        PlannerContext(task=mismatched_scope_task, observation=obs, safe_observation=safe)
    frame_mismatch = _frame(frame_id="f2")
    obs_f1 = _observation(frame_id="f1")
    safe_f1 = redact(obs_f1, scope)
    with pytest.raises(PlannerContextError):
        PlannerContext(
            task=task,
            observation=obs_f1,
            safe_observation=safe_f1,
            frame=frame_mismatch,
        )
    with pytest.raises(PlannerContextError):
        PlannerContext(
            task=task,
            observation=obs,
            safe_observation=safe,
            repair_trigger="not_allowlisted",
        )
    with pytest.raises(PlannerContextError):
        PlannerContext(
            task=task,
            observation=obs,
            safe_observation=safe,
            focus_ref="bad..id",
        )
    with pytest.raises(PlannerContextError):
        PlannerContext(
            task=task,
            observation=obs,
            safe_observation=safe,
            epoch=-1,
        )
    with pytest.raises(PlannerContextError):
        PlannerContext(
            task=task,
            observation=obs,
            safe_observation=safe,
            cross_app_initial=cast(Any, 1),
        )
    with pytest.raises(PlannerContextError):
        PreviousFailure(code="NOT_A_CODE")
    with pytest.raises(PlannerContextError):
        PreviousFailure(code="TIMEOUT", reason="RAW REASON WITH SPACES")
    with pytest.raises(PlannerContextError):
        PreviousFailure(code="TIMEOUT", attempt=0)
    with pytest.raises(PlannerContextError):
        PreviousFailure(code="TIMEOUT", target_ref="bad..ref")
    with pytest.raises(PlannerContextError):
        sanitize_receipt(
            ReceiptSummary(
                seq=1,
                op="op1",
                lane="bogus",
                target_ref="node1",
                state="PREPARED",
            )
        )
    with pytest.raises(PlannerContextError):
        sanitize_receipt(
            ReceiptSummary(
                seq=1,
                op="op1",
                lane="browser",
                target_ref="node1",
                state="NOT_A_STATE",
            )
        )
    with pytest.raises(PlannerContextError):
        sanitize_receipt(
            ReceiptSummary(
                seq=-1,
                op="op1",
                lane="browser",
                target_ref="node1",
                state="PREPARED",
            )
        )
    context_with_receipts = PlannerContext(
        task=task,
        observation=obs,
        safe_observation=safe,
        receipts=tuple(
            ReceiptSummary(
                seq=i,
                op=f"op{i}",
                lane="browser",
                target_ref="node1",
                state="PREPARED",
            )
            for i in range(1, 6)
        ),
    )
    assert [receipt.seq for receipt in context_with_receipts.receipts] == [3, 4, 5]


def test_validate_proposal_against_context_boundaries() -> None:
    context = _context()
    valid = parse_proposal(json.dumps(_observe_proposal()).encode("utf-8"))
    validate_proposal_against_context(valid, context)
    with pytest.raises(StaleObservationError):
        validate_proposal_against_context(
            parse_proposal(json.dumps(_observe_proposal(obs_id="old_obs")).encode("utf-8")),
            context,
        )
    with pytest.raises(DeskAgentError):
        validate_proposal_against_context(
            parse_proposal(json.dumps(_observe_proposal(target="n99")).encode("utf-8")),
            context,
        )
    with pytest.raises(DeskAgentError):
        validate_proposal_against_context(
            parse_proposal(json.dumps(_fill_proposal(slot="missing_slot")).encode("utf-8")),
            context,
        )
    with pytest.raises(TaskNotVerifiableError):
        no_check_task = _task(checks=[])
        no_check_obs = _observation(nodes=[_node("n1"), _node("n2", role="textbox", label="Query")])
        no_check_scope = _scope()
        no_check_context = PlannerContext(
            task=no_check_task,
            observation=no_check_obs,
            safe_observation=redact(no_check_obs, no_check_scope),
        )
        act = parse_proposal(json.dumps(_fill_proposal()).encode("utf-8"))
        validate_proposal_against_context(act, no_check_context)
    act_proposal = parse_proposal(json.dumps(_fill_proposal()).encode("utf-8"))
    with pytest.raises(TaskNotVerifiableError):
        validate_proposal_for(
            act_proposal,
            observation=_observation(),
            task=_task(checks=[]),
            registry=None,
            frame=None,
        )


def test_package_import_is_offline_and_reads_no_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Importing the planner module must not consult ambient credentials or network.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    import deskagent.planner as planner_pkg

    assert planner_pkg.MODEL == MODEL == "claude-haiku-5-5"
    assert planner_pkg.API_KEY_NAME == API_KEY_NAME
    assert not any(isinstance(value, AnthropicPlanner) for value in vars(planner_pkg).values())


def test_clear_local_secrets_guard() -> None:
    clear_local_secrets()
    assert mask_text(f"value {CANARY}") == "value [REDACTED]"
    assert FakeClock(0).now_ns() == 0
    assert Mode.ACT.value == "act"
    assert SlotKind.TEXT.value == "text"
    assert SlotOrigin.USER.value == "user"
    assert VerdictState.PASS.value == "pass"
    assert MAX_STEPS == 3
    assert MAX_INPUT_TOKENS == 16384
    assert NEAR_CAP_TOKENS == 14336
    assert ABSOLUTE_TIMEOUT_LOW_S == 12.0
    assert ABSOLUTE_TIMEOUT_MEDIUM_S == 25.0
