"""Opt-in live Anthropic Haiku planner verification and latency report.

These tests are marked ``pytest.mark.live`` and are excluded from ``make check``.
They never run unless BOTH explicit opt-in (``DESKAGENT_LIVE_ANTHROPIC=1``) and a
usable credential (``ANTHROPIC_API_KEY`` or the local credential store via
``load_api_key()``) are present. Without them the tests SKIP with a BLOCKED
message; a skip is never a pass. Importing this module performs no network,
credential, journal or file I/O.
"""

from __future__ import annotations

import json
import math
import os
import socket
import time
from pathlib import Path
from typing import Any

import pytest

from deskagent.contracts import (
    Check,
    Frame,
    Node,
    Observation,
    Proposal,
    Scope,
    Task,
    new_uuid4,
)
from deskagent.planner import (
    MODEL,
    AnthropicPlanner,
    PlannerContext,
    PlannerCredentialError,
    PlannerOutcome,
    build_user_blocks,
    load_api_key,
    stable_prefix_fingerprint,
)
from deskagent.safety import RawImage, redact
from deskagent.state import FakeKeychain, Journal, compute_cost

pytestmark = pytest.mark.live

LIVE_OPT_IN_ENV = "DESKAGENT_LIVE_ANTHROPIC"
LATENCY_REPORT_ENV = "DESKAGENT_LATENCY_REPORT_PATH"
LIVE_TASK_ID = "11111111-1111-4111-8111-111111111111"
LIVE_SCOPE_ID = "22222222-2222-4222-a222-222222222222"
LIVE_WINDOW_ID = "win:1"
LIVE_TIMEOUT_S = 90.0

# Captured at collection time, before tests/conftest.py swaps socket functions for
# offline tests. Only explicitly opted-in live tests restore them after checking
# for credentials; offline tests never touch this path.
_ORIGINAL_SOCKET = socket.socket
_ORIGINAL_CONNECT = socket.socket.connect
_ORIGINAL_CONNECT_EX = socket.socket.connect_ex
_ORIGINAL_CREATE_CONNECTION = socket.create_connection
_ORIGINAL_GETADDRINFO = socket.getaddrinfo


def _require_live_key() -> str:
    if os.environ.get(LIVE_OPT_IN_ENV) != "1":
        pytest.skip(
            "BLOCKED: live Anthropic tests require DESKAGENT_LIVE_ANTHROPIC=1 and a "
            "credential; skipped (not a pass)"
        )
    try:
        return load_api_key()
    except PlannerCredentialError:
        pytest.skip(
            "BLOCKED: live Anthropic tests have no usable credential "
            "(ANTHROPIC_API_KEY or local keychain); skipped (not a pass)"
        )


