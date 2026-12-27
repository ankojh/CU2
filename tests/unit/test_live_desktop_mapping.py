"""Provider-free contract tests for scoped desktop fixture-to-CUA mapping."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from bench import evaluate, live_desktop
from bench.live_desktop import (
    DesktopMappingError,
    FixtureProcessIdentity,
    classify_desktop_display,
    proc_start_ticks,
    resolve_fixture_window_mapping,
    verify_fixture_window_mapping,
)

from deskagent.contracts import ResultEffect, ResultStatus
from deskagent.drivers.desktop import CuaDriver, Rect, WindowInfo


def _window(
    *,
    pid: int,
    window_id: int,
    title: str = "Records — DeskAgent Fixture",
    start_ticks: int = 1234,
    bounds: Rect | None = None,
) -> WindowInfo:
    return WindowInfo(
        window_id=window_id,
        pid=pid,
        pid_start_ticks=start_ticks,
        title=title,
        title_fingerprint=__import__("hashlib").sha256(title.encode()).hexdigest(),
        bounds=bounds or Rect(100, 100, 560, 420),
        active=True,
    )


class _DummyProcess:
    def __init__(self, pid: int, *, alive: bool = True) -> None:
        self.pid = pid
        self._alive = alive

    def poll(self) -> int | None:
        return None if self._alive else 0


def _fake_fixture(pid: int, *, backend: str = "gtk-x11", alive: bool = True) -> Any:
    launch = SimpleNamespace(
        backend=backend,
        processes=[_DummyProcess(pid, alive=alive)],
        display=":99",
        display_server_name="Xvfb",
    )
    return SimpleNamespace(_desktop_launch=launch)


def test_correct_pid_window_mapping_is_unique_and_exact() -> None:
    process = FixtureProcessIdentity(
        backend="gtk-x11", pid=4242, start_ticks=888, alive=True, display=":99"
    )
    windows = [
        _window(pid=1111, window_id=10),
        _window(pid=4242, window_id=20, start_ticks=888),
        _window(pid=4242, window_id=21, title="Notification", start_ticks=888),
    ]
    mapping = resolve_fixture_window_mapping(process, windows)
    assert mapping.window_ref == "4242:20"
    assert mapping.window.window_id == 20
    assert mapping.fixture_pid == 4242


def test_ambiguous_duplicate_windows_refuse_before_input() -> None:
    process = FixtureProcessIdentity(
        backend="gtk-x11", pid=4242, start_ticks=888, alive=True, display=":99"
    )
    windows = [
        _window(pid=4242, window_id=20, start_ticks=888),
        _window(pid=4242, window_id=21, start_ticks=888),
    ]
    with pytest.raises(DesktopMappingError) as raised:
        resolve_fixture_window_mapping(process, windows)
    assert raised.value.code == "desktop_window_mapping_ambiguous"


def test_stale_process_or_window_identity_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    dead = FixtureProcessIdentity(
        backend="gtk-x11", pid=4242, start_ticks=888, alive=False, display=":99"
    )
    with pytest.raises(DesktopMappingError) as raised:
        resolve_fixture_window_mapping(dead, [_window(pid=4242, window_id=20)])
    assert raised.value.code == "desktop_fixture_process_dead"

    wrong_start = FixtureProcessIdentity(
        backend="gtk-x11", pid=4242, start_ticks=888, alive=True, display=":99"
    )
    with pytest.raises(DesktopMappingError) as raised:
        resolve_fixture_window_mapping(
            wrong_start,
            [_window(pid=4242, window_id=20, start_ticks=999)],
        )
    assert raised.value.code == "desktop_window_start_identity_mismatch"

    pid = os.getpid()
    fixture = _fake_fixture(pid)
    ticks = proc_start_ticks(pid)
    if ticks is None:
        ticks = 1234
        monkeypatch.setattr(live_desktop, "proc_start_ticks", lambda _pid: 1234)  # no /proc
    window = _window(pid=pid, window_id=20, start_ticks=ticks)
    process = FixtureProcessIdentity(
        backend="gtk-x11", pid=pid, start_ticks=ticks, alive=True, display=":99"
    )
    mapping = resolve_fixture_window_mapping(process, [window])
    stale_window = _window(
        pid=pid,
        window_id=20,
        start_ticks=ticks,
        bounds=Rect(111, 111, 560, 420),
    )

    class Probe:
        def __init__(self, items: list[WindowInfo]) -> None:
            self.items = items

        def list_windows(self) -> tuple[WindowInfo, ...]:
            return tuple(self.items)

    with pytest.raises(DesktopMappingError) as raised:
        verify_fixture_window_mapping(fixture, Probe([stale_window]), mapping)
    assert raised.value.code == "desktop_window_mapping_stale"


def test_desktop_dispatch_refuses_without_proof_and_never_calls_cua(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden_dispatch(self: Any, intent: Any, permit: Any) -> Any:
        del self, intent, permit
        raise AssertionError("CUA input must not be issued without verified mapping")

    monkeypatch.setattr(CuaDriver, "dispatch", forbidden_dispatch)
    driver = cast(Any, object.__new__(evaluate._LiveFixtureDesktopDriver))
    driver._live_fixture = _fake_fixture(9091, alive=False)
    driver._mapping = SimpleNamespace(
        backend="gtk-x11",
        fixture_pid=9091,
        fixture_start_ticks=None,
        logical_window="main",
    )
    driver._bound = {}
    driver._probe = object()
    driver.live_mapping_error = None
    intent = SimpleNamespace(action_id="11111111-1111-4111-8111-111111111111", bindings={})
    result = asyncio.run(driver.dispatch(cast(Any, intent), cast(Any, object())))
    assert result.status == ResultStatus.REFUSED
    assert result.effect == ResultEffect.NONE
    assert driver.live_mapping_error == "desktop_fixture_process_dead"


def test_xvfb_simulation_is_never_physical_qualification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "bench.live_desktop.display_socket_server_comm",
        lambda display: ("Xvfb", "1"),
    )
    display_class, reason = classify_desktop_display(
        platform_name="linux", backend="gtk-x11", display=":99"
    )
    assert display_class == "xvfb_simulation"
    assert reason is not None and "physical" in reason
    sim_class, sim_reason = classify_desktop_display(
        platform_name="linux",
        backend="gtk-x11",
        display=":99",
        allow_xvfb_simulation=True,
    )
    assert sim_class == "xvfb_simulation"
    assert sim_reason is None
    assert not Path("/nonexistent").exists()
