"""Offline replay comparison for OpenAI Realtime vs Gemini Live (CU-19).

SIMULATION ONLY: uses recorded-shape fixtures and scripted timings.
Prints real delay, real accuracy, and real cost as missing until a live run.
Makes zero network calls, uses zero API keys, and never touches the microphone.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .pricing import (
    GEMINI_LIVE_SOURCE,
    OPENAI_REALTIME_TRANSCRIBE_SOURCE,
    SPEECH_PRICING_DATE,
    speech_worst_case_reservation_micro_usd,
)

DISCLAIMER = (
    "SIMULATION ONLY — NOT A LIVE MEASUREMENT. "
    "Scripted timings are synthetic, and the same for both providers; real delay, accuracy, and cost are missing until a live run."
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "cloud_speech"
CORPUS_PATH = FIXTURE_DIR / "replay_corpus.json"


def provider_messages(provider: str, steps: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
    """The wire message for each corpus step, or None where the provider sends nothing."""
    if provider not in ("openai", "gemini"):
        raise ValueError(f"unknown provider: {provider}")
    heard: dict[str, str] = {}
    finished: set[str] = set()
    out: list[dict[str, Any] | None] = []
    for step in steps:
        kind = step["kind"] if step["op"] == "event" else ""
        item = step.get("item_id", "item")
        text = step.get("text", "")
        message: dict[str, Any] | None = None
        if kind == "session_ready":
            message = {"type": "session.updated"} if provider == "openai" else {"setupComplete": {}}
        elif kind == "partial" and provider == "openai":
            # OpenAI sends only the new words; the corpus holds the text so far.
            message = {
                "type": "conversation.item.input_audio_transcription.delta",
                "item_id": item,
                "delta": text.removeprefix(heard.get(item, "")),
            }
            heard[item] = text
        elif kind == "partial":
            message = {"serverContent": {"interimInputTranscription": {"text": text}}}
        elif kind == "final" and provider == "openai":
            message = {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": item,
                "transcript": text,
            }
        elif kind == "final" and item not in finished:
            # Gemini sends no item ids: a second copy would mean the words were said twice.
            message = {"serverContent": {"inputTranscription": {"text": text}}}
        if kind == "final":
            finished.add(item)
        out.append(message)
    return out


class _ReferenceMapper:
    """Python stand-in for the Swift parsers. test_replay_corpus_through_the_real_path
    runs the same corpus through the app's own code."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.stopped = False
        self.session_ready = False
        self.accepted_finals: set[str] = set()
        self.accepted_texts: list[str] = []
        self.partial_texts: list[str] = []
        self.dropped_outputs = 0
        self.tool_call_terminated = False
        self.gemini_item_seq = 0
        self.gemini_active_item = ""
        self.openai_last_item = ""

    def start(self) -> None:
        self.stopped = False
        self.session_ready = False
        self.accepted_finals.clear()
        self.gemini_active_item = ""
        self.openai_last_item = ""

    def stop(self) -> None:
        self.stopped = True
        self.session_ready = False
        self.gemini_active_item = ""

    def consume_wire(self, message: dict[str, Any], step_item_id: str = "") -> None:
        if self.stopped or not message:
            return
        if self.provider == "openai":
            mtype = message.get("type", "")
            if mtype == "session.updated":
                self.session_ready = True
            elif mtype == "conversation.item.input_audio_transcription.delta":
                item_id = message.get("item_id", "")
                if item_id in self.accepted_finals:
                    return
                self.partial_texts.append(message.get("delta", ""))
            elif mtype == "conversation.item.input_audio_transcription.completed":
                item_id = message.get("item_id", "")
                if item_id in self.accepted_finals:
                    return
                self.accepted_finals.add(item_id)
                self.accepted_texts.append(message.get("transcript", "").strip())
            elif mtype.startswith("response.function_call_arguments."):
                self.tool_call_terminated = True
                self.stop()
            elif mtype.startswith("response."):
                self.dropped_outputs += 1
        else:
            if "toolCall" in message or "toolCallCancellation" in message:
                self.tool_call_terminated = True
                self.stop()
                return
            if "setupComplete" in message:
                self.session_ready = True
            content = message.get("serverContent")
            if isinstance(content, dict):
                if "modelTurn" in content:
                    self.dropped_outputs += 1
                if "outputTranscription" in content:
                    self.dropped_outputs += 1
                interim = content.get("interimInputTranscription")
                if isinstance(interim, dict) and interim.get("text"):
                    key = step_item_id or self.gemini_active_item
                    if key in self.accepted_finals:
                        return
                    self.gemini_active_item = key
                    self.partial_texts.append(interim["text"])
                inp = content.get("inputTranscription")
                if isinstance(inp, dict) and inp.get("text"):
                    key = step_item_id or self.gemini_active_item or f"g-{self.gemini_item_seq}"
                    self.gemini_item_seq += 1
                    if key in self.accepted_finals:
                        return
                    self.accepted_finals.add(key)
                    self.gemini_active_item = ""
                    self.accepted_texts.append(inp["text"].strip())


