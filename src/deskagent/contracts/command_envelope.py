"""Versioned CU-07 command envelope parser and validator.

Shares the exact wire format, bounds, closed verb enum and rejection codes with
``mac/DeskAgent/CommandEnvelope.swift``. Does not alter v1 ``Proposal``,
``Intent``, ``Result`` or ``schemas/v1/`` behavior.
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .errors import (
    ContractError,
    DepthExceededError,
    DuplicateKeyError,
    ErrorCode,
    InvalidJsonError,
    NonFiniteNumberError,
    NullByteError,
    PayloadTooLargeError,
    StringTooLongError,
    UnknownVersionError,
)
from .types import (
    MAX_DEPTH,
    MAX_REQUEST_BYTES,
    MAX_STRING_BYTES,
    OPAQUE_ID_PATTERN,
    PROTOCOL_VERSION,
    strict_json_loads,
)

__all__ = [
    "MAX_BATCH_STEPS",
    "MAX_COORDINATE",
    "MAX_DEADLINE_MS",
    "MAX_DRAW_STROKES",
    "MIN_COORDINATE",
    "CommandEnvelope",
    "CommandEnvelopeError",
    "CommandEnvelopeErrorCode",
    "CommandStep",
    "CommandTarget",
    "CommandTargetKind",
    "CommandVerb",
    "ExpectedChange",
    "ExpectedChangeKind",
    "canonical_args_digest",
    "canonical_value_bytes",
    "command_envelope_canonical_bytes",
    "command_envelope_digest",
    "expand_batch_steps",
    "parse_command_envelope",
]

MAX_BATCH_STEPS = 6
MAX_DRAW_STROKES = 400
MIN_COORDINATE = 0.0
MAX_COORDINATE = 16_384.0
MAX_DEADLINE_MS = 86_400_000

_OPAQUE_RE = re.compile(OPAQUE_ID_PATTERN)
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

_ENVELOPE_KEYS = frozenset(
    {
        "v",
        "request",
        "branch",
        "generation",
        "target",
        "revision",
        "verb",
        "args",
        "expected_change",
        "deadline_ms",
        "idempotency_key",
    }
)
_TARGET_KEYS = frozenset(
    {"kind", "pid", "window_id", "element_token", "frame_id", "bundle_id", "tab_id"}
)
_EXPECTED_CHANGE_KEYS = frozenset({"kind", "summary"})
_STEP_KEYS = frozenset({"verb", "target", "args"})
_BUTTONS = frozenset({"left", "right", "middle"})
_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_SCROLL_UNITS = frozenset({"line", "page"})
_FRAMES = frozenset({"window", "desktop"})
_CAPTURE_MODES = frozenset({"ax", "vision"})
_CLICK_ARGS = frozenset(
    {
        "x",
        "y",
        "button",
        "name",
        "role",
        "label",
        "ref",
        "count",
        "modifiers",
        "from_zoom",
        "coordinate_frame",
        "scope",
    }
)
_VERB_ARG_KEYS: dict[str, frozenset[str]] = {
    "click": _CLICK_ARGS,
    "double_click": _CLICK_ARGS,
    "right_click": _CLICK_ARGS,
    "type_text": frozenset(
        {"text", "x", "y", "ref", "submit", "press_enter", "coordinate_frame", "scope"}
    ),
    "set_value": frozenset({"value", "name", "role", "label", "coordinate_frame", "scope"}),
    "press_key": frozenset({"key", "modifiers", "x", "y", "coordinate_frame", "scope"}),
    "hotkey": frozenset({"keys", "x", "y", "coordinate_frame", "scope"}),
    "scroll": frozenset(
        {
            "x",
            "y",
            "dx",
            "dy",
            "direction",
            "amount",
            "by",
            "from_zoom",
            "coordinate_frame",
            "scope",
        }
    ),
    "drag": frozenset(
        {"from_x", "from_y", "to_x", "to_y", "from_zoom", "coordinate_frame", "scope"}
    ),
    "draw": frozenset({"strokes", "canvas", "image_size", "speed", "coordinate_frame", "scope"}),
    "invoke_menu": frozenset({"path"}),
    "launch_app": frozenset({"name", "bundle_id", "url", "urls"}),
    "bring_to_front": frozenset(),
    "observe": frozenset(
        {
            "query",
            "include_screenshot",
            "include_accessibility_tree",
            "display_only",
            "fresh",
            "full_output",
            "verbose",
            "on_screen_only",
            "max_image_dimension",
            "max_depth",
            "max_dimension",
            "max_elements",
            "tree_format",
            "capture_mode",
            "since",
            "screenshot_out_file",
            "app",
            "x1",
            "y1",
            "x2",
            "y2",
            "source_tool",
        }
    ),
    "navigate": frozenset({"url"}),
    "batch": frozenset({"steps", "observe"}),
}


class CommandEnvelopeErrorCode(StrEnum):
    """Stable rejection codes shared 1:1 with Swift."""

    INVALID_JSON = "invalid_json"
    DUPLICATE_KEY = "duplicate_key"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    DEPTH_EXCEEDED = "depth_exceeded"
    STRING_TOO_LONG = "string_too_long"
    NULL_BYTE = "null_byte"
    NON_FINITE_NUMBER = "non_finite_number"
    UNKNOWN_VERSION = "unknown_version"
    UNKNOWN_VERB = "unknown_verb"
    COORDINATE_OUT_OF_RANGE = "coordinate_out_of_range"
    BATCH_TOO_LARGE = "batch_too_large"
    INVALID_ARGS = "invalid_args"
    INVALID_FIELD = "invalid_field"


class CommandEnvelopeError(ContractError):
    """Typed rejection carrying a stable cross-runtime error code."""

    def __init__(self, envelope_code: CommandEnvelopeErrorCode, message: str) -> None:
        super().__init__(message, code=ErrorCode.INVALID)
        self.envelope_code = envelope_code


class CommandVerb(StrEnum):
    """Closed set of typed command verbs."""

    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    TYPE_TEXT = "type_text"
    SET_VALUE = "set_value"
    PRESS_KEY = "press_key"
    HOTKEY = "hotkey"
    SCROLL = "scroll"
    DRAG = "drag"
    DRAW = "draw"
    INVOKE_MENU = "invoke_menu"
    LAUNCH_APP = "launch_app"
    BRING_TO_FRONT = "bring_to_front"
    OBSERVE = "observe"
    NAVIGATE = "navigate"
    BATCH = "batch"


class CommandTargetKind(StrEnum):
    NODE = "node"
    WINDOW = "window"
    FRAME = "frame"
    APP = "app"
    BROWSER = "browser"
    SCREEN = "screen"
    NONE = "none"


class ExpectedChangeKind(StrEnum):
    NONE = "none"
    STATE_CHANGE = "state_change"
    WINDOW_FRONT = "window_front"
    TEXT_PRESENT = "text_present"
    NAVIGATION = "navigation"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class CommandTarget:
    kind: CommandTargetKind
    pid: int | None
    window_id: int | None
    element_token: str | None
    frame_id: str | None
    bundle_id: str | None
    tab_id: str | None


@dataclass(frozen=True, slots=True)
class ExpectedChange:
    kind: ExpectedChangeKind
    summary: str | None


@dataclass(frozen=True, slots=True)
class CommandStep:
    verb: CommandVerb
    target: CommandTarget
    args: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CommandEnvelope:
    v: int
    request: str
    branch: str
    generation: int
    target: CommandTarget
    revision: int
    verb: CommandVerb
    args: dict[str, Any]
    expected_change: ExpectedChange | None
    deadline_ms: int
    idempotency_key: str

    def summary(self) -> dict[str, Any]:
        """Return content-free metadata suitable for diagnostics (no raw args)."""
        return {
            "v": self.v,
            "request": self.request,
            "branch": self.branch,
            "generation": self.generation,
            "revision": self.revision,
            "verb": self.verb.value,
            "target_kind": self.target.kind.value,
            "deadline_ms": self.deadline_ms,
            "idempotency_key": self.idempotency_key,
        }

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return a full plain-JSON mapping of every validated envelope field."""
        expected: dict[str, Any] | None = None
        if self.expected_change is not None:
            expected = {
                "kind": self.expected_change.kind.value,
                "summary": self.expected_change.summary,
            }
        return {
            "v": self.v,
            "request": self.request,
            "branch": self.branch,
            "generation": self.generation,
            "target": {
                "kind": self.target.kind.value,
                "pid": self.target.pid,
                "window_id": self.target.window_id,
                "element_token": self.target.element_token,
                "frame_id": self.target.frame_id,
                "bundle_id": self.target.bundle_id,
                "tab_id": self.target.tab_id,
            },
            "revision": self.revision,
            "verb": self.verb.value,
            "args": self.args,
            "expected_change": expected,
            "deadline_ms": self.deadline_ms,
            "idempotency_key": self.idempotency_key,
        }

    def canonical_bytes(self) -> bytes:
        """Return cross-language canonical bytes shared with Swift Approval/FastPathAuth."""
        return command_envelope_canonical_bytes(self)

    def canonical_digest(self) -> str:
        """Return lowercase SHA-256 hex digest of the full validated envelope."""
        return command_envelope_digest(self)


