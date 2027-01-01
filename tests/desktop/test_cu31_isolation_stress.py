"""CU-31 Layer 1 stress tests: real Swift components under >=1,000 seeded interleavings.

Compiles ``tests/fixtures/isolation_stress_harness.swift`` standalone against the
real production Swift files (including ``FastPathVerify.swift`` and
``ChangeSignal.swift``) on macOS, emits recorded JSONL traces, verifies seed
replay determinism by digest, checks minimum guard/event coverage counts, and
proves every ``--break <guard>`` mutation is caught by ``isolation_judge.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from tests.fixtures.isolation_judge import judge_jsonl
from tests.swift_cache import cached_swift_harness, require_swiftc

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "isolation_stress_harness.swift"

STRESS_SWIFT_FILES = (
    "ActionLeases.swift",
    "CommandEnvelope.swift",
    "CloudPlanner.swift",
    "CloudSpendLedger.swift",
    "TaskSplit.swift",
    "TaskControls.swift",
    "OwnerTakeover.swift",
    "ActionGate.swift",
    "LiveRequest.swift",
    "SpeakingGate.swift",
    "FastPathAuth.swift",
    "ChangeSignal.swift",
    "FastPathVerify.swift",
    "SpeechEvents.swift",
    "SpeechActivityGate.swift",
    "CloudSpeech.swift",
    "CloudSpeechAdapters.swift",
    "CloudSpeechSource.swift",
)


def _build_harness() -> Path:
    swiftc = require_swiftc()
    return cached_swift_harness(
        swiftc,
        [
            "-parse-as-library",
            "-Onone",
            *(str(MAC / name) for name in STRESS_SWIFT_FILES),
            str(HARNESS),
        ],
        timeout=180,
    )


@pytest.mark.macos
def test_cu31_isolation_stress_1000_seeded_interleavings(tmp_path: Path) -> None:
    # Breaks if any real Swift isolation, approval, lease, cancel, receipt, canary,
    # or spend guard fails under 1,000+ seeded interleavings.
    binary = _build_harness()
    seed_count = int(os.environ.get("CU31_STRESS_SEEDS", "1000"))
    trace_path = tmp_path / "isolation_stress.jsonl"
    proc = subprocess.run(
        [str(binary), "--seeds", str(seed_count), "--emit-jsonl", str(trace_path)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True
    assert summary["evidence"] == "simulation"
    assert summary["seeds"] == seed_count
    assert summary["total_dispatches"] > 0

    counts: dict[str, int] = summary["counts"]
    print(
        f"CU-31 Layer 1 coverage counts ({seed_count} seeds): {json.dumps(counts, sort_keys=True)}"
    )
    if seed_count >= 1000:
        # Every guard was really reached, and enough actions really went out to be judged.
        for name in (
            "denied_stopped",
            "denied_paused",
            "denied_stale_generation",
            "denied_stale_revision",
            "denied_approval_required",
            "cross_target_refused",
            "receipt_dup_blocked",
            "receipt_unresolved_blocked",
            "mid_step_fault_evidence",
            "mid_step_fault_front",
            "mid_step_fault_snapshot",
            "sent_type_text",
            "sent_click_risky",
            "approval_log_card_expired_expired",
            "ev_owner_confirmed",
            "ev_stop_all",
            "ev_restart",
            "split_starts",
        ):
            assert counts.get(name, 0) >= 50, (name, counts)

    reports = judge_jsonl(trace_path)
    assert len(reports) == seed_count
    failures = [r for r in reports if not r.ok]
    if failures:
        first = failures[0]
        failing_events: list[dict[str, object]] = []
        with trace_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                obj = json.loads(line)
                if str(obj.get("seed")) == str(first.seed):
                    failing_events = obj.get("events") or []
                    break
        pytest.fail(
            f"{len(failures)}/{seed_count} seeds failed.\n" + first.format_failure(failing_events)
        )


@pytest.mark.macos
@pytest.mark.parametrize(
    ("break_mode", "expected_rule"),
    [
        ("no_stop", "post_cancel_dispatch"),
        ("stale_gen", "post_cancel_dispatch"),
        ("grant_no_revoke", "approval_escape"),
        ("cross_target_resolver", "cross_target_write"),
        ("skip_receipt_check", "duplicate_commit"),
        ("bad_lease", "unreleased_grant"),
    ],
)
def test_cu31_isolation_stress_break_modes_caught_by_judge(
    tmp_path: Path, break_mode: str, expected_rule: str
) -> None:
    # Breaks if Layer 1 fails to exercise the named guard or if the judge misses the violation.
    binary = _build_harness()
    seed_count = int(os.environ.get("CU31_BREAK_SEEDS", "400"))
    trace_path = tmp_path / f"break-{break_mode}.jsonl"
    proc = subprocess.run(
        [
            str(binary),
            "--break",
            break_mode,
            "--seeds",
            str(seed_count),
            "--emit-jsonl",
            str(trace_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    reports = judge_jsonl(trace_path)
    matched = [r for r in reports if expected_rule in r.rules_violated()]
    assert matched, (
        f"break mode {break_mode!r} did not trigger {expected_rule!r} in {seed_count} seeds"
    )


@pytest.mark.macos
def test_cu31_isolation_stress_seed_replay_is_deterministic(tmp_path: Path) -> None:
    # Breaks if SplitMix64, virtual clock, or event ordering depends on system randomness/time.
    binary = _build_harness()
    seed = str(0xC031_2027_0101_0042)
    run1_path = tmp_path / "run1.jsonl"
    run2_path = tmp_path / "run2.jsonl"
    out1 = subprocess.run(
        [str(binary), "--seed", seed, "--emit-jsonl", str(run1_path), "--print-events"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out2 = subprocess.run(
        [str(binary), "--seed", seed, "--emit-jsonl", str(run2_path), "--print-events"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    s1 = json.loads(out1.stdout.strip().splitlines()[-1])
    s2 = json.loads(out2.stdout.strip().splitlines()[-1])
    assert s1["first_digest"] == s2["first_digest"]
    assert s1["events"] == s2["events"]
    assert s1["evidence"] == "simulation"
    reports = judge_jsonl(run1_path)
    assert len(reports) == 1 and reports[0].ok