def replay_provider(provider: str, corpus: dict[str, Any] | None = None) -> dict[str, Any]:
    data = corpus if corpus is not None else json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    scenario_rows: list[dict[str, Any]] = []
    correction_errors = 0
    wrong_acceptances = 0
    simulated_delays_ms: list[int] = []

    for scenario in data["scenarios"]:
        mapper = _ReferenceMapper(provider)
        messages = provider_messages(provider, scenario["steps"])
        for step, wire in zip(scenario["steps"], messages, strict=True):
            op = step["op"]
            if op == "start":
                mapper.start()
            elif op == "stop" or op == "loss" or op == "silence_timeout":
                mapper.stop()
            elif op == "level":
                # Overlapping loud sound without words never starts a task.
                continue
            elif wire is not None:
                mapper.consume_wire(wire, step_item_id=step.get("item_id", ""))
        expected = scenario["expected_accepted"]
        actual = mapper.accepted_texts[-1] if mapper.accepted_texts else None
        extra_accepts = max(0, len(mapper.accepted_texts) - (1 if expected is not None else 0))
        if expected is None and mapper.accepted_texts:
            wrong_acceptances += len(mapper.accepted_texts)
        elif expected is not None:
            wrong_acceptances += extra_accepts
            if actual != expected:
                correction_errors += 1
        speech_end = scenario.get("speech_end_ms")
        final_rx = scenario.get("final_received_ms")
        sim_delay = (
            int(final_rx - speech_end) if speech_end is not None and final_rx is not None else None
        )
        if sim_delay is not None:
            simulated_delays_ms.append(sim_delay)
        scenario_rows.append(
            {
                "id": scenario["id"],
                "expected_accepted": expected,
                "actual_accepted": actual,
                "accepted_count": len(mapper.accepted_texts),
                "simulated_endpoint_delay_ms": sim_delay,
                "dropped_outputs": mapper.dropped_outputs,
                "tool_call_terminated": mapper.tool_call_terminated,
            }
        )

    return {
        "provider": provider,
        "source_url": (
            OPENAI_REALTIME_TRANSCRIBE_SOURCE if provider == "openai" else GEMINI_LIVE_SOURCE
        ),
        "pricing_date": SPEECH_PRICING_DATE,
        "reservation_1min_micro_usd": speech_worst_case_reservation_micro_usd(
            provider, duration_seconds=60
        ),
        "simulated_median_endpoint_delay_ms": (
            sorted(simulated_delays_ms)[len(simulated_delays_ms) // 2]
            if simulated_delays_ms
            else None
        ),
        "correction_errors": correction_errors,
        "wrong_acceptances": wrong_acceptances,
        "real_delay_ms": None,
        "real_accuracy": None,
        "real_cost_micro_usd": None,
        "missing_live_fields": ["real_delay_ms", "real_accuracy", "real_cost_micro_usd"],
        "scenarios": scenario_rows,
    }


def compare(corpus: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": "SIMULATION_ONLY",
        "is_live_measurement": False,
        "disclaimer": DISCLAIMER,
        "pricing_date": SPEECH_PRICING_DATE,
        "providers": {
            "openai": replay_provider("openai", corpus),
            "gemini": replay_provider("gemini", corpus),
        },
    }


def format_table(report: dict[str, Any]) -> str:
    lines = [
        DISCLAIMER,
        "",
        "Provider  | Sim Endpoint (ms) | Corr Err | Wrong Acc | 1m Resv (uUSD) | Real Delay | Real Acc | Real Cost",
        "----------+-------------------+----------+-----------+----------------+------------+----------+----------",
    ]
    for name in ("openai", "gemini"):
        row = report["providers"][name]
        sim = (
            str(row["simulated_median_endpoint_delay_ms"])
            if row["simulated_median_endpoint_delay_ms"] is not None
            else "missing"
        )
        lines.append(
            f"{name:<9} | {sim:>17} | {row['correction_errors']:>8} | "
            f"{row['wrong_acceptances']:>9} | {row['reservation_1min_micro_usd']:>14} | "
            f"{'missing':>10} | {'missing':>8} | {'missing':>9}"
        )
    lines.extend(["", DISCLAIMER])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = compare()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