def _is_strict_number(value: Any) -> bool:
    return type(value) is int or type(value) is float


def _is_opaque_id(value: Any) -> bool:
    return isinstance(value, str) and ".." not in value and _OPAQUE_RE.fullmatch(value) is not None


def _is_ref_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and ".." not in value
        and "://" not in value
        and _REF_RE.fullmatch(value) is not None
    )


def _require_non_neg_int(obj: dict[str, Any], key: str) -> int:
    value = obj.get(key)
    if type(value) is not int or value < 0:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, f"{key} must be a non-negative integer"
        )
    return value


def _optional_non_neg_int(obj: dict[str, Any], key: str) -> int | None:
    value = obj.get(key)
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, f"{key} must be a non-negative integer or null"
        )
    return value


def _optional_opaque_id(obj: dict[str, Any], key: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not _is_opaque_id(value):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, f"{key} must be an opaque identifier or null"
        )
    return str(value)


def _check_enum(args: dict[str, Any], key: str, allowed: frozenset[str]) -> None:
    if key in args and (not isinstance(args[key], str) or args[key] not in allowed):
        raise CommandEnvelopeError(CommandEnvelopeErrorCode.INVALID_ARGS, f"invalid {key}")


def _is_desktop_frame(args: dict[str, Any]) -> bool:
    _check_enum(args, "coordinate_frame", _FRAMES)
    _check_enum(args, "scope", _FRAMES)
    return args.get("coordinate_frame") == "desktop" or args.get("scope") == "desktop"


