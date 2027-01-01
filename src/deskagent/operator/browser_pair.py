"""Isolated two-worker browser search coordinator (CU-24).

Runs at most two concurrent scoped browser searches under one parent
``StopController``.  Each worker owns a distinct ``BrowserDriver``,
``BrowserSession`` (temporary profile directory, loopback allowlist proxy,
context, cookies and tab UUID), ``StopController``, ``PermitAuthority``,
``BrowserRegistry``, reader instances, ``run_id``, ``Scope`` and origin
allowlist.  Nothing mutable is shared between workers.

Off by default: neither the prompt bar nor the single-task ``OperatorSession``
imports or enables this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts.actions import ResultStatus, Step, StepArg, StepOp
from ..contracts.errors import DeskAgentError, ErrorCode, StopRequested
from ..contracts.types import (
    Check,
    JsonScalar,
    Observation,
    Scope,
    Slot,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
)
from ..drivers.browser import (
    DEFAULT_ASSERTION_WAIT_MS,
    DEFAULT_TARGET_WAIT_MS,
    BrowserBlockedError,
    BrowserDriver,
    BrowserReader,
    BrowserRegistry,
    BrowserTimeout,
    BrowserUnavailableError,
    SiteProfile,
    load_orders_profile,
    site_profile_path,
)
from ..safety import (
    ApprovalError,
    PermitAuthority,
    PermitError,
    PolicyDenied,
    PolicyProfile,
    StopController,
    StopReason,
    authorize,
    classify,
    load_profile,
)

__all__ = [
    "MAX_BROWSER_WORKERS",
    "BrowserPair",
    "BrowserPairConfigError",
    "BrowserPairError",
    "BrowserPairLimitError",
    "BrowserSearchResult",
    "BrowserSearchSpec",
    "BrowserSearchWorker",
]

MAX_BROWSER_WORKERS = 2
_WORKER_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_DEFAULT_CLEANUP_TIMEOUT_S = 5.0


async def _finish(task: asyncio.Task[None]) -> None:
    """Wait until *task* is done, even if the caller is cancelled meanwhile.

    *task* must end by itself. A cancellation is passed on afterwards.
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    if cancelled:
        raise asyncio.CancelledError


class BrowserPairError(DeskAgentError):
    """Base error for isolated browser pair orchestration."""

    code = ErrorCode.INVALID


class BrowserPairLimitError(BrowserPairError):
    """Raised immediately when a third worker is requested (never queued)."""

    code = ErrorCode.REFUSAL


class BrowserPairConfigError(BrowserPairError):
    """Raised when a worker spec is invalid or attempts to share mutable state."""

    code = ErrorCode.INVALID


@dataclass(frozen=True)
class BrowserSearchSpec:
    """Typed specification for one isolated browser search worker."""

    label: str
    scope: Scope
    query: str
    checks: tuple[Check, ...]
    start_url: str | None = None
    start_path: str = "/"
    query_role: str = "textbox"
    query_label: str = "Search orders"
    search_role: str = "button"
    search_label: str = "Search"
    site_profile: SiteProfile | None = None
    policy_profile: PolicyProfile | None = None
    readers_factory: Callable[[], Mapping[str, BrowserReader]] | None = None
    extra_slots: Mapping[str, JsonScalar] = field(default_factory=dict)
    headless: bool = True
    target_wait_ms: int = DEFAULT_TARGET_WAIT_MS
    assertion_wait_ms: int = DEFAULT_ASSERTION_WAIT_MS
    deadline_ms: int = 15000
    upstream_overrides: Mapping[str, str] = field(default_factory=dict)
    window_frame: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not _WORKER_LABEL_RE.fullmatch(self.label):
            raise BrowserPairConfigError("worker label must match ^[a-z0-9][a-z0-9_-]{0,31}$")
        if not isinstance(self.scope, Scope):
            raise BrowserPairConfigError("worker scope must be a Scope")
        if not self.scope.origins:
            raise BrowserPairConfigError("worker scope must declare at least one origin")
        if not isinstance(self.query, str) or not self.query.strip():
            raise BrowserPairConfigError("worker query must be non-empty text")
        if not self.checks or any(not isinstance(item, Check) for item in self.checks):
            raise BrowserPairConfigError("worker must declare at least one trusted Check")
        object.__setattr__(self, "checks", tuple(self.checks))
        if type(self.headless) is not bool:
            raise BrowserPairConfigError("headless must be a boolean")
        if type(self.deadline_ms) is not int or self.deadline_ms <= 0:
            raise BrowserPairConfigError("deadline_ms must be a positive integer")
        if type(self.target_wait_ms) is not int or self.target_wait_ms <= 0:
            raise BrowserPairConfigError("target_wait_ms must be a positive integer")
        if type(self.assertion_wait_ms) is not int or self.assertion_wait_ms <= 0:
            raise BrowserPairConfigError("assertion_wait_ms must be a positive integer")
        object.__setattr__(self, "extra_slots", dict(self.extra_slots))
        object.__setattr__(self, "upstream_overrides", dict(self.upstream_overrides))