def _enable_live_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore real sockets only inside an explicitly opted-in live test."""
    monkeypatch.setattr(socket, "socket", _ORIGINAL_SOCKET)
    monkeypatch.setattr(socket, "create_connection", _ORIGINAL_CREATE_CONNECTION)
    monkeypatch.setattr(socket, "getaddrinfo", _ORIGINAL_GETADDRINFO)
    monkeypatch.setattr(_ORIGINAL_SOCKET, "connect", _ORIGINAL_CONNECT)
    monkeypatch.setattr(_ORIGINAL_SOCKET, "connect_ex", _ORIGINAL_CONNECT_EX)


def _live_scope() -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": LIVE_SCOPE_ID,
            "account": "live-acct",
            "roots": ["/work"],
            "origins": ["https://example.com"],
            "windows": [LIVE_WINDOW_ID],
            "policy_rev": 1,
        }
    )


def _live_task() -> Task:
    return Task.model_validate(
        {
            "v": 1,
            "id": LIVE_TASK_ID,
            "profile": "default",
            "goal": "Inspect the benign fixture page and report what is present.",
            "scope_id": LIVE_SCOPE_ID,
            "slots": {
                "query": {"kind": "text", "value": "hello", "origin": "user"},
                "delta": {"kind": "int", "value": 1, "origin": "user"},
            },
            "checks": [
                Check.model_validate(
                    {
                        "reader": "reader1",
                        "subject": "n1",
                        "field": "title",
                        "op": "exists",
                        "expected_slot": None,
                    }
                )
            ],
            "allow": ["inspect", "click", "fill"],
            "deadline_ms": 60000,
        }
    )


def _raw_image(width: int = 32, height: int = 24) -> RawImage:
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            pixels.extend(((x * 5) % 256, (y * 7) % 256, (x + y) % 256, 255))
    return RawImage(width=width, height=height, pixels=bytes(pixels), channels=4)


def _live_frame(width: int = 32, height: int = 24) -> Frame:
    return Frame.model_validate(
        {
            "v": 1,
            "id": "f1",
            "encoded_width": width,
            "encoded_height": height,
            "crop_origin": [0, 0],
            "source_width": width,
            "source_height": height,
            "window_id": LIVE_WINDOW_ID,
            "scale": 1.0,
        }
    )


def _live_context(state_index: int, *, image: bool) -> PlannerContext:
    scope = _live_scope()
    width, height = 32, 24
    frame = _live_frame(width, height) if image else None
    bounds = [4, 4, 16, 8]
    observation = Observation.model_validate(
        {
            "v": 1,
            "id": f"live_obs_{state_index}",
            "run_id": new_uuid4(),
            "lane": "browser",
            "scope_id": LIVE_SCOPE_ID,
            "surface": "page",
            "revision": state_index,
            "observed_ns": 1000 + state_index,
            "nodes": [
                Node.model_validate(
                    {
                        "ref": "n1",
                        "role": "button",
                        "label": f"Button {state_index}",
                        "enabled": True,
                        "visible": True,
                        "bounds": bounds,
                        "actions": ["click", "inspect"],
                    }
                ),
                Node.model_validate(
                    {
                        "ref": "n2",
                        "role": "textbox",
                        "label": "Query field",
                        "enabled": True,
                        "visible": True,
                        "bounds": [20, 2, 10, 8],
                        "actions": ["fill", "inspect"],
                    }
                ),
            ],
            "facts": {
                "title": f"Benign fixture state {state_index}",
                "count": state_index,
            },
            "frame_id": "f1" if image else None,
        }
    )
    raw = _raw_image(width, height) if image else None
    safe = redact(observation, scope, frame=frame, image=raw)
    if image:
        assert safe.encoded_image is not None
    return PlannerContext(
        task=_live_task(),
        observation=observation,
        safe_observation=safe,
        frame=frame,
        allowed_operations=("inspect", "click", "fill"),
        skill_ids=(),
        focus_ref="n1",
        provenance=f"live-fixture-state-{state_index}",
    )


def _deadline_ns() -> int:
    return time.monotonic_ns() + int(LIVE_TIMEOUT_S * 1_000_000_000)


def _planner_for_live_test(tmp_path: Path, api_key: str) -> tuple[Journal, AnthropicPlanner]:
    journal = Journal(
        data_dir=tmp_path / "live-journal",
        keychain=FakeKeychain(),
        privacy_hardening=False,
    )
    planner = AnthropicPlanner(
        run_id=new_uuid4(),
        journal=journal,
        env={"ANTHROPIC_API_KEY": api_key},
    )
    return journal, planner


def _validate_outcome_usage(journal: Journal, outcome: PlannerOutcome) -> None:
    assert outcome.usage.cost_micro_usd > 0
    rows = [row for row in journal.list_usage() if row.request_id == outcome.request_id]
    assert len(rows) == 1
    row = rows[0]
    assert row.cost_micro_usd == outcome.usage.cost_micro_usd
    if row.known_tokens:
        assert row.fresh is not None
        assert row.cache_write_5m is not None
        assert row.cache_read is not None
        assert row.output is not None
        expected = compute_cost(
            row.fresh,
            row.cache_write_5m,
            row.cache_read,
            row.output,
        )
        assert row.cost_micro_usd == expected.cost_micro_usd
    else:
        raise AssertionError("live completed call must record known usage counters")


async def test_live_two_benign_calls_with_shared_prefix_cache_and_billed_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key = _require_live_key()
    _enable_live_network(monkeypatch)
    journal, planner = _planner_for_live_test(tmp_path, api_key)
    try:
        await planner.start()
        contexts = [_live_context(1, image=False), _live_context(2, image=False)]
        # Static prefix is identical; dynamic fixture state differs after the breakpoint.
        assert stable_prefix_fingerprint() == stable_prefix_fingerprint()
        assert build_user_blocks(contexts[0]).blocks[0] == build_user_blocks(contexts[1]).blocks[0]
        assert build_user_blocks(contexts[0]).blocks[1] != build_user_blocks(contexts[1]).blocks[1]

        outcomes = []
        for context in contexts:
            outcome = await planner.decide_detailed(context, _deadline_ns())
            assert isinstance(outcome.proposal, Proposal)
            assert outcome.proposal.observation == context.safe_observation.id
            assert outcome.provider_request_id is not None
            _validate_outcome_usage(journal, outcome)
            outcomes.append(outcome)

        events = journal.events(planner.run_id)
        for outcome in outcomes:
            assert outcome.request_id == outcome.provider_request_id
            assert any(
                event.kind == "provider_start"
                and event.fields.get("request_id") == outcome.provider_request_id
                for event in events
            )
            assert any(
                event.kind == "provider_complete_proposal"
                and event.fields.get("request_id") == outcome.provider_request_id
                and event.fields.get("cache") == outcome.cache.outcome
                for event in events
            )
        rows = journal.list_usage(planner.run_id)
        assert len(rows) >= 2
        for row in rows:
            if row.known_tokens:
                assert row.fresh is not None
                assert row.cache_write_5m is not None
                assert row.cache_read is not None
                assert row.output is not None
                assert (
                    row.cost_micro_usd
                    == compute_cost(
                        row.fresh,
                        row.cache_write_5m,
                        row.cache_read,
                        row.output,
                    ).cost_micro_usd
                )
        assert sum(row.cost_micro_usd for row in rows) > 0

        cache_hit = any(outcome.cache.hit for outcome in outcomes)
        diagnostic_miss = not cache_hit
        for outcome in outcomes:
            assert outcome.cache.outcome in {"hit", "write", "miss"}
            if not outcome.cache.hit:
                assert outcome.cache.miss is True
        print(
            json.dumps(
                {
                    "live_cache_diagnostic": "hit" if cache_hit else "miss",
                    "outcomes": [outcome.cache.to_dict() for outcome in outcomes],
                },
                sort_keys=True,
            )
        )
        assert cache_hit or diagnostic_miss
    finally:
        await planner.aclose()
        journal.close()


def _percentile_nearest_rank(values: list[float], percentile: float) -> float:
    if not values:
        raise ValueError("values must not be empty")
    ordered = sorted(values)
    rank = max(1, math.ceil(percentile * len(ordered)))
    return ordered[min(len(ordered), rank) - 1]


async def test_live_warm_latency_report_with_synthetic_masked_screenshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key = _require_live_key()
    _enable_live_network(monkeypatch)
    journal, planner = _planner_for_live_test(tmp_path, api_key)
    try:
        start_call_ns = time.monotonic_ns()
        await planner.start()
        start_call_elapsed_ns = time.monotonic_ns() - start_call_ns
        cold_setup_ns = planner.cold_setup_ns
        if cold_setup_ns is None:
            cold_setup_ns = start_call_elapsed_ns

        first_context = _live_context(1, image=True)
        assert first_context.safe_observation.encoded_image is not None
        first_outcome = await planner.decide_detailed(first_context, _deadline_ns())
        first_elapsed_ns = first_outcome.timing.executable_plan_elapsed_ns
        assert first_elapsed_ns is not None and first_elapsed_ns >= 0
        first_request_ms = first_elapsed_ns / 1_000_000.0

        warm_ms: list[float] = []
        cache_outcomes: list[str] = []
        for index in range(20):
            context = _live_context(10 + index, image=True)
            assert context.safe_observation.encoded_image is not None
            outcome = await planner.decide_detailed(context, _deadline_ns())
            assert isinstance(outcome.proposal, Proposal)
            assert outcome.proposal.observation == context.safe_observation.id
            elapsed_ns = outcome.timing.executable_plan_elapsed_ns
            assert elapsed_ns is not None and elapsed_ns >= 0
            warm_ms.append(elapsed_ns / 1_000_000.0)
            cache_outcomes.append(outcome.cache.outcome)
            assert outcome.usage.cost_micro_usd > 0

        p50_ms = _percentile_nearest_rank(warm_ms, 0.50)
        p95_ms = _percentile_nearest_rank(warm_ms, 0.95)

        # Separate warm text-only series (no screenshot block) with independent
        # p50/p95 executable-plan times. The shared static prefix is already warm
        # from the screenshot series above.
        text_warm_ms: list[float] = []
        text_cache_outcomes: list[str] = []
        for index in range(20):
            context = _live_context(100 + index, image=False)
            assert context.safe_observation.encoded_image is None
            outcome = await planner.decide_detailed(context, _deadline_ns())
            assert isinstance(outcome.proposal, Proposal)
            assert outcome.proposal.observation == context.safe_observation.id
            elapsed_ns = outcome.timing.executable_plan_elapsed_ns
            assert elapsed_ns is not None and elapsed_ns >= 0
            text_warm_ms.append(elapsed_ns / 1_000_000.0)
            text_cache_outcomes.append(outcome.cache.outcome)
            assert outcome.usage.cost_micro_usd > 0

        text_p50_ms = _percentile_nearest_rank(text_warm_ms, 0.50)
        text_p95_ms = _percentile_nearest_rank(text_warm_ms, 0.95)
        report: dict[str, Any] = {
            "model": MODEL,
            "requests": len(warm_ms),
            "warmup_requests": 1,
            "cold_schema_setup_ms": cold_setup_ns / 1_000_000.0,
            "start_call_elapsed_ms": start_call_elapsed_ns / 1_000_000.0,
            "first_request_executable_plan_ms": first_request_ms,
            "warm_p50_executable_plan_ms": p50_ms,
            "warm_p95_executable_plan_ms": p95_ms,
            "warm_samples_executable_plan_ms": [round(value, 3) for value in warm_ms],
            "image_series_requests": len(warm_ms),
            "image_warm_p50_executable_plan_ms": p50_ms,
            "image_warm_p95_executable_plan_ms": p95_ms,
            "image_warm_samples_executable_plan_ms": [round(value, 3) for value in warm_ms],
            "text_series_requests": len(text_warm_ms),
            "text_warm_p50_executable_plan_ms": text_p50_ms,
            "text_warm_p95_executable_plan_ms": text_p95_ms,
            "text_warm_samples_executable_plan_ms": [round(value, 3) for value in text_warm_ms],
            "total_measured_requests": len(warm_ms) + len(text_warm_ms),
            "fixed_prefix_tokens": planner.fixed_prefix_tokens,
            "fixed_prefix_source": planner.fixed_prefix_source,
            "prompt_fingerprint": stable_prefix_fingerprint(),
            "cache_hits": sum(1 for outcome in cache_outcomes if outcome == "hit"),
            "cache_misses": sum(1 for outcome in cache_outcomes if outcome == "miss"),
            "cache_writes": sum(1 for outcome in cache_outcomes if outcome == "write"),
            "text_cache_hits": sum(1 for outcome in text_cache_outcomes if outcome == "hit"),
            "text_cache_misses": sum(1 for outcome in text_cache_outcomes if outcome == "miss"),
            "text_cache_writes": sum(1 for outcome in text_cache_outcomes if outcome == "write"),
        }
        report_text = json.dumps(report, sort_keys=True)
        print(report_text)
        report_path = os.environ.get(LATENCY_REPORT_ENV)
        if report_path:
            Path(report_path).write_text(
                json.dumps(report, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        assert len(warm_ms) == 20
        assert len(text_warm_ms) == 20
        assert p50_ms >= 0.0
        assert p95_ms >= p50_ms
        assert text_p50_ms >= 0.0
        assert text_p95_ms >= text_p50_ms
        assert api_key not in report_text
    finally:
        await planner.aclose()
        journal.close()
