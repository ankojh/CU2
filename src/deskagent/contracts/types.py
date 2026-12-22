"""Canonical wire types, strict JSON parsing and validation limits.

Every wire object is a closed Pydantic model (``extra="forbid"``, strict
types). The shared envelope validator rejects NUL characters, strings over
4096 UTF-8 bytes, non-finite numbers, nesting deeper than 12 containers and
serialized payloads over 64 KiB. :func:`strict_json_loads` additionally
rejects duplicate object members and non-finite JSON constants before
Pydantic sees the data.

No module in this package imports display, provider or credential code.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal, NoReturn, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .errors import (
    ContractError,
    ContractValidationError,
    DepthExceededError,
    DeskAgentError,
    DuplicateKeyError,
    InvalidJsonError,
    NonFiniteNumberError,
    NullByteError,
    PayloadTooLargeError,
    StringTooLongError,
    UnknownVersionError,
)

__all__ = [
    "MAX_ARGS",
    "MAX_DEPTH",
    "MAX_REQUEST_BYTES",
    "MAX_STEPS",
    "MAX_STRING_BYTES",
    "PROTOCOL_VERSION",
    "Check",
    "CheckOp",
    "Frame",
    "JsonScalar",
    "Lane",
    "Node",
    "Observation",
    "OpaqueId",
    "RegisteredId",
    "ResourceRef",
    "Scope",
    "SecretRef",
    "Slot",
    "SlotKind",
    "SlotOrigin",
    "Task",
    "Uuid4Str",
    "Verdict",
    "VerdictState",
    "WireModel",
    "format_rfc3339_utc",
    "is_opaque_id",
    "is_resource_ref",
    "is_secret_ref",
    "new_uuid4",
    "parse_check",
    "parse_frame",
    "parse_observation",
    "parse_rfc3339_utc",
    "parse_scope",
    "parse_slot",
    "parse_task",
    "parse_verdict",
    "parse_wire",
    "strict_json_loads",
    "task_allows_writes",
    "validate_json_value",
    "validate_rfc3339_utc",
]

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 64 * 1024
MAX_DEPTH = 12
MAX_STRING_BYTES = 4096
MAX_STEPS = 3
MAX_ARGS = 12

UUID4_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
OPAQUE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
RESOURCE_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
SECRET_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
WINDOW_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
RFC3339_UTC_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$"

JsonScalar = str | int | float | bool | None


def _no_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer")
    return value


def _reject_dotdot(value: str) -> str:
    if ".." in value:
        raise ValueError("identifier must not contain '..'")
    return value


def _check_resource_ref(value: str) -> str:
    if ".." in value or "://" in value:
        raise ValueError("resource reference must be an opaque local reference")
    return value


def _check_window_id(value: str) -> str:
    if ".." in value or "://" in value:
        raise ValueError("window identity must be an opaque reference")
    return value


def _check_secret_ref(value: str) -> str:
    if ".." in value or "://" in value:
        raise ValueError("secret_ref must be an opaque reference, never a secret value")
    return value


def _check_uuid4(value: str) -> str:
    parsed = uuid.UUID(value)
    if parsed.version != 4 or parsed.variant != uuid.RFC_4122:
        raise ValueError("identifier must be a UUIDv4")
    return value


def is_opaque_id(value: str) -> bool:
    """Return True when *value* is an opaque non-path identifier."""
    return (
        isinstance(value, str)
        and re.fullmatch(OPAQUE_ID_PATTERN, value) is not None
        and ".." not in value
    )


def is_resource_ref(value: str) -> bool:
    """Return True when *value* is an opaque local resource reference."""
    return (
        isinstance(value, str)
        and re.fullmatch(RESOURCE_REF_PATTERN, value) is not None
        and ".." not in value
        and "://" not in value
    )


def is_secret_ref(value: str) -> bool:
    """Return True when *value* is an opaque secret reference, not a secret."""
    return (
        isinstance(value, str)
        and re.fullmatch(SECRET_REF_PATTERN, value) is not None
        and ".." not in value
        and "://" not in value
    )


OpaqueId = Annotated[str, Field(pattern=OPAQUE_ID_PATTERN), AfterValidator(_reject_dotdot)]
RegisteredId = Annotated[str, Field(pattern=OPAQUE_ID_PATTERN), AfterValidator(_reject_dotdot)]
ResourceRef = Annotated[
    str, Field(pattern=RESOURCE_REF_PATTERN), AfterValidator(_check_resource_ref)
]
SecretRef = Annotated[str, Field(pattern=SECRET_REF_PATTERN), AfterValidator(_check_secret_ref)]
WindowId = Annotated[str, Field(pattern=WINDOW_ID_PATTERN), AfterValidator(_check_window_id)]
Uuid4Str = Annotated[str, Field(pattern=UUID4_PATTERN), AfterValidator(_check_uuid4)]
StrictInt = Annotated[int, BeforeValidator(_no_bool)]
NonNegInt = Annotated[int, Field(ge=0), BeforeValidator(_no_bool)]
PosInt = Annotated[int, Field(ge=1), BeforeValidator(_no_bool)]
PositiveFloat = Annotated[
    float,
    Field(gt=0, allow_inf_nan=False),
    BeforeValidator(
        lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
    ),
]
Rfc3339UtcStr = Annotated[
    str,
    Field(pattern=RFC3339_UTC_PATTERN),
]


def new_uuid4() -> str:
    """Return a new canonical lowercase UUIDv4 string."""
    return str(uuid.uuid4())


def parse_rfc3339_utc(value: str) -> datetime:
    """Parse an RFC3339 UTC timestamp (``Z`` suffix required)."""
    if not isinstance(value, str) or re.fullmatch(RFC3339_UTC_PATTERN, value) is None:
        raise ValueError("timestamp must be RFC3339 UTC with a trailing Z")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def format_rfc3339_utc(value: datetime) -> str:
    """Format a timezone-aware UTC datetime as an RFC3339 UTC timestamp."""
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be timezone-aware UTC")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def validate_rfc3339_utc(value: str) -> str:
    """Validate and return an RFC3339 UTC timestamp string."""
    parse_rfc3339_utc(value)
    return value


def validate_string(value: str, *, label: str = "string") -> None:
    """Enforce the per-string NUL and UTF-8 byte limits."""
    if "\x00" in value:
        raise NullByteError(f"{label} must not contain NUL")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ContractError(f"{label} is not valid Unicode") from exc
    if len(encoded) > MAX_STRING_BYTES:
        raise StringTooLongError(f"{label} exceeds {MAX_STRING_BYTES} UTF-8 bytes")


def validate_json_value(value: Any, *, path: str = "$", depth: int = 0) -> None:
    """Validate strict JSON-compatible data with the contract limits."""
    if isinstance(value, dict):
        next_depth = depth + 1
        if next_depth > MAX_DEPTH:
            raise DepthExceededError(f"{path}: JSON nesting exceeds {MAX_DEPTH}")
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError(f"{path}: object keys must be strings")
            validate_string(key, label=f"{path} key")
            validate_json_value(item, path=f"{path}.{key}", depth=next_depth)
        return
    if isinstance(value, list):
        next_depth = depth + 1
        if next_depth > MAX_DEPTH:
            raise DepthExceededError(f"{path}: JSON nesting exceeds {MAX_DEPTH}")
        for index, item in enumerate(value):
            validate_json_value(item, path=f"{path}[{index}]", depth=next_depth)
        return
    if isinstance(value, str):
        validate_string(value, label=path)
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise NonFiniteNumberError(f"{path}: non-finite numbers are not allowed")
        return
    raise ContractError(f"{path}: unsupported JSON value type {type(value).__name__}")


def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(token: str) -> NoReturn:
    raise NonFiniteNumberError(f"non-finite JSON constant {token!r} is not allowed")


def strict_json_loads(payload: str | bytes | bytearray) -> Any:
    """Parse JSON while rejecting duplicates, non-finite numbers and contract overruns."""
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
        if len(raw) > MAX_REQUEST_BYTES:
            raise PayloadTooLargeError(f"payload exceeds {MAX_REQUEST_BYTES} UTF-8 bytes")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidJsonError("payload is not valid UTF-8") from exc
    elif isinstance(payload, str):
        try:
            raw = payload.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise InvalidJsonError("payload is not valid Unicode") from exc
        if len(raw) > MAX_REQUEST_BYTES:
            raise PayloadTooLargeError(f"payload exceeds {MAX_REQUEST_BYTES} UTF-8 bytes")
        text = payload
    else:
        raise ContractError("payload must be str or bytes")

    if "\x00" in text:
        raise NullByteError("payload must not contain NUL")

    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs_hook,
            parse_constant=_reject_constant,
        )
    except DeskAgentError:
        raise
    except RecursionError as exc:
        raise DepthExceededError(f"JSON nesting exceeds {MAX_DEPTH}") from exc
    except ValueError as exc:
        raise InvalidJsonError("payload is not valid JSON") from exc

    validate_json_value(value)
    return value


class WireModel(BaseModel):
    """Closed strict Pydantic model with the shared wire envelope checks."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        allow_inf_nan=False,
        validate_default=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_enum_strings(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        updates: dict[str, Any] = {}
        for name, field in cls.model_fields.items():
            if name not in data:
                continue
            annotation = field.annotation
            if not (isinstance(annotation, type) and issubclass(annotation, StrEnum)):
                continue
            value = data[name]
            if type(value) is str:
                try:
                    updates[name] = annotation(value)
                except ValueError as exc:
                    raise ValueError(f"{name}: invalid {annotation.__name__} value") from exc
        if not updates:
            return data
        merged = dict(data)
        merged.update(updates)
        return merged

    @classmethod
    def model_validate_json(
        cls,
        json_data: str | bytes | bytearray,
        **kwargs: Any,
    ) -> Self:
        """Validate strict JSON through the duplicate/NUL/size/depth checks."""
        data = strict_json_loads(json_data)
        if isinstance(data, dict) and "v" in data:
            version = data["v"]
            if type(version) is not int or version != PROTOCOL_VERSION:
                raise UnknownVersionError("unsupported contract version; expected integer 1")
        return cls.model_validate(data, **kwargs)

    @model_validator(mode="after")
    def _validate_envelope(self) -> Self:
        try:
            dumped = self.model_dump(mode="json")
            validate_json_value(dumped)
            encoded = json.dumps(
                dumped,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > MAX_REQUEST_BYTES:
                raise PayloadTooLargeError(
                    f"serialized object exceeds {MAX_REQUEST_BYTES} UTF-8 bytes"
                )
        except DeskAgentError as exc:
            raise ValueError(str(exc)) from exc
        return self


def _safe_validation_summary(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ())) or "$"
        message = str(error.get("msg", "invalid value"))
        parts.append(f"{location}: {message}")
    return "; ".join(parts) if parts else "validation failed"


def parse_wire[ModelT: WireModel](
    model_type: type[ModelT],
    payload: str | bytes | bytearray,
    *,
    error_cls: type[ContractError] = ContractValidationError,
) -> ModelT:
    """Parse strict JSON bytes/text into *model_type* with contract errors."""
    data = strict_json_loads(payload)
    if not isinstance(data, dict):
        raise InvalidJsonError("top-level JSON value must be an object")
    if "v" in data:
        version = data["v"]
        if type(version) is not int or version != PROTOCOL_VERSION:
            raise UnknownVersionError("unsupported contract version; expected integer 1")
    try:
        return model_type.model_validate(data)
    except ValidationError as exc:
        raise error_cls(_safe_validation_summary(exc)) from exc


class SlotKind(StrEnum):
    TEXT = "text"
    INT = "int"
    BOOL = "bool"
    RESOURCE = "resource"
    SECRET_REF = "secret_ref"


class SlotOrigin(StrEnum):
    USER = "user"
    TRUSTED_READ = "trusted_read"
    UNTRUSTED = "untrusted"


class Slot(WireModel):
    """Typed task input. Secret slots persist references only, never raw secrets."""

    kind: SlotKind
    value: JsonScalar
    origin: SlotOrigin

    @model_validator(mode="after")
    def _check_kind_value(self) -> Self:
        value = self.value
        if self.kind == SlotKind.TEXT:
            if type(value) is not str:
                raise ValueError("text slot value must be a string")
        elif self.kind == SlotKind.INT:
            if type(value) is not int:
                raise ValueError("int slot value must be an integer")
        elif self.kind == SlotKind.BOOL:
            if type(value) is not bool:
                raise ValueError("bool slot value must be a boolean")
        elif self.kind == SlotKind.RESOURCE:
            if type(value) is not str or not is_resource_ref(value):
                raise ValueError("resource slot value must be an opaque resource reference")
        elif self.kind == SlotKind.SECRET_REF and (
            type(value) is not str or not is_secret_ref(value)
        ):
            raise ValueError("secret_ref slot value must be an opaque reference only")
        return self


class CheckOp(StrEnum):
    EQ = "eq"
    EXISTS = "exists"
    ABSENT = "absent"
    CONTAINS = "contains"


class Check(WireModel):
    """Trusted outcome check supplied by the profile or operator."""

    reader: RegisteredId
    subject: ResourceRef
    field: RegisteredId
    op: CheckOp
    expected_slot: OpaqueId | None

    @model_validator(mode="after")
    def _check_expected_slot(self) -> Self:
        if self.op in (CheckOp.EXISTS, CheckOp.ABSENT):
            if self.expected_slot is not None:
                raise ValueError(f"{self.op.value} check must have expected_slot null")
        elif self.expected_slot is None:
            raise ValueError(f"{self.op.value} check requires an expected_slot")
        return self


class Node(WireModel):
    """One semantic control reference issued for a single observation revision."""

    ref: OpaqueId
    role: OpaqueId
    label: str
    enabled: bool
    visible: bool
    bounds: list[StrictInt] | None
    actions: list[OpaqueId]

    @field_validator("bounds")
    @classmethod
    def _check_bounds(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        if len(value) != 4:
            raise ValueError("bounds must be [x, y, w, h] or null")
        if any(type(item) is not int for item in value):
            raise ValueError("bounds coordinates must be integers")
        if value[2] < 0 or value[3] < 0:
            raise ValueError("bounds width and height must be non-negative")
        return value

    @field_validator("actions")
    @classmethod
    def _check_actions(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("node actions must be unique")
        return value


class Frame(WireModel):
    """Frame metadata for an encoded image, crop, source and window transform."""

    v: Literal[1]
    id: OpaqueId
    encoded_width: PosInt
    encoded_height: PosInt
    crop_origin: list[NonNegInt]
    source_width: PosInt
    source_height: PosInt
    window_id: WindowId
    scale: PositiveFloat

    @field_validator("v", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        return _require_v1(value)

    @field_validator("crop_origin")
    @classmethod
    def _check_crop_origin(cls, value: list[int]) -> list[int]:
        if len(value) != 2:
            raise ValueError("crop_origin must be [x, y]")
        if any(type(item) is not int for item in value):
            raise ValueError("crop origin coordinates must be integers")
        return value


class Lane(StrEnum):
    BROWSER = "browser"
    TOOL = "tool"
    DESKTOP = "desktop"


class Observation(WireModel):
    """Point-in-time observed surface, semantic nodes and scalar facts."""

    v: Literal[1]
    id: OpaqueId
    run_id: Uuid4Str
    lane: Lane
    scope_id: Uuid4Str
    surface: OpaqueId
    revision: NonNegInt
    observed_ns: NonNegInt
    nodes: list[Node]
    facts: dict[str, JsonScalar]
    frame_id: OpaqueId | None

    @field_validator("v", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        return _require_v1(value)

    @model_validator(mode="after")
    def _check_nodes(self) -> Self:
        refs = [node.ref for node in self.nodes]
        if len(set(refs)) != len(refs):
            raise ValueError("node refs must be unique within an observation revision")
        return self


class Scope(WireModel):
    """Local authority scope binding account, destinations and policy revision."""

    v: Literal[1]
    id: Uuid4Str
    account: str
    roots: list[str]
    origins: list[str]
    windows: list[WindowId]
    policy_rev: NonNegInt

    @field_validator("v", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        return _require_v1(value)

    @field_validator("account")
    @classmethod
    def _check_account(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("account must not be empty")
        return value

    @field_validator("roots", "origins")
    @classmethod
    def _check_unique_strings(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("scope entries must be unique")
        return value

    @field_validator("windows")
    @classmethod
    def _check_unique_windows(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("window entries must be unique")
        return value


class Task(WireModel):
    """Authorized task envelope with typed slots, checks and operation allowlist."""

    v: Literal[1]
    id: Uuid4Str
    profile: RegisteredId
    goal: str
    scope_id: Uuid4Str
    slots: dict[OpaqueId, Slot] = Field(
        json_schema_extra={"additionalProperties": False},
    )
    checks: list[Check]
    allow: list[RegisteredId]
    deadline_ms: PosInt

    @field_validator("v", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        return _require_v1(value)

    @field_validator("allow")
    @classmethod
    def _check_allow(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allow entries must be unique")
        return value


class VerdictState(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"


class Verdict(WireModel):
    """Outcome reported by a trusted registered reader for one check."""

    state: VerdictState
    check_id: OpaqueId
    evidence_ref: ResourceRef | None
    observed_ns: NonNegInt


def _require_v1(value: Any) -> int:
    if type(value) is not int or value != PROTOCOL_VERSION:
        raise ValueError("version must be integer 1")
    return value


def task_allows_writes(task: Task) -> bool:
    """A task permits writes only when trusted checks define a verifiable goal."""
    return len(task.checks) > 0


def parse_task(payload: str | bytes | bytearray) -> Task:
    return parse_wire(Task, payload)


def parse_slot(payload: str | bytes | bytearray) -> Slot:
    return parse_wire(Slot, payload)


def parse_check(payload: str | bytes | bytearray) -> Check:
    return parse_wire(Check, payload)


def parse_observation(payload: str | bytes | bytearray) -> Observation:
    return parse_wire(Observation, payload)


def parse_frame(payload: str | bytes | bytearray) -> Frame:
    return parse_wire(Frame, payload)


def parse_verdict(payload: str | bytes | bytearray) -> Verdict:
    return parse_wire(Verdict, payload)


def parse_scope(payload: str | bytes | bytearray) -> Scope:
    return parse_wire(Scope, payload)