@dataclass(frozen=True)
class BrowserSearchResult:
    """Sanitized outcome of one isolated browser search.

    Never carries cookies, page text, labels, URLs with query strings, or
    temporary profile contents.
    """

    worker: str
    status: str
    error_code: str | None
    tab_id: str | None
    run_id: str
    query: str
    verdicts: tuple[Verdict, ...]
    receipt_ids: tuple[str, ...]
    profile_clean: bool
    cleanup_error: str | None = None


def _build_task(scope: Scope, spec: BrowserSearchSpec, *, query: str | None = None) -> Task:
    active_query = spec.query if query is None else query
    slots: dict[str, Slot] = {
        "query": Slot.model_validate({"kind": "text", "value": active_query, "origin": "user"})
    }
    for name, value in spec.extra_slots.items():
        if name == "query":
            raise BrowserPairConfigError("extra_slots must not overwrite query")
        if type(value) is bool:
            kind = "bool"
        elif type(value) is int:
            kind = "int"
        elif isinstance(value, str):
            kind = "text"
        else:
            raise BrowserPairConfigError(f"unsupported extra_slot type for {name!r}")
        slots[name] = Slot.model_validate({"kind": kind, "value": value, "origin": "user"})
    return Task.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "profile": "orders" if spec.site_profile is None else spec.site_profile.id,
            "goal": f"Isolated browser search for {spec.label}",
            "scope_id": scope.id,
            "slots": slots,
            "checks": list(spec.checks),
            "allow": [],
            "deadline_ms": spec.deadline_ms,
        }
    )


def _find_unique_ref(obs: Observation, *, role: str, label: str) -> str | None:
    matches = [node.ref for node in obs.nodes if node.role == role and node.label == label]
    if len(matches) != 1:
        return None
    return matches[0]


def _step_failure(status: ResultStatus, code: ErrorCode) -> tuple[str, str] | None:
    """Worker status and error code for a step that did not succeed."""
    if status == ResultStatus.OK:
        return None
    if code == ErrorCode.INTERRUPTED:
        return "CANCELLED", code.value.lower()
    if code in (ErrorCode.BLOCKED, ErrorCode.REFUSAL):
        return "BLOCKED", code.value.lower()
    return "FAILED", code.value.lower()


def _append_receipt(receipts: list[str], value: str | None) -> None:
    if isinstance(value, str) and value and value not in receipts:
        receipts.append(value)


def _default_profiles(
    spec: BrowserSearchSpec,
) -> tuple[SiteProfile, PolicyProfile]:
    site = spec.site_profile if spec.site_profile is not None else load_orders_profile()
    if spec.policy_profile is not None:
        policy = spec.policy_profile
    elif site.id == "orders":
        policy = load_profile(site_profile_path("orders"))
    else:
        policy = load_profile()
    return site, policy