def _check_coordinate(
    value: Any, label: str, *, allow_zero: bool = True, desktop: bool = False
) -> float:
    if not _is_strict_number(value):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, f"{label} must be a number"
        )
    num = float(value)
    if not math.isfinite(num):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.NON_FINITE_NUMBER, f"{label} must be finite"
        )
    low = -MAX_COORDINATE if desktop else MIN_COORDINATE
    too_low = num < low if allow_zero else num <= low
    if too_low or num > MAX_COORDINATE:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.COORDINATE_OUT_OF_RANGE,
            f"{label} is outside the valid coordinate range",
        )
    return num


def _check_paired_coords(args: dict[str, Any], *, desktop: bool) -> None:
    has_x = "x" in args
    has_y = "y" in args
    if has_x != has_y:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, "x and y must be provided together"
        )
    if has_x:
        _check_coordinate(args["x"], "x", desktop=desktop)
        _check_coordinate(args["y"], "y", desktop=desktop)


def _check_optional_string(
    args: dict[str, Any], key: str, *, non_empty: bool = False, max_bytes: int | None = None
) -> None:
    if key not in args:
        return
    value = args[key]
    if not isinstance(value, str):
        raise CommandEnvelopeError(CommandEnvelopeErrorCode.INVALID_ARGS, f"{key} must be a string")
    if non_empty and not value:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, f"{key} must be non-empty"
        )
    if max_bytes is not None and len(value.encode("utf-8")) > max_bytes:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, f"{key} exceeds {max_bytes} UTF-8 bytes"
        )


def _check_optional_bool(args: dict[str, Any], key: str) -> None:
    if key in args and type(args[key]) is not bool:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, f"{key} must be a boolean"
        )


