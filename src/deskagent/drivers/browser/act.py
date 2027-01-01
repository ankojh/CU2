"""Scoped browser Driver implementation with permits, stop checks and read-back.

``BrowserDriver`` implements the ticket-01 :class:`Driver` protocol.  Action
resolution uses trusted target definitions and registered operations only.
Every dispatch consumes a ticket-03 one-shot permit through the dispatch gate,
honours stop epochs before touching the page, waits with bounded Playwright
expectations, verifies typed values and commits through independent authorized
readers, and treats timeouts after a click as a possible effect.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...contracts.actions import (
    Effect,
    Intent,
    Result,
    ResultEffect,
    ResultStatus,
    Step,
    StepOp,
    resolve_intent,
)
from ...contracts.errors import (
    ContractError,
    DeskAgentError,
    ErrorCode,
    MismatchError,
    StaleObservationError,
    StopRequested,
    TaskNotVerifiableError,
    UnavailableError,
)
from ...contracts.ports import Clock, Permit
from ...contracts.types import (
    Check,
    CheckOp,
    JsonScalar,
    Lane,
    Observation,
    Scope,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    task_allows_writes,
)
from ...safety import (
    ApprovalError,
    DispatchGate,
    OperationSpec,
    PermitAuthority,
    PermitError,
    PolicyDenied,
    PolicyProfile,
    SafetyError,
    StopController,
    Surface,
    TargetSpec,
    WatchdogHealth,
    load_profile,
    mask_text,
)
from ...safety import Permit as SafetyPermit
from .observe import (
    BrowserObserver,
    LocalRecipe,
    ObservationResult,
    SurfaceIdentity,
)
from .readers import (
    BrowserReader,
    BrowserRegistry,
    OrdersReader,
    OrdersSearchReader,
    ReadContext,
    check_id_for,
)
from .resolve import ResolutionError, TargetResolver
from .session import (
    DEFAULT_ASSERTION_WAIT_MS,
    DEFAULT_TARGET_WAIT_MS,
    BrowserConfigurationError,
    BrowserError,
    BrowserSession,
    BrowserSessionConfig,
    BrowserTimeout,
    BrowserUnavailableError,
    SiteProfile,
    TargetDefinition,
    load_orders_profile,
    site_profile_path,
    validate_upstream_overrides,
)

if TYPE_CHECKING:
    from playwright.async_api import Page

__all__ = [
    "RESULT_WAIT_MS",
    "TARGET_WAIT_MS",
    "BrowserActionError",
    "BrowserDriver",
]

TARGET_WAIT_MS = DEFAULT_TARGET_WAIT_MS
RESULT_WAIT_MS = DEFAULT_ASSERTION_WAIT_MS

_RESULT_ASSERTION_SCRIPT = r"""({before, mode}) => {
  const state = globalThis.__deskagent_browser_v1__;
  if (mode === 'status_loaded') {
    if (!state || typeof state.mutations !== 'number' || state.mutations <= before) return false;
    const status = document.querySelector('[role="status"]');
    if (!status) return false;
    return /^\s*Loaded \d+ rows?\s*$/.test((status.textContent || ''));
  }
  if (mode === 'modal_closed') {
    if (!state || typeof state.mutations !== 'number' || state.mutations <= before) return false;
    const dialogs = Array.from(document.querySelectorAll(
      '[role="dialog"], [role="alertdialog"], dialog[open]'
    ));
    for (const dialog of dialogs) {
      const style = getComputedStyle(dialog);
      const rect = dialog.getBoundingClientRect();
      if (style.display !== 'none' && style.visibility !== 'hidden' &&
          parseFloat(style.opacity) !== 0 && rect.width > 0 && rect.height > 0) return false;
    }
    return true;
  }
  return false;
}"""

_MUTATION_COUNT_SCRIPT = r"""() => {
  const state = globalThis.__deskagent_browser_v1__;
  return state && typeof state.mutations === 'number' ? state.mutations : 0;
}"""

_ROW_PATTERN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MAX_SIGNAL_WAKES = 32
_EFFECT_RANK = {
    Effect.READ: 0,
    Effect.DRAFT: 1,
    Effect.COMMIT: 2,
    Effect.DENY: 3,
}


class BrowserActionError(DeskAgentError):
    """A browser action was refused locally before any page mutation."""

    code = ErrorCode.REFUSAL


def _max_effect(first: Effect, second: Effect) -> Effect:
    return first if _EFFECT_RANK[first] >= _EFFECT_RANK[second] else second


@dataclass(frozen=True)
class BoundIntent:
    intent: Intent
    recipe: LocalRecipe | None
    observation_id: str
    observation_surface: str
    identity: SurfaceIdentity | None
    revision: int
    spec: TargetDefinition | None
    operation_id: str | None
    operation_read_only: bool
    checks: tuple[Check, ...]
    slot_bindings: Mapping[str, str]
    expected_record_id: int | None
    expected_tenant: str | None


def _same_intent(first: Intent, second: Intent) -> bool:
    return first.model_dump(mode="json") == second.model_dump(mode="json")


def _ok(
    intent: Intent,
    *,
    effect: ResultEffect = ResultEffect.NONE,
    evidence_ref: str | None = None,
) -> Result:
    return Result(
        action_id=intent.action_id,
        status=ResultStatus.OK,
        code=ErrorCode.OK,
        effect=effect,
        evidence_ref=evidence_ref,
    )


def _refused(intent: Intent, code: ErrorCode) -> Result:
    return Result(
        action_id=intent.action_id,
        status=ResultStatus.REFUSED,
        code=code,
        effect=ResultEffect.NONE,
        evidence_ref=None,
    )


def _possible(intent: Intent, code: ErrorCode) -> Result:
    return Result(
        action_id=intent.action_id,
        status=ResultStatus.UNKNOWN,
        code=code,
        effect=ResultEffect.POSSIBLE,
        evidence_ref=None,
    )


class _PageSignalWaiter:
    """Scoped Playwright page-signal waiter with coalescing and guaranteed cleanup.

    Listens for main-frame ``requestfinished`` (matching the current origin when
    known), ``framenavigated``, ``load``, and ``domcontentloaded`` events.
    Signals only trigger an earlier re-read; the 50 ms poll remains the fallback.
    """

    def __init__(
        self, page: Any, *, origin: str | None = None, max_wakes: int = _MAX_SIGNAL_WAKES
    ) -> None:
        self._page = page
        self._origin = origin
        self._max_wakes = max_wakes
        self._event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handlers: list[tuple[str, Any]] = []
        self._active = False
        self._closed = False
        self._wakes = 0

    @property
    def active(self) -> bool:
        return self._active and not self._closed

    def __enter__(self) -> _PageSignalWaiter:
        page = self._page
        if (
            page is None
            or not callable(getattr(page, "on", None))
            or not callable(getattr(page, "remove_listener", None))
        ):
            return self
        try:
            self._loop = asyncio.get_running_loop()
            self._event = asyncio.Event()
        except RuntimeError:
            return self

        def _signal() -> None:
            if self._closed or self._event is None:
                return
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            with contextlib.suppress(RuntimeError):
                self._event.set()

        def _on_request_finished(request: Any) -> None:
            if self._closed:
                return
            main_frame = getattr(page, "main_frame", None)
            frame = getattr(request, "frame", None)
            if main_frame is not None and frame is not None and frame != main_frame:
                return
            if self._origin is not None:
                url = str(getattr(request, "url", "") or "")
                base = self._origin.rstrip("/")
                if url and url != base and not url.startswith((base + "/", base + "?", base + "#")):
                    return
            _signal()

        def _on_frame_navigated(frame: Any) -> None:
            if self._closed:
                return
            main_frame = getattr(page, "main_frame", None)
            if main_frame is not None and frame != main_frame:
                return
            _signal()

        def _on_page_event(*_args: Any) -> None:
            if self._closed:
                return
            _signal()

        mapping = (
            ("requestfinished", _on_request_finished),
            ("framenavigated", _on_frame_navigated),
            ("load", _on_page_event),
            ("domcontentloaded", _on_page_event),
        )
        for name, handler in mapping:
            try:
                page.on(name, handler)
                self._handlers.append((name, handler))
            except Exception:
                continue
        self._active = bool(self._handlers)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._active = False
        handlers = self._handlers
        self._handlers = []
        page = self._page
        if page is not None and callable(getattr(page, "remove_listener", None)):
            for name, handler in handlers:
                with contextlib.suppress(Exception):
                    page.remove_listener(name, handler)
        self._event = None
        self._loop = None

    async def wait(self, timeout_s: float) -> bool:
        """Wait up to ``timeout_s`` for a page signal; returns True if woken."""
        if timeout_s <= 0:
            return False
        if not self.active or self._event is None or self._wakes >= self._max_wakes:
            await asyncio.sleep(timeout_s)
            return False
        event = self._event
        if event.is_set():
            event.clear()
            self._wakes += 1
            return True
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_s)
        except TimeoutError:
            return False
        if event.is_set():
            event.clear()
            self._wakes += 1
            return True
        return False


class BrowserDriver:
    """Agent browser driver backed by a dedicated sandboxed Chromium context."""

    def __init__(
        self,
        *,
        site_profile: SiteProfile | None = None,
        policy_profile: PolicyProfile | Mapping[str, Any] | str | Path | None = None,
        headless: bool = False,
        controller: StopController | None = None,
        authority: PermitAuthority | None = None,
        registry: BrowserRegistry | None = None,
        readers: Mapping[str, BrowserReader] | None = None,
        clock: Clock | None = None,
        start_url: str | None = None,
        start_path: str = "/",
        target_wait_ms: int = TARGET_WAIT_MS,
        assertion_wait_ms: int = RESULT_WAIT_MS,
        run_id: str | None = None,
        upstream_overrides: Mapping[str, str] | None = None,
        worker_label: str | None = None,
        on_target_bounds: Callable[[dict[str, Any]], None] | None = None,
        window_frame: tuple[int, int, int, int] | None = None,
    ) -> None:
        if type(target_wait_ms) is not int or target_wait_ms <= 0:
            raise BrowserConfigurationError("target_wait_ms must be a positive integer")
        if type(assertion_wait_ms) is not int or assertion_wait_ms <= 0:
            raise BrowserConfigurationError("assertion_wait_ms must be a positive integer")
        if not isinstance(headless, bool):
            raise BrowserConfigurationError("headless must be a boolean")
        self.site_profile = site_profile
        if policy_profile is None and site_profile is not None and site_profile.id == "orders":
            policy_profile = load_profile(site_profile_path("orders"))
        self.policy_profile = policy_profile
        self.headless = headless
        self._start_url = start_url
        self._start_path = start_path
        self._target_wait_ms = target_wait_ms
        self._assertion_wait_ms = assertion_wait_ms
        if controller is not None and not isinstance(controller, StopController):
            raise BrowserConfigurationError("controller must be a StopController")
        self.controller: StopController = (
            controller if controller is not None else StopController(clock=clock)
        )
        if authority is not None:
            if not isinstance(authority, PermitAuthority):
                raise BrowserConfigurationError("authority must be a PermitAuthority")
            if authority.controller is not self.controller:
                raise BrowserConfigurationError("authority belongs to another controller")
            self.authority = authority
        else:
            self.authority = PermitAuthority(self.controller, clock=clock)
        self.registry: BrowserRegistry = (
            registry if registry is not None else BrowserRegistry(site_profile)
        )
        self.readers: dict[str, BrowserReader] = dict(readers or {})
        if (
            "orders_reader" not in self.readers
            and site_profile is not None
            and site_profile.reader("orders_reader") is not None
        ):
            self.readers["orders_reader"] = OrdersReader()
        if (
            "orders_search_reader" not in self.readers
            and site_profile is not None
            and site_profile.reader("orders_search_reader") is not None
        ):
            self.readers["orders_search_reader"] = OrdersSearchReader()
        self.run_id = run_id if run_id is not None else new_uuid4()
        self._worker_label = worker_label
        self._on_target_bounds = on_target_bounds
        self._bounds_seq = 0
        self._bounds_report_errors = 0
        self._session: BrowserSession | None = None
        self._last_session: BrowserSession | None = None
        self._observer: BrowserObserver | None = None
        self._resolver: TargetResolver | None = None
        self._scope: Scope | None = None
        self._task: Task | None = None
        self._current_observation: Observation | None = None
        self._recipes: dict[str, LocalRecipe] = {}
        self._last_identity: SurfaceIdentity | None = None
        self._bound: dict[str, BoundIntent] = {}
        self._expected_record_id: int | None = None
        self._expected_tenant: str | None = None
        self._closed = False
        self._upstream_overrides = validate_upstream_overrides(upstream_overrides)
        self._window_frame = window_frame

    @classmethod
    def for_orders(cls, **kwargs: Any) -> BrowserDriver:
        """Create a driver seeded with the packaged orders site and policy profile."""
        kwargs.setdefault("site_profile", load_orders_profile())
        kwargs.setdefault("policy_profile", load_profile(site_profile_path("orders")))
        return cls(**kwargs)

    @property
    def session(self) -> BrowserSession:
        if self._session is None:
            raise BrowserUnavailableError("browser session has not been started")
        return self._session

    @property
    def observer(self) -> BrowserObserver:
        if self._observer is None:
            raise BrowserUnavailableError("browser observer is not available")
        return self._observer

    @property
    def resolver(self) -> TargetResolver:
        if self._resolver is None:
            raise BrowserUnavailableError("browser resolver is not available")
        return self._resolver

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def local_bindings(self) -> Mapping[str, LocalRecipe]:
        return dict(self._recipes)

    @property
    def last_surface_identity(self) -> SurfaceIdentity | None:
        return self._last_identity

    @property
    def last_observation(self) -> Observation | None:
        return self._current_observation

    @property
    def expected_record_id(self) -> int | None:
        return self._expected_record_id

    @property
    def last_session(self) -> BrowserSession | None:
        return self._session if self._session is not None else self._last_session

    @property
    def bounds_report_errors(self) -> int:
        return self._bounds_report_errors

    async def _emit_target_bounds(self, target: Any, remaining_ms: int) -> None:
        callback = self._on_target_bounds
        if callback is None:
            return
        timeout_ms = max(1, min(150, remaining_ms))
        timeout_s = timeout_ms / 1000.0 + 0.05
        deadline = time.monotonic() + timeout_s

        def _left_ms() -> int:
            return int((deadline - time.monotonic()) * 1000)

        try:
            session = self._session
            if session is None or session.closed:
                return
            tab_id = session.tab_id
            async with asyncio.timeout(timeout_s):
                box = await target.locator.bounding_box(timeout=timeout_ms)
            if not isinstance(box, Mapping):
                return
            raw_x = box.get("x")
            raw_y = box.get("y")
            raw_w = box.get("width")
            raw_h = box.get("height")
            if (
                isinstance(raw_x, bool)
                or isinstance(raw_y, bool)
                or isinstance(raw_w, bool)
                or isinstance(raw_h, bool)
                or not isinstance(raw_x, (int, float))
                or not isinstance(raw_y, (int, float))
                or not isinstance(raw_w, (int, float))
                or not isinstance(raw_h, (int, float))
            ):
                return
            fx, fy, fw, fh = float(raw_x), float(raw_y), float(raw_w), float(raw_h)
            if not all(math.isfinite(v) for v in (fx, fy, fw, fh)):
                return
            if (
                fw <= 0
                or fh <= 0
                or abs(fx) > 100_000
                or abs(fy) > 100_000
                or fw > 100_000
                or fh > 100_000
            ):
                return
            headed_info: tuple[dict[str, float], int, dict[str, float]] | None = None
            if not self.headless:
                window_rect: dict[str, float] | None = None
                browser_pid: int | None = None
                viewport_size: dict[str, float] | None = None
                try:
                    remaining_s = deadline - time.monotonic()
                    if remaining_s > 0:
                        async with asyncio.timeout(remaining_s):
                            left = _left_ms()
                            if left > 0:
                                window_rect = await session.browser_window_rect(timeout_ms=left)
                            if window_rect is not None:
                                left = _left_ms()
                                if left > 0:
                                    browser_pid = await session.browser_pid(timeout_ms=left)
                            if window_rect is not None and browser_pid is not None:
                                left = _left_ms()
                                if left > 0:
                                    viewport_size = await session.browser_viewport_size(
                                        timeout_ms=left
                                    )
                except TimeoutError:
                    pass
                except Exception:
                    self._bounds_report_errors += 1
                    window_rect = None
                    browser_pid = None
                    viewport_size = None
                if (
                    window_rect is not None
                    and browser_pid is not None
                    and viewport_size is not None
                ):
                    headed_info = (window_rect, browser_pid, viewport_size)
            self._bounds_seq += 1
            payload: dict[str, Any] = {
                "type": "browser_target_bounds",
                "tab_id": tab_id,
                "seq": self._bounds_seq,
                "viewport_rect": {
                    "x": fx,
                    "y": fy,
                    "width": fw,
                    "height": fh,
                },
            }
            if self._worker_label is not None:
                payload["worker"] = self._worker_label
            if headed_info is not None:
                payload["window_rect"] = headed_info[0]
                payload["browser_pid"] = headed_info[1]
                payload["viewport_size"] = headed_info[2]
            callback(payload)
        except Exception:
            self._bounds_report_errors += 1

    def _now_ns(self) -> int:
        return self.controller.now_ns()

    def _require_open(self) -> None:
        if self._closed:
            raise UnavailableError("browser driver is closed")

    def _remaining_ms(self, deadline_ns: int) -> int:
        return max(0, (deadline_ns - self._now_ns()) // 1_000_000)

    @staticmethod
    def _budget_remaining_ms(deadline: float) -> int:
        return max(1, int((deadline - time.monotonic()) * 1000))

    async def _ensure_session(self, scope: Scope) -> BrowserSession:
        self._require_open()
        if not isinstance(scope, Scope):
            raise MismatchError("observe requires a Scope")
        if self._session is None:
            if not scope.origins:
                raise BrowserConfigurationError("scope has no authorized browser origins")
            config = BrowserSessionConfig(
                origins=tuple(scope.origins),
                headless=self.headless,
                site_profile=self.site_profile,
                start_path=self._start_path,
                start_url=self._start_url,
                target_wait_ms=self._target_wait_ms,
                assertion_wait_ms=self._assertion_wait_ms,
                upstream_overrides=self._upstream_overrides,
                window_frame=self._window_frame,
            )
            session = BrowserSession(config)
            session.measure_page_top = self._on_target_bounds is not None
            self._last_session = session
            await session.start()
            self._session = session
            self._scope = scope
            self._observer = BrowserObserver(
                session,
                self.site_profile,
                run_id=self.run_id,
                clock_ns=self._now_ns,
            )
            self._resolver = TargetResolver(session)
            return session
        if self._scope is None or self._scope.id != scope.id:
            raise MismatchError("scope does not match the active browser session")
        from .session import normalize_origin

        requested = {normalize_origin(item) for item in scope.origins}
        allowed = set(self._session.allowed_origins)
        if requested != allowed:
            raise MismatchError("scope origins do not match the browser allowlist")
        await self._session.ensure_page()
        return self._session

    async def start(self, scope: Scope) -> None:
        self.controller.require_active(self.controller.epoch)
        await self._ensure_session(scope)

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        self._require_open()
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        self.controller.require_active(self.controller.epoch)
        if self._remaining_ms(deadline) <= 0:
            raise BrowserTimeout("observation deadline elapsed")
        await self._ensure_session(scope)
        result = await self.observer.observe(scope, deadline)
        self._current_observation = result.observation
        self._recipes = dict(result.recipes)
        self._last_identity = result.surface_identity
        self.controller.note_observation(result.observation)
        return result.observation

    def _binding_values(self, step: Step, task: Task) -> dict[str, JsonScalar]:
        values: dict[str, JsonScalar] = {}
        for arg in step.args:
            slot = task.slots.get(arg.slot)
            if slot is not None:
                values[arg.name] = slot.value
        return values

    def _effect_for(
        self,
        spec: TargetDefinition,
        op: StepOp,
        bindings: Mapping[str, JsonScalar],
    ) -> Effect:
        effect = Effect(spec.effect_for_action(op.value))
        if op == StepOp.FILL and spec.autosave:
            auto = Effect(spec.autosave_effect or "commit")
            effect = _max_effect(effect, auto)
        if op == StepOp.PRESS and bindings.get("key") == "Enter":
            if not spec.form_submit:
                raise BrowserActionError("form submission is not authorized for this target")
            effect = _max_effect(effect, Effect.COMMIT)
        return effect

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self._require_open()
        self.controller.require_active(self.controller.epoch)
        if self._current_observation is None or obs.id != self._current_observation.id:
            raise StaleObservationError("observation handle is not current")
        if self._scope is None or obs.scope_id != self._scope.id:
            raise MismatchError("observation and scope differ")
        self._task = task
        recipe: LocalRecipe | None = None
        spec: TargetDefinition | None = None
        operation_id: str | None = None
        operation_read_only = False
        expected_record_id: int | None = None
        expected_tenant: str | None = None
        bindings = self._binding_values(step, task)
        if step.target != obs.surface:
            recipe = self._recipes.get(step.target)
            if recipe is None:
                raise StaleObservationError("target has no live local binding")
            if recipe.revision != obs.revision:
                raise StaleObservationError("target revision is stale")
        if step.op == StepOp.INSPECT:
            effect = Effect.READ
            operation_read_only = True
            if recipe is not None and self.site_profile is not None:
                spec = self.site_profile.trusted_target(recipe)
                operation_id = spec.operation if spec is not None else None
            elif recipe is not None:
                spec = None
        elif step.op == StepOp.SCROLL:
            effect = Effect.READ
            operation_read_only = True
        else:
            if recipe is None:
                raise BrowserActionError("only inspect and scroll may target the surface")
            if self.site_profile is None:
                raise BrowserActionError(
                    "site is read-only until an operator authorizes scoped controls"
                )
            spec = self.site_profile.trusted_target(recipe)
            if spec is None:
                raise BrowserActionError("control is not authorized by a trusted target definition")
            if step.op.value not in spec.actions:
                raise BrowserActionError("operation is not authorized for this control")
            if not task_allows_writes(task):
                raise TaskNotVerifiableError(
                    "a task without trusted checks permits observation and inspection only"
                )
            effect = self._effect_for(spec, step.op, bindings)
            operation_id = spec.operation
            if operation_id is None:
                raise BrowserActionError("authorized control has no registered operation")
            opdef = self.site_profile.operation(operation_id)
            if opdef is None or not opdef.known_effect or opdef.effect == "deny":
                raise BrowserActionError("operation is not registered with a known effect")
            if self.registry.get_operation(operation_id) is None:
                raise BrowserActionError("registered operation is missing from the registry")
            operation_read_only = opdef.read_only or opdef.effect == "read"
            if spec.requires_row_key:
                if (
                    recipe.row_key is None
                    or recipe.row_attr != spec.row_key_attr
                    or not _ROW_PATTERN_RE.fullmatch(recipe.row_key)
                    or (
                        spec.row_key_pattern is not None
                        and re.fullmatch(spec.row_key_pattern, recipe.row_key) is None
                    )
                ):
                    raise BrowserActionError("row binding does not satisfy the trusted target")
                if spec.exact_record_id:
                    if not recipe.row_key.isdigit():
                        raise BrowserActionError("row business key is not an exact record id")
                    expected_record_id = int(recipe.row_key)
                    expected_tenant = self._scope.account if self._scope is not None else None
        deadline_ns = self._now_ns() + task.deadline_ms * 1_000_000
        intent = resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self.controller.epoch,
            action_id=new_uuid4(),
            deadline_ns=deadline_ns,
            effect=effect,
            before=(),
            after=list(task.checks),
        )
        self._bound[intent.action_id] = BoundIntent(
            intent=intent,
            recipe=recipe,
            observation_id=obs.id,
            observation_surface=obs.surface,
            identity=self._last_identity,
            revision=obs.revision,
            spec=spec,
            operation_id=operation_id,
            operation_read_only=operation_read_only,
            checks=tuple(task.checks),
            slot_bindings={arg.name: arg.slot for arg in step.args},
            expected_record_id=expected_record_id,
            expected_tenant=expected_tenant,
        )
        return intent

    def display_label(self, recipe: LocalRecipe, spec: TargetDefinition | None) -> str:
        if spec is not None and spec.requires_row_key and recipe.row_key is not None:
            return f"Row {recipe.row_key}"
        if spec is not None and spec.display_label:
            return spec.display_label
        return recipe.name or recipe.role

    def display_target(self, recipe: LocalRecipe, spec: TargetDefinition | None) -> str | None:
        """Sanitized human-readable approval target for a trusted control.

        Untrusted/unprofiled controls keep the generic opaque reference display
        behavior (``display_target None``) in the safety policy.
        """
        if spec is None:
            return None
        if spec.requires_row_key and recipe.row_key is not None:
            raw = f"Row {recipe.row_key}"
        elif spec.display_label:
            raw = spec.display_label
        elif spec.name is not None:
            raw = spec.name
        elif recipe.row_key is not None:
            raw = f"{recipe.role} {recipe.row_key}"
        else:
            raw = recipe.role
        cleaned = mask_text(raw)
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned)
        cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", cleaned)
        cleaned = re.sub(r"<[^<>]{0,512}>", " ", cleaned)
        cleaned = cleaned.replace("<", " ").replace(">", " ")
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return None
        return cleaned[:120]

    def policy_surface(
        self,
        observation: Observation,
        scope: Scope,
        intent: Intent,
        task: Task,
    ) -> Surface:
        """Build the trusted local policy Surface for one resolved intent."""
        del task
        if self._session is None or self._session.current_origin is None:
            raise BrowserUnavailableError("browser session has no active origin")
        origin = self._session.current_origin
        targets: dict[str, TargetSpec] = {}
        operations: dict[str, OperationSpec] = {}
        bound = self._bound.get(intent.action_id)
        for ref, recipe in self._recipes.items():
            spec = self.site_profile.trusted_target(recipe) if self.site_profile else None
            operation_def = (
                self.site_profile.operation(spec.operation)
                if self.site_profile is not None and spec is not None and spec.operation
                else None
            )
            targets[ref] = TargetSpec(
                ref=ref,
                role=recipe.role,
                label=self.display_label(recipe, spec),
                display_target=self.display_target(recipe, spec),
                visible=True,
                enabled=recipe.enabled,
                field_kind=spec.field_kind if spec is not None else None,
                click_effect=(
                    Effect(spec.click_effect)
                    if spec is not None and spec.click_effect is not None
                    else None
                ),
                effect=None,
                tags=spec.tags if spec is not None else frozenset(),
                form_submit=False,
                autosave=spec.autosave if spec is not None else False,
                autosave_effect=(
                    Effect(spec.autosave_effect)
                    if spec is not None and spec.autosave_effect is not None
                    else None
                ),
                reversible=spec.reversible if spec is not None else False,
            )
            if spec is not None and spec.operation is not None and operation_def is not None:
                primary = "click" if "click" in spec.actions else spec.actions[0]
                default_effect = Effect(spec.effect_for_action(primary))
                operations[ref] = OperationSpec(
                    id=spec.operation,
                    effect=default_effect,
                    reversible=(bool(spec.reversible) if default_effect == Effect.DRAFT else False),
                    known_effect=operation_def.known_effect,
                    tags=operation_def.tags,
                    role=recipe.role,
                    field_kind=spec.field_kind,
                )
        targets[observation.surface] = TargetSpec(
            ref=observation.surface,
            role="document",
            label=str(observation.facts.get("title", "") or "page")[:120],
            visible=True,
            enabled=True,
        )
        if intent.target == observation.surface:
            operations[intent.target] = OperationSpec(
                id="browser.surface",
                effect=intent.effect if intent.effect != Effect.COMMIT else Effect.READ,
                reversible=False,
                known_effect=True,
                tags=frozenset({"surface"}),
                role="document",
            )
        else:
            target_recipe = self._recipes.get(intent.target)
            spec = (
                self.site_profile.trusted_target(target_recipe)
                if self.site_profile is not None and target_recipe is not None
                else None
            )
            if intent.op in (StepOp.INSPECT, StepOp.SCROLL) and (
                spec is None or spec.operation is None
            ):
                operations[intent.target] = OperationSpec(
                    id="browser.scroll" if intent.op == StepOp.SCROLL else "browser.inspect",
                    effect=Effect.READ,
                    reversible=False,
                    known_effect=True,
                    tags=frozenset({intent.op.value}),
                    role=target_recipe.role if target_recipe is not None else "document",
                )
            elif spec is not None and spec.operation is not None:
                operation_def = (
                    self.site_profile.operation(spec.operation)
                    if self.site_profile is not None
                    else None
                )
                operations[intent.target] = OperationSpec(
                    id=spec.operation,
                    effect=intent.effect,
                    reversible=(intent.effect == Effect.DRAFT and bool(spec.reversible)),
                    known_effect=bool(operation_def.known_effect) if operation_def else True,
                    tags=operation_def.tags if operation_def else frozenset(),
                    role=target_recipe.role if target_recipe is not None else None,
                    field_kind=spec.field_kind,
                )
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.BROWSER,
            surface="web",
            profile=self.policy_profile,
            origin=origin.normalized(),
            domain=origin.host,
            targets=targets,
            operations=operations,
            watchdog=WatchdogHealth.managed_ready(),
            controller=self.controller,
            authority=self.authority,
            tags=frozenset(),
            slot_bindings=dict(bound.slot_bindings) if bound is not None else {},
            physical=False,
            attended=True,
            unattended=False,
            resource_version=observation.revision,
        )

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        self._require_open()
        if not isinstance(intent, Intent):
            raise ContractError("intent must be an Intent")
        bound = self._bound.pop(intent.action_id, None)
        if bound is None:
            return _refused(intent, ErrorCode.REFUSAL)
        if not _same_intent(bound.intent, intent):
            return _refused(intent, ErrorCode.MISMATCH)
        if not isinstance(permit, SafetyPermit):
            return _refused(intent, ErrorCode.REFUSAL)
        gate = DispatchGate(self.controller, self.authority)
        try:
            result: Result = await gate.handoff_async(
                intent,
                permit,
                lambda: self._execute(intent, bound),
            )
            return result
        except StopRequested:
            return _refused(intent, ErrorCode.INTERRUPTED)
        except (PermitError, ApprovalError, PolicyDenied, SafetyError):
            return _refused(intent, ErrorCode.REFUSAL)
        except ResolutionError as exc:
            return _refused(intent, exc.code)
        except BrowserTimeout:
            return _refused(intent, ErrorCode.TIMEOUT)
        except BrowserError as exc:
            return _refused(intent, exc.code)
        except DeskAgentError as exc:
            return _refused(intent, exc.code)
        except Exception:
            return _possible(intent, ErrorCode.UNCERTAIN)

    def _invalidate_active(self) -> None:
        self._current_observation = None
        self._recipes = {}
        if self._observer is not None:
            self._observer.invalidate()

    async def _refresh_for_dispatch(self, intent: Intent, bound: BoundIntent) -> LocalRecipe | None:
        if self._scope is None:
            raise MismatchError("driver has no active scope")
        result: ObservationResult = await self.observer.observe(self._scope, intent.deadline_ns)
        self._current_observation = result.observation
        self._recipes = dict(result.recipes)
        self._last_identity = result.surface_identity
        if bound.identity is None:
            if (
                result.observation.surface != bound.observation_surface
                or result.observation.revision != bound.revision
            ):
                raise ResolutionError("surface changed since resolution")
            return None
        if (
            result.surface_identity.as_tuple() != bound.identity.as_tuple()
            or result.observation.revision != bound.revision
        ):
            raise ResolutionError("page state changed since resolution")
        if bound.recipe is None:
            return None
        matched: LocalRecipe | None = None
        for recipe in result.recipes.values():
            if (
                recipe.frame == bound.recipe.frame
                and recipe.element_token == bound.recipe.element_token
            ):
                matched = recipe
                break
        if matched is None:
            raise ResolutionError("control is missing after refresh")
        if (
            matched.role != bound.recipe.role
            or matched.name != bound.recipe.name
            or matched.ancestor != bound.recipe.ancestor
            or matched.row_key != bound.recipe.row_key
            or matched.row_attr != bound.recipe.row_attr
            or matched.control_type != bound.recipe.control_type
            or matched.origin != bound.recipe.origin
        ):
            raise ResolutionError("control identity changed after refresh")
        return matched

    def _assert_input_allowed(self, intent: Intent) -> None:
        self.controller.require_active(intent.epoch)
        if self._remaining_ms(intent.deadline_ns) <= 0:
            raise BrowserTimeout("action deadline elapsed before input")

    def _after_input_failure(self, intent: Intent) -> Result | None:
        try:
            self.controller.require_active(intent.epoch)
        except StopRequested:
            return _possible(intent, ErrorCode.INTERRUPTED)
        if self._remaining_ms(intent.deadline_ns) <= 0:
            return _possible(intent, ErrorCode.TIMEOUT)
        return None

    async def _mutation_count(self, page: Page) -> int:
        try:
            value = await page.evaluate(_MUTATION_COUNT_SCRIPT)
        except Exception:
            return 0
        return value if type(value) is int else 0

    async def _wait_dom_assertion(
        self,
        page: Page,
        mode: str,
        before: int,
        deadline_ns: int,
    ) -> bool:
        from playwright.async_api import Error as PlaywrightError

        timeout_ms = min(self._assertion_wait_ms, self._remaining_ms(deadline_ns))
        if timeout_ms <= 0:
            return False
        try:
            await page.wait_for_function(
                _RESULT_ASSERTION_SCRIPT,
                arg={"before": before, "mode": mode},
                timeout=timeout_ms,
            )
            return True
        except PlaywrightError:
            return False

    async def _verify_checks(
        self,
        intent: Intent,
        checks: tuple[Check, ...],
        *,
        timeout_ms: int | None = None,
        signal_waiter: _PageSignalWaiter | None = None,
    ) -> tuple[bool, str | None]:
        if not checks:
            return False, None
        wait_ms = self._assertion_wait_ms
        if timeout_ms is not None:
            wait_ms = max(1, min(wait_ms, timeout_ms))
        assertion_deadline_ns = min(
            intent.deadline_ns,
            self._now_ns() + wait_ms * 1_000_000,
        )
        wall_deadline = (
            time.monotonic() + min(wait_ms, max(1, self._remaining_ms(intent.deadline_ns))) / 1000.0
        )
        owned_waiter: _PageSignalWaiter | None = None
        active_waiter = signal_waiter
        if active_waiter is None and self._session is not None:
            origin = self._session.current_origin
            owned_waiter = _PageSignalWaiter(
                getattr(self._session, "page", None),
                origin=origin.normalized() if origin is not None else None,
            ).__enter__()
            active_waiter = owned_waiter
        try:
            while True:
                self.controller.require_active(intent.epoch)
                all_pass = True
                evidence: str | None = None
                for check in checks:
                    try:
                        verdict = await self.read(check, assertion_deadline_ns)
                    except StopRequested:
                        raise
                    except DeskAgentError:
                        all_pass = False
                        break
                    if verdict.state != VerdictState.PASS:
                        all_pass = False
                        break
                    if verdict.evidence_ref is not None:
                        evidence = verdict.evidence_ref
                if all_pass:
                    return True, evidence
                now = self._now_ns()
                if now >= assertion_deadline_ns or time.monotonic() >= wall_deadline:
                    return False, None
                delay_s = min(0.05, max(0.0, (assertion_deadline_ns - now) / 1e9))
                if active_waiter is not None and active_waiter.active:
                    await active_waiter.wait(delay_s)
                else:
                    await asyncio.sleep(delay_s)
        finally:
            if owned_waiter is not None:
                owned_waiter.close()

    def _orders_field_evidence(
        self,
        *,
        spec: TargetDefinition,
        operation_id: str | None,
        operation_read_only: bool,
        intent: Intent,
        expected: str,
        actual: str,
    ) -> str | None:
        """Exact read-back evidence for the reviewed orders search field only."""
        if actual != expected:
            return None
        if not (
            self.site_profile is not None
            and self.site_profile.id == "orders"
            and operation_id == "orders.search"
            and spec.field_kind == "search"
            and operation_read_only
            and intent.effect == Effect.DRAFT
        ):
            return None
        # The request already binds the value. Keep low-entropy queries out of receipts.
        return f"orders:field:search:{intent.action_id}"

    async def _after_click(
        self,
        intent: Intent,
        bound: BoundIntent,
        recipe: LocalRecipe,
        *,
        before_mutations: int,
        signal_waiter: _PageSignalWaiter | None = None,
    ) -> Result:
        spec = bound.spec
        if spec is None:
            return _possible(intent, ErrorCode.UNCERTAIN)
        page = self.session.page
        post_click = self._after_input_failure(intent)
        if post_click is not None:
            return post_click
        assertion = spec.result_assertion
        if assertion in ("status_loaded", "modal_closed"):
            ok = await self._wait_dom_assertion(
                page, assertion, before_mutations, intent.deadline_ns
            )
            post_assertion = self._after_input_failure(intent)
            if post_assertion is not None:
                return post_assertion
            if not ok:
                return _possible(intent, ErrorCode.TIMEOUT)
        settle_timeout = min(2.0, max(0.05, self._remaining_ms(intent.deadline_ns) / 1000.0))
        await self.session.settle_search_capture(timeout_s=settle_timeout)
        if not bound.operation_read_only:
            try:
                verified, evidence = await self._verify_checks(
                    intent,
                    bound.checks,
                    timeout_ms=2000,
                    signal_waiter=signal_waiter,
                )
            except StopRequested:
                return _possible(intent, ErrorCode.INTERRUPTED)
            if not verified:
                # For a reviewed orders selection commit, independently read
                # the persisted selection API *and* require positive
                # action-correlated capture of this exact POST /api/select
                # returning 409 STALE before allowing a safe re-search.  A
                # malformed/empty/delayed/missing/ambiguous response, or any
                # other selection state, remains POSSIBLE (never replayed).
                if (
                    self.site_profile is not None
                    and self.site_profile.id == "orders"
                    and bound.expected_record_id is not None
                ):
                    remaining = max(0.01, self._remaining_ms(intent.deadline_ns) / 1000.0)
                    await self.session.settle_search_capture(timeout_s=min(0.25, remaining))
                    try:
                        status, payload = await self.session.trusted_get_json(
                            "/api/selection", timeout_ms=1000
                        )
                    except Exception:
                        status, payload = 0, None
                    explicit_null = (
                        status == 200
                        and isinstance(payload, Mapping)
                        and set(payload.keys()) == {"selection"}
                        and payload.get("selection") is None
                    )
                    stale_capture = self.session.has_definite_stale_select(
                        action_id=intent.action_id,
                        expected_order_id=bound.expected_record_id,
                    )
                    if explicit_null and stale_capture:
                        return _refused(intent, ErrorCode.STALE)
                return _possible(intent, ErrorCode.TIMEOUT)
            return _ok(intent, effect=ResultEffect.CONFIRMED, evidence_ref=evidence)
        del recipe
        evidence_ref: str | None = None
        snapshot = self.session.search_evidence_snapshot()
        if (
            self.site_profile is not None
            and self.site_profile.id == "orders"
            and self._task is not None
            and snapshot is not None
            and snapshot.action_id == intent.action_id
        ):
            reader = self.readers.get("orders_search_reader")
            if reader is not None:
                check = Check(
                    reader="orders_search_reader",
                    subject="orders:search",
                    field="result_ids",
                    op=CheckOp.EXISTS,
                    expected_slot=None,
                )
                origin = self.session.current_origin
                if self._scope is None:
                    return _ok(intent, effect=ResultEffect.NONE, evidence_ref=None)
                context = ReadContext(
                    scope=self._scope,
                    task=self._task,
                    origin=origin.normalized() if origin is not None else "",
                    session=self.session,
                    expected_record_id=bound.expected_record_id,
                    expected_tenant=bound.expected_tenant,
                    clock_ns=self._now_ns,
                )
                started_ns = self._now_ns()
                verdict = await reader.read(check, context, intent.deadline_ns)
                current = self.session.search_evidence_snapshot()
                if (
                    verdict.state == VerdictState.PASS
                    and verdict.check_id == check_id_for(check)
                    and started_ns <= verdict.observed_ns <= self._now_ns() <= intent.deadline_ns
                    and verdict.evidence_ref
                    and current is not None
                    and current.action_id == intent.action_id
                    and bound.operation_id == "orders.search"
                    and bound.operation_read_only
                ):
                    evidence_ref = f"orders:search:{intent.action_id}"
        return _ok(intent, effect=ResultEffect.NONE, evidence_ref=evidence_ref)

    async def _execute(self, intent: Intent, bound: BoundIntent) -> Result:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        controller = self.controller
        controller.require_active(intent.epoch)
        if self._scope is None:
            raise MismatchError("driver has no active scope")
        scope = self._scope
        self.session.begin_search_capture(intent.action_id)
        recipe = await self._refresh_for_dispatch(intent, bound)
        if intent.op == StepOp.INSPECT:
            if recipe is None:
                return _ok(intent)
            timeout_ms = min(self._target_wait_ms, self._remaining_ms(intent.deadline_ns))
            await self.resolver.locate(recipe, timeout_ms=timeout_ms)
            return _ok(intent)
        if intent.op == StepOp.SCROLL:
            delta = intent.bindings.get("delta")
            if type(delta) is not int or delta == 0:
                return _refused(intent, ErrorCode.INVALID)
            remaining = self._remaining_ms(intent.deadline_ns)
            if remaining <= 0:
                return _refused(intent, ErrorCode.TIMEOUT)
            controller.require_active(intent.epoch)
            page = self.session.page
            if recipe is not None:
                timeout_ms = min(self._target_wait_ms, remaining)
                located = await self.resolver.locate(recipe, timeout_ms=timeout_ms)
                self._assert_input_allowed(intent)
                with_context = await located.locator.bounding_box(
                    timeout=self._budget_remaining_ms(time.monotonic() + timeout_ms / 1000.0)
                )
                self._assert_input_allowed(intent)
                if with_context is None:
                    raise ResolutionError("control has no bounding box")
                x = with_context["x"] + with_context["width"] / 2
                y = with_context["y"] + with_context["height"] / 2
            else:
                x = 160.0
                y = 160.0
            self._assert_input_allowed(intent)
            try:
                await page.mouse.move(x, y)
            except PlaywrightError:
                self._invalidate_active()
                return _possible(intent, ErrorCode.TIMEOUT)
            after_move = self._after_input_failure(intent)
            if after_move is not None:
                self._invalidate_active()
                return after_move
            self._assert_input_allowed(intent)
            try:
                await page.mouse.wheel(0, int(delta) * 40)
            except PlaywrightError:
                self._invalidate_active()
                return _possible(intent, ErrorCode.TIMEOUT)
            self._invalidate_active()
            after_wheel = self._after_input_failure(intent)
            if after_wheel is not None:
                return after_wheel
            return _ok(intent)
        if recipe is None or bound.spec is None:
            return _refused(intent, ErrorCode.REFUSAL)
        spec = bound.spec
        if not recipe.enabled:
            raise ResolutionError("control was disabled in the observation")
        timeout_ms = min(self._target_wait_ms, self._remaining_ms(intent.deadline_ns))
        if timeout_ms <= 0:
            return _refused(intent, ErrorCode.TIMEOUT)
        target_budget = time.monotonic() + timeout_ms / 1000.0
        target = await self.resolver.locate(recipe, timeout_ms=timeout_ms)
        if intent.op == StepOp.CLICK:
            remaining = min(
                self._budget_remaining_ms(target_budget),
                max(1, self._remaining_ms(intent.deadline_ns)),
            )
            await self.resolver.ensure_click_actionable(target, remaining)
            if bound.expected_record_id is not None:
                self._expected_record_id = bound.expected_record_id
                self._expected_tenant = bound.expected_tenant or scope.account
            self._assert_input_allowed(intent)
            before_mutations = await self._mutation_count(self.session.page)
            self._assert_input_allowed(intent)
            click_remaining = self._remaining_ms(intent.deadline_ns)
            if click_remaining <= 0:
                return _refused(intent, ErrorCode.TIMEOUT)
            if self._on_target_bounds is not None:
                await self._emit_target_bounds(target, click_remaining)
                self._assert_input_allowed(intent)
                click_remaining = self._remaining_ms(intent.deadline_ns)
                if click_remaining <= 0:
                    return _refused(intent, ErrorCode.TIMEOUT)
            origin = self.session.current_origin
            with _PageSignalWaiter(
                self.session.page if not bound.operation_read_only else None,
                origin=origin.normalized() if origin is not None else None,
            ) as signal_waiter:
                try:
                    await target.locator.click(
                        timeout=max(1, min(self._target_wait_ms, click_remaining))
                    )
                except PlaywrightTimeoutError:
                    self._invalidate_active()
                    return _possible(intent, ErrorCode.TIMEOUT)
                except PlaywrightError:
                    self._invalidate_active()
                    return _possible(intent, ErrorCode.UNCERTAIN)
                self._invalidate_active()
                post_click = self._after_input_failure(intent)
                if post_click is not None:
                    return post_click
                return await self._after_click(
                    intent,
                    bound,
                    recipe,
                    before_mutations=before_mutations,
                    signal_waiter=signal_waiter,
                )
        if intent.op == StepOp.FILL:
            remaining = min(
                self._budget_remaining_ms(target_budget),
                max(1, self._remaining_ms(intent.deadline_ns)),
            )
            await self.resolver.ensure_fill_actionable(target, remaining)
            value = intent.bindings.get("value")
            if type(value) is not str:
                return _refused(intent, ErrorCode.INVALID)
            self._assert_input_allowed(intent)
            fill_remaining = self._remaining_ms(intent.deadline_ns)
            if self._on_target_bounds is not None:
                await self._emit_target_bounds(target, fill_remaining)
                self._assert_input_allowed(intent)
                fill_remaining = self._remaining_ms(intent.deadline_ns)
                if fill_remaining <= 0:
                    return _refused(intent, ErrorCode.TIMEOUT)
            requires_check = not bound.operation_read_only and (
                intent.effect == Effect.COMMIT
                or (spec.autosave and (spec.autosave_effect or "commit") == "commit")
            )
            origin = self.session.current_origin
            with _PageSignalWaiter(
                self.session.page if requires_check else None,
                origin=origin.normalized() if origin is not None else None,
            ) as signal_waiter:
                try:
                    await target.locator.fill(
                        value,
                        timeout=max(1, min(self._target_wait_ms, fill_remaining)),
                    )
                except PlaywrightTimeoutError:
                    self._invalidate_active()
                    return _possible(intent, ErrorCode.TIMEOUT)
                except PlaywrightError:
                    self._invalidate_active()
                    return _possible(intent, ErrorCode.UNCERTAIN)
                self._invalidate_active()
                after_fill = self._after_input_failure(intent)
                if after_fill is not None:
                    return after_fill
                try:
                    actual = await target.locator.input_value(
                        timeout=max(1, min(self._target_wait_ms, fill_remaining))
                    )
                except PlaywrightError:
                    return _possible(intent, ErrorCode.UNCERTAIN)
                after_read = self._after_input_failure(intent)
                if after_read is not None:
                    return after_read
                if actual != value:
                    return _possible(intent, ErrorCode.MISMATCH)
                if requires_check:
                    try:
                        verified, evidence = await self._verify_checks(
                            intent,
                            bound.checks,
                            signal_waiter=signal_waiter,
                        )
                    except StopRequested:
                        return _possible(intent, ErrorCode.INTERRUPTED)
                    if not verified:
                        return _possible(intent, ErrorCode.TIMEOUT)
                    return _ok(intent, effect=ResultEffect.CONFIRMED, evidence_ref=evidence)
            evidence_ref = self._orders_field_evidence(
                spec=spec,
                operation_id=bound.operation_id,
                operation_read_only=bound.operation_read_only,
                intent=intent,
                expected=value,
                actual=actual,
            )
            return _ok(intent, effect=ResultEffect.CONFIRMED, evidence_ref=evidence_ref)
        if intent.op == StepOp.PRESS:
            key_value = intent.bindings.get("key")
            if not isinstance(key_value, str) or key_value not in ("Tab", "Escape", "Enter"):
                return _refused(intent, ErrorCode.INVALID)
            key = key_value
            if key == "Enter":
                if not spec.form_submit or bound.operation_id is None:
                    raise BrowserActionError("form submission is not authorized for this target")
                if self.site_profile is None:
                    raise BrowserActionError("no site profile authorizes form submission")
                opdef = self.site_profile.operation(bound.operation_id)
                if opdef is None or not opdef.read_only or opdef.effect != "read":
                    raise BrowserActionError("only the read-only search form may be submitted")
            remaining = min(
                self._budget_remaining_ms(target_budget),
                max(1, self._remaining_ms(intent.deadline_ns)),
            )
            await self.resolver.ensure_press_actionable(target, remaining)
            self._assert_input_allowed(intent)
            before_mutations = await self._mutation_count(self.session.page)
            self._assert_input_allowed(intent)
            press_remaining = self._remaining_ms(intent.deadline_ns)
            if press_remaining <= 0:
                return _refused(intent, ErrorCode.TIMEOUT)
            if self._on_target_bounds is not None:
                await self._emit_target_bounds(target, press_remaining)
                self._assert_input_allowed(intent)
                press_remaining = self._remaining_ms(intent.deadline_ns)
                if press_remaining <= 0:
                    return _refused(intent, ErrorCode.TIMEOUT)
            try:
                await target.locator.press(
                    key,
                    timeout=max(1, min(self._target_wait_ms, press_remaining)),
                )
            except PlaywrightTimeoutError:
                self._invalidate_active()
                return _possible(intent, ErrorCode.TIMEOUT)
            except PlaywrightError:
                self._invalidate_active()
                return _possible(intent, ErrorCode.UNCERTAIN)
            self._invalidate_active()
            post_press = self._after_input_failure(intent)
            if post_press is not None:
                return post_press
            assertion = spec.result_assertion
            if key == "Enter" and assertion in ("status_loaded", "modal_closed"):
                ok = await self._wait_dom_assertion(
                    self.session.page, assertion, before_mutations, intent.deadline_ns
                )
                post_assertion = self._after_input_failure(intent)
                if post_assertion is not None:
                    return post_assertion
                if not ok:
                    return _possible(intent, ErrorCode.TIMEOUT)
                settle_timeout = min(
                    2.0, max(0.05, self._remaining_ms(intent.deadline_ns) / 1000.0)
                )
                await self.session.settle_search_capture(timeout_s=settle_timeout)
            return _ok(intent, effect=ResultEffect.NONE)
        return _refused(intent, ErrorCode.REFUSAL)

    async def read_field_value(self, ref: str, deadline: int) -> str | None:
        """Read the current input value for an observed ref without modifying the page.

        Returns ``None`` if the control cannot be located or read (fail closed).
        """
        from playwright.async_api import Error as PlaywrightError

        self._require_open()
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        self.controller.require_active(self.controller.epoch)
        remaining = self._remaining_ms(deadline)
        if remaining <= 0:
            raise BrowserTimeout("field read deadline elapsed")
        recipe = self._recipes.get(ref)
        if recipe is None:
            return None
        timeout_ms = max(1, min(self._target_wait_ms, remaining))
        try:
            target = await self.resolver.locate(recipe, timeout_ms=timeout_ms)
            self.controller.require_active(self.controller.epoch)
            value: str = await target.locator.input_value(
                timeout=max(1, min(self._target_wait_ms, self._remaining_ms(deadline)))
            )
            self.controller.require_active(self.controller.epoch)
            return value
        except (StopRequested, BrowserTimeout):
            raise
        except (ResolutionError, PlaywrightError, DeskAgentError):
            return None

    async def read(self, check: Check, deadline: int) -> Verdict:
        self._require_open()
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        if self._scope is None or self._session is None:
            raise MismatchError("read requires an active observed scope")
        spec = self.registry.get_reader(check.reader)
        if spec is None:
            raise ContractError("check reader is not registered")
        if check.field not in spec.fields and not self.registry.has_field(check.field):
            raise ContractError("check field is not registered for this reader")
        reader = self.readers.get(check.reader)
        if reader is None:
            raise UnavailableError("check reader implementation is unavailable")
        origin = self._session.current_origin
        context = ReadContext(
            scope=self._scope,
            task=self._task,
            origin=origin.normalized() if origin is not None else "",
            session=self._session,
            expected_record_id=self._expected_record_id,
            expected_tenant=self._expected_tenant,
            clock_ns=self._now_ns,
        )
        return await reader.read(check, context, deadline)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._bound.clear()
        self._current_observation = None
        self._recipes = {}
        if self._session is not None:
            await self._session.close()
        elif self._last_session is not None:
            await self._last_session.close()
        if self._observer is not None:
            self._observer.invalidate()

    async def __aenter__(self) -> BrowserDriver:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        await self.close()
