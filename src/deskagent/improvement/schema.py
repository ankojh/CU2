"""Strict content-free telemetry schema v1 and owner-only POSIX helpers.

Matches the contracts in ``mac/DeskAgent/RunLog.swift``,
``mac/DeskAgent/CloudPlanner.swift``, ``mac/DeskAgent/CloudSpeech.swift``,
``mac/DeskAgent/TaskSplit.swift``, ``scripts/live_request_results.py`` and CU-02.

Every record is validated at BOTH sender and receiver ends.  Arbitrary text,
URLs, filesystem paths, credentials, prompts, transcripts, window titles,
clipboard contents, screenshots, raw tool arguments and free-form error
messages are dropped/rejected even when placed under known keys.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import BATCH_FORMAT_V1, EVENT_FORMAT_V1, SCHEMA_VERSION

__all__ = [
    "ALLOWED_BOOL_FIELDS",
    "ALLOWED_ENUM_FIELDS",
    "ALLOWED_NUMERIC_FIELDS",
    "ALLOWED_ORIGINS",
    "ALLOWED_TOP_LEVEL_EVENT_KEYS",
    "BATCH_FORMAT_V1",
    "DEFAULT_AGGREGATE_RETENTION_DAYS",
    "DEFAULT_EVENT_RETENTION_DAYS",
    "DIR_MODE",
    "EVENT_FORMAT_V1",
    "FILE_MODE",
    "FORBIDDEN_CONTENT_KEYS",
    "INITIAL_BACKFILL_FILES",
    "INITIAL_BACKFILL_LINES_PER_FILE",
    "KNOWN_EVENTS",
    "MAX_BATCH_BYTES",
    "MAX_EVENTS_PER_BATCH",
    "MAX_EVENT_LINE_BYTES",
    "MAX_OUTBOX_BATCHES",
    "MAX_OUTBOX_BYTES",
    "SCHEMA_VERSION",
    "TOOL_FAMILY_MAP",
    "SchemaValidationError",
    "atomic_write_private",
    "classify_model_class",
    "classify_tool",
    "compute_event_key",
    "ensure_private_dir",
    "is_sensitive_string",
    "load_or_create_salt",
    "parse_strict_json_bytes",
    "reject_symlink",
    "remap_identifier",
    "sanitize_raw_event",
    "utc_now_iso",
    "validate_batch_id",
    "validate_host_id",
    "validate_source_rev",
    "validate_v1_batch",
    "validate_v1_event",
]

DIR_MODE = 0o700
FILE_MODE = 0o600

MAX_BATCH_BYTES = 1_048_576  # 1 MiB
MAX_EVENTS_PER_BATCH = 2_000
MAX_SQLITE_INT = (1 << 63) - 1
MAX_EVENT_LINE_BYTES = 65_536  # 64 KiB
MAX_OUTBOX_BATCHES = 128
MAX_OUTBOX_BYTES = 16 * 1_048_576  # 16 MiB
INITIAL_BACKFILL_FILES = 10
INITIAL_BACKFILL_LINES_PER_FILE = 500
DEFAULT_EVENT_RETENTION_DAYS = 30
DEFAULT_AGGREGATE_RETENTION_DAYS = 90

_HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SOURCE_REV_RE = re.compile(r"^(?:unknown|[0-9a-f]{7,40}(?:-dirty)?)$")
_BATCH_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")
_EVENT_KEY_RE = re.compile(r"^[a-f0-9]{32}$")
_RUN_TOKEN_RE = re.compile(r"^r_[a-f0-9]{16}$")
_WORKER_TOKEN_RE = re.compile(r"^w_[a-f0-9]{12}$")
_STEP_TOKEN_RE = re.compile(r"^s_[a-f0-9]{16}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://", re.IGNORECASE),
    re.compile(
        r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{4,}", re.IGNORECASE
    ),
    re.compile(r"\bbearer\s+\S+", re.IGNORECASE),
    re.compile(r"\b(?:akia|asia)[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*KEY-----", re.IGNORECASE),
    re.compile(r"(?:^|[\s'\"])/(?:Users|home|var|etc|tmp|Applications|System|Library)/"),
    re.compile(r"[A-Za-z]:\\(?:Users|Windows|Program Files)\\", re.IGNORECASE),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"[\x00-\x1f\x7f]"),
    re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"),
)

# Forbidden raw-content keys — dropped on sanitization, hard-rejected on validation.
FORBIDDEN_CONTENT_KEYS: frozenset[str] = frozenset(
    {
        "prompt",
        "text",
        "message",
        "clipboard",
        "transcript",
        "url",
        "uri",
        "title",
        "window_title",
        "file",
        "filename",
        "run_file",
        "dir",
        "directory",
        "cwd",
        "credentials",
        "token",
        "secret",
        "password",
        "passwd",
        "api_key",
        "authorization",
        "headers",
        "screenshot",
        "image",
        "audio",
        "args",
        "arguments",
        "tool_args",
        "input_text",
        "raw",
        "error",
        "error_message",
        "stderr",
        "stdout",
        "app",
        "bundle_id",
        "bundle_path",
        "email",
        "recipient",
        "query",
        "body",
        "label",
        "value",
        "values",
        "name",
        "description",
        "alias",
        "request_id",
        "from",
        "to",
        "subject",
        "content",
    }
)

KNOWN_EVENTS: frozenset[str] = frozenset(
    {
        # RunLog.swift lifecycle & milestones
        "run_start",
        "engine_ready",
        "scene_ready",
        "command_ready",
        "speech_accepted",
        "target_frontmost",
        "command_dispatched",
        "change_verified",
        "interrupt",
        "model_resolved",
        "model_change",
        "usage",
        "message",
        "first_output",
        "round_trip",
        "hook_wait",
        "hook_deny",
        "front_check",
        "action_start",
        "action_end",
        "stop_ack",
        "grounding",
        "visual_crop",
        "step_group",
        "verify_wait",
        "planner_attempt",
        "model_escalation",
        "model_escalation_result",
        "task_split",
        "task_control",
        "owner_takeover",
        "background_check",
        "lease",
        "cloud_speech",
        "result",
        "log_error",
        # live_request_results.py & CU-02 companion events
        "fixture_change",
        "input",
        "fault",
        # Cache & sender health telemetry
        "cache_event",
        "ingestion_gap",
        "ingestion_malformed",
        "ingestion_overflow",
        # Safe bucket for any unrecognized event name
        "unknown_event",
    }
)

TOOL_FAMILY_MAP: dict[str, str] = {
    # Setup actions (live_request_results.py SETUP)
    "launch_app": "setup",
    "bring_to_front": "setup",
    "move_cursor": "setup",
    # Read-only tools (live_request_results.py read_only)
    "list_windows": "read_only",
    "list_apps": "read_only",
    "get_window_state": "read_only",
    "get_desktop_state": "read_only",
    "get_browser_state": "read_only",
    "list_sessions": "read_only",
    "get_session": "read_only",
    "get_cursor_position": "read_only",
    "get_screen_size": "read_only",
    "get_config": "read_only",
    "check_permissions": "read_only",
    "get_recording_state": "read_only",
    "get_agent_cursor_state": "read_only",
    "health_report": "read_only",
    "get_guide": "read_only",
    "inspect": "read_only",
    "read_file": "read_only",
    "find_files": "read_only",
    # Pointer actions
    "click": "pointer",
    "double_click": "pointer",
    "right_click": "pointer",
    "middle_click": "pointer",
    "drag": "pointer",
    "scroll": "pointer",
    "point": "pointer",
    # Keyboard / input actions
    "type_text": "keyboard",
    "hotkey": "keyboard",
    "press": "keyboard",
    "fill": "keyboard",
    "key_down": "keyboard",
    "key_up": "keyboard",
    # Tool / app / window actions
    "invoke": "tool",
    "run_skill": "tool",
    "create_draft": "tool",
    "close_window": "window",
    "resize_window": "window",
    "focus_window": "window",
    # Internal stages
    "grounding": "verify",
    "visual_crop": "verify",
    "verify_wait": "verify",
    "step_group": "planner",
    "profile_lookup": "cache",
    "scene_cache": "cache",
    "other": "other",
}

TOOL_FAMILIES: frozenset[str] = frozenset(TOOL_FAMILY_MAP.values())
KNOWN_TOOLS: frozenset[str] = frozenset(TOOL_FAMILY_MAP.keys())

_HOOK_DENY_CODES: frozenset[str] = frozenset(
    {
        "stopped",
        "timeout",
        "gate_error",
        "denied",
        "paused",
        "look_again",
        "no_target",
        "bad_token",
        "multi_app",
        "multi_window",
        "bad_batch",
        "bad_tool",
        "desktop_scope",
        "own_panel",
        "owner_typing",
        "panel_keyboard",
        "not_front",
        "background_tab",
        "driver_not_ready",
        "lease_busy",
        "lease_revoked",
        "lease_needs_look",
        "lease_expired",
        "bg_tool_unsupported",
        "bg_tool_needs_fg",
        "bg_tool_blocked",
        "bg_click_bad_arg",
        "bg_missing_target",
        "bg_read_bad_target",
        "bg_process_changed",
        "bg_window_missing",
        "concurrency_disabled",
        "bg_window_pid_mismatch",
        "bg_window_not_normal",
        "bg_window_offscreen",
        "bg_overlay_or_modal",
        "bg_overlay_unknown",
        "bg_stale_token",
        "bg_token_mismatch",
        "bg_element_disabled",
        "bg_element_secure",
        "bg_no_axpress",
        "bg_app_unknown",
        "bg_app_unsupported",
        "bg_app_demoted",
        "bg_role_unsupported",
        "bg_doc_changed",
        "bg_target_frontmost",
        "owner_changed",
        "split_effect_denied",
    }
)

_TASK_SPLIT_REASONS: frozenset[str] = frozenset(
    {
        "independent_targets",
        "single_goal",
        "dependency_order",
        "commit_serialized",
        "same_app_serialized",
        "background_capability_missing",
        "invalid_json",
        "unknown_version",
        "unknown_key",
        "missing_key",
        "invalid_field",
        "empty_goals",
        "too_many_goals",
        "duplicate_goal_id",
        "empty_goal",
        "goal_too_long",
        "invalid_effect",
        "effect_mismatch",
        "dependency_cycle",
        "missing_fact_producer",
        "duplicate_write",
        "unknown_target",
        "unrequested_target",
        "unrequested_recipient",
        "insufficient_budget",
        "invalid_fact_spec",
        "planner_failed",
        "stopped",
    }
)

_TASK_CONTROL_CODES: frozenset[str] = frozenset(
    {
        "route_task_a",
        "route_task_b",
        "route_focused",
        "route_asked",
        "route_answered_a",
        "route_answered_b",
        "route_dropped_escape",
        "route_dropped_expired",
        "stop_all",
        "stop_task_a",
        "stop_task_b",
        "card_shown",
        "card_answered",
        "card_declined",
        "card_expired",
        "card_refused",
        "card_cancelled",
        "concurrency_blocked",
        "background_blocked",
        "concurrency_disabled",
        "unknown",
    }
)

_TASK_CONTROL_REASONS: frozenset[str] = frozenset(
    {
        "typed",
        "voice",
        "question",
        "escape",
        "expired",
        "ambiguous",
        "shared_target",
        "no_active_card",
        "wrong_id",
        "already_used",
        "too_soon",
        "click_before_shown",
        "invalid_binding",
        "stopped",
        "paused_by_owner",
        "redirected",
        "approved",
        "denied",
        "foreground_once",
        "guarded_session",
        "slot_a",
        "slot_b",
        "driver_sessions_unproven",
        "background_actions_unproven",
        "rollback",
        "unknown",
    }
)

_OWNER_TAKEOVER_REASONS: frozenset[str] = frozenset(
    {
        "owner_window_hit",
        "owner_process_hit",
        "owner_browser_window_hit",
        "uncertain_origin",
        "no_window_for_click",
        "no_frontmost_process",
        "no_focused_window",
        "window_list_unavailable",
        "target_without_window",
        "tap_create_failed",
        "tap_disabled",
        "tap_timeout",
        "permission_lost",
        "secure_input",
        "unknown",
    }
)

_BACKGROUND_CODES: frozenset[str] = frozenset(
    {
        "target_came_front",
        "front_changed",
        "clipboard_changed",
        "fg_grant_created",
        "fg_grant_used",
        "fg_grant_expired",
        "fg_grant_declined",
        "fg_grant_revoked",
        "unknown",
    }
)

_PLANNER_ERROR_KINDS: frozenset[str] = frozenset(
    {
        "disabled",
        "missing_credential",
        "invalid_credential",
        "cap_exceeded",
        "unknown_price",
        "unsupported_mode",
        "refusal",
        "rate_limited",
        "overloaded",
        "http_error",
        "stream_error",
        "truncated_stream",
        "truncated_tool_input",
        "invalid_tool_input",
        "invalid_response",
        "connection_lost",
        "timeout",
        "cancelled",
        "turn_limit_exceeded",
        "unknown_write_outcome",
        "route_unavailable",
        "busy",
        "other",
    }
)

_CLOUD_SPEECH_ERROR_CODES: frozenset[str] = frozenset(
    {
        "screen_locked",
        "backoff_active",
        "consent_required",
        "missing_credential",
        "invalid_endpoint",
        "socket_unavailable",
        "device_lost",
        "mic_denied",
        "mic_failed",
        "connect_timeout",
        "session_timeout",
        "final_timeout",
        "silence_timeout",
        "invalid_api_key",
        "key_rejected",
        "buffer_overflow",
        "unknown_price",
        "other",
    }
)

_ACTION_ERROR_CODES: frozenset[str] = frozenset(
    {
        "timeout",
        "refusal",
        "stale",
        "invalid",
        "mismatch",
        "budget",
        "blocked",
        "unavailable",
        "uncertain",
        "stopped",
        "cancelled",
        "not_applied",
        "no_reply",
        "rpc_error",
        "driver_error",
        "invalid_request",
        "method_not_found",
        "invalid_params",
        "other",
    }
)

_ALL_REASONS: frozenset[str] = (
    _HOOK_DENY_CODES
    | _TASK_SPLIT_REASONS
    | _TASK_CONTROL_REASONS
    | _OWNER_TAKEOVER_REASONS
    | frozenset(
        {
            "expected_change",
            "missing_verification",
            "missing_acceptance",
            "clock_mismatch",
            "interrupted",
            "owner_input",
            "drift",
            "stop",
            "failure",
            "verification_failed",
            "scope_change",
            "precondition_failed",
            "non_cacheable",
            "stale_epoch",
            "absent",
            "read_only_hit",
            "coalesced",
            "focus_change",
            "move",
            "mutation",
            "exclusion",
            "wake",
            "takeover",
            "display_change",
            "space_change",
            "disabled",
            "invalid_key",
            "manual",
            "evicted",
            "partial_line",
            "truncated",
            "replaced",
            "pruned",
            "malformed_json",
            "oversized_line",
            "outbox_overflow",
            "unknown",
            "other",
        }
    )
)

_ALL_CODES: frozenset[str] = (
    _TASK_CONTROL_CODES
    | _BACKGROUND_CODES
    | _HOOK_DENY_CODES
    | _ACTION_ERROR_CODES
    | frozenset(
        {
            "ok",
            "matched",
            "ambiguous",
            "no_match",
            "reobserved",
            "narrowed",
            "verified",
            "partial",
            "aborted",
            "acquired",
            "contended",
            "released",
            "revoked",
            "expired",
            "hit",
            "miss",
            "invalidation",
            "unknown",
            "other",
        }
    )
)

ALLOWED_ENUM_FIELDS: dict[str, frozenset[str]] = {
    "event": KNOWN_EVENTS,
    "event_bucket": frozenset({"known", "unknown"}),
    "tool_family": TOOL_FAMILIES,
    "tool": KNOWN_TOOLS,
    "outcome": frozenset(
        {
            "ok",
            "fail",
            "failed",
            "error",
            "verified",
            "done_unverified",
            "stopped",
            "paused",
            "interrupted",
            "timeout",
            "incomplete",
            "contradictory",
            "not_started",
            "blocked",
            "refused",
            "denied",
            "cancelled",
            "hit",
            "miss",
            "invalidation",
            "unknown",
            "other",
        }
    ),
    "reason": _ALL_REASONS,
    "code": _ALL_CODES,
    "error_code": _ACTION_ERROR_CODES | _CLOUD_SPEECH_ERROR_CODES | _HOOK_DENY_CODES,
    "error_kind": _PLANNER_ERROR_KINDS,
    "decision": frozenset({"together", "in_order", "single", "unknown"}),
    "join_outcome": frozenset(
        {
            "verified",
            "done_unverified",
            "failed",
            "stopped",
            "paused",
            "not_started",
            "contradictory",
            "incomplete",
            "unknown",
        }
    ),
    "route": frozenset({"cli", "direct_api", "instant", "skill", "local", "unknown", "other"}),
    "cost_basis": frozenset({"metered_api", "subscription_estimate", "local", "unknown"}),
    "cache_outcome": frozenset(
        {"hit", "miss", "write", "read", "invalidation", "bypass", "unknown"}
    ),
    "wake_source": frozenset(
        {"ax_notification", "poll", "timer", "immediate", "event", "none", "unknown", "other"}
    ),
    "coverage_tier": frozenset({"full", "partial", "minimal", "truncated", "unknown", "other"}),
    "resource": frozenset(
        {
            "window",
            "app",
            "pointer",
            "keyboard",
            "clipboard",
            "browser",
            "focus",
            "driver",
            "unknown",
            "other",
        }
    ),
    "source": frozenset(
        {
            "draw_engine",
            "driver",
            "owner_watch",
            "deskagent",
            "improvement_loop",
            "unknown",
            "other",
        }
    ),
    "input_kind": frozenset(
        {
            "typed",
            "voice",
            "skill",
            "instant",
            "click",
            "scroll",
            "key",
            "system",
            "secure_input",
            "unknown",
        }
    ),
    "path_kind": frozenset(
        {"instant", "skill", "cloud", "direct_api", "cli", "local", "unknown", "other"}
    ),
    "provider": frozenset({"anthropic", "openai", "gemini", "apple", "local", "unknown", "other"}),
    "state": frozenset(
        {
            "idle",
            "connecting",
            "listening",
            "transcribing",
            "stopped",
            "lost",
            "active",
            "completed",
            "failed",
            "unknown",
            "other",
        }
    ),
    "refusal_limit": frozenset(
        {
            "run_cap",
            "daily_cap",
            "session_cap",
            "turn_cap",
            "rate_limit",
            "unknown_price",
            "unknown",
            "other",
        }
    ),
    "clock": frozenset({"system_uptime", "monotonic", "unknown"}),
    "model_class": frozenset(
        {"haiku", "sonnet", "opus", "instant", "skill", "local", "unknown", "other"}
    ),
    "origin": frozenset({"user", "command", "test"}),
}

ALLOWED_ORIGINS: frozenset[str] = ALLOWED_ENUM_FIELDS["origin"]

ALLOWED_NUMERIC_FIELDS: frozenset[str] = frozenset(
    {
        "duration_ms",
        "duration_s",
        "wait_ms",
        "elapsed_ms",
        "time_to_switch_ms",
        "endpoint_delay_ms",
        "request_start_ms",
        "first_byte_ms",
        "first_valid_tool_ms",
        "first_dispatch_ms",
        "first_verified_result_ms",
        "started_rel_ms",
        "gate_rel_ms",
        "exact_command_rel_ms",
        "stop_ack_rel_ms",
        "last_input_rel_ms",
        "chars",
        "message_chars",
        "error_chars",
        "tools",
        "attempts",
        "planning_turn",
        "epoch",
        "goals",
        "verified_facts",
        "contradictions",
        "candidate_count",
        "element_count",
        "byte_count",
        "pixel_width",
        "pixel_height",
        "mask_count",
        "verified_steps",
        "stopped_at_step",
        "planning_turns",
        "driver_calls",
        "grounding_calls",
        "write_calls",
        "remaining_steps",
        "turns_before",
        "turns_after",
        "input_tokens",
        "fresh_input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cost_micro_usd",
        "estimated_upper_bound_micro_usd",
        "reserved_micro_usd",
        "settled_micro_usd",
        "unknown_micro_usd",
        "calls_in_flight",
        "session_generation",
        "utterance_generation",
        "gap_count",
        "malformed_count",
        "overflow_count",
        "work_avoided",
        "cache_hits",
        "cache_misses",
        "cache_invalidations",
    }
)

ALLOWED_BOOL_FIELDS: frozenset[str] = frozenset(
    {
        "ok",
        "driver_warm",
        "switched",
        "reobserved",
        "narrowed",
        "truncated",
        "effect_known",
        "usage_conflict",
        "usage_known",
        "connection_reused",
        "owner_or_unknown",
        "improvement_self",
    }
)

ALLOWED_TOP_LEVEL_EVENT_KEYS: frozenset[str] = frozenset(
    {
        "v",
        "format",
        "event_key",
        "host",
        "source_rev",
        "run",
        "generation",
        "worker",
        "step_id",
        "seq",
        "t_rel_ms",
        "mono_ms",
        "day_bucket",
        "captured_at",
        "event",
        "event_bucket",
        "tool_family",
        "tool",
        "outcome",
        "reason",
        "code",
        "error_code",
        "error_kind",
        "decision",
        "join_outcome",
        "route",
        "cost_basis",
        "cache_outcome",
        "wake_source",
        "coverage_tier",
        "resource",
        "source",
        "input_kind",
        "path_kind",
        "provider",
        "state",
        "refusal_limit",
        "clock",
        "model_class",
        "origin",
        "metrics",
        "flags",
    }
)

_HEALTH_KEYS: frozenset[str] = frozenset(
    {
        "gaps",
        "malformed",
        "dropped_overflow",
        "unknown_events",
        "pruned_files",
        "replaced_files",
        "backfill_truncated",
        "pending_outbox",
    }
)

_BATCH_TOP_KEYS: frozenset[str] = frozenset(
    {
        "v",
        "format",
        "batch_id",
        "host",
        "source_rev",
        "created_at",
        "events",
        "health",
    }
)


class SchemaValidationError(ValueError):
    """Raised when telemetry fails strict v1 validation at sender or receiver."""


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_finite_non_negative_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def is_sensitive_string(text: str) -> bool:
    """Return True if *text* contains URLs, paths, secrets, emails or controls."""
    return any(pattern.search(text) is not None for pattern in _SENSITIVE_PATTERNS)


def reject_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise SchemaValidationError(f"refusing symlink path: {path.name}")


def ensure_private_dir(path: Path) -> Path:
    """Create or verify *path* as an owner-only (0700) non-symlink directory."""
    reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SchemaValidationError("state directory must be a real directory")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise SchemaValidationError("state directory must be owned by current user")
    with contextlib.suppress(OSError):
        os.chmod(path, DIR_MODE)
    return path


def atomic_write_private(path: Path, data: bytes) -> None:
    """Atomically write *data* with mode 0600 and fsync both file and parent dir."""
    ensure_private_dir(path.parent)
    reject_symlink(path)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=path.parent)
    try:
        os.fchmod(fd, FILE_MODE)
        view = memoryview(data)
        written = 0
        while written < len(view):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise OSError("short write")
            written += chunk
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def load_or_create_salt(state_dir: Path) -> bytes:
    """Load or create a 32-byte owner-only local HMAC salt for opaque ID remapping."""
    ensure_private_dir(state_dir)
    salt_path = state_dir / "id_salt"
    reject_symlink(salt_path)
    if salt_path.exists():
        raw = salt_path.read_text(encoding="utf-8").strip()
        try:
            decoded = bytes.fromhex(raw)
        except ValueError as exc:
            raise SchemaValidationError("corrupt local id_salt file") from exc
        if len(decoded) >= 16:
            return decoded
        raise SchemaValidationError("local id_salt file is too short")
    salt = secrets.token_bytes(32)
    atomic_write_private(salt_path, (salt.hex() + "\n").encode("ascii"))
    return salt


def remap_identifier(raw: str, *, salt: bytes, prefix: str, hex_len: int) -> str:
    """Deterministically remap an opaque local ID via HMAC-SHA256."""
    digest = hmac.new(salt, f"{prefix}\x00{raw}".encode(), hashlib.sha256).hexdigest()
    return f"{prefix}_{digest[:hex_len]}"


def compute_event_key(
    *,
    host: str,
    run: str,
    generation: int,
    seq: int,
    event: str,
    file_hash: str,
    line_offset: int,
) -> str:
    material = f"{host}|{run}|{generation}|{seq}|{event}|{file_hash}|{line_offset}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def validate_host_id(value: object) -> str:
    if not isinstance(value, str) or _HOST_ID_RE.fullmatch(value) is None:
        raise SchemaValidationError("host must match ^[a-z0-9][a-z0-9_-]{0,31}$")
    return value


def validate_source_rev(value: object) -> str:
    if not isinstance(value, str) or _SOURCE_REV_RE.fullmatch(value) is None:
        return "unknown"
    return value


def validate_batch_id(value: object) -> str:
    if not isinstance(value, str) or _BATCH_ID_RE.fullmatch(value) is None:
        raise SchemaValidationError("batch_id must be 16-64 lowercase hex chars")
    return value


def classify_tool(raw_tool: object) -> tuple[str, str]:
    """Map a tool name to ``(safe_tool, tool_family)``; unknown names become ``other``."""
    if not isinstance(raw_tool, str):
        return "other", "other"
    lowered = raw_tool.strip().lower()
    if lowered in TOOL_FAMILY_MAP:
        return lowered, TOOL_FAMILY_MAP[lowered]
    return "other", "other"


def classify_model_class(raw_model: object) -> str:
    """Reduce arbitrary model strings to a closed coarse class."""
    if not isinstance(raw_model, str):
        return "unknown"
    lowered = raw_model.strip().lower()
    if not lowered:
        return "unknown"
    for prefix in ("haiku", "sonnet", "opus", "instant", "skill", "local"):
        if prefix in lowered:
            return prefix
    return "other"


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SchemaValidationError(f"duplicate JSON key: {key}")
        out[key] = value
    return out


def parse_strict_json_bytes(raw: bytes, *, max_bytes: int = MAX_BATCH_BYTES) -> Any:
    """Strictly parse UTF-8 JSON bytes rejecting NUL, oversized payloads, duplicates and NaN/Inf."""
    if len(raw) > max_bytes:
        raise SchemaValidationError(f"payload exceeds {max_bytes} byte cap")
    if b"\x00" in raw:
        raise SchemaValidationError("payload contains NUL byte")
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise SchemaValidationError("payload is not valid UTF-8") from exc

    def _reject_constant(token: str) -> Any:
        raise SchemaValidationError(f"non-finite JSON constant rejected: {token}")

    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, ValueError, RecursionError, OverflowError) as exc:
        raise SchemaValidationError("malformed JSON payload") from exc


def _enum_or_bucket(field: str, value: object, *, fallback: str = "other") -> str | None:
    if not isinstance(value, str):
        return None
    allowed = ALLOWED_ENUM_FIELDS[field]
    lowered = value.strip().lower()
    if lowered in allowed:
        return lowered
    if fallback in allowed:
        return fallback
    return "unknown" if "unknown" in allowed else None


def _coerce_non_neg_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0:
            return None
        return float(value)
    except OverflowError:
        return None


def _coerce_non_neg_int(value: object) -> int | None:
    if type(value) is bool:
        return None
    if type(value) is int:
        return value if 0 <= value <= MAX_SQLITE_INT else None
    return None


def _extract_day_bucket(raw: Mapping[str, Any], default_day: str | None) -> str:
    if isinstance(default_day, str) and _DAY_RE.fullmatch(default_day):
        return default_day
    ts = raw.get("day_bucket")
    if isinstance(ts, str) and _DAY_RE.fullmatch(ts):
        return ts
    return datetime.now(UTC).strftime("%Y-%m-%d")


def sanitize_raw_event(
    raw: Mapping[str, Any],
    *,
    host_id: str,
    id_salt: bytes,
    source_rev: str = "unknown",
    origin: str | None = None,
    seq: int,
    file_hash: str,
    line_offset: int,
    run_hint: str | None = None,
    run_t0_s: float | None = None,
    default_day: str | None = None,
    captured_at: str | None = None,
) -> dict[str, Any]:
    """Convert one raw DeskAgent RunLog JSON object into a clean v1 event.

    Drops all content keys, remaps opaque IDs locally with HMAC-SHA256, maps
    unknown event names to ``unknown_event`` and validates the resulting dict.
    """
    safe_host = validate_host_id(host_id)
    safe_rev = validate_source_rev(source_rev)

    raw_event = raw.get("event")
    if not isinstance(raw_event, str) or not raw_event.strip():
        raise SchemaValidationError("event name missing or invalid")
    normalized_event = raw_event.strip().lower()
    if normalized_event in KNOWN_EVENTS and normalized_event != "unknown_event":
        event_name = normalized_event
        event_bucket = "known"
    else:
        event_name = "unknown_event"
        event_bucket = "unknown"

    raw_at = _coerce_non_neg_float(raw.get("at"))
    if raw_at is None:
        raise SchemaValidationError("monotonic timestamp 'at' missing or invalid")
    mono_ms = round(raw_at * 1000.0, 3)
    if run_t0_s is not None and raw_at >= run_t0_s:
        t_rel_ms: float | None = round((raw_at - run_t0_s) * 1000.0, 3)
    elif event_name == "run_start":
        t_rel_ms = 0.0
    else:
        t_rel_ms = None

    raw_run = raw.get("run")
    if isinstance(raw_run, str) and raw_run.strip():
        run_token = remap_identifier(raw_run.strip(), salt=id_salt, prefix="r", hex_len=16)
    elif isinstance(run_hint, str) and run_hint.strip():
        run_token = remap_identifier(run_hint.strip(), salt=id_salt, prefix="r", hex_len=16)
    else:
        run_token = remap_identifier(f"file:{file_hash}", salt=id_salt, prefix="r", hex_len=16)

    generation_val = _coerce_non_neg_int(raw.get("generation"))
    generation = generation_val if generation_val is not None else 0

    raw_worker = raw.get("worker")
    worker_token = (
        remap_identifier(raw_worker.strip(), salt=id_salt, prefix="w", hex_len=12)
        if isinstance(raw_worker, str) and raw_worker.strip()
        else None
    )

    raw_step = raw.get("id")
    step_token = (
        remap_identifier(raw_step.strip(), salt=id_salt, prefix="s", hex_len=16)
        if isinstance(raw_step, str) and raw_step.strip()
        else None
    )

    event_key = compute_event_key(
        host=safe_host,
        run=run_token,
        generation=generation,
        seq=seq,
        event=event_name,
        file_hash=file_hash,
        line_offset=line_offset,
    )

    out: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "format": EVENT_FORMAT_V1,
        "event_key": event_key,
        "host": safe_host,
        "source_rev": safe_rev,
        "run": run_token,
        "generation": generation,
        "worker": worker_token,
        "step_id": step_token,
        "seq": max(0, int(seq)),
        "t_rel_ms": t_rel_ms,
        "mono_ms": mono_ms,
        "day_bucket": _extract_day_bucket(raw, default_day),
        "captured_at": captured_at or utc_now_iso(),
        "event": event_name,
        "event_bucket": event_bucket,
    }

    if "tool" in raw and raw["tool"] is not None:
        safe_tool, tool_family = classify_tool(raw["tool"])
        out["tool"] = safe_tool
        out["tool_family"] = tool_family

    # Enum mappings (with safe bucket fallback).
    enum_sources: list[tuple[str, str, str]] = [
        ("outcome", "outcome", "other"),
        ("reason", "reason", "unknown"),
        ("code", "code", "unknown"),
        ("error_code", "error_code", "other"),
        ("error_kind", "error_kind", "other"),
        ("decision", "decision", "unknown"),
        ("join_outcome", "join_outcome", "unknown"),
        ("route", "route", "other"),
        ("cost_basis", "cost_basis", "unknown"),
        ("cache_outcome", "cache_outcome", "unknown"),
        ("wake_source", "wake_source", "other"),
        ("coverage_tier", "coverage_tier", "other"),
        ("resource", "resource", "other"),
        ("source", "source", "other"),
        ("input", "input_kind", "unknown"),
        ("input_kind", "input_kind", "unknown"),
        ("path", "path_kind", "other"),
        ("path_kind", "path_kind", "other"),
        ("provider", "provider", "other"),
        ("state", "state", "other"),
        ("refusal_limit", "refusal_limit", "other"),
        ("clock", "clock", "unknown"),
    ]
    for src_key, dst_key, fallback in enum_sources:
        if src_key in raw and raw[src_key] is not None and dst_key not in out:
            if src_key == "path" and event_name != "run_start":
                # Never treat filesystem path fields as run path_kind outside run_start.
                continue
            mapped = _enum_or_bucket(dst_key, raw[src_key], fallback=fallback)
            if mapped is not None:
                out[dst_key] = mapped

    if "model" in raw and raw["model"] is not None:
        out["model_class"] = classify_model_class(raw["model"])

    effective_origin = origin if origin is not None else raw.get("origin")
    if effective_origin is not None:
        if not isinstance(effective_origin, str) or effective_origin not in ALLOWED_ORIGINS:
            raise SchemaValidationError("invalid origin")
        out["origin"] = effective_origin

    # Permitted numeric fields (convert seconds -> ms where RunLog logs seconds).
    metrics: dict[str, int | float] = {}
    if event_name in ("hook_wait", "hook_deny", "front_check") and "duration" in raw:
        dur_s = _coerce_non_neg_float(raw["duration"])
        if dur_s is not None:
            metrics["duration_ms"] = round(dur_s * 1000.0, 3)

    # Map relative timestamp fields against run_t0_s when available.
    if run_t0_s is not None:
        for src_k, dst_k in (
            ("started_at", "started_rel_ms"),
            ("gate_at", "gate_rel_ms"),
            ("exact_command_at", "exact_command_rel_ms"),
            ("stop_ack", "stop_ack_rel_ms"),
            ("last_input", "last_input_rel_ms"),
            ("request_start", "request_start_ms"),
            ("first_byte", "first_byte_ms"),
            ("first_valid_tool", "first_valid_tool_ms"),
            ("first_dispatch", "first_dispatch_ms"),
            ("first_verified_result", "first_verified_result_ms"),
        ):
            val = _coerce_non_neg_float(raw.get(src_k))
            if val is not None and val >= run_t0_s:
                metrics[dst_k] = round((val - run_t0_s) * 1000.0, 3)

    for key in ALLOWED_NUMERIC_FIELDS:
        if key in metrics or key not in raw:
            continue
        val = raw[key]
        if type(val) is bool:
            continue
        if type(val) is int and val >= 0:
            metrics[key] = val
        elif type(val) is float and math.isfinite(val) and val >= 0:
            metrics[key] = round(val, 3)

    if metrics:
        out["metrics"] = metrics

    flags: dict[str, bool] = {}
    for key in ALLOWED_BOOL_FIELDS:
        if key in raw and type(raw[key]) is bool:
            flags[key] = raw[key]
    if flags:
        out["flags"] = flags

    # Strictly validate our own output before returning.
    validate_v1_event(out, expected_host=safe_host)
    return out


def validate_v1_event(event: object, *, expected_host: str | None = None) -> dict[str, Any]:
    """Strictly validate one sanitized v1 event dict. Rejects extra or unsafe fields."""
    if not isinstance(event, dict):
        raise SchemaValidationError("event must be a JSON object")
    keys = set(event.keys())
    forbidden_present = keys & FORBIDDEN_CONTENT_KEYS
    if forbidden_present:
        raise SchemaValidationError(f"forbidden content keys present: {sorted(forbidden_present)}")
    extra = keys - ALLOWED_TOP_LEVEL_EVENT_KEYS
    if extra:
        raise SchemaValidationError(f"unexpected event keys: {sorted(extra)}")
    required = {
        "v",
        "format",
        "event_key",
        "host",
        "source_rev",
        "run",
        "generation",
        "seq",
        "mono_ms",
        "day_bucket",
        "captured_at",
        "event",
        "event_bucket",
    }
    missing = required - keys
    if missing:
        raise SchemaValidationError(f"missing required event keys: {sorted(missing)}")
    if type(event["v"]) is not int or event["v"] != SCHEMA_VERSION:
        raise SchemaValidationError("unsupported event schema version")
    if event["format"] != EVENT_FORMAT_V1:
        raise SchemaValidationError("unsupported event format")
    event_key = event["event_key"]
    if not isinstance(event_key, str) or _EVENT_KEY_RE.fullmatch(event_key) is None:
        raise SchemaValidationError("invalid event_key")
    host = validate_host_id(event["host"])
    if expected_host is not None and host != expected_host:
        raise SchemaValidationError("event host mismatch")
    rev = event["source_rev"]
    if not isinstance(rev, str) or _SOURCE_REV_RE.fullmatch(rev) is None:
        raise SchemaValidationError("invalid source_rev")
    run_id = event["run"]
    if not isinstance(run_id, str) or _RUN_TOKEN_RE.fullmatch(run_id) is None:
        raise SchemaValidationError("invalid remapped run token")
    if type(event["generation"]) is not int or not (0 <= event["generation"] <= MAX_SQLITE_INT):
        raise SchemaValidationError("generation must be non-negative int64")
    worker = event.get("worker")
    if worker is not None and (
        not isinstance(worker, str) or _WORKER_TOKEN_RE.fullmatch(worker) is None
    ):
        raise SchemaValidationError("invalid remapped worker token")
    step_id = event.get("step_id")
    if step_id is not None and (
        not isinstance(step_id, str) or _STEP_TOKEN_RE.fullmatch(step_id) is None
    ):
        raise SchemaValidationError("invalid remapped step_id token")
    if type(event["seq"]) is not int or not (0 <= event["seq"] <= MAX_SQLITE_INT):
        raise SchemaValidationError("seq must be non-negative int64")
    if not _is_finite_non_negative_number(event["mono_ms"]):
        raise SchemaValidationError("mono_ms must be finite non-negative number")
    t_rel_ms = event.get("t_rel_ms")
    if t_rel_ms is not None and not _is_finite_non_negative_number(t_rel_ms):
        raise SchemaValidationError("t_rel_ms must be null or finite non-negative number")
    day_bucket = event["day_bucket"]
    if not isinstance(day_bucket, str) or _DAY_RE.fullmatch(day_bucket) is None:
        raise SchemaValidationError("invalid day_bucket")
    captured_at = event["captured_at"]
    if not isinstance(captured_at, str) or _ISO_UTC_RE.fullmatch(captured_at) is None:
        raise SchemaValidationError("invalid captured_at")

    for field, allowed in ALLOWED_ENUM_FIELDS.items():
        if field not in event:
            continue
        val = event[field]
        if not isinstance(val, str) or val not in allowed or is_sensitive_string(val):
            raise SchemaValidationError(f"invalid enum value for {field}")

    metrics = event.get("metrics")
    if metrics is not None:
        if not isinstance(metrics, dict):
            raise SchemaValidationError("metrics must be an object")
        for m_key, m_val in metrics.items():
            if m_key not in ALLOWED_NUMERIC_FIELDS:
                raise SchemaValidationError(f"disallowed metric key: {m_key}")
            if not _is_finite_non_negative_number(m_val):
                raise SchemaValidationError(f"metric {m_key} must be finite non-negative number")
            if type(m_val) is int and m_val > MAX_SQLITE_INT:
                raise SchemaValidationError(f"metric {m_key} exceeds int64 range")

    flags = event.get("flags")
    if flags is not None:
        if not isinstance(flags, dict):
            raise SchemaValidationError("flags must be an object")
        for f_key, f_val in flags.items():
            if f_key not in ALLOWED_BOOL_FIELDS:
                raise SchemaValidationError(f"disallowed flag key: {f_key}")
            if type(f_val) is not bool:
                raise SchemaValidationError(f"flag {f_key} must be boolean")

    return event


def validate_v1_batch(
    batch: object,
    *,
    expected_host: str | None = None,
    max_events: int = MAX_EVENTS_PER_BATCH,
) -> dict[str, Any]:
    """Strictly validate a v1 telemetry batch envelope and every enclosed event."""
    if not isinstance(batch, dict):
        raise SchemaValidationError("batch must be a JSON object")
    keys = set(batch.keys())
    extra = keys - _BATCH_TOP_KEYS
    if extra:
        raise SchemaValidationError(f"unexpected batch keys: {sorted(extra)}")
    missing = _BATCH_TOP_KEYS - keys
    if missing:
        raise SchemaValidationError(f"missing required batch keys: {sorted(missing)}")
    if type(batch["v"]) is not int or batch["v"] != SCHEMA_VERSION:
        raise SchemaValidationError("unsupported batch schema version")
    if batch["format"] != BATCH_FORMAT_V1:
        raise SchemaValidationError("unsupported batch format")
    validate_batch_id(batch["batch_id"])
    host = validate_host_id(batch["host"])
    if expected_host is not None and host != expected_host:
        raise SchemaValidationError("batch host mismatch")
    rev = batch["source_rev"]
    if not isinstance(rev, str) or _SOURCE_REV_RE.fullmatch(rev) is None:
        raise SchemaValidationError("invalid batch source_rev")
    created_at = batch["created_at"]
    if not isinstance(created_at, str) or _ISO_UTC_RE.fullmatch(created_at) is None:
        raise SchemaValidationError("invalid batch created_at")
    health = batch["health"]
    if not isinstance(health, dict):
        raise SchemaValidationError("batch health must be an object")
    if set(health.keys()) - _HEALTH_KEYS:
        raise SchemaValidationError("unexpected health keys")
    for h_key, h_val in health.items():
        if type(h_val) is not int or h_val < 0:
            raise SchemaValidationError(f"health counter {h_key} must be non-negative int")
    events = batch["events"]
    if not isinstance(events, list):
        raise SchemaValidationError("batch events must be a list")
    if len(events) > max_events:
        raise SchemaValidationError(f"batch exceeds max_events ({max_events})")
    for item in events:
        validate_v1_event(item, expected_host=host)
    return batch