def _check_bounded_int(args: dict[str, Any], key: str, *, minimum: int, maximum: int) -> None:
    if key not in args:
        return
    val = args[key]
    if type(val) is not int or val < minimum or val > maximum:
        raise CommandEnvelopeError(CommandEnvelopeErrorCode.INVALID_ARGS, f"{key} out of bounds")


def _check_string_list(
    value: Any, label: str, *, min_items: int, max_items: int, max_item_bytes: int
) -> None:
    if not isinstance(value, list):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, f"{label} must be an array"
        )
    if len(value) < min_items or len(value) > max_items:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, f"{label} length is out of bounds"
        )
    for item in value:
        if not isinstance(item, str) or not item or len(item.encode("utf-8")) > max_item_bytes:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS,
                f"{label} entries must be bounded non-empty strings",
            )


def _parse_target(raw: Any) -> CommandTarget:
    if not isinstance(raw, dict) or set(raw.keys()) != _TARGET_KEYS:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "target has missing or unexpected fields"
        )
    raw_kind = raw["kind"]
    if not isinstance(raw_kind, str):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "target.kind must be a string"
        )
    try:
        kind = CommandTargetKind(raw_kind)
    except ValueError as exc:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "target.kind is invalid"
        ) from exc
    token = raw["element_token"]
    if token is not None and (
        not isinstance(token, str) or not token or len(token.encode("utf-8")) > 128
    ):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD,
            "target.element_token must be a non-empty string up to 128 UTF-8 bytes or null",
        )
    return CommandTarget(
        kind=kind,
        pid=_optional_non_neg_int(raw, "pid"),
        window_id=_optional_non_neg_int(raw, "window_id"),
        element_token=token,
        frame_id=_optional_opaque_id(raw, "frame_id"),
        bundle_id=_optional_opaque_id(raw, "bundle_id"),
        tab_id=_optional_opaque_id(raw, "tab_id"),
    )


def _parse_expected_change(raw: Any) -> ExpectedChange | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw.keys()) != _EXPECTED_CHANGE_KEYS:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD,
            "expected_change has missing or unexpected fields",
        )
    raw_kind = raw["kind"]
    if not isinstance(raw_kind, str):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "expected_change.kind must be a string"
        )
    try:
        kind = ExpectedChangeKind(raw_kind)
    except ValueError as exc:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "expected_change.kind is invalid"
        ) from exc
    summary = raw["summary"]
    if summary is not None and (not isinstance(summary, str) or len(summary.encode("utf-8")) > 256):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD,
            "expected_change.summary must be a string up to 256 UTF-8 bytes or null",
        )
    return ExpectedChange(kind=kind, summary=summary)


def _parse_verb(raw: Any) -> CommandVerb:
    if not isinstance(raw, str):
        raise CommandEnvelopeError(CommandEnvelopeErrorCode.UNKNOWN_VERB, "verb must be a string")
    try:
        return CommandVerb(raw)
    except ValueError as exc:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.UNKNOWN_VERB, "unknown command verb"
        ) from exc


