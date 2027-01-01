"""Offline tests for bench/provider_compare.py (CU-16)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from bench.pricing import DEFAULT_PRICING, compute_cost_micro_usd
from bench.provider_compare import (
    DISCLAIMER,
    SCENARIOS,
    _parse_sse_events,
    compare,
    format_table,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_compare_offline_disclaimer_and_separate_cost_bases() -> None:
    report = compare()
    assert report["status"] == "SIMULATION_ONLY"
    assert report["is_speed_result"] is False
    assert "NOT A SPEED RESULT" in report["disclaimer"]
    assert report["disclaimer"] == DISCLAIMER
    assert report["model"] == DEFAULT_PRICING.model_id

    totals = report["cost_totals"]
    assert set(totals.keys()) == {"metered_api", "subscription_estimate"}
    assert totals["metered_api"]["cost_basis"] == "metered_api"
    assert totals["subscription_estimate"]["cost_basis"] == "subscription_estimate"
    assert "combined" not in totals

    assert report["rows"]
    seen_scenarios = {row["scenario"] for row in report["rows"]}
    assert seen_scenarios == set(SCENARIOS)

    for row in report["rows"]:
        cli = row["cli"]
        direct = row["direct"]
        assert cli["route"] == "cli"
        assert cli["cost_basis"] == "subscription_estimate"
        assert direct["route"] == "direct_anthropic"
        assert direct["cost_basis"] == "metered_api"
        # Same redacted prompt digest across both routes.
        assert cli["prompt_sha256"] == direct["prompt_sha256"]
        # CLI honestly reports fields it does not expose as missing (None).
        assert cli["first_byte_ms"] is None
        assert cli["first_verified_result_ms"] is None
        assert cli["connection_reused"] is None
        assert {"first_byte", "first_verified_result", "connection_reused"} <= set(
            cli["missing_fields"]
        )
        if row["scenario"] == "cold":
            assert direct["connection_reused"] is False
            assert direct["cache_write_5m_tokens"] == 900
            assert direct["cache_read_tokens"] == 0
            assert direct["cost_micro_usd"] == compute_cost_micro_usd(
                {"fresh": 120, "cache_write_5m": 900, "cache_read": 0, "output": 80}
            )
        elif row["scenario"] == "warm":
            assert direct["connection_reused"] is True
            assert direct["cache_read_tokens"] == 900
            assert direct["cache_write_5m_tokens"] == 0
        elif row["scenario"] == "cancel":
            # Unknown cancelled usage is never recorded as zero.
            assert direct["usage_known"] is False
            assert direct["cost_micro_usd"] is None
            assert cli["usage_known"] is False
            assert cli["cost_micro_usd"] is None
        elif row["scenario"] == "rate_limited":
            assert direct["outcome"] == "rate_limited"
            assert direct["usage_known"] is False
            assert direct["cost_micro_usd"] is None
        elif row["scenario"] == "refusal":
            assert direct["outcome"] == "refusal"
            assert direct["first_valid_tool_ms"] is None
            assert direct["first_dispatch_ms"] is None
            assert direct["first_verified_result_ms"] is None


def test_format_table_and_cli_json_output() -> None:
    report = compare(("cold", "warm"))
    table = format_table(report)
    assert table.startswith(DISCLAIMER)
    assert table.endswith(DISCLAIMER)
    assert "missing" in table
    assert "Metered API total (separate):" in table
    assert "Subscription estimate total (separate):" in table

    proc = subprocess.run(
        [sys.executable, "-m", "bench.provider_compare", "--json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["is_speed_result"] is False
    assert parsed["status"] == "SIMULATION_ONLY"


def test_python_sse_parser_byte_split_and_truncation() -> None:
    raw = (
        ": keepalive\r\n"
        "event: ping\r\n"
        'data: {"type":"ping"}\r\n\r\n'
        "event: message_delta\n"
        'data: {"text":"héllo 🚀"}\n\n'
    ).encode()
    whole = _parse_sse_events([raw])
    byte_by_byte = _parse_sse_events([bytes([b]) for b in raw])
    assert whole == byte_by_byte
    assert len(whole) == 2
    assert json.loads(whole[1][1])["text"] == "héllo 🚀"

    try:
        _parse_sse_events([b'event: message_start\ndata: {"type":"message_start"}'])
    except ValueError as exc:
        assert "truncated" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected truncated SSE ValueError")
