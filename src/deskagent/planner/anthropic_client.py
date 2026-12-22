"""Direct Anthropic Messages planner with bounded reasoning and strict outcomes.

Instantiates the locked official Python SDK as ``AsyncAnthropic`` with
``max_retries=0`` and the fixed standard API endpoint. The API key is read from
the local credential store or ``ANTHROPIC_API_KEY`` for development and is
never logged, persisted or passed to child processes. Every decision is a fresh
one-turn streamed request with a stable cached tools+system prefix; partial tool
input is never treated as an action, and a late response cannot revive an old
stop epoch.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import json
import os
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic
import httpx2
from anthropic import AsyncAnthropic

from ..contracts.actions import Proposal, parse_proposal
from ..contracts.errors import (
    DeskAgentError,
    ErrorCode,
    MismatchError,
    StaleObservationError,
    StopRequested,
    TaskNotVerifiableError,
)
from ..contracts.ports import Clock, StopToken
from ..contracts.types import new_uuid4
from ..safety.stop import StopController
from ..state.budget import BudgetError, BudgetExceeded, UsageConflictError, UsageRecord
from ..state.metrics import disable_sdk_debug_logging
from ..state.receipts import Journal, Keychain
from .context import (
    BuiltUserContent,
    PlannerContext,
    PlannerContextError,
    build_user_blocks,
    validate_proposal_against_context,
)
from .prompt import (
    ABSOLUTE_TIMEOUT_LOW_S,
    ABSOLUTE_TIMEOUT_MEDIUM_S,
    CONNECT_TIMEOUT_S,
    EFFORT_LOW,
    EFFORT_MEDIUM,
    ENVELOPE_MARGIN_TOKENS,
    JITTER_MAX_S,
    MAX_INPUT_TOKENS,
    MODEL,
    NEAR_CAP_TOKENS,
    STANDARD_API_BASE_URL,
    STREAM_IDLE_TIMEOUT_S,
    PlannerConfigurationError,
    PlannerError,
    PlannerInputOverflowError,
    StrictSchemaError,
    build_count_params,
    build_stream_params,
    conservative_input_bound,
    effort_settings,
    load_system_prompt,
    max_tokens_for_effort,
    stable_prefix_bytes,
    verify_provider_schema,
)
from .usage import (
    CacheDiagnostic,
    PlannerBudgetError,
    UsageCounters,
    cache_diagnostic,
    counters_from_provider,
    estimated_usage,
    failed_usage,
    known_usage,
    normalize_provider_request_id,
    record_attempt_usage,
    upper_bound_for_max_tokens,
)

__all__ = [
    "ABSOLUTE_TIMEOUT_LOW_S",
    "ABSOLUTE_TIMEOUT_MEDIUM_S",
    "API_KEY_NAME",
    "CONNECT_TIMEOUT_S",
    "JITTER_MAX_S",
    "MAX_ATTEMPTS_PER_DECISION",
    "STANDARD_API_BASE_URL",
    "AnthropicPlanner",
    "PlannerBudgetError",
    "PlannerBusyError",
    "PlannerClosedError",
    "PlannerConfigurationError",
    "PlannerContextError",
    "PlannerCredentialError",
    "PlannerError",
    "PlannerInputOverflowError",
    "PlannerOutcome",
    "PlannerPausedError",
    "PlannerProviderError",
    "PlannerRefusalError",
    "PlannerTiming",
    "StrictSchemaError",
    "anthropic",
    "child_env_without_secrets",
    "load_api_key",
]

API_KEY_NAME = "deskagent.anthropic.api_key.v1"
MAX_ATTEMPTS_PER_DECISION = 4
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 529, 500, 502, 503, 504})
TRANSIENT_5XX_CODES: frozenset[int] = frozenset({500, 502, 503, 504})
SENSITIVE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_WEBHOOK_SIGNING_KEY",
        "ANTHROPIC_IDENTITY_TOKEN",
        "ANTHROPIC_IDENTITY_TOKEN_FILE",
        "ANTHROPIC_FEDERATION_RULE_ID",
        "ANTHROPIC_ORGANIZATION_ID",
    }
)
_SENSITIVE_ENV_MARKERS = (
    "API_KEY",
    "AUTH_TOKEN",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
)
_API_KEY_RE = re.compile(r"^[^\s\x00-\x1f\x7f]+$")
_ACTIVE_RUNS: set[str] = set()
_ACTIVE_RUNS_LOCK = threading.Lock()


class PlannerCredentialError(PlannerError):
    """No valid Anthropic API credential could be loaded."""

    code = ErrorCode.BLOCKED


class PlannerBusyError(PlannerError):
    """Another decision request is already in flight for this run."""

    code = ErrorCode.BLOCKED


class PlannerClosedError(PlannerError):
    """The planner or its transport was closed (including on emergency stop)."""

    code = ErrorCode.UNAVAILABLE


class PlannerProviderError(PlannerError):
    """Provider transport, status or stream failure with bounded retry metadata."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.UNAVAILABLE,
        retryable: bool = False,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retryable = retryable
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.provider_request_id = provider_request_id


class PlannerRefusalError(PlannerError):
    """Provider safety refusal; terminal and never repaired or retried."""

    code = ErrorCode.REFUSAL
    terminal = True

    def __init__(self, message: str = "provider refused the decision request", **_: Any) -> None:
        super().__init__(message)


