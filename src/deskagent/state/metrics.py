"""Sanitized event whitelist, monotonic stage timings and privacy defaults.

Events are deliberately narrow: a closed set of event kinds and a strict
whitelist of fields containing only non-negative counts/timings, booleans,
closed enums and opaque local identifiers. Unknown fields, raw text, extra
keys and secret-like strings are rejected before persistence, so event rows
(and therefore WAL/log exports) cannot carry raw prompts, bindings or secrets.

Stage timing tracks capture, encode, queue, provider start/first byte/complete
proposal/executable plan, guard, dispatch, settle and verify independently on
a monotonic clock. UTC timestamps are used only for persistence across
sessions. Client TTFT (first byte) is reported separately from the time until
an executable plan exists.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..contracts.errors import DeskAgentError, ErrorCode

__all__ = [
    "BOOL_FIELDS",
    "ENUM_FIELDS",
    "EVENT_KINDS",
    "INT_FIELDS",
    "OPAQUE_FIELDS",
    "STAGES",
    "EventValidationError",
    "MetricsError",
    "MetricsRecorder",
    "ProviderTiming",
    "Stage",
    "StageTiming",
    "TimingRecorder",
    "TimingTracker",
    "apply_privacy_defaults",
    "canonical_event_json",
    "disable_core_dumps",
    "disable_sdk_debug_logging",
    "harden_process_privacy",
    "sanitize_event_fields",
    "validate_event_fields",
]


class MetricsError(DeskAgentError):
    """Base error for event validation and timing failures."""

    code = ErrorCode.INVALID


class EventValidationError(MetricsError):
    """An event kind or field failed the strict privacy whitelist."""


class Stage(StrEnum):
    """Independent monotonic timing stages from the ticket-04 contract."""

    CAPTURE = "capture"
    ENCODE = "encode"
    QUEUE = "queue"
    PROVIDER_START = "provider_start"
    PROVIDER_FIRST_BYTE = "provider_first_byte"
    PROVIDER_COMPLETE_PROPOSAL = "provider_complete_proposal"
    PROVIDER_PLAN_READY = "provider_plan_ready"
    GUARD = "guard"
    DISPATCH = "dispatch"
    SETTLE = "settle"
    VERIFY = "verify"


STAGES: tuple[Stage, ...] = tuple(Stage)

EVENT_KINDS: frozenset[str] = frozenset(
    {stage.value for stage in Stage}
    | {
        "action_transition",
        "usage_recorded",
        "invariant_failure",
        "reservation",
        "run_start",
        "run_end",
        "reconciliation_reviewed",
        "purge",
        "provider_failed",
        "provider_interrupted",
        "stage",
    }
)

INT_FIELDS: frozenset[str] = frozenset(
    {
        "count",
        "bytes",
        "width",
        "height",
        "primitives",
        "requests",
        "retries",
        "attempt",
        "fresh",
        "cache_write_5m",
        "cache_read",
        "output",
        "tokens_fresh",
        "tokens_cache_write_5m",
        "tokens_cache_read",
        "tokens_output",
        "cost_micro_usd",
        "duration_ns",
        "duration_ms",
        "elapsed_ns",
        "latency_ns",
        "offset_ns",
        "ttft_ns",
        "ttft_ms",
        "client_ttft_ns",
        "plan_ready_ns",
        "size",
        "prompt_tokens",
        "completion_tokens",
        "token_count",
        "queue_ns",
        "capture_ns",
        "encode_ns",
        "guard_ns",
        "dispatch_ns",
        "settle_ns",
        "verify_ns",
        "start_ns",
        "first_byte_ns",
        "complete_ns",
        "executable_plan_ns",
        "active_ns",
        "seq",
        "epoch",
        "policy_rev",
        "revision",
        "deleted",
        "retained",
        "unresolved_count",
        "estimated_count",
        "confirmed_count",
    }
)

BOOL_FIELDS: frozenset[str] = frozenset(
    {
        "ok",
        "cached",
        "estimated",
        "read_back",
        "independent",
        "operator_review",
        "invariant_failure",
        "abandoned",
        "interrupted",
        "recovered",
        "reconciled",
        "blocked",
        "success",
        "local_only",
    }
)

_ACTION_STATES = frozenset(
    {"PREPARED", "ISSUING", "ACK", "UNCERTAIN", "VERIFIED", "FAILED", "BLOCKED"}
)
_ERROR_CODES = frozenset(code.value for code in ErrorCode)
_REASONS = frozenset(
    {
        "abandoned",
        "abandoned_on_restart",
        "pre_dispatch_failure",
        "refused",
        "interrupted",
        "timeout",
        "transport_failure",
        "acknowledged",
        "uncertain",
        "verified",
        "failed",
        "mismatch",
        "sensitive_payload_required",
        "unrecoverable_without_sensitive_payload",
        "manual_reconciliation_required",
        "operator_resolved",
        "reconciliation_reviewed",
        "long_context_multiplier",
        "disk_full",
        "budget_exceeded",
        "retention",
        "purge",
        "cancelled",
        "blocked",
    }
)

ENUM_FIELDS: dict[str, frozenset[str]] = {
    "stage": frozenset(stage.value for stage in Stage),
    "lane": frozenset({"browser", "tool", "desktop"}),
    "op": frozenset(
        {"click", "fill", "press", "scroll", "point", "invoke", "inspect", "run_skill"}
    ),
    "effect": frozenset({"none", "possible", "confirmed", "read", "draft", "commit", "deny"}),
    "mode": frozenset({"act", "observe", "skill", "clarify", "finish"}),
    "state": _ACTION_STATES,
    "from_state": _ACTION_STATES,
    "to_state": _ACTION_STATES,
    "code": _ERROR_CODES,
    "terminal_code": _ERROR_CODES,
    "error_code": _ERROR_CODES,
    "reason": _REASONS,
    "status": frozenset(
        {
            "ok",
            "refused",
            "unknown",
            "ack",
            "uncertain",
            "verified",
            "failed",
            "blocked",
            "active",
            "completed",
        }
    ),
    "outcome": frozenset(
        {"ok", "fail", "unknown", "ack", "uncertain", "verified", "failed", "blocked"}
    ),
    "provider": frozenset({"anthropic"}),
    "cache": frozenset({"hit", "miss", "write", "read"}),
    "currency": frozenset({"usd_micro", "micro_usd"}),
    "event_kind": EVENT_KINDS,
}

OPAQUE_FIELDS: frozenset[str] = frozenset(
    {
        "run_id",
        "action_id",
        "receipt_id",
        "scope_id",
        "request_id",
        "target_ref",
        "check_ref",
        "evidence_ref",
        "external_key",
        "surface",
        "field",
        "reader",
        "skill",
        "operation",
        "model",
        "effort",
        "profile",
        "window_id",
        "frame_id",
        "node_ref",
        "reservation_id",
        "rate_rev",
        "phase",
        "actor",
    }
)

_OPAQUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_RATE_REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$")
_SECRET_PREFIXES = (
    "sk-",
    "sk_",
    "pk-",
    "ghp_",
    "gho_",
    "ghs_",
    "github_pat_",
    "akia",
    "asia",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "bearer",
    "basic",
    "-----begin",
)


def _looks_like_secret(value: str) -> bool:
    lowered = value.strip().lower()
    if any(lowered.startswith(prefix) for prefix in _SECRET_PREFIXES):
        return True
    markers = (
        "password=",
        "secret=",
        "token=",
        "canary",
        "secret",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "authorization",
    )
    return any(marker in lowered for marker in markers)


def _validate_opaque(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise EventValidationError(f"event field {label} must be an opaque identifier")
    pattern = _RATE_REV_RE if label == "rate_rev" else _OPAQUE_RE
    if (
        len(value) > 128
        or "\x00" in value
        or ".." in value
        or "://" in value
        or pattern.fullmatch(value) is None
        or _looks_like_secret(value)
    ):
        raise EventValidationError(f"event field {label} must be a safe opaque identifier")
    return value


def sanitize_event_fields(kind: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Validate event kind/fields against the strict whitelist."""
    if not isinstance(kind, str) or kind not in EVENT_KINDS:
        raise EventValidationError("event kind is not in the allowlist")
    if not isinstance(fields, Mapping):
        raise EventValidationError("event fields must be a mapping")
    sanitized: dict[str, Any] = {}
    for key in fields:
        if not isinstance(key, str):
            raise EventValidationError("event field names must be strings")
        if (
            key not in INT_FIELDS
            and key not in BOOL_FIELDS
            and key not in ENUM_FIELDS
            and key not in OPAQUE_FIELDS
        ):
            raise EventValidationError(f"event field {key!r} is not allowlisted")
    for key, value in fields.items():
        if key in INT_FIELDS:
            if type(value) is not int or value < 0:
                raise EventValidationError(f"event field {key} must be a non-negative integer")
            sanitized[key] = value
        elif key in BOOL_FIELDS:
            if type(value) is not bool:
                raise EventValidationError(f"event field {key} must be a boolean")
            sanitized[key] = value
        elif key in ENUM_FIELDS:
            if not isinstance(value, str):
                raise EventValidationError(f"event field {key} must be an enum string")
            allowed = ENUM_FIELDS[key]
            text = str(value)
            if text not in allowed:
                raise EventValidationError(f"event field {key} value is not allowlisted")
            sanitized[key] = text
        else:
            sanitized[key] = _validate_opaque(value, label=key)
    # Prove the result is valid strict JSON with no ambient secrets.
    try:
        json.dumps(sanitized, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise EventValidationError("event fields are not strict JSON") from exc
    return sanitized


def validate_event_fields(kind: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Alias for :func:`sanitize_event_fields`."""
    return sanitize_event_fields(kind, fields)


def canonical_event_json(fields: Mapping[str, Any]) -> str:
    """Serialize sanitized event fields in stable compact form."""
    return json.dumps(
        dict(fields), allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


@dataclass
class StageTiming:
    """One independently measured monotonic stage interval.

    ``measure`` yields a live instance whose ``ended_ns`` is filled in when the
    context exits; ``record`` returns a finalized immutable-by-convention copy.
    """

    stage: Stage
    started_ns: int
    ended_ns: int
    run_id: str | None = None
    action_id: str | None = None
    sequence: int = 0

    def __post_init__(self) -> None:
        if type(self.started_ns) is not int or type(self.ended_ns) is not int:
            raise MetricsError("stage timings must be integer monotonic nanoseconds")
        if self.started_ns < 0 or self.ended_ns < self.started_ns:
            raise MetricsError("stage timing interval must be non-negative and ordered")
        if self.run_id is not None:
            _validate_opaque(self.run_id, label="run_id")
        if self.action_id is not None:
            _validate_opaque(self.action_id, label="action_id")

    @property
    def duration_ns(self) -> int:
        return self.ended_ns - self.started_ns

    @property
    def duration_ms(self) -> float:
        return self.duration_ns / 1_000_000.0


class TimingRecorder:
    """Collect independent monotonic stage timings and optionally emit events."""

    def __init__(
        self,
        mono_ns: Callable[[], int] = time.monotonic_ns,
        *,
        journal: Any = None,
        run_id: str | None = None,
    ) -> None:
        self._mono_ns = mono_ns
        self._journal = journal
        self._run_id = run_id
        self._timings: list[StageTiming] = []
        self._sequence = 0

    @property
    def run_id(self) -> str | None:
        return self._run_id

    def set_run(self, run_id: str | None) -> None:
        if run_id is not None:
            _validate_opaque(run_id, label="run_id")
        self._run_id = run_id

    def now_ns(self) -> int:
        value = self._mono_ns()
        if type(value) is not int or value < 0:
            raise MetricsError("monotonic clock must return non-negative integer nanoseconds")
        return value

    def start(self) -> int:
        return self.now_ns()

    def record(
        self,
        stage: Stage | str,
        *,
        started_ns: int,
        ended_ns: int,
        run_id: str | None = None,
        action_id: str | None = None,
        emit: bool = True,
    ) -> StageTiming:
        stage_enum = stage if isinstance(stage, Stage) else Stage(stage)
        self._sequence += 1
        timing = StageTiming(
            stage=stage_enum,
            started_ns=started_ns,
            ended_ns=ended_ns,
            run_id=run_id or self._run_id,
            action_id=action_id,
            sequence=self._sequence,
        )
        self._timings.append(timing)
        if emit and self._journal is not None and timing.run_id is not None:
            fields: dict[str, Any] = {
                "stage": stage_enum.value,
                "duration_ns": timing.duration_ns,
                "start_ns": timing.started_ns,
            }
            if timing.action_id is not None:
                fields["action_id"] = timing.action_id
            self._journal.emit(
                stage_enum.value,
                fields,
                run_id=timing.run_id,
                offset_ns=timing.ended_ns,
            )
        return timing

    @contextlib.contextmanager
    def measure(
        self,
        stage: Stage | str,
        *,
        run_id: str | None = None,
        action_id: str | None = None,
        emit: bool = True,
    ) -> Iterator[StageTiming]:
        stage_enum = stage if isinstance(stage, Stage) else Stage(stage)
        started = self.now_ns()
        self._sequence += 1
        timing = StageTiming(
            stage=stage_enum,
            started_ns=started,
            ended_ns=started,
            run_id=run_id or self._run_id,
            action_id=action_id,
            sequence=self._sequence,
        )
        try:
            yield timing
        finally:
            ended = self.now_ns()
            if ended < started:
                raise MetricsError("monotonic clock moved backwards during stage")
            timing.ended_ns = ended
            timing.run_id = run_id or self._run_id
            timing.action_id = action_id
            self._timings.append(timing)
            if emit and self._journal is not None and timing.run_id is not None:
                fields: dict[str, Any] = {
                    "stage": stage_enum.value,
                    "duration_ns": timing.duration_ns,
                    "start_ns": timing.started_ns,
                }
                if timing.action_id is not None:
                    fields["action_id"] = timing.action_id
                self._journal.emit(
                    stage_enum.value,
                    fields,
                    run_id=timing.run_id,
                    offset_ns=timing.ended_ns,
                )

    def timings(self) -> tuple[StageTiming, ...]:
        return tuple(self._timings)

    def by_stage(self) -> dict[Stage, tuple[StageTiming, ...]]:
        grouped: dict[Stage, list[StageTiming]] = {stage: [] for stage in STAGES}
        for timing in self._timings:
            grouped[timing.stage].append(timing)
        return {stage: tuple(items) for stage, items in grouped.items()}

    def total_ns(self, stage: Stage | str) -> int:
        stage_enum = stage if isinstance(stage, Stage) else Stage(stage)
        return sum(timing.duration_ns for timing in self._timings if timing.stage == stage_enum)

    def latest(self, stage: Stage | str) -> StageTiming | None:
        stage_enum = stage if isinstance(stage, Stage) else Stage(stage)
        for timing in reversed(self._timings):
            if timing.stage == stage_enum:
                return timing
        return None

    def clear(self) -> None:
        self._timings.clear()
        self._sequence = 0


@dataclass(frozen=True)
class ProviderTiming:
    """Provider request marks; client TTFT is distinct from executable-plan time."""

    start_ns: int
    first_byte_ns: int | None = None
    complete_proposal_ns: int | None = None
    executable_plan_ns: int | None = None

    def __post_init__(self) -> None:
        marks = [
            ("start_ns", self.start_ns, True),
            ("first_byte_ns", self.first_byte_ns, False),
            ("complete_proposal_ns", self.complete_proposal_ns, False),
            ("executable_plan_ns", self.executable_plan_ns, False),
        ]
        previous: int | None = None
        for name, value, required in marks:
            if value is None:
                if required:
                    raise MetricsError(f"{name} is required")
                continue
            if type(value) is not int or value < 0:
                raise MetricsError(f"{name} must be non-negative integer nanoseconds")
            if previous is not None and value < previous:
                raise MetricsError("provider timing marks must be monotonic")
            previous = value

    @classmethod
    def from_marks(
        cls,
        *,
        start_ns: int,
        first_byte_ns: int | None = None,
        complete_proposal_ns: int | None = None,
        executable_plan_ns: int | None = None,
    ) -> ProviderTiming:
        return cls(
            start_ns=start_ns,
            first_byte_ns=first_byte_ns,
            complete_proposal_ns=complete_proposal_ns,
            executable_plan_ns=executable_plan_ns,
        )

    @property
    def client_ttft_ns(self) -> int | None:
        """Time from request start until the first response byte is observed."""
        if self.first_byte_ns is None:
            return None
        return self.first_byte_ns - self.start_ns

    @property
    def proposal_complete_elapsed_ns(self) -> int | None:
        if self.complete_proposal_ns is None:
            return None
        return self.complete_proposal_ns - self.start_ns

    @property
    def time_to_executable_plan_ns(self) -> int | None:
        """Time from request start until a locally executable plan exists."""
        if self.executable_plan_ns is None:
            return None
        return self.executable_plan_ns - self.start_ns

    @property
    def plan_build_ns(self) -> int | None:
        """Additional time after proposal completion until the plan is executable."""
        if self.executable_plan_ns is None or self.complete_proposal_ns is None:
            return None
        return self.executable_plan_ns - self.complete_proposal_ns


SENSITIVE_SDK_LOGGERS: tuple[str, ...] = (
    "anthropic",
    "openai",
    "httpx",
    "httpcore",
    "urllib3",
    "boto3",
    "botocore",
    "google",
    "grpc",
)


def disable_sdk_debug_logging() -> None:
    """Raise provider/HTTP SDK loggers to WARNING so debug payloads are not logged."""
    for name in SENSITIVE_SDK_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.WARNING)
    for name, candidate in list(logging.root.manager.loggerDict.items()):
        if any(
            name == prefix or name.startswith(prefix + ".") for prefix in SENSITIVE_SDK_LOGGERS
        ) and isinstance(candidate, logging.Logger):
            candidate.setLevel(logging.WARNING)


def disable_core_dumps() -> bool:
    """Disable process core dumps on POSIX where the resource limit is supported."""
    if os.name != "posix":
        return False
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        return True
    except (ImportError, OSError, ValueError):
        return False


def apply_privacy_defaults() -> bool:
    """Disable SDK debug logging and core dumps; return whether core dumps were disabled."""
    disable_sdk_debug_logging()
    return disable_core_dumps()


harden_process_privacy = apply_privacy_defaults
MetricsRecorder = TimingRecorder
TimingTracker = TimingRecorder
