"""Offline side-by-side comparison of warm CLI vs streamed direct API adapters.

Replays the same redacted cases from ``bench/manifests/interactive.json``
through fake ``stream-json`` (CLI) and fake SSE byte streams (direct API).
No network calls, no credentials, and no live measurements are performed here.

Fake timings only prove that the measuring pipeline works — they are NOT a
speed result and must never be used to choose a default route.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .interactive import MANIFEST
from .pricing import PRICING_MODEL, compute_cost_micro_usd

DISCLAIMER = (
    "NOT A SPEED RESULT: fake timings and token counts only prove that measuring works. "
    "No live provider or Mac app was called. Metered API charges and subscription "
    "estimates are reported separately and never added together."
)

SCENARIOS = ("cold", "warm", "cache_miss", "cancel", "refusal", "rate_limited")


@dataclass(frozen=True)
class RouteMeasurement:
    case_id: str
    scenario: str
    prompt_sha256: str
    route: str
    cost_basis: str
    outcome: str
    request_start_ms: float | None
    first_byte_ms: float | None
    first_valid_tool_ms: float | None
    first_dispatch_ms: float | None
    first_verified_result_ms: float | None
    connection_reused: bool | None
    usage_known: bool
    fresh_input_tokens: int | None
    cache_write_5m_tokens: int | None
    cache_read_tokens: int | None
    output_tokens: int | None
    cost_micro_usd: int | None
    missing_fields: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "scenario": self.scenario,
            "prompt_sha256": self.prompt_sha256,
            "route": self.route,
            "cost_basis": self.cost_basis,
            "outcome": self.outcome,
            "request_start_ms": self.request_start_ms,
            "first_byte_ms": self.first_byte_ms,
            "first_valid_tool_ms": self.first_valid_tool_ms,
            "first_dispatch_ms": self.first_dispatch_ms,
            "first_verified_result_ms": self.first_verified_result_ms,
            "connection_reused": self.connection_reused,
            "usage_known": self.usage_known,
            "fresh_input_tokens": self.fresh_input_tokens,
            "cache_write_5m_tokens": self.cache_write_5m_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "output_tokens": self.output_tokens,
            "cost_micro_usd": self.cost_micro_usd,
            "missing_fields": list(self.missing_fields),
        }


def _missing(
    *,
    request_start_ms: float | None,
    first_byte_ms: float | None,
    first_valid_tool_ms: float | None,
    first_dispatch_ms: float | None,
    first_verified_result_ms: float | None,
    connection_reused: bool | None,
) -> tuple[str, ...]:
    missing: list[str] = []
    if request_start_ms is None:
        missing.append("request_start")
    if first_byte_ms is None:
        missing.append("first_byte")
    if first_valid_tool_ms is None:
        missing.append("first_valid_tool")
    if first_dispatch_ms is None:
        missing.append("first_dispatch")
    if first_verified_result_ms is None:
        missing.append("first_verified_result")
    if connection_reused is None:
        missing.append("connection_reused")
    return tuple(missing)


def _prompt_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _sse_frame(event: str, payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n".encode()


def _parse_sse_events(chunks: list[bytes]) -> list[tuple[str | None, str]]:
    """Minimal strict SSE parser matching AnthropicSSEParser framing rules."""
    buf = b""
    events: list[tuple[str | None, str]] = []
    event_name: str | None = None
    data_parts: list[bytes] = []
    pending_cr = False

    def flush_line(raw: bytes) -> None:
        nonlocal event_name
        if not raw:
            if data_parts:
                events.append((event_name, b"\n".join(data_parts).decode("utf-8")))
                data_parts.clear()
            event_name = None
            return
        if raw.startswith(b":"):
            return
        if b":" in raw:
            field_b, val_b = raw.split(b":", 1)
            if val_b.startswith(b" "):
                val_b = val_b[1:]
        else:
            field_b, val_b = raw, b""
        field = field_b.decode("utf-8")
        if field == "event":
            event_name = val_b.decode("utf-8")
        elif field == "data":
            data_parts.append(val_b)

    for chunk in chunks:
        for b in chunk:
            if pending_cr:
                pending_cr = False
                if b == 0x0A:
                    continue
            if b == 0x0D:
                pending_cr = True
                flush_line(buf)
                buf = b""
            elif b == 0x0A:
                flush_line(buf)
                buf = b""
            else:
                buf += bytes([b])
    if buf or data_parts or event_name is not None:
        raise ValueError("truncated SSE stream")
    return events


def _fake_usage(scenario: str) -> tuple[int, int, int, int]:
    if scenario == "cold":
        return (120, 900, 0, 80)
    if scenario == "warm":
        return (120, 0, 900, 80)
    if scenario == "cache_miss":
        return (1020, 0, 0, 80)
    return (120, 0, 900, 20)


def _fake_direct_sse(scenario: str) -> tuple[list[bytes], bool]:
    fresh, write, read, output = _fake_usage(scenario)
    reused = scenario != "cold"
    if scenario == "rate_limited":
        return ([], reused)
    frames: list[bytes] = [
        _sse_frame("ping", {"type": "ping"}),
        _sse_frame(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_fake_01",
                    "model": PRICING_MODEL,
                    "usage": {
                        "input_tokens": fresh,
                        "cache_creation_input_tokens": write,
                        "cache_read_input_tokens": read,
                        "output_tokens": 0,
                    },
                },
            },
        ),
    ]
    if scenario == "cancel":
        # Deliberately omit message_stop to model a mid-stream cancel.
        return (frames, reused)
    if scenario == "refusal":
        frames.append(
            _sse_frame(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "refusal"},
                    "usage": {"output_tokens": output},
                },
            )
        )
        frames.append(_sse_frame("message_stop", {"type": "message_stop"}))
        return (frames, reused)
    tool_input = json.dumps({"status": "done", "message": "Completed."}, sort_keys=True)
    frames.extend(
        [
            _sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_fake_01",
                        "name": "final_response",
                        "input": {},
                    },
                },
            ),
            _sse_frame(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": tool_input},
                },
            ),
            _sse_frame("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_frame(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": output},
                },
            ),
            _sse_frame("message_stop", {"type": "message_stop"}),
        ]
    )
    return (frames, reused)


def _fake_cli_events(scenario: str) -> list[dict[str, Any]]:
    fresh, write, read, output = _fake_usage(scenario)
    if scenario == "rate_limited":
        return [{"type": "result", "subtype": "error_rate_limit", "is_error": True}]
    if scenario == "cancel":
        return [{"type": "stream_event", "event": {"type": "ping"}}]
    if scenario == "refusal":
        return [
            {
                "type": "result",
                "subtype": "error_refusal",
                "is_error": True,
                "usage": {
                    "input_tokens": fresh,
                    "cache_creation_input_tokens": write,
                    "cache_read_input_tokens": read,
                    "output_tokens": output,
                },
            }
        ]
    return [
        {"type": "system", "model": PRICING_MODEL},
        {
            "type": "assistant",
            "message": {
                "model": PRICING_MODEL,
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_cli_01",
                        "name": "mcp__cua__click",
                        "input": {},
                    }
                ],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "usage": {
                "input_tokens": fresh,
                "cache_creation_input_tokens": write,
                "cache_read_input_tokens": read,
                "output_tokens": output,
            },
        },
    ]


def replay_direct(case: dict[str, Any], scenario: str) -> RouteMeasurement:
    frames, reused = _fake_direct_sse(scenario)
    digest = _prompt_digest(case["prompt"])
    if scenario == "rate_limited":
        return RouteMeasurement(
            case_id=case["id"],
            scenario=scenario,
            prompt_sha256=digest,
            route="direct_anthropic",
            cost_basis="metered_api",
            outcome="rate_limited",
            request_start_ms=0.0,
            first_byte_ms=None,
            first_valid_tool_ms=None,
            first_dispatch_ms=None,
            first_verified_result_ms=None,
            connection_reused=reused,
            usage_known=False,
            fresh_input_tokens=None,
            cache_write_5m_tokens=None,
            cache_read_tokens=None,
            output_tokens=None,
            cost_micro_usd=None,
            missing_fields=_missing(
                request_start_ms=0.0,
                first_byte_ms=None,
                first_valid_tool_ms=None,
                first_dispatch_ms=None,
                first_verified_result_ms=None,
                connection_reused=reused,
            ),
        )
    raw = b"".join(frames)
    # Split in small arbitrary chunks to verify incremental framing.
    chunks = [raw[i : i + 17] for i in range(0, len(raw), 17)]
    events = _parse_sse_events(chunks)
    saw_stop = False
    stop_reason: str | None = None
    saw_tool = False
    fresh = write = read = output = 0
    for name, data in events:
        if name == "ping":
            continue
        obj = json.loads(data)
        etype = obj.get("type", name)
        if etype == "message_start":
            u = obj["message"]["usage"]
            fresh = u["input_tokens"]
            write = u.get("cache_creation_input_tokens", 0)
            read = u.get("cache_read_input_tokens", 0)
            output = u.get("output_tokens", 0)
        elif etype == "content_block_start" and obj["content_block"]["type"] == "tool_use":
            saw_tool = True
        elif etype == "message_delta":
            stop_reason = obj.get("delta", {}).get("stop_reason")
            u = obj.get("usage", {})
            if "output_tokens" in u:
                output = u["output_tokens"]
        elif etype == "message_stop":
            saw_stop = True
    if not saw_stop:
        outcome = "cancelled"
        usage_known = False
        cost = None
    elif stop_reason == "refusal":
        outcome = "refusal"
        usage_known = True
        cost = compute_cost_micro_usd(
            {"fresh": fresh, "cache_write_5m": write, "cache_read": read, "output": output}
        )
    else:
        outcome = "verified"
        usage_known = True
        cost = compute_cost_micro_usd(
            {"fresh": fresh, "cache_write_5m": write, "cache_read": read, "output": output}
        )
    first_byte = 5.0
    first_valid_tool = 15.0 if (saw_stop and saw_tool) else None
    first_dispatch = 18.0 if (saw_stop and saw_tool) else None
    first_verified = 25.0 if (saw_stop and saw_tool) else None
    return RouteMeasurement(
        case_id=case["id"],
        scenario=scenario,
        prompt_sha256=digest,
        route="direct_anthropic",
        cost_basis="metered_api",
        outcome=outcome,
        request_start_ms=0.0,
        first_byte_ms=first_byte,
        first_valid_tool_ms=first_valid_tool,
        first_dispatch_ms=first_dispatch,
        first_verified_result_ms=first_verified,
        connection_reused=reused,
        usage_known=usage_known,
        fresh_input_tokens=fresh if usage_known else None,
        cache_write_5m_tokens=write if usage_known else None,
        cache_read_tokens=read if usage_known else None,
        output_tokens=output if usage_known else None,
        cost_micro_usd=cost,
        missing_fields=_missing(
            request_start_ms=0.0,
            first_byte_ms=first_byte,
            first_valid_tool_ms=first_valid_tool,
            first_dispatch_ms=first_dispatch,
            first_verified_result_ms=first_verified,
            connection_reused=reused,
        ),
    )


def replay_cli(case: dict[str, Any], scenario: str) -> RouteMeasurement:
    events = _fake_cli_events(scenario)
    digest = _prompt_digest(case["prompt"])
    first_tool: float | None = None
    first_dispatch: float | None = None
    usage_raw: dict[str, Any] | None = None
    outcome = "cancelled"
    for ev in events:
        etype = ev.get("type")
        if etype == "assistant":
            blocks = ev.get("message", {}).get("content", [])
            if first_tool is None and any(b.get("type") == "tool_use" for b in blocks):
                first_tool = 16.0
                first_dispatch = 19.0
        elif etype == "result":
            usage_raw = ev.get("usage")
            if ev.get("is_error"):
                outcome = "rate_limited" if scenario == "rate_limited" else "refusal"
            else:
                outcome = "success"
    usage_known = (
        isinstance(usage_raw, dict) and "input_tokens" in usage_raw and "output_tokens" in usage_raw
    )
    fresh = int(usage_raw["input_tokens"]) if usage_known and usage_raw else None
    write = (
        int(usage_raw.get("cache_creation_input_tokens", 0)) if usage_known and usage_raw else None
    )
    read = int(usage_raw.get("cache_read_input_tokens", 0)) if usage_known and usage_raw else None
    output = int(usage_raw["output_tokens"]) if usage_known and usage_raw else None
    cost = (
        compute_cost_micro_usd(
            {"fresh": fresh, "cache_write_5m": write, "cache_read": read, "output": output}
        )
        if usage_known
        else None
    )
    # CLI honestly reports first_byte, first_verified_result and connection_reused as missing.
    return RouteMeasurement(
        case_id=case["id"],
        scenario=scenario,
        prompt_sha256=digest,
        route="cli",
        cost_basis="subscription_estimate",
        outcome=outcome,
        request_start_ms=0.0,
        first_byte_ms=None,
        first_valid_tool_ms=first_tool,
        first_dispatch_ms=first_dispatch,
        first_verified_result_ms=None,
        connection_reused=None,
        usage_known=usage_known,
        fresh_input_tokens=fresh,
        cache_write_5m_tokens=write,
        cache_read_tokens=read,
        output_tokens=output,
        cost_micro_usd=cost,
        missing_fields=_missing(
            request_start_ms=0.0,
            first_byte_ms=None,
            first_valid_tool_ms=first_tool,
            first_dispatch_ms=first_dispatch,
            first_verified_result_ms=None,
            connection_reused=None,
        ),
    )


def compare(scenarios: tuple[str, ...] = SCENARIOS) -> dict[str, Any]:
    cases = [c for c in MANIFEST["cases"] if c["id"] != "exact_open"]
    rows: list[dict[str, Any]] = []
    metered_known_micro = 0
    metered_unknown_count = 0
    sub_est_micro = 0
    sub_unknown_count = 0
    for case in cases:
        for scenario in scenarios:
            cli = replay_cli(case, scenario)
            direct = replay_direct(case, scenario)
            if direct.usage_known and direct.cost_micro_usd is not None:
                metered_known_micro += direct.cost_micro_usd
            else:
                metered_unknown_count += 1
            if cli.usage_known and cli.cost_micro_usd is not None:
                sub_est_micro += cli.cost_micro_usd
            else:
                sub_unknown_count += 1
            rows.append(
                {
                    "case_id": case["id"],
                    "scenario": scenario,
                    "cli": cli.to_dict(),
                    "direct": direct.to_dict(),
                }
            )
    return {
        "status": "SIMULATION_ONLY",
        "is_speed_result": False,
        "disclaimer": DISCLAIMER,
        "model": PRICING_MODEL,
        "cost_totals": {
            "metered_api": {
                "cost_basis": "metered_api",
                "known_cost_micro_usd": metered_known_micro,
                "unknown_requests": metered_unknown_count,
            },
            "subscription_estimate": {
                "cost_basis": "subscription_estimate",
                "estimated_cost_micro_usd": sub_est_micro,
                "unknown_requests": sub_unknown_count,
            },
        },
        "rows": rows,
    }


def _fmt(value: Any) -> str:
    return "missing" if value is None else str(value)


def _fmt_cost(value: Any) -> str:
    return "missing" if value is None else f"{value}u"


def format_table(report: dict[str, Any]) -> str:
    lines = [
        report["disclaimer"],
        "",
        "Case        | Scenario     | CLI (sub_est) tool/byte/ver/reused/cache(R/W)/cost  | Direct (metered_api) tool/byte/ver/reused/cache(R/W)/cost",
        "-" * 128,
    ]
    for row in report["rows"]:
        c = row["cli"]
        d = row["direct"]
        cli_col = (
            f"{_fmt(c['first_valid_tool_ms'])}/{_fmt(c['first_byte_ms'])}/{_fmt(c['first_verified_result_ms'])}"
            f"/{_fmt(c['connection_reused'])}/{_fmt(c['cache_read_tokens'])},{_fmt(c['cache_write_5m_tokens'])}"
            f"/{_fmt_cost(c['cost_micro_usd'])} ({c['outcome']})"
        )
        dir_col = (
            f"{_fmt(d['first_valid_tool_ms'])}/{_fmt(d['first_byte_ms'])}/{_fmt(d['first_verified_result_ms'])}"
            f"/{_fmt(d['connection_reused'])}/{_fmt(d['cache_read_tokens'])},{_fmt(d['cache_write_5m_tokens'])}"
            f"/{_fmt_cost(d['cost_micro_usd'])} ({d['outcome']})"
        )
        lines.append(f"{row['case_id']:<11} | {row['scenario']:<12} | {cli_col:<51} | {dir_col}")
    totals = report["cost_totals"]
    lines.extend(
        [
            "-" * 128,
            f"Metered API total (separate): {totals['metered_api']['known_cost_micro_usd']} micro-USD known, "
            f"{totals['metered_api']['unknown_requests']} unknown",
            f"Subscription estimate total (separate): {totals['subscription_estimate']['estimated_cost_micro_usd']} micro-USD known, "
            f"{totals['subscription_estimate']['unknown_requests']} unknown",
            report["disclaimer"],
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()
    report = compare()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