def _validate_args(verb: CommandVerb, raw: Any, *, allow_batch: bool) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise CommandEnvelopeError(CommandEnvelopeErrorCode.INVALID_ARGS, "args must be an object")
    if not set(raw.keys()).issubset(_VERB_ARG_KEYS[verb.value]):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, "args contains unexpected keys for verb"
        )

    if verb in (CommandVerb.CLICK, CommandVerb.DOUBLE_CLICK, CommandVerb.RIGHT_CLICK):
        desktop = _is_desktop_frame(raw)
        _check_paired_coords(raw, desktop=desktop)
        _check_enum(raw, "button", _BUTTONS)
        for key in ("name", "role", "label"):
            _check_optional_string(raw, key)
        _check_optional_string(raw, "ref", non_empty=True, max_bytes=128)
        _check_bounded_int(raw, "count", minimum=1, maximum=3)
        if "modifiers" in raw:
            _check_string_list(
                raw["modifiers"], "modifiers", min_items=0, max_items=8, max_item_bytes=32
            )
        _check_optional_bool(raw, "from_zoom")
        return dict(raw)

    if verb == CommandVerb.TYPE_TEXT:
        if "text" not in raw or not isinstance(raw["text"], str):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "type_text requires a string text argument"
            )
        desktop = _is_desktop_frame(raw)
        _check_paired_coords(raw, desktop=desktop)
        _check_optional_string(raw, "ref", non_empty=True, max_bytes=128)
        _check_optional_bool(raw, "submit")
        _check_optional_bool(raw, "press_enter")
        return dict(raw)

    if verb == CommandVerb.SET_VALUE:
        if "value" not in raw:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "set_value requires a value argument"
            )
        value = raw["value"]
        if not (
            value is None
            or type(value) is bool
            or _is_strict_number(value)
            or isinstance(value, str)
        ):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "set_value value must be a scalar"
            )
        _is_desktop_frame(raw)
        for key in ("name", "role", "label"):
            _check_optional_string(raw, key)
        return dict(raw)

    if verb == CommandVerb.PRESS_KEY:
        press_key = raw.get("key")
        if not isinstance(press_key, str) or not press_key or len(press_key.encode("utf-8")) > 64:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "press_key requires a non-empty key string"
            )
        if "modifiers" in raw:
            _check_string_list(
                raw["modifiers"], "modifiers", min_items=0, max_items=8, max_item_bytes=32
            )
        _check_paired_coords(raw, desktop=_is_desktop_frame(raw))
        return dict(raw)

    if verb == CommandVerb.HOTKEY:
        if "keys" not in raw:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "hotkey requires a keys array"
            )
        _check_string_list(raw["keys"], "keys", min_items=1, max_items=8, max_item_bytes=32)
        _check_paired_coords(raw, desktop=_is_desktop_frame(raw))
        return dict(raw)

    if verb == CommandVerb.SCROLL:
        desktop = _is_desktop_frame(raw)
        _check_paired_coords(raw, desktop=desktop)
        for key in ("dx", "dy"):
            if key in raw:
                _check_coordinate(raw[key], key, desktop=True)
        _check_enum(raw, "direction", _DIRECTIONS)
        _check_enum(raw, "by", _SCROLL_UNITS)
        if "amount" in raw:
            val = raw["amount"]
            if not _is_strict_number(val):
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS, "amount must be a number"
                )
            num = float(val)
            if not math.isfinite(num):
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.NON_FINITE_NUMBER, "amount must be finite"
                )
            if abs(num) > 100.0:
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.COORDINATE_OUT_OF_RANGE,
                    "scroll amount is outside the valid range",
                )
        _check_optional_bool(raw, "from_zoom")
        return dict(raw)

    if verb == CommandVerb.DRAG:
        desktop = _is_desktop_frame(raw)
        for key in ("from_x", "from_y", "to_x", "to_y"):
            if key not in raw:
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS, f"drag requires {key}"
                )
            _check_coordinate(raw[key], key, desktop=desktop)
        _check_optional_bool(raw, "from_zoom")
        return dict(raw)

    if verb == CommandVerb.DRAW:
        _is_desktop_frame(raw)
        strokes = raw.get("strokes")
        if not isinstance(strokes, list) or len(strokes) == 0:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "draw requires a non-empty strokes array"
            )
        if len(strokes) > MAX_DRAW_STROKES:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.BATCH_TOO_LARGE,
                f"draw allows at most {MAX_DRAW_STROKES} strokes",
            )
        if any(not isinstance(stroke, dict) for stroke in strokes):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "draw strokes must be objects"
            )
        if "canvas" in raw:
            canvas = raw["canvas"]
            if not isinstance(canvas, dict):
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS, "canvas must be an object"
                )
            w_key = "w" if "w" in canvas else "width"
            h_key = "h" if "h" in canvas else "height"
            if not {"x", "y", w_key, h_key}.issubset(canvas.keys()) or not set(
                canvas.keys()
            ).issubset({"x", "y", "w", "h", "width", "height"}):
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS, "canvas requires x, y, w/width, h/height"
                )
            _check_coordinate(canvas["x"], "canvas.x")
            _check_coordinate(canvas["y"], "canvas.y")
            _check_coordinate(canvas[w_key], f"canvas.{w_key}", allow_zero=False)
            _check_coordinate(canvas[h_key], f"canvas.{h_key}", allow_zero=False)
        if "image_size" in raw:
            size = raw["image_size"]
            if not isinstance(size, list) or len(size) != 2:
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS, "image_size must be [width, height]"
                )
            _check_coordinate(size[0], "image_size[0]", allow_zero=False)
            _check_coordinate(size[1], "image_size[1]", allow_zero=False)
        _check_optional_string(raw, "speed", max_bytes=32)
        return dict(raw)

    if verb == CommandVerb.INVOKE_MENU:
        if "path" not in raw:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "invoke_menu requires path"
            )
        _check_string_list(raw["path"], "path", min_items=1, max_items=10, max_item_bytes=256)
        return dict(raw)

    if verb == CommandVerb.LAUNCH_APP:
        if not any(k in raw for k in ("name", "bundle_id", "url", "urls")):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS,
                "launch_app requires name, bundle_id, url or urls",
            )
        _check_optional_string(raw, "name")
        if "bundle_id" in raw and not _is_opaque_id(raw["bundle_id"]):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "bundle_id must be an opaque identifier"
            )
        _check_optional_string(raw, "url")
        if "urls" in raw:
            _check_string_list(
                raw["urls"], "urls", min_items=1, max_items=16, max_item_bytes=MAX_STRING_BYTES
            )
        return dict(raw)

    if verb == CommandVerb.BRING_TO_FRONT:
        return dict(raw)

    if verb == CommandVerb.OBSERVE:
        for key in ("query", "since", "screenshot_out_file", "app"):
            _check_optional_string(raw, key)
        for key in (
            "include_screenshot",
            "include_accessibility_tree",
            "display_only",
            "fresh",
            "full_output",
            "verbose",
            "on_screen_only",
        ):
            _check_optional_bool(raw, key)
        _check_bounded_int(raw, "max_image_dimension", minimum=0, maximum=int(MAX_COORDINATE))
        for key in ("max_depth", "max_dimension", "max_elements"):
            _check_bounded_int(raw, key, minimum=1, maximum=int(MAX_COORDINATE))
        _check_optional_string(raw, "tree_format", max_bytes=64)
        _check_enum(raw, "capture_mode", _CAPTURE_MODES)
        zoom_keys = ("x1", "y1", "x2", "y2")
        present_zoom = [k for k in zoom_keys if k in raw]
        if present_zoom:
            if len(present_zoom) != 4:
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS,
                    "zoom rectangle requires x1, y1, x2 and y2 together",
                )
            for key in zoom_keys:
                _check_coordinate(raw[key], key)
        if "source_tool" in raw and not _is_opaque_id(raw["source_tool"]):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "source_tool must be an opaque identifier"
            )
        return dict(raw)

    if verb == CommandVerb.NAVIGATE:
        url = raw.get("url")
        if not isinstance(url, str) or not url or len(url.encode("utf-8")) > MAX_STRING_BYTES:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "navigate requires a non-empty url"
            )
        return dict(raw)

    if verb == CommandVerb.BATCH:
        if not allow_batch:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "nested batch commands are not allowed"
            )
        steps = raw.get("steps")
        if not isinstance(steps, list) or len(steps) == 0:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "batch requires a non-empty steps array"
            )
        if len(steps) > MAX_BATCH_STEPS:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.BATCH_TOO_LARGE,
                f"batch allows at most {MAX_BATCH_STEPS} steps",
            )
        if "observe" in raw and not isinstance(raw["observe"], dict):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, "observe must be an object"
            )
        for step in steps:
            if not isinstance(step, dict) or set(step.keys()) != _STEP_KEYS:
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS,
                    "batch step must have verb, target and args",
                )
            step_verb = _parse_verb(step["verb"])
            _parse_target(step["target"])
            _validate_args(step_verb, step["args"], allow_batch=False)
        return dict(raw)

    raise CommandEnvelopeError(
        CommandEnvelopeErrorCode.UNKNOWN_VERB, "unknown command verb"
    )  # pragma: no cover