class PlannerPausedError(PlannerError):
    """One fresh medium repair also failed; the controller must pause."""

    code = ErrorCode.UNCERTAIN
    pause = True

    def __init__(
        self,
        message: str = "planner paused after one medium repair attempt",
        *,
        reason_code: str = "schema_invalid",
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.request_id = request_id


@dataclass(frozen=True)
class PlannerTiming:
    """Monotonic timing marks for one completed decision attempt."""

    start_ns: int
    first_byte_ns: int | None
    complete_proposal_ns: int | None
    executable_plan_ns: int | None

    @property
    def client_ttft_ns(self) -> int | None:
        if self.first_byte_ns is None:
            return None
        return self.first_byte_ns - self.start_ns

    @property
    def proposal_complete_elapsed_ns(self) -> int | None:
        if self.complete_proposal_ns is None:
            return None
        return self.complete_proposal_ns - self.start_ns

    @property
    def executable_plan_elapsed_ns(self) -> int | None:
        if self.executable_plan_ns is None:
            return None
        return self.executable_plan_ns - self.start_ns

    @property
    def plan_build_ns(self) -> int | None:
        if self.executable_plan_ns is None or self.complete_proposal_ns is None:
            return None
        return self.executable_plan_ns - self.complete_proposal_ns


@dataclass(frozen=True)
class PlannerOutcome:
    """Validated proposal plus measured timing, usage, cache and attempt metadata."""

    proposal: Proposal
    effort: str
    max_tokens: int
    repair_used: bool
    attempts: int
    request_id: str
    provider_request_id: str | None
    usage: UsageRecord
    timing: PlannerTiming
    cache: CacheDiagnostic


@dataclass(frozen=True)
class _PreparedRequest:
    built: BuiltUserContent
    messages: list[dict[str, Any]]
    estimate_tokens: int
    official_count: int | None
    trimmed: bool
    nodes_omitted: int


@dataclass(frozen=True)
class _CompletedAttempt:
    message: Any
    request_id: str
    provider_request_id: str | None
    usage_record: UsageRecord
    counters: UsageCounters
    cache: CacheDiagnostic
    start_ns: int
    first_byte_ns: int | None
    complete_ns: int
    effort: str
    max_tokens: int
    attempt_number: int


@dataclass(frozen=True)
class _RepairableFailure:
    reason_code: str


class _NullStopToken:
    def __init__(self, epoch: int = 0) -> None:
        self._epoch = epoch

    @property
    def epoch(self) -> int:
        return self._epoch

    def check(self, epoch: int) -> None:
        if epoch != self._epoch:
            raise StopRequested("stop token rejected this epoch")


class _MonotonicClock:
    def now_ns(self) -> int:
        return time.monotonic_ns()


def _validate_api_key(value: str) -> str:
    if not isinstance(value, str) or not value or _API_KEY_RE.fullmatch(value) is None:
        raise PlannerCredentialError("Anthropic API credential format is invalid")
    if len(value) < 8:
        raise PlannerCredentialError("Anthropic API credential format is invalid")
    return value


def load_api_key(
    *,
    credential_store: Keychain | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the API key from local credential storage, else ANTHROPIC_API_KEY."""
    lookup_env: Mapping[str, str] = os.environ if env is None else env
    store = credential_store
    if store is None and env is None:
        from ..state.receipts import SystemKeychain

        store = SystemKeychain()
    if store is not None:
        raw: Any = None
        try:
            raw = store.get(API_KEY_NAME)
        except Exception:
            raw = None
        if isinstance(raw, (bytes, bytearray)) and raw:
            try:
                decoded = bytes(raw).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PlannerCredentialError(
                    "local Anthropic credential is not valid UTF-8"
                ) from exc
            return _validate_api_key(decoded)
        if isinstance(raw, str) and raw:
            return _validate_api_key(raw)
    environment_value = lookup_env.get("ANTHROPIC_API_KEY")
    if isinstance(environment_value, str) and environment_value:
        return _validate_api_key(environment_value)
    raise PlannerCredentialError("no Anthropic API credential is available")


def child_env_without_secrets(
    base_env: Mapping[str, str] | None = None,
    *,
    secret_values: Iterable[str] = (),
) -> dict[str, str]:
    """Return an environment safe for child processes with API keys stripped."""
    env: dict[str, str] = dict(os.environ if base_env is None else base_env)
    secrets = tuple(value for value in secret_values if isinstance(value, str) and value)
    for key in list(env):
        upper = key.upper()
        if upper in SENSITIVE_ENV_KEYS or upper.startswith("ANTHROPIC_"):
            env.pop(key, None)
            continue
        if any(marker in upper for marker in _SENSITIVE_ENV_MARKERS):
            env.pop(key, None)
            continue
        if secrets and any(secret in env[key] for secret in secrets):
            env.pop(key, None)
    return env


def _acquire_run(run_id: str) -> bool:
    with _ACTIVE_RUNS_LOCK:
        if run_id in _ACTIVE_RUNS:
            return False
        _ACTIVE_RUNS.add(run_id)
        return True


def _release_run(run_id: str) -> None:
    with _ACTIVE_RUNS_LOCK:
        _ACTIVE_RUNS.discard(run_id)


def _retry_after_seconds(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = None
    with contextlib.suppress(Exception):
        raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    with contextlib.suppress(ValueError):
        seconds = float(text)
        if seconds >= 0:
            return seconds
    with contextlib.suppress(Exception):
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return max(0.0, (parsed - datetime.now(UTC)).total_seconds())
    return None


def _exception_causes(exc: BaseException) -> list[BaseException]:
    causes: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        causes.append(current)
        current = current.__cause__ or current.__context__
    return causes


def _is_connect_timeout(exc: BaseException) -> bool:
    return any(
        isinstance(cause, (httpx2.ConnectTimeout, httpx2.ConnectError))
        for cause in _exception_causes(exc)
    )


def _status_code(exc: BaseException) -> int | None:
    value = getattr(exc, "status_code", None)
    return value if type(value) is int else None


def _headers_from_exception(exc: BaseException) -> Any:
    response = getattr(exc, "response", None)
    return getattr(response, "headers", None) if response is not None else None


def _provider_request_id_from_exception(exc: BaseException) -> str | None:
    direct = normalize_provider_request_id(getattr(exc, "request_id", None))
    if direct is not None:
        return direct
    headers = _headers_from_exception(exc)
    if headers is not None:
        with contextlib.suppress(Exception):
            return normalize_provider_request_id(headers.get("request-id"))
    return None


def _map_status_code(status: int) -> ErrorCode:
    if status in (401, 403):
        return ErrorCode.BLOCKED
    if status == 429 or status == 529 or status in TRANSIENT_5XX_CODES or status >= 500:
        return ErrorCode.UNAVAILABLE
    if 400 <= status < 500:
        return ErrorCode.INVALID
    return ErrorCode.UNAVAILABLE


def _reason_for_status(status: int) -> str:
    if status in (401, 403):
        return "blocked"
    if status == 429 or status == 529 or status >= 500:
        return "transport_failure"
    return "failed"


def _classify_validation_error(exc: DeskAgentError) -> str:
    message = str(exc).lower()
    if any(token in message for token in ("slot", "binding", "argument", "parameter", "bindings")):
        return "invalid_binding"
    if any(
        token in message for token in ("target", "issued", "operation", "skill", "frame", "node")
    ):
        return "invalid_reference"
    return "schema_invalid"


class AnthropicPlanner:
    """One-run direct Haiku planner implementing the async Planner port."""

    def __init__(
        self,
        *,
        run_id: str,
        journal: Journal,
        credential_store: Keychain | None = None,
        env: Mapping[str, str] | None = None,
        stop: StopToken | None = None,
        controller: StopController | None = None,
        epoch: int | None = None,
        clock: Clock | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rand: Callable[[], float] | None = None,
        retry_limit: int = 1,
        prompt_path: Path | None = None,
    ) -> None:
        if not isinstance(run_id, str) or not run_id or ".." in run_id or "/" in run_id:
            raise PlannerConfigurationError("run_id must be an opaque identifier")
        if not isinstance(journal, Journal):
            raise PlannerConfigurationError("journal must be a ticket-04 Journal")
        if type(retry_limit) is not int or not (0 <= retry_limit <= 1):
            raise PlannerConfigurationError("retry_limit must be 0 or 1")
        self.run_id = run_id
        self._journal = journal
        self._credential_store = credential_store
        self._env = env
        self._retry_limit = retry_limit
        self._transport = transport
        self._sleep: Callable[[float], Awaitable[None]] = (
            sleep if sleep is not None else asyncio.sleep
        )
        self._rand: Callable[[], float] = rand if rand is not None else random.random
        self._clock: Clock = clock if clock is not None else _MonotonicClock()
        active_controller = controller
        if active_controller is None and isinstance(stop, StopController):
            active_controller = stop
        self._controller: StopController | None = active_controller
        if stop is None:
            stop = controller if controller is not None else _NullStopToken(epoch or 0)
        self._stop: StopToken = stop
        if epoch is not None:
            if type(epoch) is not int or epoch < 0:
                raise PlannerConfigurationError("epoch must be a non-negative integer")
            self._epoch = epoch
        elif controller is not None:
            self._epoch = controller.epoch
        else:
            candidate_epoch = getattr(stop, "epoch", 0)
            self._epoch = candidate_epoch if type(candidate_epoch) is int else 0
        self._system_text = load_system_prompt(prompt_path)
        self._tool = verify_provider_schema()
        self._state = "new"
        self._client: AsyncAnthropic | None = None
        self._http_client: httpx2.AsyncClient | None = None
        self._start_lock: asyncio.Lock | None = None
        self._fixed_prefix_tokens: int | None = None
        self._fixed_prefix_source = "unmeasured"
        self.cold_setup_ns: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._current_task: asyncio.Task[Any] | None = None
        self._stop_signalled = False
        self._transport_close_scheduled = False
        if self._controller is not None:
            self._controller.register_stop_hook(f"planner:{self.run_id}", self._on_stop)

    @property
    def closed(self) -> bool:
        return self._state == "closed"

    @property
    def stopped(self) -> bool:
        return self._stop_signalled

    def _stop_requested(self) -> bool:
        return self._stop_signalled

    @property
    def fixed_prefix_tokens(self) -> int | None:
        return self._fixed_prefix_tokens

    @property
    def fixed_prefix_source(self) -> str:
        return self._fixed_prefix_source

    @property
    def epoch(self) -> int:
        return self._epoch

    def _now_ns(self) -> int:
        value = self._clock.now_ns()
        if type(value) is not int or value < 0:
            raise PlannerConfigurationError("monotonic clock returned invalid nanoseconds")
        return value

    def _remaining_seconds(self, deadline: int) -> float:
        return (deadline - self._now_ns()) / 1_000_000_000.0

    def _on_stop(self) -> None:
        self._stop_signalled = True
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        task = self._current_task
        if task is not None and not task.done():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        if self._client is not None and not self._transport_close_scheduled:
            self._transport_close_scheduled = True
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._schedule_transport_close)

    def _schedule_transport_close(self) -> None:
        if self._client is None:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(self._close_transport())

    async def _close_transport(self) -> None:
        client = self._client
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

    async def start(self) -> None:
        """Verify the strict schema setup, create the SDK client and count the prefix."""
        if self._state == "closed" or self._stop_signalled:
            raise PlannerClosedError("planner transport is closed")
        if self._state == "started":
            return
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._state == "started":
                return
            if self._state == "closed" or self._stop_signalled:
                raise PlannerClosedError("planner transport is closed")
            started_real_ns = time.monotonic_ns()
            self._loop = asyncio.get_running_loop()
            disable_sdk_debug_logging()
            verify_provider_schema(self._tool)
            api_key = load_api_key(
                credential_store=self._credential_store,
                env=self._env,
            )
            timeout = httpx2.Timeout(
                connect=CONNECT_TIMEOUT_S,
                read=STREAM_IDLE_TIMEOUT_S,
                write=STREAM_IDLE_TIMEOUT_S,
                pool=CONNECT_TIMEOUT_S,
            )
            http_client = httpx2.AsyncClient(
                transport=self._transport,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
            client = AsyncAnthropic(
                api_key=api_key,
                max_retries=0,
                base_url=STANDARD_API_BASE_URL,
                timeout=timeout,
                http_client=http_client,
                default_headers={},
                open_telemetry=False,
            )
            # Ignore ambient ANTHROPIC_CUSTOM_HEADERS/beta-style header overrides.
            client._custom_headers = {}
            if str(client.base_url).rstrip("/") != STANDARD_API_BASE_URL or client.max_retries != 0:
                with contextlib.suppress(Exception):
                    await client.close()
                raise PlannerConfigurationError(
                    "AsyncAnthropic must use the standard endpoint with max_retries=0"
                )
            self._client = client
            self._http_client = http_client
            self._fixed_prefix_tokens, self._fixed_prefix_source = await self._measure_fixed_prefix(
                client
            )
            self._state = "started"
            self.cold_setup_ns = max(0, time.monotonic_ns() - started_real_ns)

    async def _measure_fixed_prefix(self, client: AsyncAnthropic) -> tuple[int, str]:
        prefix_messages: list[dict[str, Any]] = [{"role": "user", "content": "."}]
        params = build_count_params(
            system_text=self._system_text,
            messages=prefix_messages,
            effort=EFFORT_MEDIUM,
            include_cache_control=False,
        )
        try:
            async with asyncio.timeout(ABSOLUTE_TIMEOUT_LOW_S):
                counted = await client.messages.count_tokens(**params)
            value = getattr(counted, "input_tokens", None)
            if type(value) is not int or value < 0:
                raise ValueError("invalid token count")
            return value, "official"
        except Exception:
            # Conservative fallback if the count endpoint is unavailable: every
            # byte of the canonical tools+system prefix is an upper bound on its
            # token count, plus the envelope margin. This intentionally pushes
            # the pre-send estimate near/over the cap so an official count must
            # succeed before any message request is sent; otherwise fail closed.
            fallback = len(stable_prefix_bytes(self._system_text)) + ENVELOPE_MARGIN_TOKENS
            return fallback, "byte_estimate_fallback"

    async def aclose(self) -> None:
        """Close the provider transport and unregister the stop hook."""
        if self._state == "closed":
            return
        self._state = "closed"
        if self._controller is not None:
            self._controller.unregister_stop_hook(self._on_stop)
        client = self._client
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        self._client = None
        self._http_client = None

    async def __aenter__(self) -> AnthropicPlanner:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def decide(self, context: object, deadline: int) -> Proposal:
        """Return one locally validated proposal; never performs any action."""
        outcome = await self.decide_detailed(context, deadline)
        return outcome.proposal

    async def decide_detailed(self, context: object, deadline: int) -> PlannerOutcome:
        """Like :meth:`decide` but returns timing, usage, cache and attempt metadata."""
        if not isinstance(context, PlannerContext):
            raise PlannerContextError("decide requires a PlannerContext")
        if type(deadline) is not int or deadline < 0:
            raise PlannerConfigurationError("deadline must be non-negative integer nanoseconds")
        if self._state == "closed" or self._stop_requested():
            if self._stop_requested():
                raise StopRequested("planner stop was requested")
            raise PlannerClosedError("planner transport is closed")
        effective_epoch = context.epoch if context.epoch is not None else self._epoch
        stop = self._stop
        stop.check(effective_epoch)
        if not _acquire_run(self.run_id):
            raise PlannerBusyError("a planner request is already in flight for this run")
        try:
            self._loop = asyncio.get_running_loop()
            decide_task = asyncio.current_task()
            previous_task = self._current_task
            self._current_task = decide_task
            if deadline <= self._now_ns():
                raise PlannerProviderError(
                    "task deadline elapsed before provider request",
                    code=ErrorCode.TIMEOUT,
                )
            if self._state != "started":
                await self.start()
            stop.check(effective_epoch)
            initial_effort = self._choose_effort(context)
            effort = initial_effort
            repair_used = False
            repair_code: str | None = None
            attempts = 0
            while True:
                max_tokens = max_tokens_for_effort(effort)
                prepared = await self._prepare_request(
                    context,
                    effort=effort,
                    repair_code=repair_code,
                    deadline=deadline,
                    epoch=effective_epoch,
                )
                logical_attempts = 0
                while True:
                    if attempts >= MAX_ATTEMPTS_PER_DECISION:
                        raise PlannerProviderError(
                            "planner exceeded its bounded attempt budget",
                            code=ErrorCode.BLOCKED,
                        )
                    stop.check(effective_epoch)
                    if deadline <= self._now_ns():
                        raise PlannerProviderError(
                            "task deadline elapsed before provider request",
                            code=ErrorCode.TIMEOUT,
                        )
                    attempts += 1
                    logical_attempts += 1
                    try:
                        attempt = await self._perform_attempt(
                            context,
                            prepared=prepared,
                            effort=effort,
                            max_tokens=max_tokens,
                            epoch=effective_epoch,
                            deadline=deadline,
                            attempt_number=attempts,
                        )
                    except PlannerProviderError as exc:
                        if self._stop_requested():
                            try:
                                stop.check(effective_epoch)
                            except StopRequested as stop_exc:
                                raise stop_exc from None
                        if (
                            exc.retryable
                            and logical_attempts <= self._retry_limit
                            and attempts < MAX_ATTEMPTS_PER_DECISION
                        ):
                            delay = self._retry_delay(exc, deadline=deadline)
                            if delay is None:
                                raise
                            await self._sleep(delay)
                            stop.check(effective_epoch)
                            if deadline <= self._now_ns():
                                raise PlannerProviderError(
                                    "task deadline elapsed during retry wait",
                                    code=ErrorCode.TIMEOUT,
                                ) from exc
                            continue
                        raise
                    evaluation = self._evaluate_attempt(
                        attempt,
                        context=context,
                        epoch=effective_epoch,
                    )
                    if isinstance(evaluation, Proposal):
                        stop.check(effective_epoch)
                        plan_ready_ns = max(attempt.complete_ns, self._now_ns())
                        stop.check(effective_epoch)
                        self._emit_plan_ready(attempt, plan_ready_ns)
                        stop.check(effective_epoch)
                        timing = PlannerTiming(
                            start_ns=attempt.start_ns,
                            first_byte_ns=attempt.first_byte_ns,
                            complete_proposal_ns=attempt.complete_ns,
                            executable_plan_ns=plan_ready_ns,
                        )
                        return PlannerOutcome(
                            proposal=evaluation,
                            effort=attempt.effort,
                            max_tokens=attempt.max_tokens,
                            repair_used=repair_used,
                            attempts=attempts,
                            request_id=attempt.request_id,
                            provider_request_id=attempt.provider_request_id,
                            usage=attempt.usage_record,
                            timing=timing,
                            cache=attempt.cache,
                        )
                    # One fresh medium repair, then pause.
                    if repair_used:
                        stop.check(effective_epoch)
                        raise PlannerPausedError(
                            "one medium repair also failed; planner is paused",
                            reason_code=evaluation.reason_code,
                            request_id=attempt.request_id,
                        )
                    repair_used = True
                    repair_code = evaluation.reason_code
                    effort = EFFORT_MEDIUM
                    break
        finally:
            if self._stop_requested() and self._client is not None:
                with contextlib.suppress(Exception):
                    await self._close_transport()
            if self._current_task is decide_task:
                self._current_task = previous_task
            _release_run(self.run_id)

    def _choose_effort(self, context: PlannerContext) -> str:
        if context.verified_checkpoint:
            return EFFORT_LOW
        if context.cross_app_initial:
            return EFFORT_MEDIUM
        if context.repair_trigger in {"ambiguous_evidence", "failed_verification", "truncation"}:
            return EFFORT_MEDIUM
        return EFFORT_LOW

    def _retry_delay(self, exc: PlannerProviderError, *, deadline: int) -> float | None:
        remaining = self._remaining_seconds(deadline)
        if remaining <= 0:
            return None
        if exc.retry_after_s is not None:
            delay = max(0.0, float(exc.retry_after_s))
            if delay > remaining:
                return None
            return delay
        raw_rand = float(self._rand())
        fractional = min(1.0, max(0.0, raw_rand))
        delay = fractional * JITTER_MAX_S
        if delay > remaining:
            return None
        return delay

    async def _prepare_request(
        self,
        context: PlannerContext,
        *,
        effort: str,
        repair_code: str | None,
        deadline: int,
        epoch: int,
    ) -> _PreparedRequest:
        if self._client is None or self._fixed_prefix_tokens is None:
            raise PlannerClosedError("planner is not started")
        stop = self._stop
        stop.check(epoch)
        fixed = self._fixed_prefix_tokens
        built = build_user_blocks(context, repair_code=repair_code, trim_unrelated=False)
        estimate = conservative_input_bound(fixed, built.dynamic_bytes)
        trimmed = False
        nodes_omitted = 0
        official_count: int | None = None
        if estimate >= NEAR_CAP_TOKENS:
            trimmed_built = build_user_blocks(
                context,
                repair_code=repair_code,
                trim_unrelated=True,
            )
            nodes_omitted = trimmed_built.nodes_omitted
            trimmed = nodes_omitted > 0
            if trimmed:
                built = trimmed_built
                estimate = conservative_input_bound(fixed, built.dynamic_bytes)
            messages = [{"role": "user", "content": list(built.blocks)}]
            stop.check(epoch)
            remaining = self._remaining_seconds(deadline)
            if remaining <= 0:
                raise PlannerProviderError(
                    "task deadline elapsed before token count",
                    code=ErrorCode.TIMEOUT,
                )
            count_params = build_count_params(
                system_text=self._system_text,
                messages=messages,
                effort=effort,
                include_cache_control=False,
            )
            try:
                async with asyncio.timeout(min(ABSOLUTE_TIMEOUT_LOW_S, remaining)):
                    counted = await self._client.messages.count_tokens(**count_params)
                value = getattr(counted, "input_tokens", None)
                if type(value) is not int or value < 0:
                    raise ValueError("invalid token count")
                official_count = value
            except Exception as exc:
                raise PlannerProviderError(
                    "official token count failed before send; refusing overflow",
                    code=ErrorCode.UNAVAILABLE,
                ) from exc
            stop.check(epoch)
            if official_count > MAX_INPUT_TOKENS:
                raise PlannerInputOverflowError(
                    "request exceeds the 16,384-token input cap after bounded trimming"
                )
        else:
            messages = [{"role": "user", "content": list(built.blocks)}]
        return _PreparedRequest(
            built=built,
            messages=messages,
            estimate_tokens=estimate,
            official_count=official_count,
            trimmed=trimmed,
            nodes_omitted=nodes_omitted,
        )

    def _choose_request_id(self, provider_request_id: str | None, fallback: str) -> str:
        if provider_request_id is not None:
            try:
                existing = self._journal.get_usage(provider_request_id)
            except Exception:
                existing = None
            if existing is None:
                return provider_request_id
        return fallback

    def _release_reservation(self, reservation: Any) -> None:
        if reservation is not None:
            self._journal.budget.release(reservation)

    def _emit_failed_event(
        self,
        *,
        request_id: str,
        code: ErrorCode,
        reason: str,
        attempt_number: int,
        offset_ns: int,
    ) -> None:
        with contextlib.suppress(Exception):
            self._journal.emit(
                "provider_failed",
                {
                    "request_id": request_id,
                    "code": code.value,
                    "reason": reason,
                    "attempt": attempt_number,
                },
                run_id=self.run_id,
                offset_ns=offset_ns,
            )

    def _emit_interrupted_event(
        self,
        *,
        request_id: str,
        code: ErrorCode,
        reason: str,
        attempt_number: int,
        offset_ns: int,
    ) -> None:
        self._journal.emit(
            "provider_interrupted",
            {
                "request_id": request_id,
                "interrupted": True,
                "code": code.value,
                "reason": reason,
                "attempt": attempt_number,
            },
            run_id=self.run_id,
            offset_ns=offset_ns,
        )

    def _record_failed(
        self,
        *,
        context: PlannerContext,
        local_id: str,
        provider_request_id: str | None,
        effort: str,
        reservation: Any,
        attempt_number: int,
        code: ErrorCode,
        reason: str,
    ) -> str:
        request_id = self._choose_request_id(provider_request_id, local_id)
        usage = failed_usage(
            run_id=self.run_id,
            request_id=request_id,
            effort=effort,
            scope_id=context.task.scope_id,
        )
        try:
            record_attempt_usage(self._journal, usage, reservation=reservation)
        except UsageConflictError:
            request_id = local_id
            usage = failed_usage(
                run_id=self.run_id,
                request_id=request_id,
                effort=effort,
                scope_id=context.task.scope_id,
            )
            record_attempt_usage(self._journal, usage, reservation=reservation)
        self._emit_failed_event(
            request_id=request_id,
            code=code,
            reason=reason,
            attempt_number=attempt_number,
            offset_ns=self._now_ns(),
        )
        return request_id

    def _record_interrupted(
        self,
        *,
        context: PlannerContext,
        local_id: str,
        provider_request_id: str | None,
        effort: str,
        reservation: Any,
        attempt_number: int,
        code: ErrorCode,
        reason: str,
    ) -> str:
        request_id = self._choose_request_id(provider_request_id, local_id)
        upper_bound = int(reservation.cost_micro_usd)
        usage = estimated_usage(
            run_id=self.run_id,
            request_id=request_id,
            effort=effort,
            scope_id=context.task.scope_id,
            upper_bound_micro_usd=upper_bound,
        )
        try:
            record_attempt_usage(self._journal, usage, reservation=reservation)
        except UsageConflictError:
            request_id = local_id
            upper_bound = int(reservation.cost_micro_usd)
            usage = estimated_usage(
                run_id=self.run_id,
                request_id=request_id,
                effort=effort,
                scope_id=context.task.scope_id,
                upper_bound_micro_usd=upper_bound,
            )
            record_attempt_usage(self._journal, usage, reservation=reservation)
        self._emit_interrupted_event(
            request_id=request_id,
            code=code,
            reason=reason,
            attempt_number=attempt_number,
            offset_ns=self._now_ns(),
        )
        return request_id

    def _emit_provider_events(
        self,
        *,
        request_id: str,
        counters: UsageCounters,
        cache: CacheDiagnostic,
        usage_record: UsageRecord,
        start_ns: int,
        first_byte_ns: int | None,
        complete_ns: int,
        effort: str,
        attempt_number: int,
    ) -> None:
        self._journal.emit(
            "provider_start",
            {
                "request_id": request_id,
                "model": MODEL,
                "effort": effort,
                "attempt": attempt_number,
            },
            run_id=self.run_id,
            offset_ns=start_ns,
        )
        if first_byte_ns is not None:
            self._journal.emit(
                "provider_first_byte",
                {
                    "request_id": request_id,
                    "ttft_ns": max(0, first_byte_ns - start_ns),
                },
                run_id=self.run_id,
                offset_ns=first_byte_ns,
            )
        self._journal.emit(
            "provider_complete_proposal",
            {
                "request_id": request_id,
                "cache": cache.outcome,
                "fresh": counters.fresh,
                "cache_write_5m": counters.cache_write_5m,
                "cache_read": counters.cache_read,
                "output": counters.output,
                "cost_micro_usd": usage_record.cost_micro_usd,
                "elapsed_ns": max(0, complete_ns - start_ns),
            },
            run_id=self.run_id,
            offset_ns=complete_ns,
        )

    def _emit_plan_ready(self, attempt: _CompletedAttempt, plan_ready_ns: int) -> None:
        elapsed = max(0, plan_ready_ns - attempt.start_ns)
        fields: dict[str, Any] = {
            "request_id": attempt.request_id,
            "executable_plan_ns": elapsed,
        }
        if attempt.first_byte_ns is not None:
            fields["client_ttft_ns"] = max(0, attempt.first_byte_ns - attempt.start_ns)
        with contextlib.suppress(Exception):
            self._journal.emit(
                "provider_plan_ready",
                fields,
                run_id=self.run_id,
                offset_ns=plan_ready_ns,
            )

    async def _perform_attempt(
        self,
        context: PlannerContext,
        *,
        prepared: _PreparedRequest,
        effort: str,
        max_tokens: int,
        epoch: int,
        deadline: int,
        attempt_number: int,
    ) -> _CompletedAttempt:
        stop = self._stop
        stop.check(epoch)
        if self._client is None:
            raise PlannerClosedError("planner is not started")
        now_ns = self._now_ns()
        if deadline <= now_ns:
            raise PlannerProviderError(
                "task deadline elapsed before provider request",
                code=ErrorCode.TIMEOUT,
            )
        remaining_s = (deadline - now_ns) / 1_000_000_000.0
        absolute_s = (
            ABSOLUTE_TIMEOUT_MEDIUM_S if effort == EFFORT_MEDIUM else ABSOLUTE_TIMEOUT_LOW_S
        )
        timeout_s = min(absolute_s, remaining_s)
        if timeout_s <= 0:
            raise PlannerProviderError(
                "task deadline elapsed before provider request",
                code=ErrorCode.TIMEOUT,
            )
        local_id = f"planner-{new_uuid4()}"
        try:
            reservation = self._journal.reserve(
                self.run_id,
                upper_bound_for_max_tokens(max_tokens),
                request_id=local_id,
            )
        except BudgetExceeded as exc:
            raise PlannerBudgetError("request exceeds remaining task budget reservation") from exc
        except BudgetError as exc:
            raise PlannerBudgetError("request reservation failed") from exc
        settings = effort_settings(effort)
        params = build_stream_params(
            system_text=self._system_text,
            messages=prepared.messages,
            effort=settings.effort,
        )
        start_ns = self._now_ns()
        first_byte_ns: int | None = None
        complete_ns: int | None = None
        provider_request_id: str | None = None
        response_started = False
        sent = False
        recorded = False
        saw_message_stop = False
        message: Any = None
        stream_incomplete = False
        current_task = asyncio.current_task()
        previous_task = self._current_task
        self._current_task = current_task
        self._loop = asyncio.get_running_loop()
        try:
            stop.check(epoch)
            async with asyncio.timeout(timeout_s):
                sent = True
                async with self._client.messages.stream(**params) as stream:
                    response_started = True
                    provider_request_id = normalize_provider_request_id(
                        getattr(stream, "request_id", None)
                    )
                    async for event in stream:
                        if getattr(event, "type", None) == "message_stop":
                            saw_message_stop = True
                        mark = self._now_ns()
                        if first_byte_ns is None:
                            first_byte_ns = max(start_ns, mark)
                        stop.check(epoch)
                    if not saw_message_stop:
                        stream_incomplete = True
                    else:
                        message = await stream.get_final_message()
                complete_ns = max(start_ns, self._now_ns())
            if first_byte_ns is not None:
                first_byte_ns = max(start_ns, min(first_byte_ns, complete_ns))
            if stream_incomplete or message is None:
                chosen = self._record_interrupted(
                    context=context,
                    local_id=local_id,
                    provider_request_id=provider_request_id,
                    effort=effort,
                    reservation=reservation,
                    attempt_number=attempt_number,
                    code=ErrorCode.INTERRUPTED,
                    reason="transport_failure",
                )
                raise PlannerProviderError(
                    "provider stream ended before message_stop",
                    code=ErrorCode.INTERRUPTED,
                    provider_request_id=chosen,
                )
            stop.check(epoch)
            try:
                counters = counters_from_provider(getattr(message, "usage", None))
            except DeskAgentError as exc:
                self._record_interrupted(
                    context=context,
                    local_id=local_id,
                    provider_request_id=provider_request_id,
                    effort=effort,
                    reservation=reservation,
                    attempt_number=attempt_number,
                    code=ErrorCode.INTERRUPTED,
                    reason="transport_failure",
                )
                raise PlannerProviderError(
                    "provider response omitted usable usage counters",
                    code=ErrorCode.INTERRUPTED,
                    provider_request_id=provider_request_id,
                ) from exc
            request_id = self._choose_request_id(provider_request_id, local_id)
            usage = known_usage(
                run_id=self.run_id,
                request_id=request_id,
                effort=effort,
                scope_id=context.task.scope_id,
                counters=counters,
            )
            try:
                usage_record = record_attempt_usage(
                    self._journal,
                    usage,
                    reservation=reservation,
                )
            except UsageConflictError:
                request_id = local_id
                usage = known_usage(
                    run_id=self.run_id,
                    request_id=request_id,
                    effort=effort,
                    scope_id=context.task.scope_id,
                    counters=counters,
                )
                usage_record = record_attempt_usage(
                    self._journal,
                    usage,
                    reservation=reservation,
                )
            recorded = True
            cache = cache_diagnostic(counters)
            self._emit_provider_events(
                request_id=request_id,
                counters=counters,
                cache=cache,
                usage_record=usage_record,
                start_ns=start_ns,
                first_byte_ns=first_byte_ns,
                complete_ns=complete_ns,
                effort=effort,
                attempt_number=attempt_number,
            )
            return _CompletedAttempt(
                message=message,
                request_id=request_id,
                provider_request_id=provider_request_id,
                usage_record=usage_record,
                counters=counters,
                cache=cache,
                start_ns=start_ns,
                first_byte_ns=first_byte_ns,
                complete_ns=complete_ns,
                effort=effort,
                max_tokens=max_tokens,
                attempt_number=attempt_number,
            )
        except StopRequested:
            if not recorded:
                if sent:
                    self._record_interrupted(
                        context=context,
                        local_id=local_id,
                        provider_request_id=provider_request_id,
                        effort=effort,
                        reservation=reservation,
                        attempt_number=attempt_number,
                        code=ErrorCode.INTERRUPTED,
                        reason="cancelled",
                    )
                else:
                    self._release_reservation(reservation)
            raise
        except asyncio.CancelledError:
            if not recorded:
                if sent:
                    self._record_interrupted(
                        context=context,
                        local_id=local_id,
                        provider_request_id=provider_request_id,
                        effort=effort,
                        reservation=reservation,
                        attempt_number=attempt_number,
                        code=ErrorCode.INTERRUPTED,
                        reason="cancelled",
                    )
                else:
                    self._release_reservation(reservation)
            try:
                stop.check(epoch)
            except StopRequested as stop_exc:
                raise stop_exc from None
            raise
        except TimeoutError as exc:
            if not recorded:
                if sent:
                    self._record_interrupted(
                        context=context,
                        local_id=local_id,
                        provider_request_id=provider_request_id,
                        effort=effort,
                        reservation=reservation,
                        attempt_number=attempt_number,
                        code=ErrorCode.TIMEOUT,
                        reason="timeout",
                    )
                else:
                    self._release_reservation(reservation)
            raise PlannerProviderError(
                "planner request exceeded its absolute timeout",
                code=ErrorCode.TIMEOUT,
                provider_request_id=provider_request_id,
            ) from exc
        except anthropic.APITimeoutError as exc:
            if not recorded:
                if _is_connect_timeout(exc) and not response_started:
                    chosen = self._record_failed(
                        context=context,
                        local_id=local_id,
                        provider_request_id=provider_request_id,
                        effort=effort,
                        reservation=reservation,
                        attempt_number=attempt_number,
                        code=ErrorCode.UNAVAILABLE,
                        reason="transport_failure",
                    )
                    raise PlannerProviderError(
                        "provider connect failed",
                        code=ErrorCode.UNAVAILABLE,
                        retryable=True,
                        provider_request_id=chosen,
                    ) from exc
                if sent:
                    chosen = self._record_interrupted(
                        context=context,
                        local_id=local_id,
                        provider_request_id=provider_request_id,
                        effort=effort,
                        reservation=reservation,
                        attempt_number=attempt_number,
                        code=ErrorCode.TIMEOUT,
                        reason="timeout",
                    )
                    raise PlannerProviderError(
                        "provider stream timed out",
                        code=ErrorCode.TIMEOUT,
                        provider_request_id=chosen,
                    ) from exc
                self._release_reservation(reservation)
                raise PlannerProviderError(
                    "provider request timed out",
                    code=ErrorCode.TIMEOUT,
                    provider_request_id=provider_request_id,
                ) from exc
            raise
        except anthropic.APIConnectionError as exc:
            if not recorded:
                if not response_started:
                    chosen = self._record_failed(
                        context=context,
                        local_id=local_id,
                        provider_request_id=provider_request_id,
                        effort=effort,
                        reservation=reservation,
                        attempt_number=attempt_number,
                        code=ErrorCode.UNAVAILABLE,
                        reason="transport_failure",
                    )
                    raise PlannerProviderError(
                        "provider connect failed",
                        code=ErrorCode.UNAVAILABLE,
                        retryable=True,
                        provider_request_id=chosen,
                    ) from exc
                chosen = self._record_interrupted(
                    context=context,
                    local_id=local_id,
                    provider_request_id=provider_request_id,
                    effort=effort,
                    reservation=reservation,
                    attempt_number=attempt_number,
                    code=ErrorCode.INTERRUPTED,
                    reason="transport_failure",
                )
                raise PlannerProviderError(
                    "provider connection interrupted the stream",
                    code=ErrorCode.INTERRUPTED,
                    provider_request_id=chosen,
                ) from exc
            raise
        except anthropic.APIStatusError as exc:
            if recorded:
                raise
            status = _status_code(exc) or 0
            code = _map_status_code(status)
            retryable = status in RETRYABLE_STATUS_CODES
            provider_id = provider_request_id or _provider_request_id_from_exception(exc)
            retry_after = _retry_after_seconds(_headers_from_exception(exc))
            chosen = self._record_failed(
                context=context,
                local_id=local_id,
                provider_request_id=provider_id,
                effort=effort,
                reservation=reservation,
                attempt_number=attempt_number,
                code=code,
                reason=_reason_for_status(status),
            )
            raise PlannerProviderError(
                f"provider returned status {status}",
                code=code,
                retryable=retryable,
                status_code=status,
                retry_after_s=retry_after,
                provider_request_id=chosen,
            ) from exc
        except (httpx2.HTTPError, anthropic.APIError, ValueError, json.JSONDecodeError) as exc:
            if recorded:
                raise
            provider_id = provider_request_id or _provider_request_id_from_exception(exc)
            if sent and (response_started or first_byte_ns is not None):
                chosen = self._record_interrupted(
                    context=context,
                    local_id=local_id,
                    provider_request_id=provider_id,
                    effort=effort,
                    reservation=reservation,
                    attempt_number=attempt_number,
                    code=ErrorCode.INTERRUPTED,
                    reason="transport_failure",
                )
                raise PlannerProviderError(
                    "provider stream interrupted before a complete decision",
                    code=ErrorCode.INTERRUPTED,
                    provider_request_id=chosen,
                ) from exc
            retryable = isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout))
            if sent:
                chosen = self._record_failed(
                    context=context,
                    local_id=local_id,
                    provider_request_id=provider_id,
                    effort=effort,
                    reservation=reservation,
                    attempt_number=attempt_number,
                    code=ErrorCode.UNAVAILABLE,
                    reason="transport_failure",
                )
            else:
                self._release_reservation(reservation)
                chosen = local_id
            raise PlannerProviderError(
                "provider transport failed before a complete decision",
                code=ErrorCode.UNAVAILABLE,
                retryable=retryable,
                provider_request_id=chosen,
            ) from exc
        finally:
            if self._current_task is current_task:
                self._current_task = previous_task

    def _evaluate_attempt(
        self,
        attempt: _CompletedAttempt,
        *,
        context: PlannerContext,
        epoch: int,
    ) -> Proposal | _RepairableFailure:
        stop = self._stop
        stop.check(epoch)
        message = attempt.message
        stop_reason = getattr(message, "stop_reason", None)
        content_raw = getattr(message, "content", None)
        content = list(content_raw) if isinstance(content_raw, list) else []
        if stop_reason == "refusal":
            self._emit_failed_event(
                request_id=attempt.request_id,
                code=ErrorCode.REFUSAL,
                reason="refused",
                attempt_number=attempt.attempt_number,
                offset_ns=self._now_ns(),
            )
            raise PlannerRefusalError()
        if stop_reason == "max_tokens":
            return self._repairable(attempt, "max_tokens")
        if stop_reason == "schema_enforcement_failed":
            return self._repairable(attempt, "schema_invalid")
        tool_blocks = [block for block in content if getattr(block, "type", None) == "tool_use"]
        if not tool_blocks:
            return self._repairable(attempt, "text_only")
        if len(tool_blocks) > 1:
            return self._repairable(attempt, "schema_invalid")
        if stop_reason != "tool_use":
            return self._repairable(attempt, "schema_invalid")
        block = tool_blocks[0]
        if getattr(block, "name", None) != "propose":
            return self._repairable(attempt, "schema_invalid")
        raw_input = getattr(block, "input", None)
        if not isinstance(raw_input, dict):
            return self._repairable(attempt, "schema_invalid")
        try:
            encoded = json.dumps(
                raw_input,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            proposal = parse_proposal(encoded)
            validate_proposal_against_context(proposal, context)
        except (StaleObservationError, MismatchError, TaskNotVerifiableError, StopRequested):
            raise
        except PlannerContextError:
            return self._repairable(attempt, "invalid_reference")
        except DeskAgentError as exc:
            return self._repairable(attempt, _classify_validation_error(exc))
        except (TypeError, ValueError):
            return self._repairable(attempt, "schema_invalid")
        stop.check(epoch)
        return proposal

    def _repairable(self, attempt: _CompletedAttempt, reason_code: str) -> _RepairableFailure:
        self._emit_failed_event(
            request_id=attempt.request_id,
            code=ErrorCode.INVALID,
            reason="failed",
            attempt_number=attempt.attempt_number,
            offset_ns=self._now_ns(),
        )
        return _RepairableFailure(reason_code=reason_code)
