"""Independent verification, bounded polling and matching-event waits.

Verification never advances on planner text, driver prose, a stale verdict or
an image hash.  Only a fresh trusted ``Verdict`` with the exact deterministic
``check_id``, a non-null safe ``evidence_ref`` and a monotonic timestamp at or
after the dispatch boundary can satisfy a check.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..contracts.errors import ContractError, DeskAgentError, ErrorCode, StopRequested
from ..contracts.ports import Clock, Driver, Registry
from ..contracts.types import Check, CheckOp, Task, Verdict, VerdictState, is_opaque_id


class DeadlineExceeded(DeskAgentError):
    """A bounded wait reached its monotonic deadline and cancelled its work."""

    code = ErrorCode.TIMEOUT

    def __init__(self, reason: str = "deadline_elapsed") -> None:
        super().__init__(reason)
        self.reason = reason


__all__ = [
    "DEFAULT_EVENT_KINDS",
    "FRESH_READ_NS",
    "IMAGE_ONLY_FIELDS",
    "NAVIGATION_WAIT_NS",
    "POLL_DELAYS_MS",
    "STALE_OBSERVATION_NS",
    "VERIFY_WAIT_NS",
    "BoundedEventBus",
    "DeadlineExceeded",
    "VerificationEvent",
    "VerificationResult",
    "defer_call",
    "expected_check_id",
    "is_image_only_check",
    "is_navigation_check",
    "run_bounded",
    "validate_check",
    "validate_verdict",
    "verify_checks",
]

POLL_DELAYS_MS: tuple[int, ...] = (50, 100, 200, 400)
VERIFY_WAIT_NS = 2_000_000_000
NAVIGATION_WAIT_NS = 5_000_000_000
FRESH_READ_NS = 250_000_000
STALE_OBSERVATION_NS = 5_000_000_000
DEFAULT_EVENT_KINDS = frozenset({"state_changed", "commit_settled", "navigation"})
IMAGE_ONLY_FIELDS = frozenset(
    {
        "image",
        "image_hash",
        "screenshot",
        "screenshot_hash",
        "visual_hash",
        "pixel_hash",
        "frame_hash",
        "phash",
        "ssim",
    }
)
_NAVIGATION_TOKENS = (
    "nav",
    "url",
    "route",
    "location",
    "href",
    "page",
    "title",
    "path",
    "window",
)


def expected_check_id(check: Check) -> str:
    """Deterministic check id shared with concrete readers."""
    candidate = f"{check.reader}.{check.field}"
    if is_opaque_id(candidate):
        return candidate
    return "check." + hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:16]


def is_image_only_check(check: Check) -> bool:
    """True when a check is based only on an image/hash equality heuristic."""
    field_names = {check.field.lower(), check.reader.lower()}
    if field_names & IMAGE_ONLY_FIELDS:
        return True
    tokens: set[str] = set()
    for value in field_names:
        tokens.update(part for part in value.replace("-", "_").split("_") if part)
    return bool(tokens & IMAGE_ONLY_FIELDS) and bool(
        tokens & {"image", "screenshot", "pixel", "visual", "frame", "hash"}
    )


def is_navigation_check(check: Check) -> bool:
    """Conservative heuristic for checks that may follow navigation."""
    haystack = " ".join((check.reader, check.field, check.subject, check.op.value)).lower()
    return any(token in haystack for token in _NAVIGATION_TOKENS)


def validate_check(check: Check, task: Task, registry: Registry | None) -> str | None:
    """Return a safe invalid-check reason or ``None`` when trusted."""
    raw_check: Any = check
    if not isinstance(raw_check, Check):
        return "invalid_check"
    if is_image_only_check(check):
        return "image_hash_is_not_evidence"
    expected_slot = check.expected_slot
    if check.op == CheckOp.EQ or check.op == CheckOp.CONTAINS:
        if expected_slot is None or expected_slot not in task.slots:
            return "check_expected_slot_missing"
    elif expected_slot is not None:
        return "check_expected_slot_unexpected"
    if registry is not None:
        try:
            reader = registry.get_reader(check.reader)
        except Exception:
            return "check_reader_unavailable"
        if reader is None:
            return "check_reader_not_registered"
        try:
            field_ok = check.field in reader.fields or registry.has_field(check.field)
        except Exception:
            return "check_field_unavailable"
        if not field_ok:
            return "check_field_not_registered"
    return None


def validate_verdict(
    verdict: Any,
    check: Check,
    *,
    not_before_ns: int | None,
    now_ns: int,
    require_pass: bool = True,
) -> tuple[bool, str, Verdict | None]:
    """Validate one verdict's identity, freshness and affirmative evidence."""
    if not isinstance(verdict, Verdict):
        return False, "reader_invalid_verdict", None
    if verdict.check_id != expected_check_id(check):
        return False, "verdict_check_id_mismatch", verdict
    if type(verdict.observed_ns) is not int or verdict.observed_ns < 0:
        return False, "verdict_timestamp_invalid", verdict
    if not_before_ns is not None and verdict.observed_ns < not_before_ns:
        return False, "stale_verdict", verdict
    if verdict.observed_ns > now_ns:
        return False, "future_verdict", verdict
    if is_image_only_check(check):
        return False, "image_hash_is_not_evidence", verdict
    if require_pass:
        if verdict.state != VerdictState.PASS:
            return False, f"reader_{verdict.state.value}", verdict
        if verdict.evidence_ref is None:
            return False, "verdict_missing_evidence_ref", verdict
    return True, "ok", verdict


