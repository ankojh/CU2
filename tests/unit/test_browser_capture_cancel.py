"""Deterministic async regressions for cancelled browser capture callbacks.

These tests use no Chromium process, loopback socket or browser profile; they
only exercise task completion callbacks with an isolated loop exception
handler so cancelled response captures remain clean and evidence-free.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast

from deskagent.drivers.browser.session import (
    BrowserSession,
    BrowserSessionConfig,
    _SearchRequestMeta,
    _SelectRequestMeta,
    parse_origin,
)


class _BlockingResponse:
    def __init__(self, *, status: int, url: str, started: asyncio.Event) -> None:
        self.status = status
        self.url = url
        self._started = started

    async def body(self) -> bytes:
        self._started.set()
        await asyncio.Event().wait()
        raise AssertionError("cancelled response body must not return")


@contextlib.asynccontextmanager
async def _capture_loop_exceptions() -> AsyncIterator[list[dict[str, Any]]]:
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: errors.append(dict(context)))
    try:
        yield errors
    finally:
        loop.set_exception_handler(previous)


def _make_session() -> BrowserSession:
    session = BrowserSession(BrowserSessionConfig(origins=("http://127.0.0.1:8123",)))
    session._closed = False
    session._page = cast(Any, SimpleNamespace(is_closed=lambda: False))
    session._current_origin = parse_origin("http://127.0.0.1:8123")
    session._tab_id = "tab-1"
    session._search_action_id = "action-1"
    session._search_capture_epoch = 1
    session._main_generation = 2
    return session


async def _assert_cancelled_cleanly(
    task: asyncio.Task[Any],
    session: BrowserSession,
    errors: list[dict[str, Any]],
    *,
    capture_task: bool,
) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("capture task was not cancelled")
    await asyncio.sleep(0)
    assert errors == []
    assert task not in session._tasks
    if capture_task:
        assert task not in session._search_capture_tasks
    assert session._search_records == []
    assert session._select_records == []


async def test_cancelled_search_capture_callback_does_not_hit_loop_exception_handler() -> None:
    session = _make_session()
    started = asyncio.Event()
    response = _BlockingResponse(
        status=200,
        url="http://127.0.0.1:8123/api/search",
        started=started,
    )
    meta = _SearchRequestMeta(
        action_id="action-1",
        capture_epoch=1,
        context_id=session.context_id,
        tab_id="tab-1",
        document_generation=2,
        origin="http://127.0.0.1:8123",
        method="POST",
        path="/api/search",
        request_query="811",
        request_token=None,
    )
    async with _capture_loop_exceptions() as errors:
        session._schedule_search_capture(meta, response)
        task = next(iter(session._search_capture_tasks))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await _assert_cancelled_cleanly(task, session, errors, capture_task=True)


async def test_cancelled_select_capture_callback_does_not_hit_loop_exception_handler() -> None:
    session = _make_session()
    started = asyncio.Event()
    response = _BlockingResponse(
        status=409,
        url="http://127.0.0.1:8123/api/select",
        started=started,
    )
    meta = _SelectRequestMeta(
        action_id="action-1",
        capture_epoch=1,
        context_id=session.context_id,
        tab_id="tab-1",
        document_generation=2,
        origin="http://127.0.0.1:8123",
        method="POST",
        path="/api/select",
        order_id=41,
        revision=7,
    )
    async with _capture_loop_exceptions() as errors:
        session._schedule_select_capture(meta, response)
        task = next(iter(session._search_capture_tasks))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await _assert_cancelled_cleanly(task, session, errors, capture_task=True)
    assert not session.has_definite_stale_select(action_id="action-1", expected_order_id=41)


async def test_cancelled_scheduled_task_callback_does_not_hit_loop_exception_handler() -> None:
    session = _make_session()
    started = asyncio.Event()

    async def blocked() -> None:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("cancelled scheduled task must not return")

    async with _capture_loop_exceptions() as errors:
        session._schedule(blocked())
        task = next(iter(session._tasks))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await _assert_cancelled_cleanly(task, session, errors, capture_task=False)
