"""Unit tests for the CU-30 single-worker browser child protocol (no browser)."""

from __future__ import annotations

import io
import json
import os
from collections.abc import Sequence
from typing import Any

import pytest

from deskagent.contracts.types import Check, CheckOp, Verdict, VerdictState
from deskagent.drivers.browser import (
    BrowserReader,
    OperationDefinition,
    ReaderDefinition,
    RequestPolicy,
    SiteProfile,
    TargetDefinition,
)
from deskagent.operator.browser_child import (
    DEFAULT_BROWSER_CHILD_REGISTRY,
    MAX_LINE_BYTES,
    BrowserChildFact,
    BrowserChildProfile,
    BrowserChildProtocolError,
    BrowserChildRegistry,
    BrowserFactSpec,
    BrowserJob,
    normalize_origin,
    parse_command,
    parse_job,
    run_browser_child,
)
from deskagent.operator.browser_pair import BrowserSearchResult
from deskagent.safety import StopController, load_profile


def _valid_job(**overrides: Any) -> bytes:
    payload: dict[str, Any] = {
        "version": 1,
        "type": "job",
        "goal_id": "a",
        "origin": "http://127.0.0.1:41234",
        "query": "widget-pro",
        "facts": [{"name": "total", "type": "short_text"}],
    }
    payload.update(overrides)
    return (json.dumps(payload) + "\n").encode("utf-8")


def _dummy_site_profile() -> SiteProfile:
    return SiteProfile(
        id="dummy",
        targets=(
            TargetDefinition(
                id="q",
                role="textbox",
                name="Search",
                control_type="input.text",
                actions=("fill",),
                operation="dummy.search",
                fill_effect="draft",
            ),
        ),
        operations={
            "dummy.search": OperationDefinition(
                id="dummy.search",
                effect="read",
                known_effect=True,
                read_only=True,
            )
        },
        readers={
            "r": ReaderDefinition(id="r", fields=("offer",), subjects=("s",)),
        },
        request_policy=RequestPolicy(allowed_requests={"GET": ("/",)}),
    )


class _FakeWorker:
    def __init__(
        self,
        *,
        result: BrowserSearchResult,
        parent: StopController,
        on_start: Any = None,
    ) -> None:
        self.parent = parent
        self.readers: dict[str, BrowserReader] = {}
        self.profile_clean = True
        self.closed = False
        self._result = result
        self._on_start = on_start
        self.paused = False
        self.stopped_reasons: list[str] = []

    def pause(self) -> bool:
        if self.paused or self.closed:
            return False
        self.paused = True
        return True

    def resume(self) -> bool:
        if not self.paused or self.closed:
            return False
        self.paused = False
        return True

    async def run(self) -> BrowserSearchResult:
        if self._on_start is not None:
            self._on_start()
        if self.parent.stopped:
            self.closed = True
            return BrowserSearchResult(
                worker="browser-a",
                status="CANCELLED",
                error_code="cancelled",
                tab_id="tab-1",
                run_id="run-1",
                query="widget-pro",
                verdicts=(),
                receipt_ids=(),
                profile_clean=True,
            )
        self.closed = True
        return self._result

    async def close(self) -> None:
        self.closed = True


def _make_registry(
    origin: str,
    facts_to_return: Sequence[BrowserChildFact] = (),
) -> BrowserChildRegistry:
    reg = BrowserChildRegistry()
    reg.register(
        origin,
        BrowserChildProfile(
            profile_id="dummy",
            site_profile=_dummy_site_profile(),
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
            extract_facts=lambda _readers, _res, _wanted, _origin: list(facts_to_return),
        ),
    )
    return reg


