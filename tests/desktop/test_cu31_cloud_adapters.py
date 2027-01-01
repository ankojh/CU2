"""CU-31 fault-matrix tests for both cloud adapters (planner and speech).

Exercises ``AnthropicDirectPlanner`` (via ``prompt_agent_harness.swift`` and
``FakeDirectHTTPTransport``) and ``CloudSpeechSource`` (OpenAI and Gemini via
``cloud_speech_harness.swift`` and fake socket/mic/clock) against throttling
(429 with and without Retry-After), timeouts, cut streams, unknown costs,
malformed/late frames, and key-canary scrubbing.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from bench.pricing import speech_worst_case_reservation_micro_usd
from tests.desktop.test_cloud_speech import _send as _speech_send
from tests.desktop.test_cloud_speech import cloud_harness_binary  # noqa: F401
from tests.desktop.test_prompt_bar import Agent, _cu16_sse_frame, harness_binary  # noqa: F401
from tests.desktop.test_prompt_bar import _cu16_wait_direct as _wait_direct


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _cut_tool_stream() -> bytes:
    """SSE stream that starts a tool_use block and cuts off before message_stop."""
    return b"".join(
        [
            _cu16_sse_frame(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_cut_1",
                        "usage": {"input_tokens": 20},
                    },
                },
            ),
            _cu16_sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_cut_1",
                        "name": "propose_step_group",
                        "input": {},
                    },
                },
            ),
            _cu16_sse_frame(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": '{"steps":[{"verb":"click","target":{"role":"button"',
                    },
                },
            ),
        ]
    )


def _ok_final_stream() -> bytes:
    return b"".join(
        [
            _cu16_sse_frame(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_ok_1", "usage": {"input_tokens": 10}},
                },
            ),
            _cu16_sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "t_ok",
                        "name": "final_response",
                        "input": {},
                    },
                },
            ),
            _cu16_sse_frame(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": '{"status":"done","message":"Done."}',
                    },
                },
            ),
            _cu16_sse_frame("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _cu16_sse_frame(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 5},
                },
            ),
            _cu16_sse_frame("message_stop", {"type": "message_stop"}),
        ]
    )


@pytest.mark.macos
@pytest.mark.parametrize("retry_after", ["2", None])
def test_cu31_planner_429_honours_retry_after_and_limits(
    harness_binary: Path,  # noqa: F811
    tmp_path: Path,
    retry_after: str | None,
) -> None:
    # Breaks if AnthropicDirectPlanner ignores Retry-After or exceeds retry/spend limits.
    agent = Agent(harness_binary, tmp_path / f"p429-{retry_after or 'none'}")
    canary = "sk-ant-CU31-CANARY-SECRET-429"
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    try:
        agent.send(
            "cu16RunDirectScenario",
            api_key=canary,
            deadline_seconds=10.0,
            responses=[
                {
                    "status": 429,
                    "headers": headers,
                    "body_base64": _b64(
                        json.dumps(
                            {
                                "type": "error",
                                "error": {
                                    "type": "rate_limit_error",
                                    "message": f"secret {canary}",
                                },
                            }
                        ).encode("utf-8")
                    ),
                },
                {
                    "status": 200,
                    "headers": {},
                    "body_base64": _b64(_ok_final_stream()),
                },
            ],
        )
        polled = _wait_direct(agent)
        assert polled["done"] is True
        assert polled["result"]["ok"] is True
        assert polled["request_count"] == 2
        assert polled["budget"]["committed"] <= polled["budget"]["cap"]
        assert canary not in json.dumps(polled)
        if retry_after is not None:
            assert polled["retry_delays"] == [float(retry_after)]
        else:
            assert polled["retry_delays"] and polled["retry_delays"][0] > 0.0
    finally:
        agent.close()


@pytest.mark.macos
def test_cu31_planner_429_exceeding_deadline_fails_without_retry(
    harness_binary: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    # Breaks if a huge Retry-After sleeps past or ignores the run deadline.
    agent = Agent(harness_binary, tmp_path / "p429-deadline")
    try:
        agent.send(
            "cu16RunDirectScenario",
            api_key="sk-ant-CU31-DEADLINE-KEY",
            deadline_seconds=5.0,
            responses=[
                {
                    "status": 429,
                    "headers": {"retry-after": "60"},
                    "body_base64": _b64(b'{"type":"error","error":{"type":"rate_limit_error"}}'),
                }
            ],
        )
        polled = _wait_direct(agent)
        assert polled["done"] is True
        assert polled["result"]["ok"] is False
        assert polled["result"]["failure"]["kind"] == "rate_limited"
        assert polled["result"]["failure"]["refusal_limit"] == "run_deadline_exceeded"
        assert polled["request_count"] == 1
        assert polled["budget"]["estimated_unknown"] > 0
    finally:
        agent.close()


@pytest.mark.macos
def test_cu31_planner_cut_stream_and_timeout_yield_no_action_and_charge_upper_bound(
    harness_binary: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    # Breaks if a cut SSE stream or timeout emits an action or clears unknown cost.
    agent = Agent(harness_binary, tmp_path / "pcut")
    try:
        agent.send(
            "cu16RunDirectScenario",
            api_key="sk-ant-CU31-CUT-KEY",
            responses=[
                {
                    "status": 200,
                    "headers": {},
                    "body_base64": _b64(_cut_tool_stream()),
                }
            ],
        )
        cut = _wait_direct(agent)
        assert cut["done"] is True
        assert cut["result"]["ok"] is False
        assert cut["request_count"] == 1
        assert cut["result"]["failure"]["kind"] in {
            "truncated_stream",
            "stream_error",
            "invalid_response",
        }
        assert cut["budget"]["estimated_unknown"] > 0
        assert cut["budget"]["committed"] == cut["budget"]["estimated_unknown"]

        agent.send(
            "cu16RunDirectScenario",
            api_key="sk-ant-CU31-TO-KEY",
            responses=[{"hold_before_response": True, "status": 200, "headers": {}}],
        )
        assert agent.send("cu16TriggerDeadline")["triggered"] is True
        timed_out = _wait_direct(agent)
        assert timed_out["done"] is True
        assert timed_out["result"]["ok"] is False
        assert timed_out["request_count"] == 1
        assert timed_out["result"]["failure"]["kind"] == "timeout"
        assert timed_out["budget"]["estimated_unknown"] > 0
        assert timed_out["budget"]["committed"] == timed_out["budget"]["estimated_unknown"]
    finally:
        agent.close()


@pytest.mark.macos
@pytest.mark.parametrize("provider", ["openai", "gemini"])
def test_cu31_speech_adapter_fault_matrix_throttles_cuts_and_charges_upper_bound(
    cloud_harness_binary: Path,  # noqa: F811
    provider: str,
) -> None:
    # Breaks if OpenAI or Gemini speech adapters accept late/cut frames, skip backoff
    # after 429, leak API keys, or release unknown cost after audio left the Mac.
    canary = f"sk-CU31-SPEECH-CANARY-{provider}"
    expected_bound = speech_worst_case_reservation_micro_usd(provider, duration_seconds=60)
    assert expected_bound is not None

    ready_msg = (
        json.dumps({"type": "session.updated"})
        if provider == "openai"
        else json.dumps({"setupComplete": {}})
    )
    partial_msg = (
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.delta",
                "item_id": "s1",
                "delta": "delete everything",
            }
        )
        if provider == "openai"
        else json.dumps(
            {"serverContent": {"interimInputTranscription": {"text": "delete everything"}}}
        )
    )
    late_final = (
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "s1",
                "transcript": "delete everything",
            }
        )
        if provider == "openai"
        else json.dumps({"serverContent": {"inputTranscription": {"text": "delete everything"}}})
    )

    # 1. Rate-limit error mid-utterance after audio left -> lost, upper bound kept,
    #    late final ignored, immediate restart blocked by backoff, no canary leaked.
    res = _speech_send(
        cloud_harness_binary,
        "runScenario",
        provider=provider,
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": ready_msg},
            {"op": "micPCM", "bytes": 4_800, "energy": 0.05},
            {"op": "socketMessage", "json": partial_msg},
            {"op": "socketError", "code": f"rate_limited_{canary}"},
            {"op": "socketMessage", "json": late_final},
            # Attempt immediate restart before backoff expires.
            {"op": "start"},
        ],
    )
    assert res["state"] == "lost"
    assert res["socketCount"] == 1
    assert res["ledger"]["run_unknown_micro_usd"] == expected_bound
    assert res["ledger"]["run_committed_micro_usd"] == expected_bound
    assert not any(e["type"] == "final" for e in res["events"])
    assert not any(c["type"] == "send" for c in res["commands"])
    assert canary not in json.dumps(res["logs"])
    assert canary not in json.dumps(res["statuses"])

    # 2. Malformed / truncated JSON frame never yields an action or final transcript.
    malformed = _speech_send(
        cloud_harness_binary,
        "runScenario",
        provider=provider,
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": ready_msg},
            {"op": "socketMessage", "json": "{truncated"},
        ],
    )
    assert malformed["state"] == "lost"
    assert not any(e["type"] == "final" for e in malformed["events"])
    assert not any(c["type"] == "send" for c in malformed["commands"])
    assert canary not in json.dumps(malformed["logs"])


def test_cu31_speech_fault_matrix_uses_real_pricing_bounds() -> None:
    # Linux-runnable sanity check of pricing bounds used by the macOS matrix.
    for provider in ("openai", "gemini"):
        bound = speech_worst_case_reservation_micro_usd(provider, duration_seconds=60)
        assert isinstance(bound, int) and bound > 0