def _map_strict_json_error(exc: ContractError) -> CommandEnvelopeError:
    if isinstance(exc, DuplicateKeyError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.DUPLICATE_KEY, "duplicate JSON object key"
        )
    if isinstance(exc, PayloadTooLargeError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.PAYLOAD_TOO_LARGE,
            f"payload exceeds {MAX_REQUEST_BYTES} UTF-8 bytes",
        )
    if isinstance(exc, DepthExceededError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.DEPTH_EXCEEDED, f"JSON nesting exceeds {MAX_DEPTH}"
        )
    if isinstance(exc, StringTooLongError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.STRING_TOO_LONG,
            f"string exceeds {MAX_STRING_BYTES} UTF-8 bytes",
        )
    if isinstance(exc, NullByteError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.NULL_BYTE, "payload must not contain NUL"
        )
    if isinstance(exc, NonFiniteNumberError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.NON_FINITE_NUMBER, "non-finite JSON number is not allowed"
        )
    if isinstance(exc, UnknownVersionError):
        return CommandEnvelopeError(
            CommandEnvelopeErrorCode.UNKNOWN_VERSION, "version must be integer 1"
        )
    if isinstance(exc, InvalidJsonError):
        return CommandEnvelopeError(CommandEnvelopeErrorCode.INVALID_JSON, "invalid JSON payload")
    return CommandEnvelopeError(CommandEnvelopeErrorCode.INVALID_JSON, "invalid JSON payload")