class BrowserSearchWorker:
    """One isolated browser search worker bound to its own session and stop token."""

    def __init__(
        self,
        spec: BrowserSearchSpec,
        *,
        parent_controller: StopController,
        notify_host: Callable[[str, Mapping[str, Any]], None] | None = None,
        cleanup_timeout_s: float = _DEFAULT_CLEANUP_TIMEOUT_S,
    ) -> None:
        self.spec = spec
        self.label = spec.label
        self._parent_controller = parent_controller
        self._notify_host = notify_host
        self._cleanup_timeout_s = max(0.1, float(cleanup_timeout_s))
        self.scope: Scope = spec.scope.model_copy(deep=True)
        self.controller = StopController()
        self.authority = PermitAuthority(self.controller)
        self.run_id = new_uuid4()
        site_profile, policy_profile = _default_profiles(spec)
        self.registry = BrowserRegistry(site_profile)
        readers = dict(spec.readers_factory()) if spec.readers_factory is not None else {}
        self.readers = readers
        self.notify_errors = 0
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._search: asyncio.Task[BrowserSearchResult] | None = None
        self._search_cancelled = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._closed = False
        self._paused = False
        self._needs_reobserve = False
        self._expected_query: str | None = None
        self._resume_event: asyncio.Event | None = None
        self._active_query: str = spec.query
        self._pending_query: str | None = None
        self._correction_event: asyncio.Event | None = None
        self._finishing = False
        self._profile_clean = True
        self._cleanup_error: str | None = None
        self._profile_dir: Path | None = None
        self._tab_id: str | None = None
        self._result: BrowserSearchResult | None = None
        self._parent_hook_name = f"browser-pair:{self.label}:{self.run_id}"
        self._self_hook_name = f"browser-worker-cancel:{self.label}:{self.run_id}"
        self.driver = BrowserDriver(
            site_profile=site_profile,
            policy_profile=policy_profile,
            headless=spec.headless,
            controller=self.controller,
            authority=self.authority,
            registry=self.registry,
            readers=self.readers,
            start_url=spec.start_url,
            start_path=spec.start_path,
            target_wait_ms=spec.target_wait_ms,
            assertion_wait_ms=spec.assertion_wait_ms,
            run_id=self.run_id,
            upstream_overrides=dict(spec.upstream_overrides),
            window_frame=spec.window_frame,
            worker_label=self.label,
            on_target_bounds=self._emit_event if notify_host is not None else None,
        )
        self._parent_controller.register_stop_hook(self._parent_hook_name, self._on_parent_stop)
        self.controller.register_stop_hook(self._self_hook_name, self._cancel_search)

    @property
    def profile_dir(self) -> Path | None:
        session = self.driver.last_session
        if session is not None and session.profile_dir is not None:
            return session.profile_dir
        return self._profile_dir

    @property
    def tab_id(self) -> str | None:
        if self._tab_id is not None:
            return self._tab_id
        session = self.driver.last_session
        if session is not None:
            with contextlib.suppress(BrowserUnavailableError):
                return session.tab_id
        return None

    @property
    def profile_clean(self) -> bool:
        return self._profile_clean

    @property
    def cleanup_error(self) -> str | None:
        return self._cleanup_error

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def result(self) -> BrowserSearchResult | None:
        return self._result

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def _emit_event(self, payload: Mapping[str, Any]) -> None:
        notify = self._notify_host
        if notify is None:
            return
        try:
            notify("event", dict(payload))
        except Exception:
            with self._lock:
                self.notify_errors += 1

    def _on_parent_stop(self) -> None:
        if not self.controller.stopped:
            self.controller.trip(StopReason.OPERATOR)

    def _cancel_search(self) -> None:
        """Cancel the running search once; a second cancel would cut its cleanup short."""
        with self._lock:
            loop, search = self._loop, self._search
            if loop is None or search is None or self._search_cancelled:
                return
            self._search_cancelled = True
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(search.cancel)

    def _unregister_hooks(self) -> None:
        self._parent_controller.unregister_stop_hook(self._on_parent_stop)
        self.controller.unregister_stop_hook(self._cancel_search)

    def stop(self, reason: StopReason | str = StopReason.OPERATOR) -> int:
        """Stop only this worker; leaves sibling workers and parent untouched."""
        with self._lock:
            self._paused = False
            self._needs_reobserve = False
        return self.controller.trip(reason)

    def pause(self) -> bool:
        """Pause only this worker before the next step and revoke unsent permits.

        Returns ``False`` if the worker is already stopped, closed, or paused.
        Pause time counts against ``spec.deadline_ms``.
        """
        with self._lock:
            if self.controller.stopped or self._closed or self._paused:
                return False
            self._paused = True
            self._needs_reobserve = True
            loop = self._loop
            event = self._resume_event
        self.authority.revoke_all()
        if loop is not None and event is not None:
            try:
                same_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                same_loop = False
            if same_loop:
                event.clear()
            else:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.clear)
        return True

    def resume(self) -> bool:
        """Resume a paused worker. The next step re-observes and verifies the query field."""
        with self._lock:
            if self.controller.stopped or self._closed or not self._paused:
                return False
            self._paused = False
            loop = self._loop
            event = self._resume_event
        if loop is not None and event is not None:
            try:
                same_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                same_loop = False
            if same_loop:
                event.set()
            else:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)
        return True

    def correct_query(self, new_query: str) -> str:
        """Replace this worker's query mid-search with a defined status code.

        Returns one of ``"accepted"``, ``"queued_paused"``, ``"invalid_query"``,
        ``"stopped"``, or ``"finished"``. Never loses a correction silently and
        never touches sibling workers or extends this worker's deadline.
        """
        if not isinstance(new_query, str) or not new_query.strip():
            return "invalid_query"
        with self._lock:
            if self.controller.stopped or self._parent_controller.stopped:
                return "stopped"
            if self._closed or self._result is not None or self._finishing:
                return "finished"
            self._pending_query = new_query
            if self._paused:
                return "queued_paused"
            loop = self._loop
            event = self._correction_event
        if loop is not None and event is not None:
            try:
                same_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                same_loop = False
            if same_loop:
                event.set()
            else:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)
        return "accepted"

    def _has_pending_query(self) -> bool:
        with self._lock:
            return self._pending_query is not None

    def _consume_pending_query(self) -> str | None:
        with self._lock:
            pending = self._pending_query
            if pending is None:
                return None
            self._pending_query = None
            self._active_query = pending
            self._expected_query = None
            self._needs_reobserve = False
            event = self._correction_event
        if event is not None:
            event.clear()
        return pending

    def _try_mark_finishing(self) -> bool:
        with self._lock:
            if self._pending_query is not None:
                return False
            self._finishing = True
            return True

    async def _await_step_or_correction(
        self,
        coro: Any,
    ) -> tuple[bool, Any]:
        """Run *coro* until it finishes or a new query correction arrives.

        Returns ``(corrected, value)``. When interrupted by a correction, the
        in-flight task is cancelled cleanly without tripping the stop controller.
        """
        with self._lock:
            if self._pending_query is not None:
                if hasattr(coro, "close"):
                    coro.close()
                return True, None
            event = self._correction_event
        if event is None:
            return False, await coro
        work_task: asyncio.Task[Any] = asyncio.create_task(coro)
        corr_task: asyncio.Task[bool] = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait(
                {work_task, corr_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if corr_task in done:
                if not work_task.done():
                    work_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.wait({work_task}, timeout=1.0)
                return True, None
            corr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await corr_task
            return False, work_task.result()
        except asyncio.CancelledError:
            for t in (work_task, corr_task):
                if not t.done():
                    t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait({work_task, corr_task}, timeout=1.0)
            raise

    async def _wait_if_paused(self, deadline_ns: int) -> bool:
        waited = False
        while True:
            self.controller.require_active(self.controller.epoch)
            with self._lock:
                is_paused = self._paused
                event = self._resume_event
            if not is_paused:
                return waited
            waited = True
            remaining_ns = deadline_ns - self.controller.now_ns()
            if remaining_ns <= 0:
                raise BrowserTimeout("search deadline expired while paused")
            if event is None:
                await asyncio.sleep(min(0.05, remaining_ns / 1e9))
                continue
            try:
                await asyncio.wait_for(event.wait(), timeout=remaining_ns / 1e9)
            except TimeoutError as exc:
                self.controller.require_active(self.controller.epoch)
                raise BrowserTimeout("search deadline expired while paused") from exc

    async def _sync_after_pause(
        self,
        deadline_ns: int,
        *,
        require_started: bool = True,
    ) -> tuple[Observation | None, str | None]:
        """Wait out any active pause, re-observe, and confirm the query field is unchanged."""
        await self._wait_if_paused(deadline_ns)
        with self._lock:
            needs_reobserve = self._needs_reobserve
            expected_query = self._expected_query
        if not needs_reobserve:
            return None, None
        if not require_started:
            with self._lock:
                if not self._paused:
                    self._needs_reobserve = False
            return None, None
        obs = await self.driver.observe(self.scope, deadline_ns)
        if expected_query is not None:
            with self._lock:
                has_correction = self._pending_query is not None
            if has_correction:
                return obs, None
            query_ref = _find_unique_ref(
                obs, role=self.spec.query_role, label=self.spec.query_label
            )
            if query_ref is None:
                return obs, "owner_changed"
            actual = await self.driver.read_field_value(query_ref, deadline_ns)
            if actual is None or actual != expected_query:
                return obs, "owner_changed"
        with self._lock:
            if self._paused:
                return obs, None
            self._needs_reobserve = False
        return obs, None

    def _pause_pending(self) -> bool:
        with self._lock:
            return self._paused or self._needs_reobserve

    async def _run_step(
        self,
        obs: Observation,
        task: Task,
        step: Step,
    ) -> tuple[ResultStatus, ErrorCode, str | None, bool]:
        if self._pause_pending():
            return ResultStatus.REFUSED, ErrorCode.INTERRUPTED, None, True
        intent = self.driver.resolve(step, obs, task)
        surface = self.driver.policy_surface(obs, self.scope, intent, task)
        decision = classify(intent, task, surface)
        if not decision.allowed:
            return ResultStatus.REFUSED, ErrorCode.REFUSAL, None, False
        if decision.requires_approval:
            # Typed isolated browser search permits only read/draft steps.
            return ResultStatus.REFUSED, ErrorCode.REFUSAL, None, False
        if self._pause_pending():
            return ResultStatus.REFUSED, ErrorCode.INTERRUPTED, None, True
        permit = authorize(intent, None, decision=decision, authority=self.authority)
        if self._pause_pending():
            self.authority.revoke_all()
            return ResultStatus.REFUSED, ErrorCode.INTERRUPTED, None, True
        result = await self.driver.dispatch(intent, permit)
        # Only a step that was never sent may run again after a pause. One with an
        # unknown outcome may have reached the page already.
        if result.status == ResultStatus.REFUSED and self._pause_pending():
            return result.status, result.code, result.evidence_ref, True
        return result.status, result.code, result.evidence_ref, False

    async def _execute_search(self) -> BrowserSearchResult:
        receipts: list[str] = []
        verdicts: list[Verdict] = []
        tab_id: str | None = None
        status = "FAILED"
        error_code: str | None = "failed"
        try:
            self.controller.require_active(self.controller.epoch)
            if self._parent_controller.stopped:
                raise StopRequested("parent stop latch is asserted")
            active_query = self._active_query
            task = _build_task(self.scope, self.spec, query=active_query)
            deadline_ns = self.controller.now_ns() + self.spec.deadline_ms * 1_000_000
            await self._sync_after_pause(deadline_ns, require_started=False)
            await self.driver.start(self.scope)
            session = self.driver.session
            self._profile_dir = session.profile_dir
            tab_id = session.tab_id
            self._tab_id = tab_id
            if session.event_counts.get("blocked_navigation", 0) > 0:
                return self._build_result("BLOCKED", "blocked", tab_id, (), ())
            self.controller.require_active(self.controller.epoch)

            while True:
                pending = self._consume_pending_query()
                if pending is not None:
                    active_query = pending
                    task = _build_task(self.scope, self.spec, query=active_query)
                    receipts.clear()
                    verdicts.clear()
                    session._clear_search_capture()

                corrected = False
                untouched: str | None = None
                first_look = True
                while True:
                    await self._wait_if_paused(deadline_ns)
                    pending = self._consume_pending_query()
                    if pending is not None:
                        active_query = pending
                        task = _build_task(self.scope, self.spec, query=active_query)
                        receipts.clear()
                        verdicts.clear()
                        session._clear_search_capture()
                        first_look = True
                    with self._lock:
                        self._needs_reobserve = False
                    obs = await self.driver.observe(self.scope, deadline_ns)
                    query_ref = _find_unique_ref(
                        obs, role=self.spec.query_role, label=self.spec.query_label
                    )
                    if query_ref is None:
                        return self._build_result("FAILED", "target_not_found", tab_id, (), ())
                    # Never type over a text that the owner entered during a pause.
                    current = await self.driver.read_field_value(query_ref, deadline_ns)
                    if first_look:
                        untouched, first_look = current, False
                    elif current is None or current != untouched:
                        return self._build_result("FAILED", "owner_changed", tab_id, (), ())
                    fill_step = Step(
                        op=StepOp.FILL,
                        target=query_ref,
                        args=[StepArg(name="value", slot="query")],
                        x=None,
                        y=None,
                    )
                    interrupted, step_out = await self._await_step_or_correction(
                        self._run_step(obs, task, fill_step)
                    )
                    if interrupted:
                        corrected = True
                        break
                    fill_status, fill_code, fill_receipt, retry_for_pause = step_out
                    if retry_for_pause:
                        continue
                    break
                if corrected:
                    continue
                _append_receipt(receipts, fill_receipt)
                if session.event_counts.get("blocked_navigation", 0) > 0:
                    return self._build_result("BLOCKED", "blocked", tab_id, (), tuple(receipts))
                if self._has_pending_query():
                    continue
                failure = _step_failure(fill_status, fill_code)
                if failure is not None:
                    return self._build_result(*failure, tab_id, (), tuple(receipts))
                with self._lock:
                    self._expected_query = active_query

                while True:
                    self.controller.require_active(self.controller.epoch)
                    fresh_obs, change_code = await self._sync_after_pause(deadline_ns)
                    if self._has_pending_query():
                        corrected = True
                        break
                    if change_code is not None:
                        return self._build_result(
                            "FAILED", change_code, tab_id, (), tuple(receipts)
                        )
                    obs = (
                        fresh_obs
                        if fresh_obs is not None
                        else await self.driver.observe(self.scope, deadline_ns)
                    )
                    if self._has_pending_query():
                        corrected = True
                        break
                    if self._pause_pending():
                        continue
                    search_ref = _find_unique_ref(
                        obs, role=self.spec.search_role, label=self.spec.search_label
                    )
                    if search_ref is None:
                        return self._build_result(
                            "FAILED", "target_not_found", tab_id, (), tuple(receipts)
                        )
                    search_step = Step(op=StepOp.CLICK, target=search_ref, args=[], x=None, y=None)
                    interrupted, step_out = await self._await_step_or_correction(
                        self._run_step(obs, task, search_step)
                    )
                    if interrupted:
                        corrected = True
                        break
                    search_status, search_code, search_receipt, retry_for_pause = step_out
                    if retry_for_pause:
                        continue
                    break
                if corrected:
                    continue
                _append_receipt(receipts, search_receipt)
                if session.event_counts.get("blocked_navigation", 0) > 0:
                    return self._build_result("BLOCKED", "blocked", tab_id, (), tuple(receipts))
                if self._has_pending_query():
                    continue
                failure = _step_failure(search_status, search_code)
                if failure is not None:
                    return self._build_result(*failure, tab_id, (), tuple(receipts))

                self.controller.require_active(self.controller.epoch)
                all_pass = True
                for check in self.spec.checks:
                    _, change_code = await self._sync_after_pause(deadline_ns)
                    if self._has_pending_query():
                        corrected = True
                        break
                    if change_code is not None:
                        return self._build_result(
                            "FAILED", change_code, tab_id, (), tuple(receipts)
                        )
                    interrupted, verdict = await self._await_step_or_correction(
                        self.driver.read(check, deadline_ns)
                    )
                    if interrupted:
                        corrected = True
                        break
                    verdicts.append(verdict)
                    if verdict.state == VerdictState.PASS:
                        _append_receipt(receipts, verdict.evidence_ref)
                    else:
                        all_pass = False
                if corrected:
                    continue
                self.controller.require_active(self.controller.epoch)
                if not self._try_mark_finishing():
                    continue
                if session.event_counts.get("blocked_navigation", 0) > 0:
                    # The page tried to leave its origins while its result was read.
                    status = "BLOCKED"
                    error_code = "blocked"
                elif all_pass:
                    status = "VERIFIED"
                    error_code = None
                else:
                    status = "FAILED"
                    error_code = "verification_failed"
                return self._build_result(
                    status, error_code, tab_id, tuple(verdicts), tuple(receipts)
                )
        except asyncio.CancelledError:
            if self.controller.stopped or self._parent_controller.stopped:
                return self._build_result(
                    "CANCELLED", "cancelled", self.tab_id, tuple(verdicts), tuple(receipts)
                )
            raise
        except StopRequested:
            return self._build_result(
                "CANCELLED", "cancelled", self.tab_id, tuple(verdicts), tuple(receipts)
            )
        except BrowserBlockedError:
            return self._build_result(
                "BLOCKED", "blocked", self.tab_id, tuple(verdicts), tuple(receipts)
            )
        except (PolicyDenied, PermitError, ApprovalError):
            return self._build_result(
                "BLOCKED", "policy_denied", self.tab_id, tuple(verdicts), tuple(receipts)
            )
        except BrowserTimeout:
            return self._build_result(
                "FAILED", "timeout", self.tab_id, tuple(verdicts), tuple(receipts)
            )
        except BrowserUnavailableError:
            return self._build_result(
                "FAILED", "browser_unavailable", self.tab_id, tuple(verdicts), tuple(receipts)
            )
        except DeskAgentError as exc:
            return self._build_result(
                "FAILED", exc.code.value.lower(), self.tab_id, tuple(verdicts), tuple(receipts)
            )
        except Exception:
            return self._build_result(
                "FAILED", "failed", self.tab_id, tuple(verdicts), tuple(receipts)
            )
        finally:
            with self._lock:
                self._finishing = True

    def _build_result(
        self,
        status: str,
        error_code: str | None,
        tab_id: str | None,
        verdicts: tuple[Verdict, ...],
        receipt_ids: tuple[str, ...],
    ) -> BrowserSearchResult:
        return BrowserSearchResult(
            worker=self.label,
            status=status,
            error_code=error_code,
            tab_id=tab_id,
            run_id=self.run_id,
            query=self._active_query,
            verdicts=verdicts,
            receipt_ids=receipt_ids,
            profile_clean=self._profile_clean,
            cleanup_error=self._cleanup_error,
        )

    def _with_cleanup_status(self, result: BrowserSearchResult) -> BrowserSearchResult:
        return BrowserSearchResult(
            worker=result.worker,
            status=result.status,
            error_code=result.error_code,
            tab_id=result.tab_id,
            run_id=result.run_id,
            query=result.query,
            verdicts=result.verdicts,
            receipt_ids=result.receipt_ids,
            profile_clean=self._profile_clean,
            cleanup_error=self._cleanup_error,
        )

    async def run(self) -> BrowserSearchResult:
        """Execute this worker's isolated search and always clean up before returning."""
        if self._search is not None or self._cleanup_task is not None:
            raise BrowserPairError("a browser search worker runs only once")
        # The search has its own task, so that a stop ends the search and never
        # the cleanup that follows it.
        resume_event = asyncio.Event()
        correction_event = asyncio.Event()
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._resume_event = resume_event
            self._correction_event = correction_event
            if self._pending_query is not None:
                correction_event.set()
            if self._paused:
                resume_event.clear()
            else:
                resume_event.set()
        search = asyncio.create_task(self._execute_search())
        with self._lock:
            self._search = search
        self._emit_event({"type": "browser_worker_started", "worker": self.label})
        try:
            await asyncio.wait({search})
        finally:
            await self.close()
        if search.done() and not search.cancelled() and search.exception() is None:
            result = search.result()
        else:
            result = self._build_result("CANCELLED", "cancelled", self.tab_id, (), ())
        self._result = self._with_cleanup_status(result)
        return self._result

    async def close(self) -> None:
        """Stop this worker and clean up once, within the time limit."""
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup())
        await _finish(self._cleanup_task)

    async def _cleanup(self) -> None:
        limit = self._cleanup_timeout_s
        deadline = time.monotonic() + limit
        try:
            if not self.controller.stopped:
                self.controller.trip(StopReason.OPERATOR)
            self._cancel_search()
            if self._search is not None:
                await asyncio.wait({self._search}, timeout=limit / 2)
            closing = asyncio.create_task(self.driver.close())
            await asyncio.wait({closing}, timeout=max(0.1, deadline - time.monotonic()))
            if not closing.done():
                self._cleanup_error = "cleanup_timeout"
                closing.cancel()
                await asyncio.wait({closing}, timeout=3.0)
            elif not closing.cancelled() and (error := closing.exception()) is not None:
                self._cleanup_error = f"cleanup_failed:{type(error).__name__}"
        finally:
            session = self.driver.last_session
            self._profile_clean = session is None or (
                session.profile_clean or session.profile_dir is None
            )
            self._unregister_hooks()
            if self._search is not None:
                self._emit_event({"type": "browser_worker_ended", "worker": self.label})
            self._closed = True


class BrowserPair:
    """Parent coordinator owning at most two isolated browser search workers."""

    def __init__(
        self,
        *,
        controller: StopController | None = None,
        notify_host: Callable[[str, Mapping[str, Any]], None] | None = None,
        cleanup_timeout_s: float = _DEFAULT_CLEANUP_TIMEOUT_S,
    ) -> None:
        self.controller = controller if controller is not None else StopController()
        self._notify_host = notify_host
        self._cleanup_timeout_s = max(0.1, float(cleanup_timeout_s))
        self._lock = threading.Lock()
        self._workers: dict[str, BrowserSearchWorker] = {}
        self._reader_ids: set[int] = set()
        self._ran = False

    @property
    def workers(self) -> Mapping[str, BrowserSearchWorker]:
        with self._lock:
            return dict(self._workers)

    def add_worker(self, spec: BrowserSearchSpec) -> BrowserSearchWorker:
        """Register one worker; refuses a third worker immediately without queueing."""
        if not isinstance(spec, BrowserSearchSpec):
            raise BrowserPairConfigError("spec must be a BrowserSearchSpec")
        with self._lock:
            if len(self._workers) >= MAX_BROWSER_WORKERS:
                raise BrowserPairLimitError(
                    f"browser pair owns at most {MAX_BROWSER_WORKERS} workers"
                )
            if spec.label in self._workers:
                raise BrowserPairConfigError(f"duplicate worker label: {spec.label!r}")
        worker = BrowserSearchWorker(
            spec,
            parent_controller=self.controller,
            notify_host=self._notify_host,
            cleanup_timeout_s=self._cleanup_timeout_s,
        )
        with self._lock:
            if len(self._workers) >= MAX_BROWSER_WORKERS:
                worker._unregister_hooks()
                raise BrowserPairLimitError(
                    f"browser pair owns at most {MAX_BROWSER_WORKERS} workers"
                )
            for reader in worker.readers.values():
                if id(reader) in self._reader_ids:
                    worker._unregister_hooks()
                    raise BrowserPairConfigError("workers must not share mutable reader instances")
            for reader in worker.readers.values():
                self._reader_ids.add(id(reader))
            self._workers[spec.label] = worker
        return worker

    def stop(self, reason: StopReason | str = StopReason.OPERATOR) -> int:
        """Trip the parent stop controller, cascading stop to both workers."""
        return self.controller.trip(reason)

    def stop_worker(self, label: str, reason: StopReason | str = StopReason.OPERATOR) -> int:
        """Stop one worker without affecting the sibling or parent."""
        with self._lock:
            worker = self._workers.get(label)
        if worker is None:
            raise BrowserPairConfigError(f"unknown worker label: {label!r}")
        return worker.stop(reason)

    async def close_worker(self, label: str) -> None:
        """Close one worker without affecting the sibling or parent."""
        with self._lock:
            worker = self._workers.get(label)
        if worker is None:
            raise BrowserPairConfigError(f"unknown worker label: {label!r}")
        await worker.close()

    async def run(self, specs: Sequence[BrowserSearchSpec] = ()) -> dict[str, BrowserSearchResult]:
        """Start the workers at the same time, once, and clean up on every exit path."""
        if self._ran:
            raise BrowserPairError("a browser pair runs only once")
        try:
            with self._lock:
                if len(self._workers) + len(specs) > MAX_BROWSER_WORKERS:
                    raise BrowserPairLimitError(
                        f"browser pair owns at most {MAX_BROWSER_WORKERS} workers"
                    )
            for spec in specs:
                self.add_worker(spec)
            self._ran = True
            workers = list(self.workers.values())
            outcomes = await asyncio.gather(
                *(worker.run() for worker in workers), return_exceptions=True
            )
        finally:
            await self.close()
        results: dict[str, BrowserSearchResult] = {}
        for worker, outcome in zip(workers, outcomes, strict=True):
            if isinstance(outcome, BrowserSearchResult):
                results[worker.label] = outcome
            elif isinstance(outcome, asyncio.CancelledError):
                results[worker.label] = worker._build_result(
                    "CANCELLED", "cancelled", worker.tab_id, (), ()
                )
            else:
                results[worker.label] = worker._build_result(
                    "FAILED", "failed", worker.tab_id, (), ()
                )
        return results

    async def close(self) -> None:
        """Close every worker independently; one worker's cleanup error never skips the other."""
        with self._lock:
            workers = list(self._workers.values())
        if not workers:
            return
        await asyncio.gather(
            *(worker.close() for worker in workers),
            return_exceptions=True,
        )

    async def __aenter__(self) -> BrowserPair:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        await self.close()
