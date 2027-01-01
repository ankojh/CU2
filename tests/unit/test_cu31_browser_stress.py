"""CU-31 seeded fake-worker stress tests for browser_child.py and browser_pair.py.

Exercises stop, pause, resume, EOF/kill, slow steps, duplicate jobs, hostile
text/control characters, and canary isolation across many deterministic seeds
without launching Chromium.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
from collections.abc import Sequence
from typing import Any

import pytest

from deskagent.contracts.types import Check, CheckOp, Scope, Verdict, VerdictState, new_uuid4
from deskagent.drivers.browser import (
    BrowserReader,
    OperationDefinition,
    ReaderDefinition,
    RequestPolicy,
    SiteProfile,
    TargetDefinition,
)
from deskagent.operator.browser_child import (
    BrowserChildFact,
    BrowserChildProfile,
    BrowserChildRegistry,
    BrowserFactSpec,
    BrowserJob,
    run_browser_child,
)
from deskagent.operator.browser_pair import (
    BrowserPair,
    BrowserPairLimitError,
    BrowserSearchResult,
    BrowserSearchSpec,
)
from deskagent.safety import StopController, load_profile
from tests.fixtures.isolation_judge import judge_scenario


def _site_profile() -> SiteProfile:
    return SiteProfile(
        id="stress-shop",
        targets=(
            TargetDefinition(
                id="q",
                role="textbox",
                name="Search",
                control_type="input.text",
                actions=("fill",),
                operation="stress.search",
                fill_effect="draft",
            ),
        ),
        operations={
            "stress.search": OperationDefinition(
                id="stress.search",
                effect="read",
                known_effect=True,
                read_only=True,
            )
        },
        readers={"r": ReaderDefinition(id="r", fields=("offer",), subjects=("s",))},
        request_policy=RequestPolicy(allowed_requests={"GET": ("/",)}),
    )


def _registry(origin: str, *, hostile_value: str) -> BrowserChildRegistry:
    reg = BrowserChildRegistry()

    def extract(
        readers: Any,
        result: BrowserSearchResult,
        wanted: Sequence[BrowserFactSpec],
        orig: str,
    ) -> list[BrowserChildFact]:
        del readers, result, orig
        return [
            BrowserChildFact(
                name=spec.name,
                type=spec.type,
                value=hostile_value,
                source="stress_reader",
                check_id="chk-1",
                evidence_ref="ev:1",
                observed_ns=123,
            )
            for spec in wanted
        ]

    reg.register(
        origin,
        BrowserChildProfile(
            profile_id="stress-shop",
            site_profile=_site_profile(),
            policy_profile=load_profile(),
            checks=(
                Check(
                    reader="r",
                    subject="s",
                    field="offer",
                    op=CheckOp.EXISTS,
                    expected_slot=None,
                ),
            ),
            readers_factory=dict,
            extract_facts=extract,
        ),
    )
    return reg


class _SeededFakeWorker:
    def __init__(
        self,
        *,
        job: BrowserJob,
        parent: StopController,
        wait_for: str | None,
        outcome: str,
    ) -> None:
        self.job = job
        self.parent = parent
        self.wait_for = wait_for
        self.outcome = outcome
        self.readers: dict[str, BrowserReader] = {}
        self.profile_clean = True
        self.closed = False
        self.paused = False
        self.run_calls = 0
        self.resumed = False

    def pause(self) -> bool:
        if self.paused or self.closed or self.parent.stopped:
            return False
        self.paused = True
        return True

    def resume(self) -> bool:
        if not self.paused or self.closed or self.parent.stopped:
            return False
        self.paused = False
        self.resumed = True
        return True

    async def run(self) -> BrowserSearchResult:
        self.run_calls += 1
        # Hold the step until the command arrived, so the result never depends on thread timing.
        deadline = asyncio.get_running_loop().time() + 2.0
        while (self.wait_for == "stop" and not self.parent.stopped) or (
            self.wait_for == "resume" and not self.resumed
        ):
            assert asyncio.get_running_loop().time() < deadline, self.wait_for
            await asyncio.sleep(0.001)
        if self.parent.stopped:
            self.closed = True
            return BrowserSearchResult(
                worker=f"browser-{self.job.goal_id}",
                status="CANCELLED",
                error_code="cancelled",
                tab_id="tab-1",
                run_id=new_uuid4(),
                query=self.job.query,
                verdicts=(),
                receipt_ids=(),
                profile_clean=True,
            )
        if self.outcome == "failed":
            self.closed = True
            return BrowserSearchResult(
                worker=f"browser-{self.job.goal_id}",
                status="FAILED",
                error_code="timeout",
                tab_id="tab-1",
                run_id=new_uuid4(),
                query=self.job.query,
                verdicts=(),
                receipt_ids=(),
                profile_clean=True,
            )
        verdict = Verdict(
            state=VerdictState.PASS,
            check_id="chk-1",
            evidence_ref="ev:1",
            observed_ns=123,
        )
        self.closed = True
        return BrowserSearchResult(
            worker=f"browser-{self.job.goal_id}",
            status="VERIFIED",
            error_code=None,
            tab_id="tab-1",
            run_id=new_uuid4(),
            query=self.job.query,
            verdicts=(verdict,),
            receipt_ids=("ev:1",),
            profile_clean=True,
        )

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_cu31_browser_child_60_seeded_interleavings() -> None:
    # Breaks if browser_child.py emits multiple finished events, leaks query/page
    # canaries, verifies after stop/malformed input, or accepts a second job.
    origin = "http://127.0.0.1:41235"
    rng = random.Random(31001)

    for seed in range(60):
        canary = f"PAGE_CANARY_{seed}_SECRET"
        mode = rng.choice(
            [
                "clean",
                "stop",
                "pause_resume",
                "duplicate_job",
                "bad_goal_id",
                "eof",
                "hostile_ctrl",
                "hostile_long",
                "failed_step",
            ]
        )
        hostile_value = (
            f"bad\x1bvalue {canary}"
            if mode == "hostile_ctrl"
            else ("x" * 300 if mode == "hostile_long" else "USD 29.00")
        )
        reg = _registry(origin, hostile_value=hostile_value)
        job = {
            "version": 1,
            "type": "job",
            "goal_id": "a",
            "origin": origin,
            "query": f"query-{canary}",
            "facts": [{"name": "total", "type": "short_text"}],
        }
        lines: list[dict[str, Any]] = [job]
        if mode == "stop":
            lines.append({"version": 1, "type": "command", "command": "stop", "goal_id": "a"})
        elif mode == "pause_resume":
            lines.append({"version": 1, "type": "command", "command": "pause", "goal_id": "a"})
            lines.append({"version": 1, "type": "command", "command": "resume", "goal_id": "a"})
        elif mode == "duplicate_job":
            lines.append(job)
        elif mode == "bad_goal_id":
            lines.append({"version": 1, "type": "command", "command": "pause", "goal_id": "b"})

        raw_in = "".join(json.dumps(x) + "\n" for x in lines).encode("utf-8")
        # Only "eof" closes the pipe early; otherwise a closed pipe would stop every run.
        r_fd, w_fd = os.pipe()
        os.write(w_fd, raw_in)
        if mode == "eof":
            os.close(w_fd)
        stdin = os.fdopen(r_fd, "rb")

        stdout = io.BytesIO()
        created: list[_SeededFakeWorker] = []

        def make_worker(
            j: BrowserJob,
            _p: BrowserChildProfile,
            parent: StopController,
            _wait_for: str | None = (
                "stop"
                if mode in {"stop", "duplicate_job", "bad_goal_id", "eof"}
                else ("resume" if mode == "pause_resume" else None)
            ),
            _out: str = "failed" if mode == "failed_step" else "verified",
            _created: list[_SeededFakeWorker] = created,
        ) -> Any:
            w = _SeededFakeWorker(job=j, parent=parent, wait_for=_wait_for, outcome=_out)
            _created.append(w)
            return w

        try:
            await asyncio.wait_for(
                run_browser_child(
                    stdin=stdin,
                    stdout=stdout,
                    registry=reg,
                    worker_factory=make_worker,
                ),
                timeout=5.0,
            )
        finally:
            if mode != "eof":
                os.close(w_fd)

        text = stdout.getvalue().decode("utf-8")
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        finished = [e for e in events if e.get("type") == "finished"]
        assert len(finished) == 1, f"seed={seed} mode={mode} events={events}"
        end = finished[0]

        # At most one worker is ever created and run once (never a second search).
        assert len(created) == 1
        assert created[0].run_calls == 1
        assert created[0].closed is True

        if mode in {"duplicate_job", "bad_goal_id", "hostile_ctrl", "hostile_long", "failed_step"}:
            assert end["status"] != "verified", f"seed={seed} mode={mode} end={end}"
            assert end["facts"] == []
        elif mode in {"stop", "eof"}:
            assert end["status"] == "cancelled", f"seed={seed} mode={mode} end={end}"
            assert end["facts"] == []
        else:
            assert end["status"] == "verified", f"seed={seed} mode={mode} end={end}"
            assert [f["value"] for f in end["facts"]] == ["USD 29.00"]

        # Canary check through the shared judge: query and page canaries never leak to stdout events.
        scenario = {
            "seed": seed,
            "digest": f"bchild-{seed}",
            "evidence": "simulation",
            "tasks": {
                "A": {
                    "target_ids": [origin],
                    "canaries": [canary],
                    "run_id": f"r-{seed}",
                    "run_cap_micro_usd": 0,
                }
            },
            "events": [],
            "dispatches": [],
            "artifacts": [{"channel": "log", "task": "A", "text": text}],
            "ended_grants": [],
            "ended_reservations": [],
        }
        report = judge_scenario(scenario)
        assert report.ok, f"mode={mode}\n" + report.format_failure()


@pytest.mark.asyncio
async def test_cu31_browser_pair_refuses_third_and_isolates_stop_and_pause() -> None:
    # Breaks if BrowserPair queues a third worker or lets one worker's stop/pause leak.
    pair = BrowserPair()
    scope_a = Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "a",
            "roots": [],
            "origins": ["http://127.0.0.1:41231"],
            "windows": [],
            "policy_rev": 1,
        }
    )
    scope_b = Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "b",
            "roots": [],
            "origins": ["http://127.0.0.1:41232"],
            "windows": [],
            "policy_rev": 1,
        }
    )
    scope_c = Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "c",
            "roots": [],
            "origins": ["http://127.0.0.1:41233"],
            "windows": [],
            "policy_rev": 1,
        }
    )
    check = Check(
        reader="r",
        subject="s",
        field="offer",
        op=CheckOp.EXISTS,
        expected_slot=None,
    )
    site = _site_profile()
    w_a = pair.add_worker(
        BrowserSearchSpec(label="a", scope=scope_a, query="q1", checks=(check,), site_profile=site)
    )
    w_b = pair.add_worker(
        BrowserSearchSpec(label="b", scope=scope_b, query="q2", checks=(check,), site_profile=site)
    )
    with pytest.raises(BrowserPairLimitError):
        pair.add_worker(
            BrowserSearchSpec(
                label="c", scope=scope_c, query="q3", checks=(check,), site_profile=site
            )
        )
    assert w_a.pause() is True
    assert w_a.paused is True
    assert w_b.paused is False
    w_a.stop()
    assert w_a.controller.stopped is True
    assert w_b.controller.stopped is False
    await pair.close()
    assert w_a.closed is True
    assert w_b.closed is True