@dataclass(frozen=True)
class VerificationEvent:
    """One bounded event used to wake verification early."""

    seq: int
    kind: str
    fields: Mapping[str, Any] = field(default_factory=dict)
    at_ns: int = 0


class BoundedEventBus:
    """Small bounded async event bus (bounded history, no unbounded queues)."""

    def __init__(self, *, maxsize: int = 64, clock: Clock | None = None) -> None:
        if type(maxsize) is not int or maxsize < 1:
            raise ValueError("event bus maxsize must be positive")
        self.maxsize = maxsize
        self._clock = clock
        self._events: deque[VerificationEvent] = deque(maxlen=maxsize)
        self._seq = 0
        self._cond: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._notify_tasks: set[asyncio.Task[Any]] = set()

    @property
    def latest_seq(self) -> int:
        return self._seq

    def _now_ns(self) -> int:
        if self._clock is not None:
            return int(self._clock.now_ns())
        return time.monotonic_ns()

    def _append(self, kind: str, fields: Mapping[str, Any] | None) -> VerificationEvent:
        self._seq += 1
        event = VerificationEvent(
            seq=self._seq,
            kind=str(kind),
            fields=dict(fields or {}),
            at_ns=self._now_ns(),
        )
        self._events.append(event)
        return event

    def _notify(self) -> None:
        cond = self._cond
        loop = self._loop
        if cond is None or loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._wake)

    def _wake(self) -> None:
        cond = self._cond
        if cond is None:
            return
        task = asyncio.current_task()
        if task is None:
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._notify_cond())
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def _notify_cond(self) -> None:
        cond = self._cond
        if cond is None:
            return
        async with cond:
            cond.notify_all()

    def publish_nowait(
        self, kind: str, fields: Mapping[str, Any] | None = None
    ) -> VerificationEvent:
        event = self._append(kind, fields)
        self._notify()
        return event

    async def publish(
        self, kind: str, fields: Mapping[str, Any] | None = None
    ) -> VerificationEvent:
        loop = asyncio.get_running_loop()
        self._loop = loop
        if self._cond is None:
            self._cond = asyncio.Condition()
        event = self._append(kind, fields)
        async with self._cond:
            self._cond.notify_all()
        return event

    def publish_threadsafe(
        self, kind: str, fields: Mapping[str, Any] | None = None
    ) -> VerificationEvent | None:
        event = self._append(kind, fields)
        self._notify()
        return event

    def snapshot(self) -> tuple[VerificationEvent, ...]:
        return tuple(self._events)

    async def wait_for(
        self,
        kinds: Collection[str],
        *,
        since_seq: int = 0,
        timeout_ns: int,
        clock: Clock | None = None,
        run_id: str | None = None,
        target: str | None = None,
    ) -> VerificationEvent | None:
        if timeout_ns <= 0:
            return None
        loop = asyncio.get_running_loop()
        self._loop = loop
        if self._cond is None:
            self._cond = asyncio.Condition()
        cond = self._cond
        source_clock = clock if clock is not None else self._clock
        timeout_s = max(0.0, timeout_ns / 1_000_000_000.0)
        wall_deadline = loop.time() + timeout_s

        def _match() -> VerificationEvent | None:
            for event in self._events:
                if event.seq <= since_seq or event.kind not in kinds:
                    continue
                if run_id is not None and event.fields.get("run_id") != run_id:
                    continue
                if target is not None and event.fields.get("target") != target:
                    continue
                return event
            return None

        found = _match()
        if found is not None:
            return found
        async with cond:
            while True:
                found = _match()
                if found is not None:
                    return found
                remaining = wall_deadline - loop.time()
                if remaining <= 0:
                    return None
                timeout = remaining
                if source_clock is not None:
                    # Keep real waiting bounded when a fake clock never advances.
                    timeout = min(remaining, max(0.001, timeout_s))
                try:
                    await asyncio.wait_for(cond.wait(), timeout=timeout)
                except TimeoutError:
                    return _match()


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of bounded independent verification."""

    ok: bool
    state: str
    reason: str
    verdicts: tuple[Verdict, ...] = ()
    attempts: int = 0
    elapsed_ns: int = 0
    errors: tuple[str, ...] = ()
    requires_observation: bool = False
    evidence_refs: tuple[str, ...] = ()
    wake_source: str = "none"


def _poll_delay_ms(attempt_index: int) -> int:
    # attempt 0 is immediate; waits before attempt 1..n use 50/100/200/400...
    index = attempt_index - 1
    if index < len(POLL_DELAYS_MS):
        return POLL_DELAYS_MS[index]
    return POLL_DELAYS_MS[-1]


def _max_attempts(wait_ns: int) -> int:
    elapsed_ms = 0
    attempt = 1
    while elapsed_ms < math.ceil(wait_ns / 1_000_000):
        elapsed_ms += _poll_delay_ms(attempt)
        attempt += 1
    return attempt


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _read_with_driver(
    driver: Driver | None,
    driver_resolver: Callable[[Check], Driver] | None,
    check: Check,
    deadline_ns: int,
) -> Any:
    actual = driver_resolver(check) if driver_resolver is not None else driver
    if actual is None:
        raise ContractError("verification requires a driver")
    return await _maybe_await(actual.read(check, deadline_ns))


async def _cancel_task_bounded(task: asyncio.Task[Any], *, grace_s: float = 0.25) -> None:
    """Cancel a task and await its cleanup only for a bounded grace period."""
    if task.done():
        if not task.cancelled():
            with contextlib.suppress(BaseException):
                task.exception()
        return
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=max(0.0, grace_s))
    except (TimeoutError, asyncio.CancelledError, BaseException):
        if not task.done():
            # Detach a task that ignored cancellation without waiting forever.
            task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        return
    if task.done() and not task.cancelled():
        with contextlib.suppress(BaseException):
            task.exception()


async def _as_coro(awaitable: Any) -> Any:
    if inspect.isawaitable(awaitable):
        return await awaitable
    return awaitable


async def defer_call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke a callback inside the bounded task so cancelling leaks nothing."""
    result = function(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def run_bounded(
    awaitable: Any,
    *,
    clock: Clock,
    deadline_ns: int,
    reason: str = "deadline_elapsed",
    controller: Any | None = None,
    epoch: int | None = None,
    cancel_grace_s: float = 0.25,
    poll_s: float = 0.01,
) -> Any:
    """Await work with real stop/timer interruption; cancel and clean up bounded.

    Unlike a post-return clock check this actually races the operation against
    the stop latch and monotonic deadline, cancelling a blocked provider,
    precheck, observation or reader at expiry. Work that completes immediately
    is returned so caller post-checks (for example a FakeClock advanced by a
    synchronous callback) still decide expiry semantics.
    """
    if controller is not None:
        try:
            controller.require_active(epoch)
        except StopRequested:
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            raise
    work = asyncio.create_task(_as_coro(awaitable))
    stop_task: asyncio.Task[Any] | None = None
    if controller is not None:
        stop_task = asyncio.create_task(controller.wait_stopped())
    try:
        # Let immediately-ready work run once before enforcing a deadline that
        # may equal "now" (for example an instant FakeClock no-op read).
        await asyncio.sleep(0)
        while True:
            if work.done():
                try:
                    return work.result()
                except asyncio.CancelledError as exc:
                    raise StopRequested("operation cancelled") from exc
            if controller is not None:
                try:
                    controller.require_active(epoch)
                except StopRequested:
                    await _cancel_task_bounded(work, grace_s=cancel_grace_s)
                    raise
            if clock.now_ns() > deadline_ns:
                await _cancel_task_bounded(work, grace_s=cancel_grace_s)
                raise DeadlineExceeded(reason)
            remaining_ns = deadline_ns - clock.now_ns()
            wait_s = min(max(remaining_ns / 1_000_000_000.0, 0.0005), poll_s)
            waiters: set[asyncio.Task[Any]] = {work}
            if stop_task is not None and not stop_task.done():
                waiters.add(stop_task)
            try:
                done, _pending = await asyncio.wait(
                    waiters, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED
                )
            except asyncio.CancelledError:
                await _cancel_task_bounded(work, grace_s=cancel_grace_s)
                raise
            if work in done:
                try:
                    return work.result()
                except asyncio.CancelledError as exc:
                    raise StopRequested("operation cancelled") from exc
            if stop_task is not None and stop_task in done:
                await _cancel_task_bounded(work, grace_s=cancel_grace_s)
                raise StopRequested("stop_latched")
    finally:
        if stop_task is not None:
            if not stop_task.done():
                stop_task.cancel()
            with contextlib.suppress(BaseException):
                await stop_task


async def verify_checks(
    checks: Sequence[Check],
    *,
    driver: Driver | None = None,
    driver_resolver: Callable[[Check], Driver] | None = None,
    driver_for_check: Callable[[Check], Driver] | None = None,
    task: Task,
    registry: Registry | None,
    clock: Clock,
    controller: Any | None = None,
    not_before_ns: int | None,
    deadline_ns: int | None = None,
    deadline_reason: str = "verification_timeout",
    wait_ns: int = VERIFY_WAIT_NS,
    navigation: bool = False,
    navigation_predicate: Callable[[Check], bool] | None = None,
    attempt_once: bool = False,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    event_bus: BoundedEventBus | None = None,
    event_kinds: Collection[str] = DEFAULT_EVENT_KINDS,
    event_run_id: str | None = None,
    event_target: str | None = None,
    max_signal_reads: int = 32,
    on_poll: Callable[[int], Any] | None = None,
) -> VerificationResult:
    """Wait on matching events then poll 50/100/200/400 ms up to 2 s (5 s nav)."""
    check_list = tuple(checks)
    resolver = driver_resolver if driver_resolver is not None else driver_for_check
    if not check_list:
        return VerificationResult(
            ok=False,
            state="unknown",
            reason="no_verification_checks",
            errors=("no_verification_checks",),
        )
    invalid: list[str] = []
    requires_observation = False
    for check in check_list:
        reason = validate_check(check, task, registry)
        if reason is not None:
            invalid.append(reason)
            if reason == "image_hash_is_not_evidence":
                requires_observation = True
    if invalid:
        return VerificationResult(
            ok=False,
            state="invalid",
            reason=invalid[0],
            errors=tuple(invalid),
            requires_observation=requires_observation,
        )
    if navigation_predicate is not None:
        navigation = navigation or any(navigation_predicate(check) for check in check_list)
    if not navigation and any(is_navigation_check(check) for check in check_list):
        navigation = True
    effective_wait = max(0, wait_ns if not navigation else max(wait_ns, NAVIGATION_WAIT_NS))
    if attempt_once:
        effective_wait = 0
    started = clock.now_ns()
    end_ns = started + effective_wait
    if deadline_ns is not None:
        end_ns = min(end_ns, deadline_ns)
    max_attempts = 1 if attempt_once else _max_attempts(effective_wait)
    sleep_fn = sleep if sleep is not None else asyncio.sleep
    last_verdicts: list[Verdict] = []
    last_errors: list[str] = []
    last_state = "unknown"
    last_reason = "verification_unknown"
    event_seq = event_bus.latest_seq if event_bus is not None else 0
    attempts = 0
    poll_index = 0
    signal_reads = 0
    last_wake_source = "immediate"
    while True:
        if attempts > 0:
            now = clock.now_ns()
            if now >= end_ns or now > (deadline_ns if deadline_ns is not None else end_ns):
                break
            if poll_index >= max_attempts:
                break
            delay_ms = _poll_delay_ms(poll_index)
            remaining_ns = max(0, end_ns - now)
            if deadline_ns is not None:
                remaining_ns = min(remaining_ns, max(0, deadline_ns - now))
            if remaining_ns <= 0:
                break
            delay_ns = min(delay_ms * 1_000_000, remaining_ns)
            woke = False
            if event_bus is not None and delay_ns > 0 and signal_reads < max_signal_reads:
                event = await event_bus.wait_for(
                    event_kinds,
                    since_seq=event_seq,
                    timeout_ns=delay_ns,
                    clock=clock,
                    run_id=event_run_id,
                    target=event_target,
                )
                if event is not None:
                    # Drain queued bursts into a single reread while preserving
                    # any event published after this wake.
                    event_seq = max(event.seq, event_bus.latest_seq)
                    woke = True
                    signal_reads += 1
                    last_wake_source = "signal"
                else:
                    last_wake_source = "poll"
            else:
                await sleep_fn(delay_ns / 1_000_000_000.0)
                last_wake_source = "poll"
            if not woke:
                poll_index += 1
        else:
            poll_index = 1
        attempts += 1
        if on_poll is not None:
            await _maybe_await(on_poll(attempts))
        now = clock.now_ns()
        if attempt_once and deadline_ns is not None:
            read_deadline = min(deadline_ns, max(now + 1, deadline_ns))
        else:
            read_deadline = max(
                now,
                min(end_ns, deadline_ns if deadline_ns is not None else end_ns),
            )
        verdicts: list[Verdict] = []
        errors: list[str] = []
        all_pass = True
        any_fail = False
        any_unknown = False
        for check in check_list:
            try:
                raw = await run_bounded(
                    _read_with_driver(
                        driver,
                        resolver,
                        check,
                        read_deadline,
                    ),
                    clock=clock,
                    deadline_ns=max(read_deadline, now),
                    reason=deadline_reason,
                    controller=controller,
                )
            except StopRequested:
                raise
            except DeadlineExceeded as exc:
                if exc.reason in ("wall_limit_exceeded", "budget_exhausted"):
                    raise
                all_pass = False
                any_unknown = True
                errors.append("reader_timeout")
                continue
            except Exception:
                all_pass = False
                any_unknown = True
                errors.append("reader_unavailable")
                continue
            ok, reason, verdict = validate_verdict(
                raw,
                check,
                not_before_ns=not_before_ns,
                now_ns=clock.now_ns(),
                require_pass=True,
            )
            if isinstance(verdict, Verdict):
                verdicts.append(verdict)
            if ok and verdict is not None:
                continue
            all_pass = False
            errors.append(reason)
            if reason in (
                "reader_fail",
                "verdict_check_id_mismatch",
                "stale_verdict",
                "future_verdict",
            ) or reason.startswith("reader_"):
                any_fail = True
            if reason == "image_hash_is_not_evidence":
                requires_observation = True
            any_unknown = True
        last_verdicts = verdicts
        last_errors = errors
        if all_pass and len(verdicts) == len(check_list):
            evidence = tuple(
                verdict.evidence_ref for verdict in verdicts if verdict.evidence_ref is not None
            )
            return VerificationResult(
                ok=True,
                state="pass",
                reason="verified",
                verdicts=tuple(verdicts),
                attempts=attempts,
                elapsed_ns=max(0, clock.now_ns() - started),
                errors=(),
                requires_observation=False,
                evidence_refs=evidence,
                wake_source=last_wake_source,
            )
        if (any_fail and not any_unknown and attempt_once) or (any_fail and not any_unknown):
            last_state = "fail"
            last_reason = errors[0] if errors else "verification_failed"
        elif errors and all(
            err in ("reader_fail", "verdict_check_id_mismatch", "stale_verdict", "future_verdict")
            for err in errors
        ):
            last_state = "fail"
            last_reason = errors[0]
        else:
            last_state = "unknown"
            last_reason = errors[0] if errors else "verification_unknown"
        if attempt_once:
            break
        if clock.now_ns() >= end_ns:
            break
        if deadline_ns is not None and clock.now_ns() >= deadline_ns:
            break
    if poll_index >= max_attempts and clock.now_ns() < end_ns and not attempt_once:
        last_reason = (
            last_reason if last_reason != "verification_unknown" else "verification_timeout"
        )
    return VerificationResult(
        ok=False,
        state=last_state if last_state == "fail" else "timeout",
        reason=last_reason,
        verdicts=tuple(last_verdicts),
        attempts=attempts,
        elapsed_ns=max(0, clock.now_ns() - started),
        errors=tuple(last_errors),
        requires_observation=requires_observation,
    )