def parse_command_envelope(payload: str | bytes | bytearray) -> CommandEnvelope:
    """Parse strict UTF-8 JSON into a validated CU-07 :class:`CommandEnvelope`."""
    try:
        data = strict_json_loads(payload)
    except ContractError as exc:
        raise _map_strict_json_error(exc) from exc

    if not isinstance(data, dict):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_JSON, "top-level JSON value must be an object"
        )

    if "v" in data:
        version = data["v"]
        if type(version) is not int or version != PROTOCOL_VERSION:
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.UNKNOWN_VERSION, "version must be integer 1"
            )

    if set(data.keys()) != _ENVELOPE_KEYS:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "envelope has missing or unexpected fields"
        )

    request = data["request"]
    if not _is_ref_id(request):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "request must be an opaque reference"
        )
    branch = data["branch"]
    if not _is_opaque_id(branch):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "branch must be an opaque identifier"
        )
    generation = _require_non_neg_int(data, "generation")
    revision = _require_non_neg_int(data, "revision")
    deadline_ms = data["deadline_ms"]
    if type(deadline_ms) is not int or deadline_ms < 1 or deadline_ms > MAX_DEADLINE_MS:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD,
            f"deadline_ms must be an integer between 1 and {MAX_DEADLINE_MS}",
        )
    idempotency_key = data["idempotency_key"]
    if not _is_ref_id(idempotency_key):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_FIELD, "idempotency_key must be an opaque reference"
        )

    verb = _parse_verb(data["verb"])
    target = _parse_target(data["target"])
    expected_change = _parse_expected_change(data["expected_change"])
    args = _validate_args(verb, data["args"], allow_batch=True)

    return CommandEnvelope(
        v=PROTOCOL_VERSION,
        request=request,
        branch=branch,
        generation=generation,
        target=target,
        revision=revision,
        verb=verb,
        args=args,
        expected_change=expected_change,
        deadline_ms=deadline_ms,
        idempotency_key=idempotency_key,
    )


def _append_canonical_value(out: bytearray, value: Any) -> None:
    """Cross-language canonical encoding shared with ``Approval.swift`` and ``FastPathAuth.swift``.

    Format:
    - null -> ``b"N"``
    - bool -> ``b"T"`` / ``b"F"``
    - int -> ``b"I"`` + ASCII decimal
    - float -> finite integral in [-2^53, 2^53] (including -0.0) normalized to
      ``b"I"`` + ASCII int; otherwise ``b"D"`` + big-endian IEEE-754 double
    - str -> ``b"S"`` + uint32-be UTF-8 byte length + UTF-8 bytes
    - mapping -> ``b"M"`` + uint32-be entry count + entries sorted by UTF-8 key
    - list/tuple -> ``b"L"`` + uint32-be element count + encoded elements
    """
    if value is None:
        out.extend(b"N")
    elif type(value) is bool:
        out.extend(b"T" if value else b"F")
    elif type(value) is int:
        out.extend(b"I" + str(value).encode("ascii"))
    elif type(value) is float:
        if not math.isfinite(value):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.NON_FINITE_NUMBER,
                "canonical float must be finite",
            )
        if value.is_integer() and -9_007_199_254_740_992.0 <= value <= 9_007_199_254_740_992.0:
            out.extend(b"I" + str(int(value)).encode("ascii"))
        else:
            out.extend(b"D" + struct.pack(">d", value))
    elif isinstance(value, str):
        raw = value.encode("utf-8", "strict")
        out.extend(b"S" + len(raw).to_bytes(4, "big") + raw)
    elif isinstance(value, Mapping):
        items: list[tuple[bytes, str, Any]] = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_FIELD,
                    "canonical mapping keys must be strings",
                )
            items.append((key.encode("utf-8", "strict"), key, item))
        items.sort(key=lambda pair: pair[0])
        out.extend(b"M" + len(items).to_bytes(4, "big"))
        for _, key, item in items:
            _append_canonical_value(out, key)
            _append_canonical_value(out, item)
    elif isinstance(value, (list, tuple)):
        out.extend(b"L" + len(value).to_bytes(4, "big"))
        for item in value:
            _append_canonical_value(out, item)
    else:
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS,
            "value cannot be canonically encoded",
        )


