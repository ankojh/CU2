"""Emergency stop latch, one-shot permits' dispatch gate and watchdog boundaries.

The watchdog is deliberately independent from HTTP, model processing and the
driver event loop.  A trip atomically advances the epoch and latches under the
dispatch writer lock, then revokes permits, drains pending work, wakes async
waiters, cancels active streams and releases only inputs this runtime holds.
It never claims to recall input already delivered to the OS.

No display, process, signal or socket is touched at import time.  Linux XI2
includes a ctypes binding loaded only when an explicit isolated display is
monitored.  The native input monitor is a portable JSON-lines boundary for the
macOS/Swift implementation owned by ticket 09.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.util
import json
import os
import platform
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from ..contracts.errors import ContractError, ErrorCode, StopRequested, UnavailableError
from ..contracts.ports import Clock
from ..contracts.types import Observation, new_uuid4

__all__ = [
    "DEFAULT_CONTROLLER",
    "NATIVE_MONITOR_PROTOCOL_VERSION",
    "STOP_PROTOCOL_VERSION",
    "DispatchGate",
    "HeartbeatSource",
    "HeldInputs",
    "IssuedWrite",
    "LinuxX11Watchdog",
    "ManagedTerminalWatchdog",
    "NativeInputMonitorBridge",
    "ResumeCommand",
    "ResumeRejected",
    "StopController",
    "StopReason",
    "SuspendDetector",
    "VirtualDevice",
    "WatchdogHealth",
    "WatchdogSource",
    "WatchdogSupervisor",
    "WatchdogUnavailable",
    "check",
    "current_epoch",
    "is_stopped",
    "send_local_stop_command",
    "trip",
]

STOP_PROTOCOL_VERSION = 1
NATIVE_MONITOR_PROTOCOL_VERSION = 1
T = TypeVar("T")


class StopReason(StrEnum):
    """Closed reason vocabulary; arbitrary caller text is never logged."""

    USER_ESCAPE = "escape"
    POINTER_MOTION = "pointer_motion"
    STOP_COMMAND = "stop_command"
    CTRL_C = "ctrl_c"
    WATCHDOG_LOST = "watchdog_lost"
    WATCHDOG_TIMEOUT = "watchdog_timeout"
    DEVICE_HOTPLUG = "hotplug"
    UNKNOWN_INPUT_ORIGIN = "unknown_input_origin"
    DISPLAY_LOCK = "lock"
    SYSTEM_SUSPEND = "suspend"
    IPC_DISCONNECT = "ipc_disconnect"
    OPERATOR = "operator"
    OTHER = "other"

    @classmethod
    def coerce(cls, reason: StopReason | str) -> StopReason:
        if isinstance(reason, cls):
            return reason
        text = str(reason).strip().lower()
        try:
            return cls(text)
        except ValueError:
            for member in cls:
                if member.name.lower() == text:
                    return member
            return cls.OTHER


class WatchdogUnavailable(UnavailableError):
    """A required watchdog or interception stack is unavailable."""

    code = ErrorCode.UNAVAILABLE


class ResumeRejected(ContractError):
    """A resume did not have a fresh operator command or observation."""

    code = ErrorCode.REFUSAL


@dataclass(frozen=True)
class HeldInputs:
    keys: tuple[str, ...] = ()
    buttons: tuple[int, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.keys and not self.buttons


@dataclass
class IssuedWrite:
    """An already handed-off write that can only be reconciled, never replayed."""

    action_id: str
    epoch: int
    effect: str
    issued_ns: int
    reconciled: bool = False
    outcome: str | None = None


class _HeldTracker:
    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.buttons: set[int] = set()

    def snapshot_and_clear(self) -> HeldInputs:
        held = HeldInputs(keys=tuple(sorted(self.keys)), buttons=tuple(sorted(self.buttons)))
        self.keys.clear()
        self.buttons.clear()
        return held


class _PendingItem:
    def __init__(self, work_id: str, cancel: Callable[[], None] | None) -> None:
        self.work_id = work_id
        self.cancel = cancel


@dataclass(frozen=True)
class ResumeCommand:
    """Single-use local operator command; cannot be constructed outside Python RAM."""

    command_id: str
    issued_epoch: int
    token: str = field(repr=False)


class StopController:
    """Thread-safe latch with a dispatch fence, drain and resume contract."""

    def __init__(self, *, epoch: int = 0, clock: Clock | None = None) -> None:
        if type(epoch) is not int or epoch < 0:
            raise ValueError("epoch must be a non-negative integer")
        self._clock: Clock = clock if clock is not None else _MonotonicClock()
        self._lock = threading.RLock()
        self.handoff_lock = threading.RLock()
        self._epoch = epoch
        self._latched = False
        self._reason: StopReason | None = None
        self._trip_count = 0
        self._fence_ns: int | None = None
        self._last_input_ns: int | None = None
        self._input_to_fence_ns: int | None = None
        self._signal_ns: int | None = None
        self._stop_event = threading.Event()
        self._hooks: list[tuple[str, Callable[[], None]]] = []
        self._release_handlers: list[Callable[[HeldInputs], None]] = []
        self._pending: dict[str, _PendingItem] = {}
        self._pending_order: list[str] = []
        self._held = _HeldTracker()
        self._streams: dict[str, Callable[[], None]] = {}
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._issued: dict[str, IssuedWrite] = {}
        self._watchdogs: list[Any] = []
        self._seen_observations: set[str] = set()
        self._last_observed_ns: int | None = None
        self._resume_commands: dict[str, ResumeCommand] = {}
        self._resume_count = 0
        self._callback_errors = 0

    def now_ns(self) -> int:
        return self._clock.now_ns()

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._latched

    @property
    def reason(self) -> StopReason | None:
        with self._lock:
            return self._reason

    @property
    def trip_count(self) -> int:
        with self._lock:
            return self._trip_count

    @property
    def fence_ns(self) -> int | None:
        with self._lock:
            return self._fence_ns

    @property
    def signal_ns(self) -> int | None:
        with self._lock:
            return self._signal_ns

    @property
    def input_to_fence_ns(self) -> int | None:
        with self._lock:
            return self._input_to_fence_ns

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    @property
    def callback_error_count(self) -> int:
        with self._lock:
            return self._callback_errors

    def register_stop_hook(self, name: str, callback: Callable[[], None]) -> None:
        with self._lock:
            if not any(existing == name and fn == callback for existing, fn in self._hooks):
                self._hooks.append((name, callback))

    def unregister_stop_hook(self, callback: Callable[[], None]) -> None:
        with self._lock:
            # Equality, not identity: ``obj.method`` is a new object on every access.
            self._hooks = [(name, fn) for name, fn in self._hooks if fn != callback]

    def register_release_handler(self, callback: Callable[[HeldInputs], None]) -> None:
        with self._lock:
            self._release_handlers.append(callback)

    def unregister_release_handler(self, callback: Callable[[HeldInputs], None]) -> None:
        with self._lock:
            self._release_handlers = [
                handler for handler in self._release_handlers if handler != callback
            ]

    def register_stream(self, cancel: Callable[[], None]) -> str:
        token = new_uuid4()
        with self._lock:
            if self._latched:
                raise StopRequested("stop latch is asserted")
            self._streams[token] = cancel
        return token

    def unregister_stream(self, token: str) -> None:
        with self._lock:
            self._streams.pop(token, None)

    def enqueue_pending(self, work_id: str, cancel: Callable[[], None] | None = None) -> bool:
        """Queue work for the current epoch; refuses and cancels when latched."""
        with self._lock:
            if self._latched:
                reject = True
            else:
                reject = False
                self._pending[work_id] = _PendingItem(work_id, cancel)
                self._pending_order.append(work_id)
        if reject:
            if cancel is not None:
                _safe_call(cancel, self)
            return False
        return True

    def complete_pending(self, work_id: str) -> bool:
        """Mark a pending item complete; late completion after trip returns False."""
        with self._lock:
            item = self._pending.pop(work_id, None)
            if item is None:
                return False
            with contextlib.suppress(ValueError):
                self._pending_order.remove(work_id)
            return True

    def cancel_pending(self, work_id: str) -> bool:
        with self._lock:
            item = self._pending.pop(work_id, None)
            if item is None:
                return False
            with contextlib.suppress(ValueError):
                self._pending_order.remove(work_id)
        if item.cancel is not None:
            _safe_call(item.cancel, self)
        return True

    def note_observation(self, observation: Observation) -> None:
        with self._lock:
            self._seen_observations.add(observation.id)
            if self._last_observed_ns is None or observation.observed_ns > self._last_observed_ns:
                self._last_observed_ns = observation.observed_ns

    def attach_watchdog(self, watchdog: Any) -> None:
        with self._lock:
            if not any(existing is watchdog for existing in self._watchdogs):
                self._watchdogs.append(watchdog)

    def detach_watchdog(self, watchdog: Any) -> None:
        with self._lock:
            self._watchdogs = [item for item in self._watchdogs if item is not watchdog]

    def require_active(self, epoch: int | None = None) -> None:
        """Latch/epoch check used at the driver and dispatch boundary."""
        with self._lock:
            if self._latched:
                raise StopRequested("emergency stop latch is asserted")
            if epoch is not None and epoch != self._epoch:
                raise StopRequested("intent epoch does not match the active epoch")

    def check(self, epoch: int | None = None) -> None:
        self.require_active(epoch)

    def is_current_epoch(self, epoch: int) -> bool:
        with self._lock:
            return not self._latched and epoch == self._epoch

    def key_down(self, key: str) -> None:
        with self._lock:
            self._held.keys.add(key)

    def key_up(self, key: str) -> None:
        with self._lock:
            self._held.keys.discard(key)

    def button_down(self, button: int) -> None:
        with self._lock:
            self._held.buttons.add(int(button))

    def button_up(self, button: int) -> None:
        with self._lock:
            self._held.buttons.discard(int(button))

    def held_inputs(self) -> HeldInputs:
        with self._lock:
            return HeldInputs(
                keys=tuple(sorted(self._held.keys)),
                buttons=tuple(sorted(self._held.buttons)),
            )

    def trip(self, reason: StopReason | str, *, input_ns: int | None = None) -> int:
        """Atomically latch stop, advance epoch, fence dispatch and fail closed."""
        normalized = StopReason.coerce(reason)
        with self.handoff_lock, self._lock:
            self._epoch += 1
            self._latched = True
            self._reason = normalized
            self._trip_count += 1
            fence = self.now_ns()
            self._fence_ns = fence
            if input_ns is not None:
                self._last_input_ns = input_ns
                if fence >= input_ns:
                    self._input_to_fence_ns = fence - input_ns
            pending_items = [
                self._pending.pop(work_id)
                for work_id in self._pending_order
                if work_id in self._pending
            ]
            self._pending.clear()
            self._pending_order.clear()
            held = self._held.snapshot_and_clear()
            hooks = list(self._hooks)
            streams = list(self._streams.values())
            self._streams.clear()
            waiters = list(self._waiters)
            release_handlers = list(self._release_handlers)
            self._stop_event.set()
            # Latch is fully fenced before any callback runs; no lock is held
            # while user callbacks cancel streams or release inputs.
        for item in pending_items:
            if item.cancel is not None:
                _safe_call(item.cancel, self)
        for _name, hook in hooks:
            _safe_call(hook, self)
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                with self._lock:
                    self._callback_errors += 1
        with self._lock:
            self._signal_ns = self.now_ns()
            handlers = release_handlers if not held.empty else []
        for stream_cancel in streams:
            _safe_call(stream_cancel, self)
        for handler in handlers:
            try:
                handler(held)
            except Exception:
                with self._lock:
                    self._callback_errors += 1
        return self.epoch

    def record_issued(self, intent: Any, *, now_ns: int | None = None) -> IssuedWrite:
        issued_ns = self.now_ns() if now_ns is None else now_ns
        write = IssuedWrite(
            action_id=str(intent.action_id),
            epoch=int(intent.epoch),
            effect=str(intent.effect),
            issued_ns=issued_ns,
        )
        with self._lock:
            self._issued[write.action_id] = write
        return write

    def issued_writes(self) -> tuple[IssuedWrite, ...]:
        with self._lock:
            return tuple(self._issued.values())

    def unreconciled_writes(self) -> tuple[IssuedWrite, ...]:
        with self._lock:
            return tuple(write for write in self._issued.values() if not write.reconciled)

    def reconcile_issued(self, action_id: str, *, outcome: str) -> IssuedWrite | None:
        with self._lock:
            write = self._issued.get(action_id)
            if write is None:
                return None
            write.reconciled = True
            write.outcome = outcome
            return write

    def discard_late_reply(self, action_id: str, epoch: int) -> bool:
        """Return True when a late reply must be discarded."""
        with self._lock:
            if self._latched or epoch != self._epoch:
                return True
            return action_id not in self._issued and action_id not in self._pending

    async def wait_stopped(self, *, timeout_ms: float | None = None) -> bool:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        if self.stopped:
            return True
        waiter = (loop, event)
        with self._lock:
            if self._latched:
                return True
            self._waiters.append(waiter)
        try:
            if timeout_ms is None:
                await event.wait()
                return True
            try:
                await asyncio.wait_for(event.wait(), timeout=max(0.0, timeout_ms / 1000.0))
                return True
            except TimeoutError:
                return False
        finally:
            with self._lock:
                self._waiters = [item for item in self._waiters if item is not waiter]

    def issue_resume_command(self) -> ResumeCommand:
        command = ResumeCommand(
            command_id=new_uuid4(),
            issued_epoch=self.epoch,
            token=new_uuid4(),
        )
        with self._lock:
            self._resume_commands[command.token] = command
        return command

    def resume(self, command: ResumeCommand, observation: Observation) -> int:
        """Re-arm only with a fresh local command and post-fence observation."""
        if not isinstance(command, ResumeCommand):
            raise ResumeRejected("a local operator resume command is required")
        if not isinstance(observation, Observation):
            raise ResumeRejected("a fresh observation is required to resume")
        with self.handoff_lock, self._lock:
            if not self._latched:
                raise ResumeRejected("controller is not stopped")
            stored = self._resume_commands.get(command.token)
            if stored is None or stored != command:
                raise ResumeRejected("resume command is not fresh or was already used")
            if command.issued_epoch != self._epoch:
                raise ResumeRejected("resume command predates the stop epoch")
            fence = self._fence_ns or 0
            if observation.observed_ns < fence:
                raise ResumeRejected("observation predates the stop fence")
            if observation.id in self._seen_observations:
                raise ResumeRejected("resume requires a new observation handle")
            for watchdog in list(self._watchdogs):
                checker = getattr(watchdog, "ready_for_resume", None)
                if callable(checker) and not checker():
                    raise ResumeRejected("watchdog requires revalidation before resume")
            del self._resume_commands[command.token]
            self._epoch += 1
            self._latched = False
            self._reason = None
            self._resume_count += 1
            self._stop_event.clear()
            self._seen_observations.add(observation.id)
            self._last_observed_ns = observation.observed_ns
            return self._epoch


class _MonotonicClock:
    def now_ns(self) -> int:
        return time.monotonic_ns()


def _safe_call(callback: Callable[[], None], controller: StopController) -> None:
    try:
        callback()
    except Exception:
        with controller._lock:
            controller._callback_errors += 1


DEFAULT_CONTROLLER = StopController()


def trip(reason: StopReason | str, *, input_ns: int | None = None) -> int:
    return DEFAULT_CONTROLLER.trip(reason, input_ns=input_ns)


def check(epoch: int | None = None) -> None:
    DEFAULT_CONTROLLER.require_active(epoch)


def current_epoch() -> int:
    return DEFAULT_CONTROLLER.epoch


def is_stopped() -> bool:
    return DEFAULT_CONTROLLER.stopped


class DispatchGate:
    """Handoff fence: consume the one-shot permit and start under the writer lock."""

    def __init__(self, controller: StopController, permits: Any) -> None:
        self.controller = controller
        self.permits = permits

    def handoff(self, intent: Any, permit: Any, start: Callable[[], T]) -> T:
        with self.controller.handoff_lock:
            self.controller.require_active(intent.epoch)
            self.permits.consume(permit, intent, intent.epoch)
            self.controller.record_issued(intent)
            return start()

    async def handoff_async(
        self,
        intent: Any,
        permit: Any,
        dispatch: Callable[[], Any],
    ) -> Any:
        """Async variant; the guarded task rechecks the latch at its OI boundary."""
        loop = asyncio.get_running_loop()
        with self.controller.handoff_lock:
            self.controller.require_active(intent.epoch)
            self.permits.consume(permit, intent, intent.epoch)
            self.controller.record_issued(intent)

            async def guarded() -> Any:
                self.controller.require_active(intent.epoch)
                return await dispatch()

            task = loop.create_task(guarded())
        return await task


@dataclass(frozen=True)
class WatchdogHealth:
    """Snapshot used by policy to require the right interception stack."""

    healthy: bool = False
    mode: str = "managed"
    interception_reliable: bool = False
    device_hotplug_ok: bool = False
    input_origin_known: bool = False
    foreground_terminal: bool = False
    sigint_handler: bool = False
    local_stop_command: bool = False
    reason: str | None = None

    @classmethod
    def managed_ready(cls, **overrides: Any) -> WatchdogHealth:
        base: dict[str, Any] = {
            "healthy": True,
            "mode": "managed",
            "foreground_terminal": True,
            "sigint_handler": True,
            "local_stop_command": True,
        }
        base.update(overrides)
        return cls(**base)

    @classmethod
    def physical_ready(cls, *, mode: str = "x11", **overrides: Any) -> WatchdogHealth:
        base: dict[str, Any] = {
            "healthy": True,
            "mode": mode,
            "interception_reliable": True,
            "device_hotplug_ok": True,
            "input_origin_known": True,
        }
        base.update(overrides)
        return cls(**base)


@runtime_checkable
class WatchdogSource(Protocol):
    name: str

    def start(self, supervisor: WatchdogSupervisor) -> None: ...

    def close(self) -> None: ...

    def health(self) -> WatchdogHealth: ...

    def revalidate(self) -> bool: ...


class SuspendDetector:
    """Detect Linux suspend gaps using BOOTTIME vs MONOTONIC drift."""

    def __init__(self, threshold_ns: int = 200_000_000) -> None:
        self.threshold_ns = threshold_ns
        self._last: int | None = None

    def _sample(self) -> int | None:
        boot_clk = getattr(time, "CLOCK_BOOTTIME", None)
        mono_clk = getattr(time, "CLOCK_MONOTONIC", None)
        if boot_clk is None or mono_clk is None:
            return None
        try:
            boot = time.clock_gettime_ns(boot_clk)
            mono = time.clock_gettime_ns(mono_clk)
        except (OSError, ValueError):
            return None
        return boot - mono

    def delta_ns(self) -> int | None:
        sample = self._sample()
        if sample is None:
            return None
        previous = self._last
        self._last = sample
        if previous is None:
            return None
        delta = sample - previous
        return delta if delta > self.threshold_ns else 0


class HeartbeatSource:
    """Small source for explicit tests and higher-level native bridges."""

    def __init__(
        self,
        name: str = "heartbeat",
        *,
        health: WatchdogHealth | None = None,
    ) -> None:
        self.name = name
        self._health_template = health or WatchdogHealth.managed_ready()
        self._lock = threading.Lock()
        self._last_heartbeat_ns: int | None = None
        self._fault: StopReason | None = None
        self.started = False
        self.closed = False

    def start(self, supervisor: WatchdogSupervisor) -> None:
        self.started = True
        self.closed = False
        self._last_heartbeat_ns = time.monotonic_ns()

    def close(self) -> None:
        self.closed = True

    def heartbeat(self) -> None:
        with self._lock:
            self._last_heartbeat_ns = time.monotonic_ns()

    def fail(self, reason: StopReason = StopReason.WATCHDOG_LOST) -> None:
        with self._lock:
            self._fault = reason

    def health(self) -> WatchdogHealth:
        with self._lock:
            ok = self.started and not self.closed and self._fault is None
            template = self._health_template
            return WatchdogHealth(
                healthy=ok and template.healthy,
                mode=template.mode,
                interception_reliable=template.interception_reliable,
                device_hotplug_ok=template.device_hotplug_ok,
                input_origin_known=template.input_origin_known,
                foreground_terminal=template.foreground_terminal,
                sigint_handler=template.sigint_handler,
                local_stop_command=template.local_stop_command,
                reason=None if ok else (self._fault.value if self._fault else "stopped"),
            )

    def revalidate(self) -> bool:
        with self._lock:
            self._fault = None
            self._last_heartbeat_ns = time.monotonic_ns()
            return self.started and not self.closed


class WatchdogSupervisor:
    """Dedicated watchdog thread supervising one or more input monitor sources."""

    def __init__(
        self,
        controller: StopController | None = None,
        *,
        heartbeat_timeout_ms: float = 500.0,
        poll_interval_ms: float = 20.0,
        suspend_detector: SuspendDetector | None = None,
        check_suspend: bool = True,
    ) -> None:
        self.controller = controller if controller is not None else StopController()
        self.heartbeat_timeout_ns = int(max(1.0, heartbeat_timeout_ms) * 1_000_000)
        self.poll_interval_s = max(0.001, poll_interval_ms / 1000.0)
        self.suspend_detector = suspend_detector if check_suspend else None
        self._lock = threading.RLock()
        self._sources: list[WatchdogSource] = []
        self._source_last_heartbeat: dict[str, int] = {}
        self._fault: StopReason | None = None
        self._fault_reason: str | None = None
        self._fault_token = 0
        self._fault_pending_trips = 0
        self._fault_condition = threading.Condition(self._lock)
        self._revalidation_generation = 0
        self._closing = False
        self._started = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.controller.attach_watchdog(self)

    @property
    def name(self) -> str:
        return "watchdog-supervisor"

    def register(self, source: WatchdogSource, *, required: bool = True) -> None:
        del required
        with self._lock:
            self._sources.append(source)
            self._source_last_heartbeat[source.name] = time.monotonic_ns()
        try:
            source.start(self)
        except Exception as exc:
            self.report_fault(StopReason.WATCHDOG_LOST, detail="source_start_failed")
            if isinstance(exc, WatchdogUnavailable):
                raise
            raise WatchdogUnavailable("watchdog source failed to start") from exc

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._closing = False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="deskagent-watchdog",
                daemon=True,
            )
            self._thread.start()

    def heartbeat(self, source_name: str = "heartbeat") -> None:
        with self._lock:
            self._source_last_heartbeat[source_name] = time.monotonic_ns()

    def report_event(self, reason: StopReason | str, *, input_ns: int | None = None) -> None:
        self.controller.trip(StopReason.coerce(reason), input_ns=input_ns)

    def _begin_fault_trip(
        self,
        reason: StopReason,
        detail: str | None,
        *,
        generation: int | None = None,
        skip_if_faulted: bool = False,
    ) -> bool:
        """Claim a fault and register an in-flight trip under the state lock only.

        The controller trip (which takes controller locks and runs callbacks)
        is always executed outside ``self._lock`` so the lock order with
        ``StopController.resume`` (controller locks -> supervisor lock) is
        never inverted. Revalidation waits for in-flight trips on the
        condition without holding the lock across the wait.
        """
        with self._lock:
            if generation is not None and generation != self._revalidation_generation:
                return False
            if skip_if_faulted and self._fault is not None:
                return False
            if self._fault is None:
                self._fault = reason
                self._fault_reason = detail
            self._fault_token += 1
            self._fault_pending_trips += 1
            return True

    def _finish_fault_trip(self) -> None:
        with self._lock:
            self._fault_pending_trips -= 1
            self._fault_condition.notify_all()

    def report_fault(
        self,
        reason: StopReason | str,
        *,
        detail: str | None = None,
        input_ns: int | None = None,
    ) -> None:
        normalized = StopReason.coerce(reason)
        self._begin_fault_trip(normalized, detail)
        try:
            self.controller.trip(normalized, input_ns=input_ns)
        finally:
            self._finish_fault_trip()

    def report_lock(self) -> None:
        self.report_fault(StopReason.DISPLAY_LOCK)

    def report_suspend(self) -> None:
        self.report_fault(StopReason.SYSTEM_SUSPEND)

    def report_ipc_disconnect(self) -> None:
        self.report_fault(StopReason.IPC_DISCONNECT)

    def _report_fault_at_generation(
        self,
        generation: int,
        reason: StopReason,
        *,
        detail: str,
    ) -> None:
        """Trip once per fault while keeping the supervisor thread available.

        The thread must remain alive after a fault so an explicit operator
        ``revalidate()`` can clear the fault and resume only when every source
        is healthy again. A poll that started before a successful revalidation
        is discarded via the generation check so a stale observation cannot
        re-trip the controller after revalidation. The supervisor lock is not
        held across the controller trip callbacks; revalidation waits for this
        in-flight trip before clearing the fault.
        """
        if not self._begin_fault_trip(reason, detail, generation=generation, skip_if_faulted=True):
            return
        try:
            self.controller.trip(reason)
        finally:
            self._finish_fault_trip()

    def _poll_sources(self) -> None:
        with self._lock:
            sources = list(self._sources)
            generation = self._revalidation_generation
        now = time.monotonic_ns()
        for source in sources:
            try:
                health = source.health()
            except Exception:
                self._report_fault_at_generation(
                    generation, StopReason.WATCHDOG_LOST, detail="source_health_failed"
                )
                return
            if not health.healthy:
                reason = (
                    StopReason.coerce(health.reason) if health.reason else StopReason.WATCHDOG_LOST
                )
                self._report_fault_at_generation(generation, reason, detail="source_unhealthy")
                return
            if source.name == "heartbeat":
                with self._lock:
                    last = self._source_last_heartbeat.get(source.name, now)
                if now - last > self.heartbeat_timeout_ns:
                    self._report_fault_at_generation(
                        generation, StopReason.WATCHDOG_TIMEOUT, detail="heartbeat_timeout"
                    )
                    return
        if self.suspend_detector is not None:
            delta = self.suspend_detector.delta_ns()
            if delta is not None and delta > self.suspend_detector.threshold_ns:
                self._report_fault_at_generation(
                    generation, StopReason.SYSTEM_SUSPEND, detail="suspend_gap"
                )

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self._poll_sources()
                except Exception:
                    with self._lock:
                        generation = self._revalidation_generation
                    self._report_fault_at_generation(
                        generation, StopReason.WATCHDOG_LOST, detail="supervisor_exception"
                    )
                self._stop.wait(self.poll_interval_s)
        finally:
            if not self._closing and not self.controller.stopped:
                with self._lock:
                    generation = self._revalidation_generation
                self._report_fault_at_generation(
                    generation, StopReason.WATCHDOG_LOST, detail="supervisor_exit"
                )

    def health(self, mode: str | None = None) -> WatchdogHealth:
        with self._lock:
            sources = list(self._sources)
            thread = self._thread
            started = self._started
            fault = self._fault
            fault_reason = self._fault_reason
        source_healths = [source.health() for source in sources]
        source_ok = bool(sources) and all(item.healthy for item in source_healths)
        thread_ok = bool(started and thread is not None and thread.is_alive())
        healthy = source_ok and thread_ok and fault is None
        if mode is None:
            if any(item.mode in ("x11", "native") for item in source_healths):
                mode = "physical"
            else:
                mode = "managed"

        def all_true(attr: str) -> bool:
            return bool(source_healths) and all(
                bool(getattr(item, attr)) for item in source_healths
            )

        if mode in ("physical", "x11", "native"):
            return WatchdogHealth(
                healthy=healthy,
                mode=source_healths[0].mode if source_healths else "x11",
                interception_reliable=healthy and all_true("interception_reliable"),
                device_hotplug_ok=healthy and all_true("device_hotplug_ok"),
                input_origin_known=healthy and all_true("input_origin_known"),
                reason=fault_reason or (fault.value if fault else None),
            )
        return WatchdogHealth(
            healthy=healthy,
            mode="managed",
            foreground_terminal=healthy and all_true("foreground_terminal"),
            sigint_handler=healthy and all_true("sigint_handler"),
            local_stop_command=healthy and all_true("local_stop_command"),
            reason=fault_reason or (fault.value if fault else None),
        )

    def ready_for_resume(self) -> bool:
        with self._lock:
            fault = self._fault
            pending_trips = self._fault_pending_trips
            thread = self._thread
            started = self._started
        if (
            fault is not None
            or pending_trips > 0
            or not started
            or thread is None
            or not thread.is_alive()
        ):
            return False
        with self._lock:
            sources = list(self._sources)
        try:
            return all(source.health().healthy for source in sources)
        except Exception:
            return False

    def revalidate(self) -> bool:
        with self._lock:
            sources = list(self._sources)
            starting_fault_token = self._fault_token
        if not sources:
            return False
        ok = True
        for source in sources:
            try:
                ok = bool(source.revalidate()) and ok
            except Exception:
                ok = False
        if not ok:
            return False
        now = time.monotonic_ns()
        deadline = time.monotonic() + 5.0
        with self._lock:
            # Wait without holding the lock for any fault trip already claimed;
            # a fresh fault arriving during revalidation changes the token and
            # wins (revalidate fails closed instead of clearing it).
            while self._fault_pending_trips > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._fault_condition.wait(remaining)
            if self._fault_token != starting_fault_token:
                return False
            self._fault = None
            self._fault_reason = None
            self._revalidation_generation += 1
            for source in sources:
                self._source_last_heartbeat[source.name] = now
        return True

    def close(self, *, trip_on_close: bool = True) -> None:
        with self._lock:
            self._closing = True
            self._stop.set()
            thread = self._thread
            sources = list(self._sources)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        for source in sources:
            with contextlib.suppress(Exception):
                source.close()
        self.controller.detach_watchdog(self)
        if trip_on_close and not self.controller.stopped:
            self.controller.trip(StopReason.WATCHDOG_LOST)


# --- watchdog source implementations ---


@dataclass(frozen=True)
class VirtualDevice:
    """Positively identified virtual injection device (exact id and name)."""

    device_id: int
    name: str
    use: str | None = None


class _XIEventMask(ctypes.Structure):
    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("mask_len", ctypes.c_int),
        ("mask", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class _XIDeviceInfo(ctypes.Structure):
    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("name", ctypes.c_char_p),
        ("use", ctypes.c_int),
        ("attachment", ctypes.c_int),
        ("num_classes", ctypes.c_int),
        ("classes", ctypes.c_void_p),
    ]


class _XGenericEventCookie(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("extension", ctypes.c_int),
        ("evtype", ctypes.c_int),
        ("cookie", ctypes.c_uint),
        ("data", ctypes.c_void_p),
    ]


class _XIRawEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("extension", ctypes.c_int),
        ("evtype", ctypes.c_int),
        ("time", ctypes.c_ulong),
        ("deviceid", ctypes.c_int),
        ("sourceid", ctypes.c_int),
        ("detail", ctypes.c_int),
        ("flags", ctypes.c_int),
    ]


_XI_ALL_DEVICES = 0
_XI_ALL_MASTER_DEVICES = 1
_XI_GENERIC_EVENT = 35
_XI_HIERARCHY_CHANGED = 11
_XI_RAW_KEY_PRESS = 13
_XI_RAW_KEY_RELEASE = 14
_XI_RAW_BUTTON_PRESS = 15
_XI_RAW_BUTTON_RELEASE = 16
_XI_RAW_MOTION = 17
_XI_RAW_TOUCH_BEGIN = 18
_XI_RAW_TOUCH_UPDATE = 19
_XI_RAW_TOUCH_END = 20
_XK_ESCAPE = 0xFF1B


def _load_shared_library(
    env_var: str,
    candidates: Sequence[str],
    find_name: str,
) -> Any:
    errors: list[str] = []
    names: list[str] = []
    env_path = os.environ.get(env_var)
    if env_path:
        names.append(env_path)
    names.extend(candidates)
    found = ctypes.util.find_library(find_name)
    if found:
        names.append(found)
    for name in names:
        try:
            return ctypes.CDLL(name)
        except OSError as exc:
            errors.append(str(exc))
    raise WatchdogUnavailable(
        f"required X11 library is unavailable ({env_var}); {len(errors)} load attempts failed"
    )


def _configure_x11_prototypes(x11: Any, xi: Any) -> None:
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XQueryExtension.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    x11.XQueryExtension.restype = ctypes.c_int
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XPending.argtypes = [ctypes.c_void_p]
    x11.XPending.restype = ctypes.c_int
    x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    x11.XNextEvent.restype = ctypes.c_int
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XSync.restype = ctypes.c_int
    x11.XConnectionNumber.argtypes = [ctypes.c_void_p]
    x11.XConnectionNumber.restype = ctypes.c_int
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XFlush.restype = ctypes.c_int
    xi.XIQueryVersion.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    xi.XIQueryVersion.restype = ctypes.c_int
    xi.XISelectEvents.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(_XIEventMask),
        ctypes.c_int,
    ]
    xi.XISelectEvents.restype = ctypes.c_int
    xi.XIQueryDevice.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    xi.XIQueryDevice.restype = ctypes.POINTER(_XIDeviceInfo)
    xi.XIFreeDeviceInfo.argtypes = [ctypes.POINTER(_XIDeviceInfo)]
    xi.XIFreeDeviceInfo.restype = None
    xi.XGetEventData.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    xi.XGetEventData.restype = ctypes.c_int
    xi.XFreeEventData.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    xi.XFreeEventData.restype = None


class LinuxX11Watchdog:
    """IX2 raw-event monitor for an explicitly selected isolated X11 display.

    Forwards physical Escape and unexpected pointer motion as stop events,
    excludes only exact virtual devices passed by the caller, and fails closed
    on device hotplug, unresolved source devices and X connection loss.
    """

    name = "linux-x11-xi2"

    def __init__(
        self,
        display: str,
        *,
        virtual_devices: Iterable[VirtualDevice] = (),
        expected_motion: Callable[[int, int], bool] | None = None,
        libx11_path: str | None = None,
        libxi_path: str | None = None,
    ) -> None:
        if not isinstance(display, str) or not display.strip():
            raise WatchdogUnavailable("an explicit isolated X11 DISPLAY is required")
        self.display = display.strip()
        self.virtual_devices = tuple(virtual_devices)
        self.expected_motion = expected_motion
        self._libx11_path = libx11_path
        self._libxi_path = libxi_path
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._x11: Any = None
        self._xi: Any = None
        self._display_ptr: int | None = None
        self._xi_opcode = 0
        self._escape_keycode = 0
        self._devices: dict[int, tuple[str, int]] = {}
        self._refresh_requested = False
        self._closed = False
        self._started = False
        self._ready = threading.Event()
        self._setup_error: str | None = None
        self._fault: StopReason | None = None
        self._fault_detail: str | None = None
        self._supervisor: WatchdogSupervisor | None = None

    def _set_fault(self, reason: StopReason, detail: str) -> None:
        with self._lock:
            if self._fault is None:
                self._fault = reason
                self._fault_detail = detail
        supervisor = self._supervisor
        if supervisor is not None:
            supervisor.report_fault(reason, detail=detail)

    def _report_event(self, reason: StopReason, input_ns: int) -> None:
        supervisor = self._supervisor
        if supervisor is not None:
            supervisor.report_event(reason, input_ns=input_ns)

    def _load_libraries(self) -> tuple[Any, Any]:
        if self._libx11_path:
            x11 = _load_shared_library("DESKAGENT_LIBX11_PATH", [self._libx11_path], "X11")
        else:
            x11 = _load_shared_library("DESKAGENT_LIBX11_PATH", ["libX11.so.6", "libX11.so"], "X11")
        if self._libxi_path:
            xi = _load_shared_library("DESKAGENT_LIBXI_PATH", [self._libxi_path], "Xi")
        else:
            xi = _load_shared_library("DESKAGENT_LIBXI_PATH", ["libXi.so.6", "libXi.so"], "Xi")
        _configure_x11_prototypes(x11, xi)
        return x11, xi

    def _refresh_devices(self) -> None:
        x11, xi, display = self._x11, self._xi, self._display_ptr
        if display is None or xi is None:
            raise WatchdogUnavailable("X11 display is not connected")
        count = ctypes.c_int(0)
        infos = xi.XIQueryDevice(display, _XI_ALL_DEVICES, ctypes.byref(count))
        if not infos:
            raise WatchdogUnavailable("XIQueryDevice returned no device table")
        devices: dict[int, tuple[str, int]] = {}
        try:
            for index in range(int(count.value)):
                info = infos[index]
                raw_name = info.name.decode("utf-8", errors="replace") if info.name else ""
                devices[int(info.deviceid)] = (raw_name, int(info.use))
        finally:
            xi.XIFreeDeviceInfo(infos)
        del x11
        with self._lock:
            self._devices = devices
            self._refresh_requested = False

    def _install_selection(self, root: int) -> None:
        x11, xi, display = self._x11, self._xi, self._display_ptr
        if display is None:
            raise WatchdogUnavailable("X11 display is not connected")
        major = ctypes.c_int(2)
        minor = ctypes.c_int(0)
        xi.XIQueryVersion(display, ctypes.byref(major), ctypes.byref(minor))
        if major.value < 2:
            raise WatchdogUnavailable("XInput2 is not available on this display")
        opcode = ctypes.c_int(0)
        event = ctypes.c_int(0)
        error = ctypes.c_int(0)
        if not x11.XQueryExtension(
            display,
            b"XInputExtension",
            ctypes.byref(opcode),
            ctypes.byref(event),
            ctypes.byref(error),
        ):
            raise WatchdogUnavailable("XInputExtension is not available on this display")
        self._xi_opcode = int(opcode.value)

        def build_mask(deviceid: int, evtypes: Sequence[int]) -> tuple[_XIEventMask, Any]:
            size = max(evtypes) // 8 + 1
            buf = (ctypes.c_ubyte * size)()
            for evtype in evtypes:
                buf[evtype // 8] |= 1 << (evtype % 8)
            mask = _XIEventMask(
                deviceid=deviceid,
                mask_len=size,
                mask=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)),
            )
            return mask, buf

        raw_mask, raw_buf = build_mask(
            _XI_ALL_MASTER_DEVICES,
            (
                _XI_RAW_KEY_PRESS,
                _XI_RAW_KEY_RELEASE,
                _XI_RAW_BUTTON_PRESS,
                _XI_RAW_BUTTON_RELEASE,
                _XI_RAW_MOTION,
                _XI_RAW_TOUCH_BEGIN,
                _XI_RAW_TOUCH_UPDATE,
                _XI_RAW_TOUCH_END,
            ),
        )
        hierarchy_mask, hierarchy_buf = build_mask(_XI_ALL_DEVICES, (_XI_HIERARCHY_CHANGED,))
        masks = (_XIEventMask * 2)(raw_mask, hierarchy_mask)
        status = xi.XISelectEvents(display, root, masks, 2)
        del raw_buf, hierarchy_buf, raw_mask, hierarchy_mask
        if status != 0:
            raise WatchdogUnavailable("XISelectEvents rejected the raw-event mask")
        self._escape_keycode = int(x11.XKeysymToKeycode(display, _XK_ESCAPE))
        if self._escape_keycode == 0:
            raise WatchdogUnavailable("cannot map Escape on this X11 keymap")
        x11.XSync(display, 0)

    def _excluded(self, source_id: int) -> bool:
        with self._lock:
            device = self._devices.get(source_id)
        if device is None:
            return False
        name, use = device
        use_names = {
            1: "master_pointer",
            2: "master_keyboard",
            3: "slave_pointer",
            4: "slave_keyboard",
            5: "floating_slave",
        }
        use_name = use_names.get(use, "unknown")
        use_aliases = {
            "master": {"master_pointer", "master_keyboard"},
            "slave": {"slave_pointer", "slave_keyboard"},
            "pointer": {"master_pointer", "slave_pointer"},
            "keyboard": {"master_keyboard", "slave_keyboard"},
        }
        for configured in self.virtual_devices:
            if configured.device_id != source_id:
                continue
            if configured.name != name:
                continue
            if configured.use is not None:
                wanted = configured.use.strip().lower()
                allowed_uses = use_aliases.get(wanted, {wanted})
                if use_name not in allowed_uses:
                    continue
            return True
        return False

    def _known_source(self, source_id: int) -> bool:
        with self._lock:
            known = source_id in self._devices
        if known:
            return True
        try:
            self._refresh_devices()
        except Exception:
            return False
        with self._lock:
            return source_id in self._devices

    def _handle_raw_event(self, cookie: _XGenericEventCookie, now_ns: int) -> None:
        if not cookie.data:
            self._set_fault(StopReason.UNKNOWN_INPUT_ORIGIN, "raw_event_without_data")
            return
        raw = ctypes.cast(cookie.data, ctypes.POINTER(_XIRawEvent)).contents
        source_id = int(raw.sourceid) if raw.sourceid else int(raw.deviceid)
        if source_id == 0:
            self._set_fault(StopReason.UNKNOWN_INPUT_ORIGIN, "missing_source_device")
            return
        if not self._known_source(source_id):
            self._set_fault(StopReason.UNKNOWN_INPUT_ORIGIN, "unknown_source_device")
            return
        if self._excluded(source_id):
            return
        evtype = int(raw.evtype)
        if evtype == _XI_RAW_KEY_PRESS:
            if int(raw.detail) == self._escape_keycode:
                self._report_event(StopReason.USER_ESCAPE, now_ns)
            return
        if evtype in (_XI_RAW_MOTION, _XI_RAW_TOUCH_BEGIN, _XI_RAW_TOUCH_UPDATE, _XI_RAW_TOUCH_END):
            expected = self.expected_motion
            if expected is not None:
                try:
                    if expected(source_id, int(raw.detail)):
                        return
                except Exception:
                    self._set_fault(StopReason.UNKNOWN_INPUT_ORIGIN, "expected_motion_probe_failed")
                    return
            self._report_event(StopReason.POINTER_MOTION, now_ns)
            return

    def _loop(self) -> None:
        x11 = self._x11
        xi = self._xi
        display = self._display_ptr
        try:
            assert x11 is not None and xi is not None and display is not None
            root = int(x11.XDefaultRootWindow(display))
            self._refresh_devices()
            self._install_selection(root)
            with self._lock:
                self._ready.set()
            fd = int(x11.XConnectionNumber(display))
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            while not self._stop.is_set():
                with self._lock:
                    refresh = self._refresh_requested
                if refresh:
                    self._refresh_devices()
                ready = poller.poll(50)
                if ready:
                    for _fd, mask in ready:
                        if mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                            self._set_fault(StopReason.IPC_DISCONNECT, "x11_connection_closed")
                            return
                while int(x11.XPending(display)) > 0 and not self._stop.is_set():
                    buf = ctypes.create_string_buffer(256)
                    x11.XNextEvent(display, ctypes.cast(buf, ctypes.c_void_p))
                    event_type = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value
                    if event_type != _XI_GENERIC_EVENT:
                        continue
                    cookie_ptr = ctypes.cast(buf, ctypes.POINTER(_XGenericEventCookie))
                    cookie = cookie_ptr.contents
                    if cookie.extension != self._xi_opcode:
                        continue
                    now_ns = time.monotonic_ns()
                    if not xi.XGetEventData(display, cookie_ptr):
                        self._set_fault(StopReason.UNKNOWN_INPUT_ORIGIN, "event_data_unavailable")
                        continue
                    try:
                        cookie = cookie_ptr.contents
                        if cookie.evtype == _XI_HIERARCHY_CHANGED:
                            self._set_fault(StopReason.DEVICE_HOTPLUG, "xi2_hierarchy_changed")
                        elif cookie.evtype in (
                            _XI_RAW_KEY_PRESS,
                            _XI_RAW_KEY_RELEASE,
                            _XI_RAW_BUTTON_PRESS,
                            _XI_RAW_BUTTON_RELEASE,
                            _XI_RAW_MOTION,
                            _XI_RAW_TOUCH_BEGIN,
                            _XI_RAW_TOUCH_UPDATE,
                            _XI_RAW_TOUCH_END,
                        ):
                            self._handle_raw_event(cookie, now_ns)
                    finally:
                        xi.XFreeEventData(display, cookie_ptr)
        except Exception:
            if not self._closed:
                with self._lock:
                    if self._setup_error is None and not self._ready.is_set():
                        self._setup_error = "x11_setup_failed"
                self._set_fault(StopReason.IPC_DISCONNECT, "x11_loop_failed")
        finally:
            with self._lock:
                if not self._ready.is_set():
                    self._setup_error = self._setup_error or "x11_setup_failed"
                    self._ready.set()
            if self._display_ptr is not None and self._x11 is not None:
                with contextlib.suppress(Exception):
                    self._x11.XCloseDisplay(self._display_ptr)
            with self._lock:
                self._display_ptr = None

    def start(self, supervisor: WatchdogSupervisor) -> None:
        self._supervisor = supervisor
        try:
            self._x11, self._xi = self._load_libraries()
            display_ptr = self._x11.XOpenDisplay(self.display.encode("utf-8"))
            if not display_ptr:
                raise WatchdogUnavailable("could not open the isolated X11 display")
            with self._lock:
                self._display_ptr = int(display_ptr)
            self._thread = threading.Thread(
                target=self._loop,
                name="deskagent-x11-watchdog",
                daemon=True,
            )
            with self._lock:
                self._started = True
                self._closed = False
                self._ready.clear()
                self._setup_error = None
                self._fault = None
                self._fault_detail = None
                self._stop.clear()
            self._thread.start()
            if not self._ready.wait(2.0) or self._setup_error is not None:
                self.close()
                raise WatchdogUnavailable("isolated X11 XI2 monitor could not be initialized")
        except Exception:
            with self._lock:
                self._started = False
                self._closed = True
            raise

    def health(self) -> WatchdogHealth:
        with self._lock:
            thread = self._thread
            started = self._started
            closed = self._closed
            connected = self._display_ptr is not None
            ready = self._ready.is_set() and self._setup_error is None
            fault = self._fault
        alive = bool(thread is not None and thread.is_alive())
        healthy = started and not closed and connected and alive and ready and fault is None
        return WatchdogHealth(
            healthy=healthy,
            mode="x11",
            interception_reliable=healthy,
            device_hotplug_ok=healthy and fault is not StopReason.DEVICE_HOTPLUG,
            input_origin_known=healthy and fault is not StopReason.UNKNOWN_INPUT_ORIGIN,
            reason=fault.value if fault else None,
        )

    def revalidate(self) -> bool:
        with self._lock:
            thread = self._thread
            if not self._started or self._closed or thread is None or not thread.is_alive():
                return False
            self._fault = None
            self._fault_detail = None
            self._refresh_requested = True
        return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._thread = None
            self._started = False
            self._display_ptr = None


def _minimal_child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL"):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()})
    return env


class NativeInputMonitorBridge:
    """Portable JSON-lines boundary to the macOS-native input monitor (ticket 09).

    The native side is a Swift CGEventTap/IOHID bridge exposing physical Escape,
    unexpected pointer motion, hotplug, lock, suspend and heartbeat messages.
    Disconnecting, timing out, malformed protocol, an unauthorized handshake or
    a lost heartbeat fails closed.
    """

    name = "native-input-monitor"

    def __init__(
        self,
        command: Sequence[str] | str | None = None,
        *,
        env: Mapping[str, str] | None = None,
        handshake_timeout_ms: float = 2000.0,
        heartbeat_timeout_ms: float = 1000.0,
    ) -> None:
        if command is None:
            configured = os.environ.get("DESKAGENT_NATIVE_INPUT_MONITOR", "").strip()
            if not configured:
                raise WatchdogUnavailable("native input monitor command is not configured")
            command = configured
        if isinstance(command, str):
            import shlex

            parts = shlex.split(command)
        else:
            parts = list(command)
        if not parts or not all(isinstance(part, str) and part for part in parts):
            raise WatchdogUnavailable("native input monitor command is empty")
        self.command = tuple(parts)
        self.env = dict(env or {})
        self.handshake_timeout_s = max(0.05, handshake_timeout_ms / 1000.0)
        self.heartbeat_timeout_s = max(0.1, heartbeat_timeout_ms / 1000.0)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._process: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._supervisor: WatchdogSupervisor | None = None
        self._handshake = threading.Event()
        self._revalidated = threading.Event()
        self._handshake_ok = False
        self._handshake_error: str | None = None
        self._revalidated_ok = False
        self._started = False
        self._closing = False
        self._fault: StopReason | None = None
        self._fault_detail: str | None = None
        self._backend = ""
        self._flags = {
            "interception_reliable": False,
            "input_origin_known": False,
            "device_hotplug_ok": False,
        }
        self._last_heartbeat_ns: int | None = None
        self._release_handler: Callable[[HeldInputs], None] | None = None

    def _send(self, payload: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise WatchdogUnavailable("native monitor stdin is unavailable")
        line = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True) + "\n"
        with self._lock:
            process.stdin.write(line.encode("utf-8"))
            process.stdin.flush()

    def _fail(self, reason: StopReason, detail: str) -> None:
        with self._lock:
            if self._fault is None:
                self._fault = reason
                self._fault_detail = detail
        if not self._handshake.is_set():
            self._handshake_error = detail
            self._handshake_ok = False
            self._handshake.set()
        supervisor = self._supervisor
        if supervisor is not None and not self._closing:
            supervisor.report_fault(reason, detail=detail)

    def _release_held(self, held: HeldInputs) -> None:
        with contextlib.suppress(Exception):
            self._send(
                {
                    "v": NATIVE_MONITOR_PROTOCOL_VERSION,
                    "type": "release",
                    "keys": list(held.keys),
                    "buttons": list(held.buttons),
                }
            )

    def _handle_message(self, message: Any) -> None:
        if not isinstance(message, dict):
            self._fail(StopReason.WATCHDOG_LOST, "native_protocol_message")
            return
        version = message.get("v")
        if type(version) is not int or version != NATIVE_MONITOR_PROTOCOL_VERSION:
            self._fail(StopReason.WATCHDOG_LOST, "native_protocol_version")
            return
        kind = message.get("type")
        if type(kind) is not str:
            self._fail(StopReason.WATCHDOG_LOST, "native_protocol_type")
            return
        if not self._handshake.is_set():
            if kind != "hello":
                self._fail(StopReason.WATCHDOG_LOST, "native_missing_handshake")
                return
            backend = message.get("backend")
            authorized = message.get("input_monitoring_authorized") is True
            reliable = message.get("interception_reliable") is True
            origin_known = message.get("input_origin_known") is True
            hotplug_ok = message.get("device_hotplug_ok") is True
            if not isinstance(backend, str) or not backend.strip():
                self._handshake_error = "native_bad_backend"
                self._handshake.set()
                return
            if not (authorized and reliable and origin_known and hotplug_ok):
                self._handshake_error = "native_monitor_not_authorized_or_unreliable"
                self._handshake.set()
                return
            with self._lock:
                self._backend = backend.strip().lower()
                self._flags = {
                    "interception_reliable": reliable,
                    "input_origin_known": origin_known,
                    "device_hotplug_ok": hotplug_ok,
                }
                self._handshake_ok = True
                self._last_heartbeat_ns = time.monotonic_ns()
            self._handshake.set()
            return
        if kind == "heartbeat":
            with self._lock:
                self._last_heartbeat_ns = time.monotonic_ns()
            return
        if kind == "revalidated":
            with self._lock:
                self._revalidated_ok = message.get("ok") is True
                if self._revalidated_ok:
                    self._fault = None
                    self._fault_detail = None
                    self._flags["device_hotplug_ok"] = True
                    self._flags["input_origin_known"] = True
                    self._last_heartbeat_ns = time.monotonic_ns()
            self._revalidated.set()
            return
        if kind == "event":
            event_kind = message.get("kind")
            event_map: dict[str, tuple[StopReason, bool]] = {
                "escape": (StopReason.USER_ESCAPE, False),
                "motion": (StopReason.POINTER_MOTION, False),
                "pointer_motion": (StopReason.POINTER_MOTION, False),
                "hotplug": (StopReason.DEVICE_HOTPLUG, True),
                "unknown_origin": (StopReason.UNKNOWN_INPUT_ORIGIN, True),
                "lock": (StopReason.DISPLAY_LOCK, True),
                "suspend": (StopReason.SYSTEM_SUSPEND, True),
                "watchdog_lost": (StopReason.WATCHDOG_LOST, True),
                "ipc_disconnect": (StopReason.IPC_DISCONNECT, True),
            }
            if not isinstance(event_kind, str) or event_kind not in event_map:
                self._fail(StopReason.UNKNOWN_INPUT_ORIGIN, "native_unknown_event")
                return
            reason, is_fault = event_map[event_kind]
            now_ns = time.monotonic_ns()
            if is_fault:
                self._fail(reason, f"native_event_{event_kind}")
            else:
                supervisor = self._supervisor
                if supervisor is not None:
                    supervisor.report_event(reason, input_ns=now_ns)
            return
        self._fail(StopReason.WATCHDOG_LOST, "native_unknown_message")

    def _reader_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            self._fail(StopReason.IPC_DISCONNECT, "native_missing_stdout")
            return
        try:
            while not self._stop.is_set():
                raw = process.stdout.readline()
                if not raw:
                    if not self._closing:
                        self._fail(StopReason.IPC_DISCONNECT, "native_eof")
                    return
                if len(raw) > 65536:
                    self._fail(StopReason.WATCHDOG_LOST, "native_message_too_large")
                    return
                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._fail(StopReason.WATCHDOG_LOST, "native_invalid_json")
                    return
                self._handle_message(message)
        except Exception:
            if not self._closing:
                self._fail(StopReason.IPC_DISCONNECT, "native_reader_failed")
        finally:
            if not self._handshake.is_set():
                self._handshake_error = self._handshake_error or "native_no_handshake"
                self._handshake.set()

    def start(self, supervisor: WatchdogSupervisor) -> None:
        self._supervisor = supervisor
        try:
            process = subprocess.Popen(
                list(self.command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                start_new_session=True,
                env=_minimal_child_env(self.env),
            )
        except OSError as exc:
            raise WatchdogUnavailable("could not start native input monitor") from exc
        self._process = process
        self._thread = threading.Thread(
            target=self._reader_loop,
            name="deskagent-native-watchdog",
            daemon=True,
        )
        with self._lock:
            self._started = True
            self._closing = False
            self._handshake.clear()
            self._revalidated.clear()
            self._handshake_ok = False
            self._handshake_error = None
            self._fault = None
            self._fault_detail = None
            self._stop.clear()
        self._thread.start()
        if not self._handshake.wait(self.handshake_timeout_s):
            self.close()
            raise WatchdogUnavailable("native input monitor handshake timed out")
        if not self._handshake_ok or self._handshake_error:
            reason = self._handshake_error or "native_handshake_rejected"
            self._fail(StopReason.WATCHDOG_LOST, reason)
            self.close()
            raise WatchdogUnavailable("native input monitor handshake was rejected")
        try:
            self._send(
                {
                    "v": NATIVE_MONITOR_PROTOCOL_VERSION,
                    "type": "arm",
                    "epoch": supervisor.controller.epoch,
                }
            )
        except Exception as exc:
            self._fail(StopReason.IPC_DISCONNECT, "native_arm_failed")
            self.close()
            raise WatchdogUnavailable("native input monitor could not be armed") from exc
        self._release_handler = self._release_held
        supervisor.controller.register_release_handler(self._release_handler)

    def health(self) -> WatchdogHealth:
        with self._lock:
            process = self._process
            started = self._started
            closing = self._closing
            handshake_ok = self._handshake_ok
            fault = self._fault
            flags = dict(self._flags)
            last = self._last_heartbeat_ns
        alive = bool(process is not None and process.poll() is None)
        now = time.monotonic_ns()
        heartbeat_ok = last is not None and (now - last) <= int(self.heartbeat_timeout_s * 1e9)
        healthy = (
            started and not closing and handshake_ok and alive and fault is None and heartbeat_ok
        )
        reason = (
            fault.value
            if fault is not None
            else ("watchdog_timeout" if handshake_ok and not heartbeat_ok else None)
        )
        return WatchdogHealth(
            healthy=healthy,
            mode="native",
            interception_reliable=healthy and bool(flags.get("interception_reliable")),
            device_hotplug_ok=healthy and bool(flags.get("device_hotplug_ok")),
            input_origin_known=healthy and bool(flags.get("input_origin_known")),
            reason=reason,
        )

    def revalidate(self) -> bool:
        with self._lock:
            process = self._process
            if not self._started or self._closing or process is None or process.poll() is not None:
                return False
            self._revalidated.clear()
            self._revalidated_ok = False
        try:
            self._send({"v": NATIVE_MONITOR_PROTOCOL_VERSION, "type": "revalidate"})
        except Exception:
            self._fail(StopReason.IPC_DISCONNECT, "native_revalidate_send_failed")
            return False
        if not self._revalidated.wait(self.handshake_timeout_s):
            return False
        with self._lock:
            return self._revalidated_ok and self._fault is None

    def close(self) -> None:
        with self._lock:
            self._closing = True
            self._stop.set()
            process = self._process
            thread = self._thread
            handler = self._release_handler
            self._release_handler = None
        if handler is not None and self._supervisor is not None:
            self._supervisor.controller.unregister_release_handler(handler)
        if process is not None:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except Exception:
                pass
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError, ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=0.5)
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._process = None
            self._thread = None
            self._started = False
            self._handshake_ok = False


class ManagedTerminalWatchdog:
    """Foreground-terminal Ctrl+C plus local Unix-socket stop command."""

    name = "managed-terminal"

    def __init__(
        self,
        *,
        stop_socket_path: Path | None = None,
        stdin_fd: int | None = None,
        require_foreground_tty: bool = True,
    ) -> None:
        self.stop_socket_path = Path(stop_socket_path) if stop_socket_path is not None else None
        self.stdin_fd = stdin_fd
        self.require_foreground_tty = require_foreground_tty
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._supervisor: WatchdogSupervisor | None = None
        self._socket: socket.socket | None = None
        self._socket_path: Path | None = None
        self._owned_dir: Path | None = None
        self._read_fd: int | None = None
        self._write_fd: int | None = None
        self._previous_sigint: Any = None
        self._signal_installed = False
        self._threads: list[threading.Thread] = []
        self._started = False
        self._closed = False
        self._fault: StopReason | None = None
        self._fault_detail: str | None = None

    def _set_fault(self, reason: StopReason, detail: str) -> None:
        with self._lock:
            if self._fault is None:
                self._fault = reason
                self._fault_detail = detail
        supervisor = self._supervisor
        if supervisor is not None:
            supervisor.report_fault(reason, detail=detail)

    def start(self, supervisor: WatchdogSupervisor) -> None:
        self._supervisor = supervisor
        if self.require_foreground_tty:
            try:
                fd = self.stdin_fd if self.stdin_fd is not None else sys.stdin.fileno()
                if not os.isatty(fd) or os.tcgetpgrp(fd) != os.getpgrp():
                    raise WatchdogUnavailable(
                        "managed browser/tool mode requires a foreground terminal"
                    )
            except WatchdogUnavailable:
                raise
            except (OSError, ValueError) as exc:
                raise WatchdogUnavailable(
                    "managed mode cannot verify a foreground terminal"
                ) from exc
        if threading.current_thread() is not threading.main_thread():
            raise WatchdogUnavailable("Ctrl+C handler must be installed from the main thread")
        if self.stop_socket_path is not None:
            path = self.stop_socket_path
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                raise WatchdogUnavailable("local stop socket path already exists")
        else:
            owned = Path(tempfile.mkdtemp(prefix="deskagent-stop-"))
            os.chmod(owned, 0o700)
            self._owned_dir = owned
            path = owned / "stop.sock"
        self._socket_path = path
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            os.chmod(path, 0o600)
            server.listen(2)
            server.settimeout(0.1)
        except OSError as exc:
            server.close()
            if self._owned_dir is not None:
                with contextlib.suppress(OSError):
                    self._owned_dir.rmdir()
                self._owned_dir = None
            raise WatchdogUnavailable("could not create local stop command socket") from exc
        self._socket = server
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        self._read_fd = read_fd
        self._write_fd = write_fd

        def _on_sigint(_signum: int, _frame: Any) -> None:
            fd = self._write_fd
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.write(fd, b"c")

        try:
            self._previous_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _on_sigint)
            self._signal_installed = True
        except (OSError, ValueError) as exc:
            self._cleanup_resources()
            raise WatchdogUnavailable("could not install Ctrl+C handler") from exc
        self._stop.clear()
        with self._lock:
            self._started = True
            self._closed = False
            self._fault = None
            self._fault_detail = None
        sig_thread = threading.Thread(
            target=self._signal_loop, name="deskagent-sigint-watchdog", daemon=True
        )
        sock_thread = threading.Thread(
            target=self._socket_loop, name="deskagent-stop-socket", daemon=True
        )
        self._threads = [sig_thread, sock_thread]
        sig_thread.start()
        sock_thread.start()

    def _signal_loop(self) -> None:
        read_fd = self._read_fd
        if read_fd is None:
            return
        try:
            while not self._stop.is_set():
                ready, _, _ = select.select([read_fd], [], [], 0.05)
                if not ready:
                    continue
                try:
                    data = os.read(read_fd, 64)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if data:
                    supervisor = self._supervisor
                    if supervisor is not None:
                        supervisor.report_event(StopReason.CTRL_C, input_ns=time.monotonic_ns())
        except Exception:
            if not self._closed:
                self._set_fault(StopReason.WATCHDOG_LOST, "sigint_reader_failed")

    def _socket_loop(self) -> None:
        server = self._socket
        if server is None:
            return
        try:
            while not self._stop.is_set():
                try:
                    conn, _addr = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    raise
                try:
                    conn.settimeout(0.2)
                    data = conn.recv(4096)
                    if data:
                        parsed: Any = None
                        try:
                            parsed = json.loads(data.decode("utf-8").strip())
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            parsed = None
                        command = parsed.get("command") if isinstance(parsed, dict) else None
                        kind = parsed.get("type") if isinstance(parsed, dict) else None
                        if command == "stop" or kind == "stop" or data.strip() == b"stop":
                            supervisor = self._supervisor
                            if supervisor is not None:
                                supervisor.report_event(
                                    StopReason.STOP_COMMAND,
                                    input_ns=time.monotonic_ns(),
                                )
                finally:
                    conn.close()
        except Exception:
            if not self._closed:
                self._set_fault(StopReason.WATCHDOG_LOST, "stop_socket_failed")

    def health(self) -> WatchdogHealth:
        with self._lock:
            started = self._started
            closed = self._closed
            fault = self._fault
            threads = list(self._threads)
            path = self._socket_path
        threads_ok = bool(threads) and all(thread.is_alive() for thread in threads)
        healthy = (
            started
            and not closed
            and fault is None
            and threads_ok
            and path is not None
            and path.exists()
        )
        return WatchdogHealth(
            healthy=healthy,
            mode="managed",
            foreground_terminal=healthy and self.require_foreground_tty,
            sigint_handler=healthy and self._signal_installed,
            local_stop_command=healthy and self._socket is not None,
            reason=fault.value if fault else None,
        )

    def revalidate(self) -> bool:
        with self._lock:
            started = self._started
            closed = self._closed
            threads = list(self._threads)
            self._fault = None
            self._fault_detail = None
        if not started or closed or not threads:
            return False
        if not all(thread.is_alive() for thread in threads):
            return False
        return self.health().healthy

    def _cleanup_resources(self) -> None:
        if self._signal_installed:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGINT, self._previous_sigint)
            self._signal_installed = False
        for attr in ("_read_fd", "_write_fd"):
            fd = getattr(self, attr)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
                setattr(self, attr, None)
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=0.5)
        self._threads = []
        if self._socket is not None:
            with contextlib.suppress(OSError):
                self._socket.close()
            self._socket = None
        if self._socket_path is not None:
            with contextlib.suppress(OSError):
                self._socket_path.unlink(missing_ok=True)
            self._socket_path = None
        if self._owned_dir is not None:
            with contextlib.suppress(OSError):
                self._owned_dir.rmdir()
            self._owned_dir = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._started = False
            self._stop.set()
        self._cleanup_resources()

    @property
    def stop_path(self) -> Path | None:
        with self._lock:
            return self._socket_path


def send_local_stop_command(
    socket_path: Path | str,
    *,
    timeout_s: float = 1.0,
) -> None:
    """Send the local stop command over an owner-only Unix socket."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(max(0.05, timeout_s))
    try:
        client.connect(str(socket_path))
        client.sendall(b'{"v":1,"type":"stop","command":"stop"}\n')
    except OSError as exc:
        raise WatchdogUnavailable("local stop command could not be delivered") from exc
    finally:
        client.close()


def create_platform_watchdog(
    *,
    display: str | None = None,
    native_command: Sequence[str] | str | None = None,
    stop_socket_path: Path | None = None,
) -> WatchdogSource:
    """Create a platform watchdog source without starting or importing side effects."""
    system = platform.system()
    if system == "Darwin":
        return NativeInputMonitorBridge(native_command)
    if system == "Linux":
        if display is not None:
            return LinuxX11Watchdog(display)
        return ManagedTerminalWatchdog(stop_socket_path=stop_socket_path)
    raise WatchdogUnavailable(f"no supported input watchdog on {system}")