def _parse_events(buf: io.BytesIO) -> list[dict[str, Any]]:
    lines = buf.getvalue().decode("utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_cu30_default_registry_is_empty() -> None:
    # Breaks if test fixture profiles are packaged into DEFAULT_BROWSER_CHILD_REGISTRY.
    assert DEFAULT_BROWSER_CHILD_REGISTRY.origins() == ()


def test_cu30_normalize_origin_strict() -> None:
    assert normalize_origin("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert normalize_origin("HTTPS://EXAMPLE.COM/") == "https://example.com"
    assert normalize_origin("http://127.0.0.1:8080/search?q=secret") is None
    assert normalize_origin("http://user:pass@127.0.0.1:8080") is None
    assert normalize_origin("file:///etc/passwd") is None
    assert normalize_origin("http://127.0.0.1:8080#frag") is None
    assert normalize_origin("http://127.0.0.1\n") is None


def test_cu30_parse_job_rejects_malformed_inputs() -> None:
    job = parse_job(_valid_job())
    assert job == BrowserJob(
        goal_id="a",
        origin="http://127.0.0.1:41234",
        query="widget-pro",
        facts=(BrowserFactSpec(name="total", type="short_text"),),
    )

    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(_valid_job(version=2))
    assert exc.value.code == "unknown_version"

    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(_valid_job(version=True))
    assert exc.value.code == "unknown_version"

    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(_valid_job(extra="nope"))
    assert exc.value.code == "unknown_key"

    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(_valid_job(origin="http://127.0.0.1:41234/page?q=1"))
    assert exc.value.code == "invalid_origin"

    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(_valid_job(goal_id="c"))
    assert exc.value.code == "invalid_field"

    # Duplicate key rejected by strict_json_loads.
    dup = b'{"version":1,"version":1,"type":"job","goal_id":"a","origin":"http://127.0.0.1:1","query":"x","facts":[]}\n'
    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(dup)
    assert exc.value.code == "invalid_json"

    # Too long line rejected.
    too_long = b"a" * (MAX_LINE_BYTES + 1) + b"\n"
    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(too_long)
    assert exc.value.code == "line_too_long"

    # NUL byte rejected.
    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_job(_valid_job(query="bad\x00query"))
    assert exc.value.code == "invalid_json"


def test_cu30_parse_command_strict() -> None:
    for cmd in ("pause", "resume", "stop"):
        line = (
            json.dumps({"version": 1, "type": "command", "command": cmd, "goal_id": "a"}) + "\n"
        ).encode()
        assert parse_command(line, expected_goal_id="a") == cmd

    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_command(_valid_job(), expected_goal_id="a")
    assert exc.value.code == "duplicate_job"

    wrong_goal = json.dumps(
        {"version": 1, "type": "command", "command": "stop", "goal_id": "b"}
    ).encode()
    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_command(wrong_goal, expected_goal_id="a")
    assert exc.value.code == "goal_id_mismatch"

    extra_key = json.dumps(
        {"version": 1, "type": "command", "command": "stop", "goal_id": "a", "force": True}
    ).encode()
    with pytest.raises(BrowserChildProtocolError) as exc:
        parse_command(extra_key, expected_goal_id="a")
    assert exc.value.code == "unknown_key"


async def test_cu30_unregistered_origin_refused_without_starting_worker() -> None:
    started = False

    def factory(_job: BrowserJob, _prof: BrowserChildProfile, parent: StopController) -> Any:
        nonlocal started
        started = True
        raise AssertionError("worker must not start for unregistered origin")

    stdin = io.BytesIO(_valid_job())
    stdout = io.BytesIO()
    rc = await run_browser_child(
        stdin=stdin,
        stdout=stdout,
        registry=DEFAULT_BROWSER_CHILD_REGISTRY,
        worker_factory=factory,
    )
    assert rc == 3
    assert started is False
    events = _parse_events(stdout)
    assert len(events) == 1
    assert events[0]["type"] == "finished"
    assert events[0]["status"] == "failed"
    assert events[0]["error_code"] == "unregistered_origin"
    assert events[0]["facts"] == []


async def test_cu30_verified_facts_emitted_only_with_passing_verdict() -> None:
    origin = "http://127.0.0.1:41234"
    good_fact = BrowserChildFact(
        name="total",
        type="short_text",
        value="USD 29.00",
        source="catalog:shop-a",
        check_id="catalog_reader.offer",
        evidence_ref="catalog:shop-a:1:r1",
        observed_ns=123456,
    )
    reg = _make_registry(origin, facts_to_return=[good_fact])
    verdict = Verdict(
        state=VerdictState.PASS,
        check_id="catalog_reader.offer",
        evidence_ref="catalog:shop-a:1:r1",
        observed_ns=123456,
    )
    result = BrowserSearchResult(
        worker="browser-a",
        status="VERIFIED",
        error_code=None,
        tab_id="tab-1",
        run_id="run-1",
        query="widget-pro",
        verdicts=(verdict,),
        receipt_ids=("catalog:shop-a:1:r1",),
        profile_clean=True,
    )

    r_fd, w_fd = os.pipe()
    stdin_reader = os.fdopen(r_fd, "rb")
    stdin_writer = os.fdopen(w_fd, "wb")
    stdin_writer.write(_valid_job(origin=origin))
    stdin_writer.flush()
    stdout = io.BytesIO()
    try:
        rc = await run_browser_child(
            stdin=stdin_reader,
            stdout=stdout,
            registry=reg,
            worker_factory=lambda _j, _p, parent: _FakeWorker(result=result, parent=parent),  # type: ignore[arg-type, return-value]
        )
    finally:
        stdin_writer.close()
        stdin_reader.close()
    assert rc == 0
    events = _parse_events(stdout)
    assert events[0]["type"] == "started"
    assert events[-1]["type"] == "finished"
    assert events[-1]["status"] == "verified"
    assert events[-1]["error_code"] is None
    assert events[-1]["facts"] == [good_fact.to_wire()]
    # Never leaks query string or arbitrary page prose.
    assert "widget-pro" not in stdout.getvalue().decode("utf-8")


async def test_cu30_missing_verdict_or_missing_fact_never_verifies() -> None:
    origin = "http://127.0.0.1:41234"
    reg = _make_registry(origin, facts_to_return=[])
    bad_verdict = Verdict(
        state=VerdictState.FAIL,
        check_id="catalog_reader.offer",
        evidence_ref=None,
        observed_ns=10,
    )
    result = BrowserSearchResult(
        worker="browser-a",
        status="VERIFIED",
        error_code=None,
        tab_id="tab-1",
        run_id="run-1",
        query="widget-pro",
        verdicts=(bad_verdict,),
        receipt_ids=(),
        profile_clean=True,
    )
    r_fd, w_fd = os.pipe()
    stdin_reader = os.fdopen(r_fd, "rb")
    stdin_writer = os.fdopen(w_fd, "wb")
    stdin_writer.write(_valid_job(origin=origin))
    stdin_writer.flush()
    stdout = io.BytesIO()
    try:
        rc = await run_browser_child(
            stdin=stdin_reader,
            stdout=stdout,
            registry=reg,
            worker_factory=lambda _j, _p, parent: _FakeWorker(result=result, parent=parent),  # type: ignore[arg-type, return-value]
        )
    finally:
        stdin_writer.close()
        stdin_reader.close()
    assert rc == 0
    finished = _parse_events(stdout)[-1]
    assert finished["status"] == "failed"
    assert finished["error_code"] == "missing_verdict"
    assert finished["facts"] == []


async def test_cu30_second_job_fails_protocol_and_emits_single_finished() -> None:
    origin = "http://127.0.0.1:41234"
    reg = _make_registry(origin)
    verdict = Verdict(
        state=VerdictState.PASS,
        check_id="catalog_reader.offer",
        evidence_ref="catalog:shop-a:1:r1",
        observed_ns=100,
    )
    result = BrowserSearchResult(
        worker="browser-a",
        status="VERIFIED",
        error_code=None,
        tab_id="tab-1",
        run_id="run-1",
        query="widget-pro",
        verdicts=(verdict,),
        receipt_ids=("catalog:shop-a:1:r1",),
        profile_clean=True,
    )
    # Give a valid job followed immediately by a second job.
    stdin = io.BytesIO(_valid_job(origin=origin) + _valid_job(origin=origin))
    stdout = io.BytesIO()

    import asyncio

    async def slow_run(self: _FakeWorker) -> BrowserSearchResult:
        await asyncio.sleep(0.1)
        if self.parent.stopped:
            self.closed = True
            return BrowserSearchResult(
                worker="browser-a",
                status="CANCELLED",
                error_code="cancelled",
                tab_id="tab-1",
                run_id="run-1",
                query="widget-pro",
                verdicts=(),
                receipt_ids=(),
                profile_clean=True,
            )
        self.closed = True
        return result

    def make_worker(_j: BrowserJob, _p: BrowserChildProfile, parent: StopController) -> Any:
        w = _FakeWorker(result=result, parent=parent)
        w.run = lambda: slow_run(w)  # type: ignore[method-assign]
        return w

    rc = await run_browser_child(
        stdin=stdin,
        stdout=stdout,
        registry=reg,
        worker_factory=make_worker,
    )
    assert rc == 2
    events = _parse_events(stdout)
    finished_events = [e for e in events if e["type"] == "finished"]
    assert len(finished_events) == 1
    assert finished_events[0]["status"] == "failed"
    assert finished_events[0]["error_code"] == "duplicate_job"
    assert finished_events[0]["facts"] == []