def canonical_value_bytes(value: Any) -> bytes:
    """Encode a validated JSON value using the shared Swift/Python canonical format."""
    out = bytearray()
    _append_canonical_value(out, value)
    return bytes(out)


def command_envelope_canonical_bytes(envelope: CommandEnvelope) -> bytes:
    """Return canonical bytes covering every field of a validated ``CommandEnvelope``."""
    return canonical_value_bytes(envelope.to_canonical_dict())


def command_envelope_digest(envelope: CommandEnvelope) -> str:
    """Return lowercase SHA-256 hex digest of a validated ``CommandEnvelope``."""
    return hashlib.sha256(command_envelope_canonical_bytes(envelope)).hexdigest()


def canonical_args_digest(args: Mapping[str, Any]) -> str:
    """Return lowercase SHA-256 hex digest of canonicalized command arguments."""
    return hashlib.sha256(canonical_value_bytes(dict(args))).hexdigest()


def _step_idempotency_key(parent_key: str, index: int) -> str:
    if len(parent_key) <= 120:
        return f"{parent_key}:step:{index}"
    digest = hashlib.sha256(parent_key.encode("utf-8")).hexdigest()[:32]
    return f"s{index}:{digest}"


def expand_batch_steps(envelope: CommandEnvelope) -> list[CommandEnvelope]:
    """Expand a ``batch`` envelope into one validated synthetic envelope per step.

    Raises ``CommandEnvelopeError`` if any step is invalid rather than skipping it,
    so indices stay aligned and no step escapes classification.
    Each step receives its own deterministic ``idempotency_key`` and inherits
    ``envelope.target`` only when the step target kind is ``none``.
    """
    if envelope.verb != CommandVerb.BATCH:
        return []
    raw_steps = envelope.args.get("steps")
    if not isinstance(raw_steps, list):
        raise CommandEnvelopeError(
            CommandEnvelopeErrorCode.INVALID_ARGS, "batch steps must be an array"
        )
    out: list[CommandEnvelope] = []
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            raise CommandEnvelopeError(
                CommandEnvelopeErrorCode.INVALID_ARGS, f"batch step {index} must be an object"
            )
        for field in ("verb", "target", "args"):
            if field not in raw_step:
                raise CommandEnvelopeError(
                    CommandEnvelopeErrorCode.INVALID_ARGS,
                    f"batch step {index} missing required field {field!r}",
                )
        step_verb = _parse_verb(raw_step["verb"])
        step_target = _parse_target(raw_step["target"])
        effective_target = (
            envelope.target if step_target.kind == CommandTargetKind.NONE else step_target
        )
        step_args = _validate_args(step_verb, raw_step["args"], allow_batch=False)
        out.append(
            CommandEnvelope(
                v=envelope.v,
                request=envelope.request,
                branch=envelope.branch,
                generation=envelope.generation,
                target=effective_target,
                revision=envelope.revision,
                verb=step_verb,
                args=step_args,
                expected_change=None,
                deadline_ms=envelope.deadline_ms,
                idempotency_key=_step_idempotency_key(envelope.idempotency_key, index),
            )
        )
    return out
