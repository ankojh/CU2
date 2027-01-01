"""Pinned Cua Driver MCP adapter, reviewed desktop profile and driver.

The adapter spawns the pinned ``cua-driver mcp`` executable over private stdio
with a minimal display/session environment (never API keys), initializes one
MCP session, compares ``tools/list`` against the checked-in schema manifest and
exposes only typed wrappers for the seven allowlisted tools.  Models never see
raw MCP calls.  :class:`CuaDriver` implements the ticket-01 Driver protocol
with ticket-03 policy surfaces, one-shot permits, stop checks, window/frame
guards, scoped handles, masked overview frames and independent read-back.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import jsonschema  # type: ignore[import-untyped]
from jsonschema import Draft202012Validator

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
)
from ...contracts.ports import Clock, Permit, RegisteredSpec
from ...contracts.types import (
    Check,
    CheckOp,
    Frame,
    JsonScalar,
    Lane,
    Node,
    Observation,
    Scope,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    task_allows_writes,
)
from ...resources import PROFILE_DESKTOP_RESOURCE, resource_path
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
from .frames import (
    FrameBoundsError,
    FrameError,
    FrameTransform,
    MaskedOverview,
    RawImage,
    SourceCrop,
    WindowMetrics,
    decode_png,
    prepare_overview,
    validate_transform,
)
from .handles import (
    MAX_HANDLES,
    ElementHandle,
    HandleStore,
    Snapshot,
    is_sensitive_control,
    normalize_role,
)
from .platform import (
    DisplayLayout,
    PlatformBlockedError,
    PlatformCapabilities,
    PlatformMismatchError,
    PlatformProbe,
    PlatformUnavailable,
    Rect,
    WindowInfo,
    create_platform_probe,
    window_ref,
)
from .watcher import InputWatcher

__all__ = [
    "DEFAULT_DESKTOP_PROFILE",
    "PINNED_CUA_DRIVER_VERSION",
    "CuaClient",
    "CuaDriver",
    "CuaImage",
    "CuaIntegrityError",
    "CuaMacOSPin",
    "CuaManifest",
    "CuaProtocolError",
    "CuaRpcError",
    "CuaSchemaMismatch",
    "CuaSessionLost",
    "CuaTimeoutError",
    "CuaToolResult",
    "DesktopActionError",
    "DesktopAmbiguousError",
    "DesktopBlockedError",
    "DesktopConfigurationError",
    "DesktopDriver",
    "DesktopError",
    "DesktopManifest",
    "DesktopMismatchError",
    "DesktopOperation",
    "DesktopProfile",
    "DesktopReadContext",
    "DesktopReader",
    "DesktopReaderSpec",
    "DesktopRegistry",
    "DesktopStaleError",
    "DesktopTarget",
    "DesktopTimeout",
    "DesktopUnavailable",
    "PixelRegion",
    "ToolSchemaPin",
    "canonical_digest",
    "cua_error_code",
    "default_desktop_profile_path",
    "load_desktop_profile",
    "normalize_tool_schema",
]

DEFAULT_DESKTOP_PROFILE = PROFILE_DESKTOP_RESOURCE
PINNED_CUA_DRIVER_VERSION = "0.55.0"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MAX_MCP_LINE_BYTES = 16 * 1024 * 1024


class DesktopError(DeskAgentError):
    """Base error for the desktop adapter."""

    code = ErrorCode.UNAVAILABLE


class DesktopConfigurationError(DesktopError):
    """The desktop profile, manifest or configuration is invalid."""

    code = ErrorCode.INVALID


class DesktopUnavailable(DesktopError):
    """Live platform, accessibility, input monitor or CUA capability is unavailable."""

    code = ErrorCode.UNAVAILABLE


class DesktopBlockedError(DesktopError):
    """A live guard blocked the operation (lock, modal, sensitive control, ...)."""

    code = ErrorCode.BLOCKED


class DesktopActionError(DesktopError):
    """An action is not authorized or not valid for the trusted target."""

    code = ErrorCode.REFUSAL


class DesktopTimeout(DesktopError):
    """A bounded desktop operation exceeded its deadline."""

    code = ErrorCode.TIMEOUT


class DesktopAmbiguousError(DesktopError):
    """A window/target match was ambiguous and no unique identity was proven."""

    code = ErrorCode.AMBIGUOUS


class DesktopStaleError(DesktopError):
    """A handle or snapshot is not current."""

    code = ErrorCode.STALE


class DesktopMismatchError(DesktopError):
    """Foreground/window/display/session identity changed since planning."""

    code = ErrorCode.MISMATCH


class CuaIntegrityError(DesktopUnavailable):
    """The pinned CUA executable/release identity or manifest did not verify."""


class CuaSessionLost(DesktopUnavailable):
    """The CUA MCP stdio session exited, closed or became unusable."""


class CuaProtocolError(DesktopError):
    """The CUA server violated the strict stdio JSON-RPC boundary."""


class CuaSchemaMismatch(DesktopError):
    """tools/list did not match the checked-in pinned tool schemas."""

    code = ErrorCode.MISMATCH


class CuaTimeoutError(DesktopTimeout):
    """A bounded CUA tool call did not return before its deadline."""


class CuaRpcError(CuaProtocolError):
    """The CUA server returned a JSON-RPC error object."""


def canonical_digest(value: Any) -> str:
    """Deterministic SHA-256 of canonical compact JSON."""
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_tool_schema(schema: Any, *, path: str = "inputSchema") -> Any:
    """Strip human descriptions and sort schema keys for exact comparison."""
    if isinstance(schema, dict):
        result: dict[str, Any] = {}
        for key in sorted(schema):
            if key == "description":
                continue
            result[str(key)] = normalize_tool_schema(schema[key], path=f"{path}.{key}")
        return result
    if isinstance(schema, list):
        return [normalize_tool_schema(item, path=f"{path}[]") for item in schema]
    if isinstance(schema, (str, int, bool)) or schema is None:
        return schema
    raise DesktopConfigurationError(f"{path}: unsupported schema value")


def _require_str(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DesktopConfigurationError(f"{label} must be a non-empty string")
    return value.strip()


def _require_bool(value: Any, *, label: str) -> bool:
    if type(value) is not bool:
        raise DesktopConfigurationError(f"{label} must be a boolean")
    return value


def _require_int(value: Any, *, label: str, minimum: int | None = None) -> int:
    if type(value) is not int:
        raise DesktopConfigurationError(f"{label} must be an integer")
    if minimum is not None and value < minimum:
        raise DesktopConfigurationError(f"{label} must be at least {minimum}")
    return value


def _parse_effect(value: Any, *, label: str, allow_none: bool = False) -> Effect | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str):
        raise DesktopConfigurationError(f"{label} must be an effect string")
    try:
        return Effect(value)
    except ValueError as exc:
        raise DesktopConfigurationError(f"{label} has an unknown effect") from exc


def _parse_str_list(value: Any, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise DesktopConfigurationError(f"{label} must be a list of strings")
    if len(set(value)) != len(value):
        raise DesktopConfigurationError(f"{label} must not contain duplicates")
    return tuple(str(item) for item in value)


# ---------------------------------------------------------------------------
# Checked-in manifest / profile types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSchemaPin:
    """Pinned normalized input schema and parameter names for one CUA tool."""

    name: str
    input_schema: Mapping[str, Any]
    schema_sha256: str
    parameters: tuple[str, ...]
    required: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_schema": dict(self.input_schema),
            "schema_sha256": self.schema_sha256,
            "parameters": list(self.parameters),
            "required": list(self.required),
        }


@dataclass(frozen=True)
class CuaMacOSPin:
    """Pinned official Apple-silicon Cua Driver release, app and CLI identities."""

    min_os_major: int
    arch: str
    app_path: str
    app_bundle_id: str
    app_name: str
    app_version: str
    app_executable: str
    signing_identifier: str
    team_id: str
    release_tag: str
    asset: str
    asset_sha256: str
    asset_size: int
    app_executable_sha256: str
    app_executable_size: int
    standalone_cli_name: str
    standalone_cli_sha256: str
    standalone_cli_size: int
    mcp_argv: tuple[str, ...]
    protocol_version: str
    permissions: Mapping[str, str]
    allowed_tools: tuple[str, ...]
    required_tools: tuple[str, ...]
    optional_tools: tuple[str, ...]
    tool_schemas: Mapping[str, ToolSchemaPin]
    tools_digest: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_os_major": self.min_os_major,
            "arch": self.arch,
            "app_path": self.app_path,
            "app_bundle_id": self.app_bundle_id,
            "app_name": self.app_name,
            "app_version": self.app_version,
            "app_executable": self.app_executable,
            "signing_identifier": self.signing_identifier,
            "team_id": self.team_id,
            "release_tag": self.release_tag,
            "asset": self.asset,
            "asset_sha256": self.asset_sha256,
            "asset_size": self.asset_size,
            "app_executable_sha256": self.app_executable_sha256,
            "app_executable_size": self.app_executable_size,
            "standalone_cli_name": self.standalone_cli_name,
            "standalone_cli_sha256": self.standalone_cli_sha256,
            "standalone_cli_size": self.standalone_cli_size,
            "mcp_argv": list(self.mcp_argv),
            "protocol_version": self.protocol_version,
            "permissions": dict(self.permissions),
            "allowed_tools": list(self.allowed_tools),
            "required_tools": list(self.required_tools),
            "optional_tools": list(self.optional_tools),
            "tool_schemas": {
                name: pin.as_dict() for name, pin in sorted(self.tool_schemas.items())
            },
            "tools_digest": self.tools_digest,
        }


@dataclass(frozen=True)
class CuaManifest:
    """Pinned official Cua Driver release, executable digest and tool schemas."""

    name: str
    release_tag: str
    version: str
    asset: str
    asset_sha256: str
    executable: str
    executable_sha256: str
    executable_size: int
    transport: str
    protocol_version: str
    mcp_argv: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    required_tools: tuple[str, ...]
    optional_tools: tuple[str, ...]
    tool_schemas: Mapping[str, ToolSchemaPin]
    tools_digest: str
    enabled: bool = True
    production: bool = True
    requires_live_capability_checks: bool = True
    platforms: tuple[str, ...] = ("linux-x11",)
    macos_backend: str = "ticket-09"
    macos: CuaMacOSPin | None = None

    def for_host(self, sysname: str | None = None) -> CuaManifest:
        """The tools reviewed for this host's driver build.

        The macOS and Linux builds of one release describe their tools differently.
        On macOS only the reading tools are reviewed, so input stays refused there.
        """
        if (sysname or os.uname().sysname) != "Darwin" or self.macos is None:
            return self
        return replace(
            self,
            allowed_tools=self.macos.allowed_tools,
            required_tools=self.macos.required_tools,
            optional_tools=self.macos.optional_tools,
            tool_schemas=self.macos.tool_schemas,
            tools_digest=self.macos.tools_digest,
        )

    def schema_for(self, tool: str) -> ToolSchemaPin | None:
        return self.tool_schemas.get(tool)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "release_tag": self.release_tag,
            "version": self.version,
            "asset": self.asset,
            "asset_sha256": self.asset_sha256,
            "executable": self.executable,
            "executable_sha256": self.executable_sha256,
            "executable_size": self.executable_size,
            "transport": self.transport,
            "protocol_version": self.protocol_version,
            "mcp_argv": list(self.mcp_argv),
            "allowed_tools": list(self.allowed_tools),
            "required_tools": list(self.required_tools),
            "optional_tools": list(self.optional_tools),
            "tool_schemas": {
                name: pin.as_dict() for name, pin in sorted(self.tool_schemas.items())
            },
            "tools_digest": self.tools_digest,
            "enabled": self.enabled,
            "production": self.production,
            "requires_live_capability_checks": self.requires_live_capability_checks,
            "platforms": list(self.platforms),
            "macos_backend": self.macos_backend,
            "macos": self.macos.as_dict() if self.macos is not None else None,
        }


# Backward/alias export used by operator docs and wheel smoke.
DesktopManifest = CuaManifest


@dataclass(frozen=True)
class DesktopOperation:
    id: str
    effect: Effect
    known_effect: bool
    reversible: bool
    read_only: bool
    description: str = ""
    tags: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DesktopReaderSpec:
    id: str
    fields: tuple[str, ...]
    subjects: tuple[str, ...]


@dataclass(frozen=True)
class DesktopTarget:
    id: str
    role: str
    name: str
    control_type: str
    actions: tuple[str, ...]
    operation: str | None
    click_effect: Effect | None
    fill_effect: Effect | None
    press_effect: Effect | None
    field_kind: str | None
    form_submit: bool
    autosave: bool
    autosave_effect: Effect | None
    reversible: bool
    result_assertion: str | None
    tags: frozenset[str]
    display_label: str
    name_regex: str | None = None

    def matches(self, handle: ElementHandle) -> bool:
        wanted_role = self.role.strip().lower()
        handle_role = handle.raw_role.strip().lower()
        normalized_handle_role = normalize_role(handle.raw_role)
        if wanted_role not in {handle_role, normalized_handle_role}:
            return False
        if self.control_type and self.control_type not in {
            handle_role,
            normalized_handle_role,
        }:
            # CUA control types are role aliases; require the pinned role to match.
            return False
        if self.name_regex:
            return (
                re.fullmatch(self.name_regex, handle.label.strip(), flags=re.IGNORECASE) is not None
            )
        if self.name:
            return handle.label.strip().lower() == self.name.strip().lower()
        # Unlabelled controls must remain uniquely identified by role and actions.
        return all(
            action in handle.actions for action in self.actions if action != "press"
        ) or not (set(handle.actions) & set(self.actions))

    def effect_for(self, op: StepOp) -> Effect | None:
        if op == StepOp.CLICK:
            return self.click_effect
        if op == StepOp.FILL:
            return self.fill_effect
        if op == StepOp.PRESS:
            return self.press_effect
        return None

    def display_text(self, handle: ElementHandle) -> str:
        if self.display_label:
            return self.display_label
        if self.name:
            return self.name
        if handle.label:
            return handle.label
        return handle.role.replace("_", " ")


@dataclass(frozen=True)
class PixelRegion:
    id: str
    window: str
    bounds: Rect
    operation: str
    effect: Effect
    requires_task_checks: bool = True

    def contains(self, x: int, y: int) -> bool:
        return self.bounds.contains(x, y)


@dataclass(frozen=True)
class DesktopProfile:
    id: str
    policy_revision: int
    aliases: tuple[str, ...]
    path: Path
    operations: Mapping[str, DesktopOperation]
    readers: Mapping[str, DesktopReaderSpec]
    targets: tuple[DesktopTarget, ...]
    pixel_regions: tuple[PixelRegion, ...]
    manifest: CuaManifest
    raw_digest: str

    def operation(self, operation_id: str | None) -> DesktopOperation | None:
        if operation_id is None:
            return None
        return self.operations.get(operation_id)

    def trusted_target(self, handle: ElementHandle) -> DesktopTarget | None:
        matches = [target for target in self.targets if target.matches(handle)]
        specific = [target for target in matches if target.name or target.name_regex is not None]
        if specific:
            matches = specific
        if len(matches) == 1:
            return matches[0]
        return None

    def pixel_region(self, window: str, x: int, y: int) -> PixelRegion | None:
        matches = [
            region
            for region in self.pixel_regions
            if region.window in (window, "*") and region.contains(x, y)
        ]
        if len(matches) == 1:
            return matches[0]
        return None


class DesktopRegistry:
    """Read-only registry of desktop operations and trusted reader fields."""

    def __init__(self, profile: DesktopProfile) -> None:
        self.profile = profile
        self._operations = {
            key: RegisteredSpec(id=key, params=(), fields=()) for key in profile.operations
        }
        self._readers = {
            key: RegisteredSpec(id=key, params=(), fields=spec.fields)
            for key, spec in profile.readers.items()
        }
        self._fields: set[str] = set()
        for spec in profile.readers.values():
            self._fields.update(spec.fields)

    def get_operation(self, operation_id: str) -> RegisteredSpec | None:
        return self._operations.get(operation_id)

    def get_skill(self, skill_id: str) -> RegisteredSpec | None:
        del skill_id
        return None

    def get_reader(self, reader_id: str) -> RegisteredSpec | None:
        return self._readers.get(reader_id)

    def has_field(self, field_id: str) -> bool:
        return field_id in self._fields

    @property
    def fields(self) -> frozenset[str]:
        return frozenset(self._fields)


def _parse_tool_pins(
    data: Mapping[str, Any], allowed_tools: tuple[str, ...], *, label: str
) -> tuple[dict[str, ToolSchemaPin], str]:
    """Strictly validate the pinned tool schemas of one driver build."""
    raw_schemas = data.get("tool_schemas")
    if not isinstance(raw_schemas, Mapping) or set(raw_schemas) != set(allowed_tools):
        raise DesktopConfigurationError(f"{label}.tool_schemas must cover exactly allowed_tools")
    pins: dict[str, ToolSchemaPin] = {}
    for tool in allowed_tools:
        entry = raw_schemas[tool]
        if not isinstance(entry, Mapping):
            raise DesktopConfigurationError(f"schema pin for {tool} must be an object")
        schema = normalize_tool_schema(entry.get("input_schema"))
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise DesktopConfigurationError(f"schema for {tool} must be an object schema")
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            raise DesktopConfigurationError(f"schema for {tool} must declare properties")
        parameters = tuple(sorted(str(key) for key in properties))
        if parameters != _parse_str_list(entry.get("parameters"), label=f"{tool}.parameters"):
            raise DesktopConfigurationError(f"schema parameters for {tool} do not match properties")
        required = _parse_str_list(entry.get("required", []), label=f"{tool}.required")
        if not set(required) <= set(parameters):
            raise DesktopConfigurationError(f"schema required fields for {tool} are invalid")
        digest = _require_str(entry.get("schema_sha256"), label=f"{tool}.schema_sha256")
        if digest != canonical_digest(schema) or _HEX64_RE.fullmatch(digest) is None:
            raise DesktopConfigurationError(f"schema digest for {tool} does not match schema")
        Draft202012Validator.check_schema(schema)
        pins[tool] = ToolSchemaPin(
            name=tool,
            input_schema=schema,
            schema_sha256=digest,
            parameters=parameters,
            required=required,
        )
    tools_digest = _require_str(data.get("tools_digest"), label=f"{label}.tools_digest")
    expected_digest = canonical_digest({name: pin.as_dict() for name, pin in sorted(pins.items())})
    if tools_digest != expected_digest:
        raise DesktopConfigurationError(f"{label}.tools_digest does not match tool schemas")
    return pins, tools_digest


def _parse_manifest(data: Any) -> CuaManifest:
    if not isinstance(data, Mapping):
        raise DesktopConfigurationError("cua_driver manifest must be an object")
    name = _require_str(data.get("name"), label="cua_driver.name")
    if name != "cua-driver":
        raise DesktopConfigurationError("cua_driver.name must be cua-driver")
    release_tag = _require_str(data.get("release_tag"), label="cua_driver.release_tag")
    version = _require_str(data.get("version"), label="cua_driver.version")
    if version != PINNED_CUA_DRIVER_VERSION:
        raise DesktopConfigurationError("cua_driver.version is not the tested release")
    asset = _require_str(data.get("asset"), label="cua_driver.asset")
    asset_sha256 = _require_str(data.get("asset_sha256"), label="cua_driver.asset_sha256")
    executable = _require_str(data.get("executable"), label="cua_driver.executable")
    executable_sha256 = _require_str(
        data.get("executable_sha256"), label="cua_driver.executable_sha256"
    )
    for label, digest in (
        ("asset_sha256", asset_sha256),
        ("executable_sha256", executable_sha256),
    ):
        if _HEX64_RE.fullmatch(digest) is None:
            raise DesktopConfigurationError(f"cua_driver.{label} must be a SHA-256 hex digest")
    executable_size = _require_int(
        data.get("executable_size"), label="cua_driver.executable_size", minimum=1
    )
    transport = _require_str(data.get("transport"), label="cua_driver.transport")
    if transport != "stdio":
        raise DesktopConfigurationError("cua_driver.transport must be stdio")
    protocol_version = _require_str(
        data.get("protocol_version"), label="cua_driver.protocol_version"
    )
    mcp_argv = _parse_str_list(data.get("mcp_argv"), label="cua_driver.mcp_argv")
    if mcp_argv != ("mcp",):
        raise DesktopConfigurationError("cua_driver.mcp_argv must be exactly ['mcp']")
    allowed_tools = _parse_str_list(data.get("allowed_tools"), label="cua_driver.allowed_tools")
    required_tools = _parse_str_list(data.get("required_tools"), label="cua_driver.required_tools")
    optional_tools = _parse_str_list(data.get("optional_tools"), label="cua_driver.optional_tools")
    expected_allowed = (
        "list_windows",
        "get_window_state",
        "click",
        "type_text",
        "press_key",
        "scroll",
        "zoom",
    )
    if set(allowed_tools) != set(expected_allowed):
        raise DesktopConfigurationError("cua_driver.allowed_tools must be the seven pinned tools")
    if set(required_tools) | set(optional_tools) != set(allowed_tools):
        raise DesktopConfigurationError(
            "required_tools and optional_tools must partition allowed_tools"
        )
    if set(required_tools) & set(optional_tools):
        raise DesktopConfigurationError("required_tools and optional_tools must be disjoint")
    pins, tools_digest = _parse_tool_pins(data, allowed_tools, label="cua_driver")
    enabled = _require_bool(data.get("enabled", True), label="cua_driver.enabled")
    production = _require_bool(data.get("production", True), label="cua_driver.production")
    requires_checks = _require_bool(
        data.get("requires_live_capability_checks", True),
        label="cua_driver.requires_live_capability_checks",
    )
    platforms = _parse_str_list(data.get("platforms", ["linux-x11"]), label="cua_driver.platforms")
    macos_backend = _require_str(
        data.get("macos_backend", "ticket-09"), label="cua_driver.macos_backend"
    )
    macos = _parse_macos_pin(data.get("macos"), version=version, release_tag=release_tag)
    return CuaManifest(
        name=name,
        release_tag=release_tag,
        version=version,
        asset=asset,
        asset_sha256=asset_sha256,
        executable=executable,
        executable_sha256=executable_sha256,
        executable_size=executable_size,
        transport=transport,
        protocol_version=protocol_version,
        mcp_argv=mcp_argv,
        allowed_tools=allowed_tools,
        required_tools=required_tools,
        optional_tools=optional_tools,
        tool_schemas=pins,
        tools_digest=tools_digest,
        enabled=enabled,
        production=production,
        requires_live_capability_checks=requires_checks,
        platforms=platforms,
        macos_backend=macos_backend,
        macos=macos,
    )


def _parse_macos_pin(
    raw: Any,
    *,
    version: str,
    release_tag: str,
) -> CuaMacOSPin:
    """Strictly validate the checked-in official arm64 macOS Cua Driver pin."""
    if not isinstance(raw, Mapping):
        raise DesktopConfigurationError("cua_driver.macos must be an object")
    if raw.get("arch") != "arm64":
        raise DesktopConfigurationError("cua_driver.macos.arch must be arm64")
    min_os_major = _require_int(
        raw.get("min_os_major"), label="cua_driver.macos.min_os_major", minimum=14
    )
    app_path = _require_str(raw.get("app_path"), label="cua_driver.macos.app_path")
    if app_path != "/Applications/CuaDriver.app":
        raise DesktopConfigurationError(
            "cua_driver.macos.app_path must be /Applications/CuaDriver.app"
        )
    if raw.get("app_bundle_id") != "com.trycua.driver":
        raise DesktopConfigurationError("cua_driver.macos.app_bundle_id must be com.trycua.driver")
    app_version = _require_str(raw.get("app_version"), label="cua_driver.macos.app_version")
    if app_version != version:
        raise DesktopConfigurationError("cua_driver.macos.app_version must match the release")
    app_executable = _require_str(
        raw.get("app_executable"), label="cua_driver.macos.app_executable"
    )
    if app_executable != "cua-driver":
        raise DesktopConfigurationError("cua_driver.macos.app_executable must be cua-driver")
    signing_identifier = _require_str(
        raw.get("signing_identifier"), label="cua_driver.macos.signing_identifier"
    )
    if signing_identifier != "com.trycua.driver":
        raise DesktopConfigurationError(
            "cua_driver.macos.signing_identifier must be com.trycua.driver"
        )
    team_id = _require_str(raw.get("team_id"), label="cua_driver.macos.team_id")
    if re.fullmatch(r"[A-Z0-9]{10}", team_id) is None:
        raise DesktopConfigurationError(
            "cua_driver.macos.team_id must be a 10-character Apple team identifier"
        )
    mac_release_tag = _require_str(raw.get("release_tag"), label="cua_driver.macos.release_tag")
    if mac_release_tag != release_tag:
        raise DesktopConfigurationError("cua_driver.macos.release_tag must match the release")
    asset = _require_str(raw.get("asset"), label="cua_driver.macos.asset")
    if asset != f"cua-driver-rs-{version}-darwin-arm64.tar.gz":
        raise DesktopConfigurationError("cua_driver.macos.asset is not the official arm64 asset")
    digests: dict[str, str] = {}
    sizes: dict[str, int] = {}
    for key in ("asset", "app_executable", "standalone_cli"):
        digest = _require_str(raw.get(f"{key}_sha256"), label=f"cua_driver.macos.{key}_sha256")
        if _HEX64_RE.fullmatch(digest) is None:
            raise DesktopConfigurationError(
                f"cua_driver.macos.{key}_sha256 must be a SHA-256 hex digest"
            )
        digests[key] = digest
        sizes[key] = _require_int(
            raw.get(f"{key}_size"), label=f"cua_driver.macos.{key}_size", minimum=1
        )
    standalone_cli_name = _require_str(
        raw.get("standalone_cli_name"), label="cua_driver.macos.standalone_cli_name"
    )
    if standalone_cli_name != "cua-driver":
        raise DesktopConfigurationError("cua_driver.macos.standalone_cli_name must be cua-driver")
    mcp_argv = _parse_str_list(raw.get("mcp_argv"), label="cua_driver.macos.mcp_argv")
    if mcp_argv != ("mcp",):
        raise DesktopConfigurationError("cua_driver.macos.mcp_argv must be exactly ['mcp']")
    protocol_version = _require_str(
        raw.get("protocol_version"), label="cua_driver.macos.protocol_version"
    )
    if protocol_version != "2024-11-05":
        raise DesktopConfigurationError("cua_driver.macos.protocol_version is not supported")
    permissions_raw = raw.get("permissions")
    if not isinstance(permissions_raw, Mapping):
        raise DesktopConfigurationError("cua_driver.macos.permissions must be an object")
    expected_permissions = {"accessibility", "screen_recording", "input_monitoring"}
    if set(permissions_raw) != expected_permissions:
        raise DesktopConfigurationError("cua_driver.macos.permissions has unexpected keys")
    permissions = {
        key: _require_str(permissions_raw[key], label=f"cua_driver.macos.permissions.{key}")
        for key in sorted(expected_permissions)
    }
    allowed_tools = _parse_str_list(
        raw.get("allowed_tools"), label="cua_driver.macos.allowed_tools"
    )
    required_tools = _parse_str_list(
        raw.get("required_tools"), label="cua_driver.macos.required_tools"
    )
    optional_tools = _parse_str_list(
        raw.get("optional_tools"), label="cua_driver.macos.optional_tools"
    )
    if (allowed_tools, required_tools, optional_tools) != (
        ("list_windows", "get_window_state", "zoom"),
        ("list_windows", "get_window_state"),
        ("zoom",),
    ):
        raise DesktopConfigurationError(
            "cua_driver.macos tools must be exactly the reviewed reading tools"
        )
    pins, tools_digest = _parse_tool_pins(raw, allowed_tools, label="cua_driver.macos")
    return CuaMacOSPin(
        min_os_major=min_os_major,
        arch="arm64",
        app_path=app_path,
        app_bundle_id="com.trycua.driver",
        app_name="Cua Driver",
        app_version=app_version,
        app_executable=app_executable,
        signing_identifier=signing_identifier,
        team_id=team_id,
        release_tag=mac_release_tag,
        asset=asset,
        asset_sha256=digests["asset"],
        asset_size=sizes["asset"],
        app_executable_sha256=digests["app_executable"],
        app_executable_size=sizes["app_executable"],
        standalone_cli_name=standalone_cli_name,
        standalone_cli_sha256=digests["standalone_cli"],
        standalone_cli_size=sizes["standalone_cli"],
        mcp_argv=mcp_argv,
        protocol_version=protocol_version,
        permissions=permissions,
        allowed_tools=allowed_tools,
        required_tools=required_tools,
        optional_tools=optional_tools,
        tool_schemas=pins,
        tools_digest=tools_digest,
    )


def default_desktop_profile_path() -> Path:
    """Resolve the packaged (wheel) or canonical checkout desktop profile."""
    return resource_path(PROFILE_DESKTOP_RESOURCE)


def load_desktop_profile(path: Path | str | None = None) -> DesktopProfile:
    """Load and strictly validate the reviewed desktop profile/manifest."""
    target = Path(path) if path is not None else default_desktop_profile_path()
    try:
        raw_text = target.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DesktopConfigurationError("desktop profile could not be loaded") from exc
    if not isinstance(data, dict):
        raise DesktopConfigurationError("desktop profile must be an object")
    if data.get("v") != 1 or type(data.get("v")) is not int:
        raise DesktopConfigurationError("desktop profile version must be integer 1")
    profile_id = _require_str(data.get("id"), label="profile.id")
    revision = _require_int(data.get("policy_revision"), label="policy_revision", minimum=0)
    aliases = _parse_str_list(data.get("aliases", []), label="aliases")
    try:
        load_profile(target)
    except Exception as exc:
        raise DesktopConfigurationError("desktop safety profile is invalid") from exc
    raw_operations = data.get("operations")
    if not isinstance(raw_operations, list):
        raise DesktopConfigurationError("profile.operations must be a list")
    operations: dict[str, DesktopOperation] = {}
    for item in raw_operations:
        if not isinstance(item, Mapping):
            raise DesktopConfigurationError("operation entry must be an object")
        op_id = _require_str(item.get("id"), label="operation.id")
        if op_id in operations:
            raise DesktopConfigurationError("duplicate operation id")
        polish = str(item.get("effect", "")).strip()
        if polish not in ("read", "draft", "commit"):
            raise DesktopConfigurationError("operation effect must be read/draft/commit")
        operations[op_id] = DesktopOperation(
            id=op_id,
            effect=Effect(polish),
            known_effect=_require_bool(item.get("known_effect"), label="operation.known_effect"),
            reversible=_require_bool(item.get("reversible"), label="operation.reversible"),
            read_only=_require_bool(item.get("read_only"), label="operation.read_only"),
            description=str(item.get("description", "")),
            tags=frozenset(str(tag) for tag in item.get("tags", []) or []),
        )
    raw_readers = data.get("readers")
    if not isinstance(raw_readers, list) or not raw_readers:
        raise DesktopConfigurationError("profile.readers must be a non-empty list")
    readers: dict[str, DesktopReaderSpec] = {}
    for item in raw_readers:
        if not isinstance(item, Mapping):
            raise DesktopConfigurationError("reader entry must be an object")
        reader_id = _require_str(item.get("id"), label="reader.id")
        fields = _parse_str_list(item.get("fields"), label="reader.fields")
        subjects = _parse_str_list(item.get("subjects"), label="reader.subjects")
        readers[reader_id] = DesktopReaderSpec(id=reader_id, fields=fields, subjects=subjects)
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list):
        raise DesktopConfigurationError("profile.targets must be a list")
    targets: list[DesktopTarget] = []
    seen_target_ids: set[str] = set()
    for item in raw_targets:
        if not isinstance(item, Mapping):
            raise DesktopConfigurationError("target entry must be an object")
        target_id = _require_str(item.get("id"), label="target.id")
        if target_id in seen_target_ids:
            raise DesktopConfigurationError("duplicate target id")
        seen_target_ids.add(target_id)
        role = _require_str(item.get("role"), label="target.role")
        name = str(item.get("name", ""))
        name_regex_raw = item.get("name_regex")
        name_regex: str | None = None
        if name_regex_raw is not None:
            if (
                not isinstance(name_regex_raw, str)
                or not name_regex_raw
                or len(name_regex_raw) > 256
            ):
                raise DesktopConfigurationError("target.name_regex must be bounded text or null")
            try:
                re.compile(name_regex_raw)
            except re.error as exc:
                raise DesktopConfigurationError("target.name_regex is invalid") from exc
            name_regex = name_regex_raw
        control_type = str(item.get("control_type", "")).strip().lower()
        actions = _parse_str_list(item.get("actions"), label="target.actions")
        operation_id = item.get("operation")
        if operation_id is not None:
            operation_id = _require_str(operation_id, label="target.operation")
            if operation_id not in operations:
                raise DesktopConfigurationError("target operation is not registered")
        click_effect = _parse_effect(
            item.get("click_effect"), label="target.click_effect", allow_none=True
        )
        fill_effect = _parse_effect(
            item.get("fill_effect"), label="target.fill_effect", allow_none=True
        )
        press_effect = _parse_effect(
            item.get("press_effect"), label="target.press_effect", allow_none=True
        )
        autosave_effect = _parse_effect(
            item.get("autosave_effect"), label="target.autosave_effect", allow_none=True
        )
        field_kind = item.get("field_kind")
        if field_kind is not None and not isinstance(field_kind, str):
            raise DesktopConfigurationError("target.field_kind must be text or null")
        result_assertion = item.get("result_assertion")
        if result_assertion is not None and not isinstance(result_assertion, str):
            raise DesktopConfigurationError("target.result_assertion must be text or null")
        tags_raw = item.get("tags", [])
        if not isinstance(tags_raw, list) or any(not isinstance(tag, str) for tag in tags_raw):
            raise DesktopConfigurationError("target.tags must be strings")
        targets.append(
            DesktopTarget(
                id=target_id,
                role=role,
                name=name,
                control_type=control_type,
                actions=actions,
                operation=operation_id,
                click_effect=click_effect,
                fill_effect=fill_effect,
                press_effect=press_effect,
                field_kind=field_kind.strip().lower() if field_kind else None,
                form_submit=_require_bool(
                    item.get("form_submit", False), label="target.form_submit"
                ),
                autosave=_require_bool(item.get("autosave", False), label="target.autosave"),
                autosave_effect=autosave_effect,
                reversible=_require_bool(item.get("reversible", False), label="target.reversible"),
                result_assertion=result_assertion,
                tags=frozenset(tag.strip().lower() for tag in tags_raw),
                display_label=str(item.get("display_label", "")).strip(),
                name_regex=name_regex,
            )
        )
    regions_raw = data.get("pixel_regions", [])
    if not isinstance(regions_raw, list):
        raise DesktopConfigurationError("profile.pixel_regions must be a list")
    regions: list[PixelRegion] = []
    for item in regions_raw:
        if not isinstance(item, Mapping):
            raise DesktopConfigurationError("pixel region must be an object")
        bounds_raw = item.get("bounds")
        if (
            not isinstance(bounds_raw, list)
            or len(bounds_raw) != 4
            or any(type(value) is not int for value in bounds_raw)
        ):
            raise DesktopConfigurationError("pixel region bounds must be four integers")
        x, y, width, height = bounds_raw
        if width <= 0 or height <= 0:
            raise DesktopConfigurationError("pixel region dimensions must be positive")
        region_op = _require_str(item.get("operation"), label="pixel_region.operation")
        if region_op not in operations:
            raise DesktopConfigurationError("pixel region operation is not registered")
        region_effect = _parse_effect(item.get("effect"), label="pixel_region.effect")
        assert region_effect is not None
        regions.append(
            PixelRegion(
                id=_require_str(item.get("id"), label="pixel_region.id"),
                window=_require_str(item.get("window", "*"), label="pixel_region.window"),
                bounds=Rect(x=int(x), y=int(y), width=int(width), height=int(height)),
                operation=region_op,
                effect=region_effect,
                requires_task_checks=_require_bool(
                    item.get("requires_task_checks", True),
                    label="pixel_region.requires_task_checks",
                ),
            )
        )
    manifest = _parse_manifest(data.get("cua_driver"))
    if manifest.requires_live_capability_checks is not True:
        raise DesktopConfigurationError("live capability checks may not be disabled")
    return DesktopProfile(
        id=profile_id,
        policy_revision=revision,
        aliases=aliases,
        path=target,
        operations=operations,
        readers=readers,
        targets=tuple(targets),
        pixel_regions=tuple(regions),
        manifest=manifest,
        raw_digest=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
    )


# ---------------------------------------------------------------------------
# CUA Driver MCP stdio client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CuaImage:
    mime_type: str
    data: bytes = field(repr=False)
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class CuaToolResult:
    tool: str
    ok: bool
    structured: Mapping[str, Any]
    text: str
    images: tuple[CuaImage, ...]
    refusal_code: str | None
    error_code: str | None
    effect: str | None

    @property
    def refused(self) -> bool:
        return not self.ok

    @property
    def proven_refusal(self) -> bool:
        """True only when the driver explicitly refused before delivering input."""
        if self.ok:
            return False
        status = self.structured.get("status")
        effect = self.structured.get("effect")
        code = self.refusal_code or self.error_code
        return code is not None and (status == "refused" or effect == "refused")


_CUA_REFUSAL_CODES: dict[str, ErrorCode] = {
    "stale_element_token": ErrorCode.STALE,
    "screenshot_context_missing": ErrorCode.STALE,
    "zoom_context_missing": ErrorCode.STALE,
    "ambiguous_window_target": ErrorCode.AMBIGUOUS,
    "window_target_not_found": ErrorCode.MISMATCH,
    "window_id_not_found": ErrorCode.MISMATCH,
    "window_owner_pid_mismatch": ErrorCode.MISMATCH,
    "px_frame_mismatch": ErrorCode.MISMATCH,
    "px_capture_unavailable": ErrorCode.BLOCKED,
    "point_outside_window": ErrorCode.BLOCKED,
    "background_unavailable": ErrorCode.BLOCKED,
    "foreground_required": ErrorCode.BLOCKED,
    "permission_denied": ErrorCode.BLOCKED,
    "permissions_denied": ErrorCode.BLOCKED,
    "not_authorized": ErrorCode.BLOCKED,
    "unauthorized": ErrorCode.BLOCKED,
    "timeout": ErrorCode.TIMEOUT,
    "timed_out": ErrorCode.TIMEOUT,
    "app_unresponsive": ErrorCode.TIMEOUT,
    "screen_locked": ErrorCode.BLOCKED,
    "password_field": ErrorCode.BLOCKED,
    "secret_field": ErrorCode.BLOCKED,
    "protected_surface": ErrorCode.BLOCKED,
    "invalid_arguments": ErrorCode.INVALID,
    "invalid_argument": ErrorCode.INVALID,
    "window_minimized": ErrorCode.BLOCKED,
    "window_offscreen": ErrorCode.BLOCKED,
}
_MUTATION_REFUSAL_CODES = frozenset(
    {"stale_element_token", "ambiguous_window_target", "screenshot_context_missing"}
)


def cua_error_code(raw: str | None) -> ErrorCode:
    """Map a CUA structured refusal/error code to the closed contract vocabulary."""
    if not raw:
        return ErrorCode.UNAVAILABLE
    key = raw.strip().lower()
    if key in _CUA_REFUSAL_CODES:
        return _CUA_REFUSAL_CODES[key]
    if "permission" in key or "denied" in key or "not_authorized" in key:
        return ErrorCode.BLOCKED
    if "timeout" in key or "timed_out" in key:
        return ErrorCode.TIMEOUT
    if "stale" in key:
        return ErrorCode.STALE
    if "ambiguous" in key:
        return ErrorCode.AMBIGUOUS
    if "missing" in key or "unavailable" in key or "not_found" in key:
        return ErrorCode.MISMATCH
    if "invalid" in key:
        return ErrorCode.INVALID
    return ErrorCode.REFUSAL


def _safe_message(value: Any, limit: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return text[:limit]


def _safe_child_env() -> dict[str, str]:
    allow = (
        "PATH",
        "LD_LIBRARY_PATH",
        "DISPLAY",
        "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS",
        "AT_SPI_BUS_ADDRESS",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "XDG_DATA_DIRS",
        "XDG_CONFIG_DIRS",
        "XDG_DATA_HOME",
        "GSETTINGS_BACKEND",
        "GSETTINGS_SCHEMA_DIR",
        "FONTCONFIG_FILE",
    )
    env: dict[str, str] = {}
    for key in allow:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


class CuaClient:
    """Strict typed stdio MCP client for the pinned ``cua-driver mcp`` process."""

    def __init__(
        self,
        manifest: CuaManifest,
        *,
        executable: str | Path | None = None,
        session_label: str | None = None,
        default_timeout_s: float = 10.0,
        start_timeout_s: float = 15.0,
        temp_root: str | Path | None = None,
    ) -> None:
        if not isinstance(manifest, CuaManifest):
            raise DesktopConfigurationError("manifest must be a CuaManifest")
        if not manifest.enabled:
            raise DesktopUnavailable("CUA desktop manifest is disabled")
        if type(default_timeout_s) not in (int, float) or default_timeout_s <= 0:
            raise DesktopConfigurationError("default_timeout_s must be positive")
        if type(start_timeout_s) not in (int, float) or start_timeout_s <= 0:
            raise DesktopConfigurationError("start_timeout_s must be positive")
        manifest = manifest.for_host()
        label = session_label or f"da{new_uuid4().replace('-', '')[:10]}"
        if not _SAFE_ID_RE.fullmatch(label):
            raise DesktopConfigurationError("session_label is not an opaque label")
        self.manifest = manifest
        self._explicit_executable = str(executable) if executable is not None else None
        self.session_label = label
        self.default_timeout_s = float(default_timeout_s)
        self.start_timeout_s = float(start_timeout_s)
        self._temp_root = Path(temp_root) if temp_root is not None else None
        self._validators = {
            name: Draft202012Validator(dict(pin.input_schema))
            for name, pin in manifest.tool_schemas.items()
        }
        self._state_lock = threading.RLock()
        self._call_lock = threading.RLock()
        self._close_lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._pending: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._next_id = 0
        self._dead = False
        self._dead_error: DeskAgentError | None = None
        self._closed = False
        self._started = False
        self._session_dir: Path | None = None
        self._executable: Path | None = None
        self._server_info: dict[str, Any] = {}
        self._active_tools: frozenset[str] = frozenset()
        self._all_tools: tuple[str, ...] = ()

    @property
    def dead(self) -> bool:
        with self._state_lock:
            return self._dead

    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._closed

    @property
    def server_info(self) -> Mapping[str, Any]:
        return dict(self._server_info)

    @property
    def active_tools(self) -> frozenset[str]:
        return self._active_tools

    @property
    def all_tools(self) -> tuple[str, ...]:
        return self._all_tools

    def _resolve_executable(self) -> Path:
        if os.uname().sysname == "Darwin":
            from .macos import verify_cua_installation

            pin = self.manifest.macos
            if pin is None:
                raise CuaIntegrityError("macOS Cua Driver pin is missing from the manifest")
            candidate = self._explicit_executable
            if not candidate:
                env_candidate = os.environ.get("DESKAGENT_CUA_DRIVER", "").strip()
                if env_candidate:
                    candidate = env_candidate
            if not candidate:
                candidate = str(Path(pin.app_path) / "Contents" / "MacOS" / pin.app_executable)
            try:
                installation = verify_cua_installation(
                    pin,
                    app_path=pin.app_path,
                    cli_path=candidate,
                )
            except Exception as exc:
                raise CuaIntegrityError(str(exc)) from exc
            return Path(installation.cli_path)
        candidate = self._explicit_executable
        if not candidate:
            env_candidate = os.environ.get("DESKAGENT_CUA_DRIVER", "").strip()
            if env_candidate:
                candidate = env_candidate
        if not candidate:
            found = shutil.which("cua-driver")
            if found:
                candidate = found
        if not candidate:
            raise CuaIntegrityError(
                "pinned cua-driver executable is not configured; set DESKAGENT_CUA_DRIVER"
            )
        try:
            path = Path(candidate).resolve(strict=True)
        except OSError as exc:
            raise CuaIntegrityError("configured cua-driver executable does not exist") from exc
        if not path.is_file() or not os.access(path, os.X_OK):
            raise CuaIntegrityError("configured cua-driver executable is not executable")
        digest = hashlib.sha256()
        size = 0
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    digest.update(chunk)
        except OSError as exc:
            raise CuaIntegrityError(
                "could not read cua-driver executable for verification"
            ) from exc
        if size != self.manifest.executable_size:
            raise CuaIntegrityError("cua-driver executable size does not match pinned manifest")
        if digest.hexdigest() != self.manifest.executable_sha256:
            raise CuaIntegrityError("cua-driver executable digest does not match pinned manifest")
        return path

    def _create_private_session(self) -> tuple[Path, dict[str, str]]:
        base: Path
        if self._temp_root is not None:
            base = self._temp_root
        else:
            preferred = Path("/tmp/opencode")
            base = preferred if preferred.is_dir() else Path(tempfile.gettempdir())
            if os.uname().sysname == "Darwin":
                # The daemon's socket lives under this folder, and macOS limits a socket
                # path to 104 characters. The default temporary folder is too long.
                base = Path("/tmp")
        session_dir = Path(tempfile.mkdtemp(prefix="deskagent-cua-", dir=str(base)))
        os.chmod(session_dir, 0o700)
        home = session_dir / "home"
        run = session_dir / "run"
        tmp = session_dir / "tmp"
        config = session_dir / "config"
        cache = session_dir / "cache"
        data = session_dir / "data"
        for directory in (home, run, tmp, config, cache, data):
            directory.mkdir(mode=0o700)
        cua_home = home / ".cua-driver"
        cua_home.mkdir(mode=0o700)
        config_file = cua_home / "config.json"
        config_file.write_text('{"telemetry_enabled": false}\n', encoding="utf-8")
        os.chmod(config_file, 0o600)
        env = _safe_child_env()
        env.update(
            {
                "HOME": str(home),
                "TMPDIR": str(tmp),
                "XDG_RUNTIME_DIR": str(run),
                "XDG_CONFIG_HOME": str(config),
                "XDG_CACHE_HOME": str(cache),
                "XDG_DATA_HOME": str(data),
            }
        )
        env.pop("WAYLAND_DISPLAY", None)
        return session_dir, env

    def start(self) -> CuaClient:
        with self._call_lock:
            if self._started:
                return self
            if self._closed:
                raise CuaSessionLost("CUA client is closed")
            executable = self._resolve_executable()
            session_dir, env = self._create_private_session()
            self._session_dir = session_dir
            self._executable = executable
            try:
                process = subprocess.Popen(
                    [str(executable), *self.manifest.mcp_argv],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=str(session_dir),
                    env=env,
                    start_new_session=True,
                    bufsize=0,
                )
            except OSError as exc:
                self._cleanup_session_dir()
                raise CuaIntegrityError("could not start pinned cua-driver mcp") from exc
            self._process = process
            self._reader = threading.Thread(
                target=self._reader_loop,
                name="deskagent-cua-reader",
                daemon=True,
            )
            self._reader.start()
            self._started = True
        try:
            self._initialize_session()
        except Exception:
            self.close()
            raise
        return self

    def _initialize_session(self) -> None:
        result = self._request(
            "initialize",
            {
                "protocolVersion": self.manifest.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "deskagent", "version": "0.1.0"},
            },
            timeout_s=self.start_timeout_s,
        )
        if not isinstance(result, dict):
            raise CuaProtocolError("initialize result must be an object")
        server_info = result.get("serverInfo")
        if not isinstance(server_info, dict):
            raise CuaIntegrityError("CUA server did not report serverInfo")
        name = server_info.get("name")
        version = server_info.get("version")
        if name != self.manifest.name or version != self.manifest.version:
            raise CuaIntegrityError("CUA server identity does not match the pinned release")
        self._server_info = dict(server_info)
        self._notify("notifications/initialized", {})
        tools: list[Any] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _page in range(20):
            params: dict[str, Any] = {}
            if cursor is not None:
                params["cursor"] = cursor
            listed = self._request("tools/list", params, timeout_s=self.start_timeout_s)
            if not isinstance(listed, dict) or not isinstance(listed.get("tools"), list):
                raise CuaProtocolError("tools/list result must contain a tools array")
            tools.extend(listed["tools"])
            next_cursor = listed.get("nextCursor")
            if next_cursor is None:
                break
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                raise CuaProtocolError("tools/list pagination cursor is invalid")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        self._verify_and_pin_tools(tools)

    def _verify_and_pin_tools(self, tools: Sequence[Any]) -> None:
        by_name: dict[str, Mapping[str, Any]] = {}
        for item in tools:
            if not isinstance(item, Mapping):
                raise CuaProtocolError("tools/list entry must be an object")
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise CuaProtocolError("tools/list entry has no name")
            if name in by_name:
                raise CuaProtocolError("tools/list contains duplicate tool names")
            by_name[name] = item
        active: set[str] = set()
        for name in self.manifest.allowed_tools:
            entry = by_name.get(name)
            if entry is None:
                if name in self.manifest.optional_tools:
                    continue
                raise CuaSchemaMismatch(f"required CUA tool {name} is missing from tools/list")
            raw_schema = entry.get("inputSchema")
            normalized = normalize_tool_schema(raw_schema)
            pin = self.manifest.tool_schemas[name]
            if (
                normalized != dict(pin.input_schema)
                or canonical_digest(normalized) != pin.schema_sha256
            ):
                raise CuaSchemaMismatch(
                    f"CUA tool schema for {name} does not match the pinned checked-in schema"
                )
            active.add(name)
        self._all_tools = tuple(sorted(by_name))
        self._active_tools = frozenset(active)

    def _stop_private_daemon(self) -> None:
        """On macOS the proxy starts a daemon that outlives it; stop only our own.

        The driver finds its daemon through HOME, and HOME is private to this client,
        so this never reaches the daemon that the DeskAgent app shares.
        """
        with self._state_lock:
            directory, executable = self._session_dir, self._executable
        if directory is None or executable is None or os.uname().sysname != "Darwin":
            return
        home = directory / "home"
        if not (home / "Library" / "Caches" / "cua-driver").is_dir():
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [str(executable), "stop"],
                env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )

    def _cleanup_session_dir(self) -> None:
        with self._state_lock:
            directory = self._session_dir
            self._session_dir = None
        if directory is not None:
            with contextlib.suppress(OSError):
                shutil.rmtree(directory, ignore_errors=True)

    def _mark_dead(self, error: DeskAgentError) -> None:
        with self._state_lock:
            if self._dead_error is None:
                self._dead_error = error
            self._dead = True
            pending = list(self._pending.values())
        for item in pending:
            with contextlib.suppress(queue.Full, ValueError):
                item.put_nowait(None)

    def _reader_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            self._mark_dead(CuaProtocolError("CUA stdout is unavailable"))
            return
        try:
            while True:
                line = process.stdout.readline()
                if not line:
                    with self._state_lock:
                        closing = self._closed
                    if not closing:
                        self._mark_dead(CuaSessionLost("CUA MCP session ended"))
                    return
                if len(line) > _MAX_MCP_LINE_BYTES:
                    self._mark_dead(CuaProtocolError("CUA MCP message exceeded the size limit"))
                    self._kill_process()
                    return
                try:
                    message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._mark_dead(CuaProtocolError("CUA MCP emitted invalid JSON"))
                    self._kill_process()
                    return
                if not isinstance(message, dict):
                    self._mark_dead(CuaProtocolError("CUA MCP message must be an object"))
                    self._kill_process()
                    return
                message_id = message.get("id")
                if message_id is None:
                    # Server-initiated notifications are ignored; server requests
                    # such as sampling/elicitation/roots are explicitly declined.
                    if isinstance(message.get("method"), str):
                        with contextlib.suppress(Exception):
                            self._send_raw(
                                {
                                    "jsonrpc": "2.0",
                                    "id": message.get("id", 0),
                                    "error": {
                                        "code": -32601,
                                        "message": "client does not support server requests",
                                    },
                                }
                            )
                    continue
                if type(message_id) is not int:
                    continue
                with self._state_lock:
                    waiter = self._pending.get(message_id)
                if waiter is not None:
                    with contextlib.suppress(queue.Full):
                        waiter.put_nowait(message)
        except Exception:
            with self._state_lock:
                closing = self._closed
            if not closing:
                self._mark_dead(CuaSessionLost("CUA MCP reader failed"))

    def _send_raw(self, payload: Mapping[str, Any]) -> None:
        with self._state_lock:
            process = self._process
            dead_error = self._dead_error
            dead = self._dead
        if dead or process is None or process.stdin is None:
            raise dead_error or CuaSessionLost("CUA MCP session is not running")
        encoded = (
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"
        ).encode("utf-8")
        if len(encoded) > _MAX_MCP_LINE_BYTES:
            raise CuaProtocolError("outgoing CUA MCP message exceeded the size limit")
        try:
            process.stdin.write(encoded)
            process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            error = CuaSessionLost("CUA MCP write failed")
            self._mark_dead(error)
            raise error from exc

    def _notify(self, method: str, params: Mapping[str, Any]) -> None:
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": dict(params)})

    def _request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> Any:
        timeout = self.default_timeout_s if timeout_s is None else float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0:
            raise DesktopTimeout("CUA request deadline elapsed")
        with self._call_lock:
            with self._state_lock:
                if self._dead:
                    raise self._dead_error or CuaSessionLost("CUA MCP session is unavailable")
                if self._process is None:
                    raise CuaSessionLost("CUA MCP session has not been started")
                self._next_id += 1
                request_id = self._next_id
                waiter: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1)
                self._pending[request_id] = waiter
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                payload["params"] = dict(params)
            try:
                self._send_raw(payload)
            except Exception:
                with self._state_lock:
                    self._pending.pop(request_id, None)
                raise
            try:
                try:
                    response = waiter.get(timeout=timeout)
                except queue.Empty:
                    error = CuaTimeoutError("CUA MCP request timed out")
                    self._mark_dead(error)
                    self._kill_process()
                    raise error from None
                if response is None:
                    with self._state_lock:
                        dead_error = self._dead_error
                    raise dead_error or CuaSessionLost("CUA MCP session ended")
                if "error" in response and response["error"] is not None:
                    error_block = response["error"]
                    code = -1
                    message = "CUA JSON-RPC error"
                    if isinstance(error_block, dict):
                        maybe_code = error_block.get("code")
                        if type(maybe_code) is int:
                            code = maybe_code
                        message = _safe_message(error_block.get("message")) or message
                    rpc_error = CuaRpcError(f"{message} (code {code})")
                    raise rpc_error
                return response.get("result")
            finally:
                with self._state_lock:
                    self._pending.pop(request_id, None)

    def _kill_process(self) -> None:
        with self._state_lock:
            process = self._process
        if process is None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=0.4)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=0.4)
        with contextlib.suppress(OSError, ValueError):
            if process.stdin is not None:
                process.stdin.close()
        with contextlib.suppress(OSError, ValueError):
            if process.stdout is not None:
                process.stdout.close()

    def close(self) -> None:
        with self._close_lock:
            with self._state_lock:
                if self._closed:
                    return
                self._closed = True
                process = self._process
            self._mark_dead(CuaSessionLost("CUA client was closed"))
            if process is not None:
                with contextlib.suppress(OSError, ValueError):
                    if process.stdin is not None:
                        process.stdin.close()
                self._kill_process()
            with self._state_lock:
                reader = self._reader
                self._reader = None
                self._process = None
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=1.0)
            self._stop_private_daemon()
            self._cleanup_session_dir()

    def __enter__(self) -> CuaClient:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    def _validate_arguments(self, tool: str, arguments: Mapping[str, Any]) -> None:
        validator = self._validators.get(tool)
        if validator is None:
            raise CuaProtocolError(f"CUA tool {tool} is not allowlisted")
        try:
            validator.validate(dict(arguments))
        except jsonschema.ValidationError as exc:
            raise DesktopConfigurationError(
                f"arguments for CUA tool {tool} violate the pinned schema"
            ) from exc

    def _call_tool(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        if tool not in self.manifest.allowed_tools:
            raise CuaProtocolError("CUA tool is not allowlisted")
        if tool not in self._active_tools:
            raise DesktopUnavailable(f"CUA tool {tool} is not supported by the pinned driver")
        self._validate_arguments(tool, arguments)
        result = self._request(
            "tools/call",
            {"name": tool, "arguments": dict(arguments)},
            timeout_s=timeout_s,
        )
        return _parse_tool_result(tool, result)

    # -- allowlisted typed wrappers only -------------------------------------
    def list_windows(
        self,
        *,
        pid: int | None = None,
        on_screen_only: bool | None = None,
        app: str | None = None,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        arguments: dict[str, Any] = {"session": self.session_label}
        if pid is not None:
            arguments["pid"] = _require_int(pid, label="pid", minimum=1)
        if on_screen_only is not None:
            arguments["on_screen_only"] = _require_bool(on_screen_only, label="on_screen_only")
        if app is not None:
            if not isinstance(app, str) or not app:
                raise DesktopConfigurationError("app must be non-empty text")
            arguments["app"] = app
        return self._call_tool("list_windows", arguments, timeout_s=timeout_s)

    def get_window_state(
        self,
        *,
        pid: int,
        window_id: int,
        tree_format: str = "elements",
        include_screenshot: bool = True,
        include_accessibility_tree: bool | None = None,
        max_image_dimension: int | None = 0,
        timeout_ms: int | None = None,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        if tree_format not in ("markdown", "elements", "both"):
            raise DesktopConfigurationError("tree_format must be markdown, elements or both")
        arguments: dict[str, Any] = {
            "pid": _require_int(pid, label="pid", minimum=1),
            "window_id": _require_int(window_id, label="window_id", minimum=1),
            "tree_format": tree_format,
            "include_screenshot": _require_bool(include_screenshot, label="include_screenshot"),
            "session": self.session_label,
        }
        if include_accessibility_tree is not None:
            arguments["include_accessibility_tree"] = _require_bool(
                include_accessibility_tree, label="include_accessibility_tree"
            )
        if max_image_dimension is not None:
            arguments["max_image_dimension"] = _require_int(
                max_image_dimension, label="max_image_dimension", minimum=0
            )
        if timeout_ms is not None:
            arguments["timeout_ms"] = _require_int(timeout_ms, label="timeout_ms", minimum=100)
            if arguments["timeout_ms"] > 120000:
                raise DesktopConfigurationError("timeout_ms is out of range")
        return self._call_tool("get_window_state", arguments, timeout_s=timeout_s)

    def click(
        self,
        *,
        pid: int,
        window_id: int,
        element_token: str | None = None,
        x: int | float | None = None,
        y: int | float | None = None,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        arguments: dict[str, Any] = {
            "pid": _require_int(pid, label="pid", minimum=1),
            "window_id": _require_int(window_id, label="window_id", minimum=1),
            "delivery_mode": "background",
            "session": self.session_label,
        }
        if element_token is not None:
            if x is not None or y is not None:
                raise DesktopConfigurationError("click accepts element_token or x/y, not both")
            if not isinstance(element_token, str) or not element_token:
                raise DesktopConfigurationError("element_token must be non-empty text")
            arguments["element_token"] = element_token
        else:
            if x is None or y is None:
                raise DesktopConfigurationError("click requires element_token or both x and y")
            for key, value in (("x", x), ("y", y)):
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    raise DesktopConfigurationError("click coordinates must be finite numbers")
                arguments[key] = value
        return self._call_tool("click", arguments, timeout_s=timeout_s)

    def type_text(
        self,
        *,
        pid: int,
        window_id: int,
        text: str,
        element_token: str | None = None,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        if not isinstance(text, str) or len(text.encode("utf-8")) > 4096:
            raise DesktopConfigurationError("text must be at most 4096 UTF-8 bytes")
        arguments: dict[str, Any] = {
            "pid": _require_int(pid, label="pid", minimum=1),
            "window_id": _require_int(window_id, label="window_id", minimum=1),
            "text": text,
            "delivery_mode": "background",
            "session": self.session_label,
        }
        if element_token is not None:
            if not isinstance(element_token, str) or not element_token:
                raise DesktopConfigurationError("element_token must be non-empty text")
            arguments["element_token"] = element_token
        return self._call_tool("type_text", arguments, timeout_s=timeout_s)

    def press_key(
        self,
        *,
        pid: int,
        window_id: int,
        key: str,
        element_token: str | None = None,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        if not isinstance(key, str) or not key or len(key) > 32:
            raise DesktopConfigurationError("key must be non-empty text")
        arguments: dict[str, Any] = {
            "pid": _require_int(pid, label="pid", minimum=1),
            "window_id": _require_int(window_id, label="window_id", minimum=1),
            "key": key,
            "delivery_mode": "background",
            "session": self.session_label,
        }
        if element_token is not None:
            if not isinstance(element_token, str) or not element_token:
                raise DesktopConfigurationError("element_token must be non-empty text")
            arguments["element_token"] = element_token
        return self._call_tool("press_key", arguments, timeout_s=timeout_s)

    def scroll(
        self,
        *,
        pid: int,
        window_id: int,
        direction: str,
        amount: int = 3,
        by: str = "line",
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        if direction not in ("up", "down", "left", "right"):
            raise DesktopConfigurationError("scroll direction is invalid")
        if by not in ("line", "page"):
            raise DesktopConfigurationError("scroll granularity is invalid")
        amount_value = _require_int(amount, label="amount", minimum=1)
        if amount_value > 50:
            raise DesktopConfigurationError("scroll amount is out of range")
        arguments: dict[str, Any] = {
            "pid": _require_int(pid, label="pid", minimum=1),
            "window_id": _require_int(window_id, label="window_id", minimum=1),
            "direction": direction,
            "amount": amount_value,
            "by": by,
            "delivery_mode": "background",
            "session": self.session_label,
        }
        return self._call_tool("scroll", arguments, timeout_s=timeout_s)

    def zoom(
        self,
        *,
        pid: int,
        window_id: int,
        x1: int | float,
        y1: int | float,
        x2: int | float,
        y2: int | float,
        timeout_s: float | None = None,
    ) -> CuaToolResult:
        if "zoom" not in self._active_tools:
            raise DesktopUnavailable("zoom is not supported by the pinned CUA driver")
        arguments: dict[str, Any] = {
            "pid": _require_int(pid, label="pid", minimum=1),
            "window_id": _require_int(window_id, label="window_id", minimum=1),
            "session": self.session_label,
        }
        for key, value in (("x1", x1), ("y1", y1), ("x2", x2), ("y2", y2)):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise DesktopConfigurationError("zoom coordinates must be finite numbers")
            arguments[key] = value
        return self._call_tool("zoom", arguments, timeout_s=timeout_s)


def _parse_tool_result(tool: str, result: Any) -> CuaToolResult:
    if not isinstance(result, dict):
        raise CuaProtocolError("tools/call result must be an object")
    is_error_raw = result.get("isError")
    if is_error_raw is not None and type(is_error_raw) is not bool:
        raise CuaProtocolError("tools/call isError must be boolean")
    is_error = is_error_raw is True
    content = result.get("content", [])
    if not isinstance(content, list):
        raise CuaProtocolError("tools/call content must be an array")
    texts: list[str] = []
    images: list[CuaImage] = []
    for block in content:
        if not isinstance(block, Mapping):
            raise CuaProtocolError("tools/call content block must be an object")
        kind = block.get("type")
        if kind == "text":
            text_value = block.get("text")
            if not isinstance(text_value, str):
                raise CuaProtocolError("text content block must contain text")
            texts.append(text_value)
        elif kind == "image":
            mime = block.get("mimeType")
            data_b64 = block.get("data")
            if not isinstance(mime, str) or not mime.startswith("image/"):
                raise CuaProtocolError("image content block has invalid mimeType")
            if not isinstance(data_b64, str):
                raise CuaProtocolError("image content block has no base64 data")
            try:
                raw = base64.b64decode(data_b64.encode("ascii"), validate=True)
            except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
                raise CuaProtocolError("image content block has invalid base64") from exc
            images.append(CuaImage(mime_type=mime, data=raw))
    structured_raw = result.get("structuredContent")
    if structured_raw is None:
        structured: dict[str, Any] = {}
    elif isinstance(structured_raw, dict):
        structured = dict(structured_raw)
    else:
        raise CuaProtocolError("structuredContent must be an object when present")
    refusal_code: str | None = None
    error_code: str | None = None
    refusal = structured.get("refusal")
    if isinstance(refusal, Mapping) and isinstance(refusal.get("code"), str):
        refusal_code = refusal["code"]
    structured_code = structured.get("code")
    if not isinstance(structured_code, str):
        structured_code = None
    status = structured.get("status")
    effect_value = structured.get("effect")
    effect = effect_value if isinstance(effect_value, str) else None
    if refusal_code is None and (status == "refused" or effect == "refused") and structured_code:
        refusal_code = structured_code
    if refusal_code is None and structured_code is not None:
        error_code = structured_code
    if is_error and refusal_code is None and error_code is None:
        error_code = "tool_error"
    ok = (
        not is_error
        and refusal_code is None
        and error_code is None
        and status != "refused"
        and effect != "refused"
    )
    if images:
        width = structured.get("width")
        height = structured.get("height")
        images = [
            CuaImage(
                mime_type=image.mime_type,
                data=image.data,
                width=width if type(width) is int else None,
                height=height if type(height) is int else None,
            )
            for image in images
        ]
    text = "\n".join(texts)
    if len(text) > 8192:
        text = text[:8192]
    return CuaToolResult(
        tool=tool,
        ok=ok,
        structured=structured,
        text=text,
        images=tuple(images),
        refusal_code=refusal_code,
        error_code=error_code,
        effect=effect,
    )


def _desktop_error_for(code: ErrorCode, message: str) -> DesktopError:
    if code == ErrorCode.STALE:
        return DesktopStaleError(message)
    if code == ErrorCode.AMBIGUOUS:
        return DesktopAmbiguousError(message)
    if code == ErrorCode.BLOCKED:
        return DesktopBlockedError(message)
    if code == ErrorCode.MISMATCH:
        return DesktopMismatchError(message)
    if code == ErrorCode.TIMEOUT:
        return DesktopTimeout(message)
    if code == ErrorCode.UNAVAILABLE:
        return DesktopUnavailable(message)
    if code == ErrorCode.REFUSAL:
        return DesktopActionError(message)
    return DesktopConfigurationError(message)


def _max_effect(first: Effect, second: Effect) -> Effect:
    rank = {
        Effect.READ: 0,
        Effect.DRAFT: 1,
        Effect.COMMIT: 2,
        Effect.DENY: 3,
    }
    return first if rank[first] >= rank[second] else second


def _same_intent(first: Intent, second: Intent) -> bool:
    return first.model_dump(mode="json") == second.model_dump(mode="json")


_INPUT_TOOLS = {
    StepOp.CLICK: "click",
    StepOp.POINT: "click",
    StepOp.FILL: "type_text",
    StepOp.PRESS: "press_key",
    StepOp.SCROLL: "scroll",
}


def _ok_result(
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


def _refused_result(intent: Intent, code: ErrorCode) -> Result:
    return Result(
        action_id=intent.action_id,
        status=ResultStatus.REFUSED,
        code=code,
        effect=ResultEffect.NONE,
        evidence_ref=None,
    )


def _possible_result(intent: Intent, code: ErrorCode) -> Result:
    return Result(
        action_id=intent.action_id,
        status=ResultStatus.UNKNOWN,
        code=code,
        effect=ResultEffect.POSSIBLE,
        evidence_ref=None,
    )


def _check_id(check: Check) -> str:
    candidate = f"{check.reader}.{check.field}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", candidate):
        return candidate
    payload = check.model_dump(mode="json")
    digest = canonical_digest(payload)[:16]
    return "check." + digest


def _evidence_ref(snapshot_id: str, field: str) -> str:
    cleaned_snapshot = re.sub(r"[^A-Za-z0-9_.:-]", "_", snapshot_id)[:48]
    cleaned_field = re.sub(r"[^A-Za-z0-9_.:-]", "_", field)[:48]
    return f"desktop-{cleaned_snapshot}-{cleaned_field}"[:128]


@dataclass(frozen=True)
class DesktopReadContext:
    """Trusted reader context for one desktop check."""

    scope: Scope
    task: Task
    driver: CuaDriver
    window: WindowInfo
    clock_ns: Any


class DesktopReader:
    """Independent fresh-window-state reader for desktop checks."""

    async def read(
        self,
        check: Check,
        context: DesktopReadContext,
        deadline: int,
    ) -> Verdict:
        if not isinstance(check, Check):
            raise ContractError("check must be a Check")
        now_ns = context.driver.controller.now_ns()
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        if deadline <= now_ns:
            raise DesktopTimeout("check deadline elapsed")
        if not check.subject.startswith("desktop:"):
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=_check_id(check),
                evidence_ref=None,
                observed_ns=now_ns,
            )
        fields, unknown_fields, snapshot_id = context.driver._read_reader_fields(
            context.scope, context.window, deadline
        )
        state = _evaluate_check(check, fields, unknown_fields, context.task)
        evidence = (
            _evidence_ref(snapshot_id, check.field) if state != VerdictState.UNKNOWN else None
        )
        return Verdict(
            state=state,
            check_id=_check_id(check),
            evidence_ref=evidence,
            observed_ns=context.driver.controller.now_ns(),
        )


def _evaluate_check(
    check: Check,
    fields: Mapping[str, JsonScalar],
    unknown_fields: frozenset[str],
    task: Task,
) -> VerdictState:
    if check.field not in fields or check.field in unknown_fields:
        return VerdictState.UNKNOWN
    value = fields[check.field]
    expected: JsonScalar | None = None
    if check.expected_slot is not None:
        slot = task.slots.get(check.expected_slot)
        if slot is None:
            return VerdictState.UNKNOWN
        expected = slot.value
    if check.op == CheckOp.EXISTS:
        return VerdictState.PASS if value is not None and value != "" else VerdictState.FAIL
    if check.op == CheckOp.ABSENT:
        return VerdictState.PASS if value is None or value == "" else VerdictState.FAIL
    if check.op == CheckOp.EQ:
        if value is None or expected is None:
            return VerdictState.FAIL
        if isinstance(value, bool) != isinstance(expected, bool):
            return VerdictState.FAIL
        return VerdictState.PASS if value == expected else VerdictState.FAIL
    if check.op == CheckOp.CONTAINS:
        if value is None or expected is None:
            return VerdictState.FAIL
        if isinstance(value, str):
            return VerdictState.PASS if str(expected) in value else VerdictState.FAIL
        return VerdictState.FAIL
    return VerdictState.UNKNOWN  # type: ignore[unreachable]


@dataclass(frozen=True)
class ParsedWindowState:
    result: CuaToolResult
    snapshot: Snapshot
    transform: FrameTransform | None
    metrics: WindowMetrics | None
    raw_image: RawImage | None
    elements: tuple[Mapping[str, Any], ...]
    observations: tuple[Mapping[str, Any], ...]
    structured: Mapping[str, Any]


@dataclass(frozen=True)
class StoredFrame:
    frame_id: str
    frame: Frame
    transform: FrameTransform
    metrics: WindowMetrics
    raw_image: RawImage | None


@dataclass(frozen=True)
class BoundIntent:
    intent: Intent
    observation_id: str
    window: WindowInfo
    layout: DisplayLayout
    session_fingerprint: str
    window_key: tuple[int, int]
    snapshot_id: str
    handle: ElementHandle | None
    target_spec: DesktopTarget | None
    operation_id: str | None
    operation_read_only: bool
    checks: tuple[Check, ...]
    slot_bindings: Mapping[str, str]
    frame_id: str | None = None
    frame_transform: FrameTransform | None = None
    pixel_region: PixelRegion | None = None
    point_image: tuple[int, int] | None = None
    driver_point: tuple[int, int] | None = None
    expected_text: str | None = None
    key_name: str | None = None
    scroll_delta: int | None = None


class CuaDriver:
    """Scoped Linux X11 / shared CUA Driver implementing the Driver protocol."""

    def __init__(
        self,
        *,
        probe: PlatformProbe | None = None,
        display: str | None = None,
        profile: DesktopProfile | str | Path | None = None,
        policy_profile: PolicyProfile | str | Path | None = None,
        client: CuaClient | None = None,
        manifest: CuaManifest | None = None,
        executable: str | Path | None = None,
        controller: StopController | None = None,
        authority: PermitAuthority | None = None,
        clock: Clock | None = None,
        registry: DesktopRegistry | None = None,
        readers: Mapping[str, DesktopReader] | None = None,
        start_watcher: bool = True,
        watcher_virtual_devices: Iterable[Any] | None = None,
        expected_motion: Any = None,
        session_label: str | None = None,
        run_id: str | None = None,
        assertion_wait_ms: int = 3000,
        mcp_timeout_s: float = 8.0,
        capability_ttl_s: float = 1.0,
        temp_root: str | Path | None = None,
    ) -> None:
        if type(assertion_wait_ms) is not int or assertion_wait_ms <= 0:
            raise DesktopConfigurationError("assertion_wait_ms must be positive")
        if type(mcp_timeout_s) not in (int, float) or mcp_timeout_s <= 0:
            raise DesktopConfigurationError("mcp_timeout_s must be positive")
        if type(capability_ttl_s) not in (int, float) or capability_ttl_s < 0:
            raise DesktopConfigurationError("capability_ttl_s must be non-negative")
        if profile is None:
            loaded_profile = load_desktop_profile()
        elif isinstance(profile, DesktopProfile):
            loaded_profile = profile
        else:
            loaded_profile = load_desktop_profile(profile)
        self.profile = loaded_profile
        if policy_profile is None:
            loaded_policy = load_profile(loaded_profile.path)
        elif isinstance(policy_profile, PolicyProfile):
            loaded_policy = policy_profile
        else:
            loaded_policy = load_profile(policy_profile)
        self.policy_profile = loaded_policy
        self._manifest = (manifest or loaded_profile.manifest).for_host()
        self._client = client
        self._explicit_executable = executable
        self._display = display
        self._probe = probe
        if controller is not None and not isinstance(controller, StopController):
            raise DesktopConfigurationError("controller must be a StopController")
        self.controller: StopController = (
            controller if controller is not None else StopController(clock=clock)
        )
        if authority is not None:
            if not isinstance(authority, PermitAuthority):
                raise DesktopConfigurationError("authority must be a PermitAuthority")
            if authority.controller is not self.controller:
                raise DesktopConfigurationError("authority belongs to another controller")
            self.authority = authority
        else:
            self.authority = PermitAuthority(self.controller, clock=clock)
        self.registry = registry or DesktopRegistry(loaded_profile)
        self.readers: dict[str, DesktopReader] = dict(readers or {})
        if "desktop_reader" not in self.readers and "desktop_reader" in loaded_profile.readers:
            self.readers["desktop_reader"] = DesktopReader()
        self.run_id = run_id or new_uuid4()
        self._session_id = new_uuid4()
        self._session_label = session_label
        self._handles = HandleStore(
            self._session_id,
            max_handles=MAX_HANDLES,
            blocked_field_kinds=loaded_policy.blocked_field_kinds,
            blocked_roles=loaded_policy.blocked_roles,
            blocked_surface_tags=loaded_policy.blocked_surface_tags,
        )
        self._start_watcher = start_watcher
        self._watcher_virtual_devices = watcher_virtual_devices
        self._expected_motion = expected_motion
        self._watcher: InputWatcher | None = None
        self._assertion_wait_ms = assertion_wait_ms
        self._mcp_timeout_s = float(mcp_timeout_s)
        self._capability_ttl_s = float(capability_ttl_s)
        self._temp_root = temp_root
        self._scope: Scope | None = None
        self._task: Task | None = None
        self._current_observation: Observation | None = None
        self._last_window: WindowInfo | None = None
        self._last_layout: DisplayLayout | None = None
        self._last_session_fingerprint: str | None = None
        self._session_scale: float | None = None
        self._frames: dict[str, StoredFrame] = {}
        self._approved_point_anchors: set[str] = set()
        self._bound: dict[str, BoundIntent] = {}
        self._tool_issued: set[str] = set()
        self._server_snapshot_refresh_required = False
        self._caps_cache: PlatformCapabilities | None = None
        self._caps_cache_ns: int = 0
        self._closed = False
        self._started = False

    # -- properties ----------------------------------------------------------
    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def handles(self) -> HandleStore:
        return self._handles

    @property
    def watcher(self) -> InputWatcher | None:
        return self._watcher

    @property
    def client(self) -> CuaClient:
        if self._client is None:
            raise DesktopUnavailable("CUA MCP client has not been started")
        return self._client

    @property
    def probe(self) -> PlatformProbe:
        if self._probe is None:
            raise DesktopUnavailable("desktop platform probe has not been initialized")
        return self._probe

    @property
    def last_observation(self) -> Observation | None:
        return self._current_observation

    @property
    def last_window(self) -> WindowInfo | None:
        return self._last_window

    @property
    def last_layout(self) -> DisplayLayout | None:
        return self._last_layout

    @property
    def last_snapshot(self) -> Snapshot | None:
        if self._current_observation is None:
            return None
        if self._last_window is None:
            return None
        return self._handles.current(self._last_window.pid, self._last_window.window_id)

    @property
    def local_bindings(self) -> Mapping[str, ElementHandle]:
        snapshot = self.last_snapshot
        if snapshot is None:
            return {}
        return dict(snapshot.by_ref)

    @property
    def watchdog_health(self) -> WatchdogHealth:
        if self._watcher is None:
            return WatchdogHealth(healthy=False, mode="x11", reason="watcher_not_started")
        try:
            return self._watcher.health()
        except Exception:
            return WatchdogHealth(healthy=False, mode="x11", reason="watcher_health_failed")

    @property
    def capabilities(self) -> PlatformCapabilities:
        if self._probe is None:
            return PlatformCapabilities.unavailable(
                platform="uninitialized",
                backend="uninitialized",
                reason="desktop platform probe has not been initialized",
            )
        try:
            return self._probe.capabilities()
        except Exception:
            return PlatformCapabilities.unavailable(
                platform="unknown", backend="unknown", reason="platform probe failed"
            )

    # -- lifecycle -----------------------------------------------------------
    def _require_open(self) -> None:
        if self._closed:
            raise DesktopUnavailable("desktop driver is closed")

    def _now_ns(self) -> int:
        return self.controller.now_ns()

    def _remaining_ms(self, deadline_ns: int) -> int:
        return max(0, (deadline_ns - self._now_ns()) // 1_000_000)

    def _ensure_probe(self) -> PlatformProbe:
        self._require_open()
        if self._probe is None:
            try:
                if self._display is not None:
                    self._probe = create_platform_probe(display=self._display)
                else:
                    self._probe = create_platform_probe()
            except PlatformUnavailable as exc:
                raise DesktopUnavailable(str(exc)) from exc
            except Exception as exc:
                raise DesktopUnavailable("desktop platform probe could not be created") from exc
        return self._probe

    def _live_capabilities(self, *, force: bool) -> PlatformCapabilities:
        probe = self._ensure_probe()
        now = self._now_ns()
        if (
            not force
            and self._caps_cache is not None
            and self._caps_cache.available
            and (now - self._caps_cache_ns) <= int(self._capability_ttl_s * 1_000_000_000)
        ):
            return self._caps_cache
        caps = probe.capabilities()
        self._caps_cache = caps
        self._caps_cache_ns = now
        return caps

    def _require_live(self, *, force: bool = False) -> PlatformCapabilities:
        self._require_open()
        caps = self._live_capabilities(force=force)
        if not caps.available:
            detail = caps.detail or caps.reason or "required desktop capability failed"
            raise DesktopUnavailable(detail)
        if self._watcher is not None:
            health = self.watchdog_health
            if not health.healthy:
                raise DesktopUnavailable(health.reason or "input watcher is unhealthy")
        elif self._start_watcher:
            raise DesktopUnavailable("input watcher was not started")
        return caps

    def _ensure_watcher(self) -> None:
        if self._watcher is not None or not self._start_watcher:
            return
        probe = self._ensure_probe()
        try:
            kwargs: dict[str, Any] = {}
            if self._watcher_virtual_devices is not None:
                kwargs["virtual_devices"] = self._watcher_virtual_devices
            if self._expected_motion is not None:
                kwargs["expected_motion"] = self._expected_motion
            watcher = probe.watch_input(self.controller, **kwargs)
        except Exception as exc:
            raise DesktopUnavailable(f"input watcher could not be started: {exc}") from exc
        if not isinstance(watcher, InputWatcher):
            raise DesktopUnavailable("platform probe returned an unsupported input watcher")
        if not watcher.health().healthy:
            with contextlib.suppress(Exception):
                watcher.close()
            raise DesktopUnavailable("input watcher did not become healthy")
        self._watcher = watcher

    def _ensure_client(self) -> CuaClient:
        if self._client is not None:
            if self._client.dead:
                raise CuaSessionLost("CUA MCP session is no longer alive")
            return self._client
        client = CuaClient(
            self._manifest,
            executable=self._explicit_executable,
            session_label=self._session_label,
            temp_root=self._temp_root,
        )
        try:
            client.start()
        except DesktopError:
            raise
        except Exception as exc:
            raise DesktopUnavailable("CUA MCP client could not start") from exc
        self._client = client
        return client

    def _ensure_session(self, scope: Scope) -> Scope:
        self._require_open()
        if not isinstance(scope, Scope):
            raise DesktopMismatchError("observe requires a Scope")
        if self._scope is not None and self._scope.id != scope.id:
            raise DesktopMismatchError("scope does not match the active desktop session")
        self._scope = scope
        caps = self._live_capabilities(force=not self._started)
        if not caps.available:
            raise DesktopUnavailable(
                caps.detail or caps.reason or "desktop capability check failed"
            )
        self._ensure_watcher()
        self._require_live(force=False)
        self._ensure_client()
        self._started = True
        return scope

    # -- window authorization/target checks ----------------------------------
    def _authorized(self, scope: Scope, window: WindowInfo) -> bool:
        return window_ref(window.pid, window.window_id) in scope.windows

    def _session_fingerprint(self) -> str:
        probe = self.probe
        getter = getattr(probe, "session_fingerprint", None)
        if callable(getter):
            try:
                value = getter()
                if isinstance(value, str) and value:
                    return value
            except Exception as exc:
                raise DesktopUnavailable("session identity could not be verified") from exc
        payload = {
            "uid": os.getuid(),
            "display": os.environ.get("DISPLAY", ""),
            "session_bus": os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""),
            "accessibility_bus": os.environ.get("AT_SPI_BUS_ADDRESS", ""),
        }
        return canonical_digest(payload)

    def _verify_live_target(
        self,
        window: WindowInfo,
        layout: DisplayLayout,
        session_fingerprint: str,
    ) -> WindowInfo:
        probe = self.probe
        if probe.locked():
            raise DesktopBlockedError("screen is locked or lock state is unverifiable")
        fresh_layout = probe.display_layout()
        if fresh_layout.fingerprint != layout.fingerprint:
            raise DesktopMismatchError("display configuration changed since planning")
        if fresh_layout.rotated:
            raise DesktopBlockedError("rotated display configuration is unsupported")
        if fresh_layout.scale != layout.scale:
            raise DesktopMismatchError("device scale changed since planning")
        if self._session_fingerprint() != session_fingerprint:
            raise DesktopMismatchError("session identity changed since planning")
        verifier = getattr(probe, "verify_dispatch_target", None)
        if callable(verifier):
            try:
                fresh = verifier(
                    window, expected_layout=layout, session_fingerprint=session_fingerprint
                )
            except PlatformBlockedError as exc:
                raise DesktopBlockedError(str(exc)) from exc
            except PlatformMismatchError as exc:
                raise DesktopMismatchError(str(exc)) from exc
            except PlatformUnavailable as exc:
                raise DesktopUnavailable(str(exc)) from exc
            if not isinstance(fresh, WindowInfo):
                raise DesktopMismatchError("platform probe returned no verified foreground window")
            return fresh
        if self.probe.locked():
            raise DesktopBlockedError("screen is locked")
        front = probe.front_window()
        if front is None:
            raise DesktopBlockedError("no verified foreground window")
        if not front.same_identity(window):
            raise DesktopMismatchError("foreground window identity or frame changed")
        if front.modal:
            raise DesktopBlockedError("active modal dialog blocks input")
        return front

    def _blocked_modal_present(self, window: WindowInfo) -> bool:
        lister = getattr(self.probe, "list_windows", None)
        if callable(lister):
            try:
                windows = lister()
            except Exception as exc:
                raise DesktopUnavailable("window list could not be verified") from exc
            for item in windows:
                if item.pid == window.pid and item.modal:
                    return True
        return bool(window.modal)

    # -- CUA state reads -----------------------------------------------------
    def _cua_get_state(
        self,
        pid: int,
        window_id: int,
        deadline_ns: int,
        *,
        include_screenshot: bool,
        retries: int = 1,
    ) -> CuaToolResult:
        remaining_ms = self._remaining_ms(deadline_ns)
        if remaining_ms <= 0:
            raise DesktopTimeout("desktop deadline elapsed before window read")
        client = self.client
        timeout_s = min(self._mcp_timeout_s, max(0.05, remaining_ms / 1000.0))
        cua_timeout_ms = max(100, min(10000, int(remaining_ms)))
        try:
            result = client.get_window_state(
                pid=pid,
                window_id=window_id,
                tree_format="elements",
                include_screenshot=include_screenshot,
                max_image_dimension=0 if include_screenshot else None,
                timeout_ms=cua_timeout_ms,
                timeout_s=timeout_s,
            )
        except CuaTimeoutError as exc:
            raise DesktopTimeout(str(exc)) from exc
        except (CuaSessionLost, CuaProtocolError, CuaRpcError, DesktopError):
            raise
        if not result.ok:
            raw_code = result.refusal_code or result.error_code
            if raw_code in _MUTATION_REFUSAL_CODES and retries > 0:
                self._handles.invalidate(pid, window_id)
                return self._cua_get_state(
                    pid,
                    window_id,
                    deadline_ns,
                    include_screenshot=include_screenshot,
                    retries=retries - 1,
                )
            mapped = cua_error_code(raw_code)
            raise _desktop_error_for(
                mapped, f"CUA get_window_state was refused ({raw_code or 'error'})"
            )
        return result

    def _parse_state(
        self,
        result: CuaToolResult,
        window: WindowInfo,
        layout: DisplayLayout,
        *,
        include_screenshot: bool,
        mutate_handles: bool = True,
    ) -> ParsedWindowState:
        structured = result.structured
        snapshot_id = structured.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not snapshot_id:
            raise DesktopUnavailable("CUA window state is missing snapshot_id")
        raw_window_id = structured.get("window_id")
        if type(raw_window_id) is not int or raw_window_id != window.window_id:
            raise DesktopMismatchError("CUA window state belongs to a different window")
        raw_pid = structured.get("pid")
        if raw_pid is not None and (type(raw_pid) is not int or raw_pid != window.pid):
            raise DesktopMismatchError("CUA window state belongs to a different process")
        state_title = structured.get("window_title")
        if not isinstance(state_title, str):
            raise DesktopMismatchError("CUA window state has no verifiable title")
        if hashlib.sha256(state_title.encode("utf-8")).hexdigest() != window.title_fingerprint:
            raise DesktopMismatchError("window title changed since foreground verification")
        bounds_raw = structured.get("window_bounds")
        if not isinstance(bounds_raw, Mapping):
            raise DesktopMismatchError("CUA window state has no window_bounds")
        bounds_values = [bounds_raw.get(key) for key in ("x", "y", "width", "height")]
        if any(type(value) is not int for value in bounds_values):
            raise DesktopMismatchError("CUA window_bounds is malformed")
        state_bounds = Rect(
            x=int(cast(int, bounds_values[0])),
            y=int(cast(int, bounds_values[1])),
            width=int(cast(int, bounds_values[2])),
            height=int(cast(int, bounds_values[3])),
        )
        if state_bounds != window.bounds:
            raise DesktopMismatchError("window frame changed since foreground verification")
        probe_object = self._probe
        geometry_hook = (
            getattr(probe_object, "snapshot_geometry", None) if probe_object is not None else None
        )
        use_geometry_hook = callable(geometry_hook)
        coordinate_frame: Any = "window"
        if not use_geometry_hook:
            coordinate_frame = structured.get("coordinate_frame")
            if coordinate_frame != "window":
                raise DesktopBlockedError("CUA driver coordinate frame/units are unknown")
            frame_scale = structured.get("frame_scale")
            if frame_scale is not None and (
                isinstance(frame_scale, bool)
                or not isinstance(frame_scale, (int, float))
                or not math.isfinite(float(frame_scale))
                or abs(float(frame_scale) - 1.0) > 1e-6
            ):
                raise DesktopBlockedError("resized CUA screenshot has unknown driver scale")
            valid_flag = structured.get("screenshot_frame_valid")
            if valid_flag is False or (include_screenshot and valid_flag is not True):
                raise DesktopBlockedError("CUA screenshot frame validity could not be established")
        elements_raw = structured.get("elements")
        if elements_raw is None:
            elements_raw = []
        if not isinstance(elements_raw, list):
            raise DesktopUnavailable("CUA window state elements malformed")
        observations_raw = structured.get("observations")
        if observations_raw is None:
            observations_raw = []
        if not isinstance(observations_raw, list):
            raise DesktopUnavailable("CUA window state observations malformed")
        elements = tuple(item for item in elements_raw if isinstance(item, Mapping))
        observations = tuple(item for item in observations_raw if isinstance(item, Mapping))
        raw_image: RawImage | None = None
        screenshot_width = structured.get("screenshot_width")
        screenshot_height = structured.get("screenshot_height")
        if include_screenshot:
            if len(result.images) != 1:
                raise DesktopBlockedError("CUA window screenshot is missing or ambiguous")
            image = result.images[0]
            if image.mime_type != "image/png":
                raise DesktopBlockedError("CUA window screenshot has an unknown mime type")
            try:
                raw_image = decode_png(image.data)
            except Exception as exc:
                raise DesktopBlockedError("CUA window screenshot could not be decoded") from exc
            if (
                type(screenshot_width) is not int
                or type(screenshot_height) is not int
                or raw_image.width != screenshot_width
                or raw_image.height != screenshot_height
            ):
                raise DesktopBlockedError("CUA screenshot dimensions do not match metadata")
        else:
            if type(screenshot_width) is not int:
                screenshot_width = window.bounds.width
            if type(screenshot_height) is not int:
                screenshot_height = window.bounds.height
        if (
            type(screenshot_width) is not int
            or type(screenshot_height) is not int
            or screenshot_width <= 0
            or screenshot_height <= 0
        ):
            raise DesktopBlockedError("CUA screenshot dimensions are invalid")
        driver_width = state_bounds.width
        driver_height = state_bounds.height
        if use_geometry_hook:
            assert geometry_hook is not None
            try:
                geometry = geometry_hook(
                    structured=structured,
                    window=window,
                    layout=layout,
                    raw_image=raw_image,
                    include_screenshot=include_screenshot,
                )
            except PlatformBlockedError as exc:
                raise DesktopBlockedError(str(exc)) from exc
            except PlatformMismatchError as exc:
                raise DesktopMismatchError(str(exc)) from exc
            except PlatformUnavailable as exc:
                raise DesktopUnavailable(str(exc)) from exc
            if not isinstance(geometry, Mapping):
                raise DesktopUnavailable("platform snapshot geometry hook returned no geometry")
            geometry_values = [
                geometry.get("screenshot_width"),
                geometry.get("screenshot_height"),
                geometry.get("driver_width"),
                geometry.get("driver_height"),
            ]
            if any(type(value) is not int or value <= 0 for value in geometry_values):
                raise DesktopBlockedError("platform snapshot geometry is malformed")
            screenshot_width = cast(int, geometry_values[0])
            screenshot_height = cast(int, geometry_values[1])
            driver_width = cast(int, geometry_values[2])
            driver_height = cast(int, geometry_values[3])
            if geometry.get("coordinate_frame") != "window" or (
                geometry.get("screenshot_frame_valid") is not True
            ):
                raise DesktopBlockedError("platform snapshot coordinate frame is unverified")
            coordinate_frame = "window"
        else:
            if screenshot_width != driver_width or screenshot_height != driver_height:
                raise DesktopBlockedError(
                    "screenshot pixels and driver coordinate extent differ; unknown driver units"
                )
            if (
                include_screenshot
                and raw_image is not None
                and (raw_image.width != driver_width or raw_image.height != driver_height)
            ):
                raise DesktopBlockedError("screenshot extent differs from window driver extent")
        total_raw = structured.get("total_element_count", len(elements))
        total_elements = total_raw if type(total_raw) is int and total_raw >= 0 else len(elements)
        truncated = structured.get("truncated") is True
        capture_raw = structured.get("capture_id")
        capture_id = capture_raw if isinstance(capture_raw, str) and capture_raw else None
        if mutate_handles:
            snapshot = self._handles.issue_snapshot(
                pid=window.pid,
                window_id=window.window_id,
                snapshot_id=snapshot_id,
                elements=elements,
                total_elements=total_elements,
                truncated=truncated,
                capture_id=capture_id,
                title=state_title,
                window_width=screenshot_width,
                window_height=screenshot_height,
                driver_width=driver_width,
                driver_height=driver_height,
                scale=layout.scale,
                coordinate_frame=coordinate_frame,
                screenshot_frame_valid=True,
            )
        else:
            # Trusted reads between observation and action must not invalidate
            # the currently issued snapshot/handles in the handle store.
            snapshot = Snapshot(
                session_id=self._session_id,
                pid=window.pid,
                window_id=window.window_id,
                snapshot_id=snapshot_id,
                revision=0,
                capture_id=capture_id,
                title=state_title,
                window_width=screenshot_width,
                window_height=screenshot_height,
                driver_width=driver_width,
                driver_height=driver_height,
                scale=layout.scale,
                coordinate_frame=coordinate_frame,
                screenshot_frame_valid=True,
                handles=(),
                total_elements=total_elements,
                filtered_elements=len(elements),
                truncated=truncated,
            )
        transform: FrameTransform | None = None
        metrics: WindowMetrics | None = None
        if include_screenshot and raw_image is not None:
            transform = FrameTransform(
                window_width=screenshot_width,
                window_height=screenshot_height,
                driver_width=driver_width,
                driver_height=driver_height,
                encoded_width=screenshot_width,
                encoded_height=screenshot_height,
                crop_x=0,
                crop_y=0,
                crop_width=screenshot_width,
                crop_height=screenshot_height,
                scale=layout.scale,
                rotation=0,
                driver_units="window_pixels",
                session_id=self._session_id,
                window_id=window_ref(window.pid, window.window_id),
                snapshot_id=snapshot_id,
            )
            metrics = WindowMetrics(
                session_id=self._session_id,
                window_id=window_ref(window.pid, window.window_id),
                snapshot_id=snapshot_id,
                window_width=screenshot_width,
                window_height=screenshot_height,
                driver_width=driver_width,
                driver_height=driver_height,
                scale=layout.scale,
                rotation=0,
                driver_units="window_pixels",
            )
        return ParsedWindowState(
            result=result,
            snapshot=snapshot,
            transform=transform,
            metrics=metrics,
            raw_image=raw_image,
            elements=elements,
            observations=observations,
            structured=structured,
        )

    def _verify_cua_listing(
        self,
        window: WindowInfo,
        deadline_ns: int,
    ) -> Mapping[str, Any]:
        remaining_ms = self._remaining_ms(deadline_ns)
        if remaining_ms <= 0:
            raise DesktopTimeout("desktop deadline elapsed before window listing")
        timeout_s = min(self._mcp_timeout_s, max(0.05, remaining_ms / 1000.0))
        try:
            result = self.client.list_windows(pid=window.pid, timeout_s=timeout_s)
        except CuaTimeoutError as exc:
            raise DesktopTimeout(str(exc)) from exc
        if not result.ok:
            code = result.refusal_code or result.error_code
            raise _desktop_error_for(
                cua_error_code(code), f"CUA list_windows was refused ({code or 'error'})"
            )
        windows_raw = result.structured.get("windows")
        if not isinstance(windows_raw, list):
            raise CuaProtocolError("CUA list_windows returned malformed data")
        matches: list[Mapping[str, Any]] = []
        for item in windows_raw:
            if not isinstance(item, Mapping):
                continue
            if item.get("window_id") != window.window_id or item.get("pid") != window.pid:
                continue
            matches.append(item)
        if len(matches) != 1:
            raise DesktopMismatchError(
                "CUA window list did not identify the exact foreground window uniquely"
            )
        entry = matches[0]
        title = entry.get("title")
        if not isinstance(title, str) or (
            hashlib.sha256(title.encode("utf-8")).hexdigest() != window.title_fingerprint
        ):
            raise DesktopMismatchError("CUA window list title disagrees with foreground identity")
        bounds = entry.get("bounds")
        if not isinstance(bounds, Mapping):
            bounds = entry
        values = [bounds.get(key) for key in ("x", "y", "width", "height")]
        if any(type(value) is not int for value in values):
            raise DesktopMismatchError("CUA window list bounds are malformed")
        if (
            Rect(
                x=int(cast(int, values[0])),
                y=int(cast(int, values[1])),
                width=int(cast(int, values[2])),
                height=int(cast(int, values[3])),
            )
            != window.bounds
        ):
            raise DesktopMismatchError("CUA window list bounds disagree with foreground frame")
        return entry

    # -- observation ---------------------------------------------------------
    async def observe(self, scope: Scope, deadline: int) -> Observation:
        self._require_open()
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        self.controller.require_active(self.controller.epoch)
        if self._remaining_ms(deadline) <= 0:
            raise DesktopTimeout("observation deadline elapsed")
        return self._observe_sync(scope, deadline)

    def _observe_sync(self, scope: Scope, deadline_ns: int) -> Observation:
        self._ensure_session(scope)
        self._require_live(force=False)
        probe = self.probe
        if probe.locked():
            raise DesktopBlockedError("screen is locked or lock state is unverifiable")
        front = probe.front_window()
        if front is None:
            raise DesktopUnavailable("no verified foreground window")
        if not self._authorized(scope, front):
            raise DesktopBlockedError("foreground window is not authorized by scope.windows")
        if self._blocked_modal_present(front):
            raise DesktopBlockedError("a modal window blocks the desktop surface")
        layout = probe.display_layout()
        if layout.rotated:
            raise DesktopBlockedError("rotated display configuration is unsupported")
        if not layout.known_units:
            raise DesktopUnavailable("display coordinate units are unknown")
        session_fp = self._session_fingerprint()
        if self._last_layout is not None:
            if layout.fingerprint != self._last_layout.fingerprint:
                self._invalidate_all()
                raise DesktopMismatchError("display configuration changed")
            if self._session_scale is not None and layout.scale != self._session_scale:
                self._invalidate_all()
                raise DesktopMismatchError("device scale changed")
        if (
            self._last_session_fingerprint is not None
            and session_fp != self._last_session_fingerprint
        ):
            self._invalidate_all()
            raise DesktopMismatchError("session identity changed")
        self._verify_cua_listing(front, deadline_ns)
        result = self._cua_get_state(
            front.pid,
            front.window_id,
            deadline_ns,
            include_screenshot=True,
        )
        parsed = self._parse_state(result, front, layout, include_screenshot=True)
        self._server_snapshot_refresh_required = False
        assert parsed.transform is not None and parsed.metrics is not None
        if parsed.snapshot.revision == 0 and self._last_window is not None:
            # Re-observe after invalidation resets revision only per store; keep monotonic
            # observation revisions through the handle store snapshot but never reuse ids.
            pass
        frame_id = f"fr-{parsed.snapshot.revision}-{new_uuid4().replace('-', '')[:8]}"
        frame = Frame(
            v=1,
            id=frame_id,
            encoded_width=parsed.transform.encoded_width,
            encoded_height=parsed.transform.encoded_height,
            crop_origin=[parsed.transform.crop_x, parsed.transform.crop_y],
            source_width=parsed.transform.window_width,
            source_height=parsed.transform.window_height,
            window_id=window_ref(front.pid, front.window_id),
            scale=float(layout.scale),
        )
        self._frames[frame_id] = StoredFrame(
            frame_id=frame_id,
            frame=frame,
            transform=parsed.transform,
            metrics=parsed.metrics,
            raw_image=parsed.raw_image,
        )
        nodes: list[Node] = []
        for handle in parsed.snapshot.handles:
            nodes.append(handle.to_node())
        surface_id = f"win-{front.window_id}"
        observation_id = f"o{parsed.snapshot.revision}-{new_uuid4().replace('-', '')[:8]}"
        observed_ns = self.controller.now_ns()
        facts: dict[str, JsonScalar] = {
            "title": mask_text(front.title),
            "focused": True,
            "modal_open": False,
            "revision": parsed.snapshot.revision,
            "scale": float(layout.scale),
            "count": len(nodes),
        }
        observation = Observation(
            v=1,
            id=observation_id,
            run_id=self.run_id,
            lane=Lane.DESKTOP,
            scope_id=scope.id,
            surface=surface_id,
            revision=parsed.snapshot.revision,
            observed_ns=observed_ns,
            nodes=nodes,
            facts=facts,
            frame_id=frame_id,
        )
        self._last_window = front
        self._last_layout = layout
        self._last_session_fingerprint = session_fp
        self._session_scale = layout.scale
        self._current_observation = observation
        self.controller.note_observation(observation)
        return observation

    def _invalidate_all(self) -> None:
        self._handles.invalidate_all()
        self._frames.clear()
        self._approved_point_anchors.clear()
        self._current_observation = None
        self._bound.clear()

    def invalidate_session_state(self) -> int:
        """Public stop-boundary hook: invalidate handles/frames and require fresh session."""
        invalidated = int(self._handles.invalidate_all())
        self._frames.clear()
        self._approved_point_anchors.clear()
        self._current_observation = None
        self._bound.clear()
        self._last_window = None
        self._last_layout = None
        self._last_session_fingerprint = None
        self._session_scale = None
        self._scope = None
        self._task = None
        self._caps_cache = None
        self._started = False
        self._session_id = new_uuid4()
        self._handles = HandleStore(
            self._session_id,
            max_handles=MAX_HANDLES,
            blocked_field_kinds=self.policy_profile.blocked_field_kinds,
            blocked_roles=self.policy_profile.blocked_roles,
            blocked_surface_tags=self.policy_profile.blocked_surface_tags,
        )
        return invalidated

    # -- resolve and policy --------------------------------------------------
    def _effect_for_bound(
        self,
        spec: DesktopTarget,
        op: StepOp,
        bindings: Mapping[str, JsonScalar],
        opdef: DesktopOperation,
    ) -> Effect:
        if op == StepOp.FILL:
            effect = spec.fill_effect
            if effect is None:
                effect = Effect.DRAFT if spec.reversible else Effect.COMMIT
            if effect == Effect.DRAFT and not (
                spec.reversible and opdef.effect == Effect.DRAFT and opdef.reversible
            ):
                raise DesktopActionError(
                    "fill draft requires a reversible registered draft operation"
                )
            return effect
        if op == StepOp.CLICK:
            effect = spec.click_effect
            return effect if effect is not None else Effect.COMMIT
        if op == StepOp.PRESS:
            effect = spec.press_effect
            if effect is None:
                effect = opdef.effect if opdef.effect != Effect.DENY else Effect.COMMIT
            key = bindings.get("key")
            if key == "Enter":
                if not spec.form_submit:
                    raise DesktopActionError("form submission is not authorized for this target")
                effect = _max_effect(effect, Effect.COMMIT)
            return effect
        if op == StepOp.SCROLL:
            return opdef.effect
        return Effect.COMMIT

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self._require_open()
        self.controller.require_active(self.controller.epoch)
        if not isinstance(step, Step):
            raise ContractError("step must be a Step")
        if not isinstance(obs, Observation):
            raise ContractError("obs must be an Observation")
        if not isinstance(task, Task):
            raise ContractError("task must be a Task")
        if self._scope is None or self._last_window is None or self._last_layout is None:
            raise DesktopUnavailable("driver has no active observed session")
        if self._current_observation is None or obs.id != self._current_observation.id:
            raise StaleObservationError("observation handle is not current")
        if obs.scope_id != self._scope.id or task.scope_id != self._scope.id:
            raise MismatchError("observation, task and scope differ")
        if self._last_session_fingerprint is None:
            raise DesktopUnavailable("session identity is unavailable")
        self._task = task
        window = self._last_window
        layout = self._last_layout
        window_key = (window.pid, window.window_id)
        snapshot = self._handles.current(window.pid, window.window_id)
        if snapshot is None:
            raise DesktopStaleError("window snapshot is no longer current")
        bindings: dict[str, JsonScalar] = {}
        for arg in step.args:
            slot = task.slots.get(arg.slot)
            if slot is not None:
                bindings[arg.name] = slot.value
        slot_bindings = {arg.name: arg.slot for arg in step.args}
        handle: ElementHandle | None = None
        spec: DesktopTarget | None = None
        operation_id: str | None = None
        operation_read_only = True
        point_region: PixelRegion | None = None
        point_image: tuple[int, int] | None = None
        driver_point: tuple[int, int] | None = None
        frame_id: str | None = None
        frame_transform: FrameTransform | None = None
        expected_text: str | None = None
        key_name: str | None = None
        scroll_delta: int | None = None

        if step.op == StepOp.INSPECT:
            if step.target != obs.surface and step.target != obs.frame_id:
                handle = self._handles.require_handle(step.target, window_key)
            effect = Effect.READ
        elif step.op == StepOp.POINT:
            if step.target != obs.frame_id or obs.frame_id is None:
                raise DesktopActionError("point must target the issued observation frame")
            frame_id = obs.frame_id
            stored = self._frames.get(frame_id)
            if stored is None or stored.transform is None:
                raise DesktopStaleError("frame metadata is not available for point input")
            if stored.transform.snapshot_id != snapshot.snapshot_id:
                raise DesktopStaleError("frame is not from the latest snapshot")
            if frame_id not in self._approved_point_anchors:
                raise DesktopBlockedError(
                    "point input requires a validated fixture anchor before enabling"
                )
            probe_object = self._probe
            point_allowed = (
                getattr(probe_object, "point_input_allowed", None)
                if probe_object is not None
                else None
            )
            if callable(point_allowed):
                try:
                    allowed = bool(point_allowed())
                except Exception as exc:
                    raise DesktopBlockedError(
                        "coordinate input capability could not be verified"
                    ) from exc
                if not allowed:
                    raise DesktopBlockedError(
                        "coordinate clicks require verified injection separation and fixture anchor"
                    )
            if step.x is None or step.y is None:
                raise DesktopActionError("point requires integer x and y")
            try:
                mapped = stored.transform.map_pixel(step.x, step.y)
            except FrameBoundsError as exc:
                raise DesktopActionError(str(exc)) from exc
            point_image = (step.x, step.y)
            driver_point = mapped
            point_region = self.profile.pixel_region(
                window_ref(window.pid, window.window_id), mapped[0], mapped[1]
            )
            if point_region is None:
                raise DesktopBlockedError(
                    "point lies outside every explicitly authorized pixel region"
                )
            operation_id = point_region.operation
            opdef = self.profile.operation(operation_id)
            if opdef is None or not opdef.known_effect or opdef.effect == Effect.DENY:
                raise DesktopActionError("pixel region operation is not registered")
            if operation_id not in task.allow:
                raise DesktopActionError("pixel region operation is not allowed by the task")
            if point_region.requires_task_checks and not task_allows_writes(task):
                raise TaskNotVerifiableError(
                    "point input requires trusted task checks to verify the outcome"
                )
            effect = point_region.effect
            operation_read_only = effect == Effect.READ
            frame_transform = stored.transform
        elif step.op in (StepOp.CLICK, StepOp.FILL, StepOp.PRESS, StepOp.SCROLL):
            handle = self._handles.require_handle(step.target, window_key)
            spec = self.profile.trusted_target(handle)
            if spec is None:
                raise DesktopActionError("control is not authorized by a trusted target definition")
            if step.op.value not in spec.actions:
                raise DesktopActionError("operation is not authorized for this control")
            if spec.operation is None:
                raise DesktopActionError("authorized control has no registered operation")
            operation_id = spec.operation
            opdef = self.profile.operation(operation_id)
            if opdef is None or not opdef.known_effect or opdef.effect == Effect.DENY:
                raise DesktopActionError("operation is not registered with a known effect")
            if self.registry.get_operation(operation_id) is None:
                raise DesktopActionError("registered operation is missing from the registry")
            if operation_id not in task.allow:
                raise DesktopActionError("operation is not allowed by the task")
            if not task_allows_writes(task):
                raise TaskNotVerifiableError(
                    "a task without trusted checks permits observation and inspection only"
                )
            effect = self._effect_for_bound(spec, step.op, bindings, opdef)
            operation_read_only = opdef.read_only or effect == Effect.READ
            if step.op == StepOp.FILL:
                if not handle.editable:
                    raise DesktopActionError("text entry requires an editable control")
                if is_sensitive_control(
                    role=handle.raw_role,
                    label=handle.label,
                    description=handle.description,
                    actions=handle.actions,
                    blocked_field_kinds=self.policy_profile.blocked_field_kinds,
                    blocked_roles=self.policy_profile.blocked_roles,
                    blocked_surface_tags=self.policy_profile.blocked_surface_tags,
                ):
                    raise DesktopActionError("text entry is blocked for sensitive controls")
                if handle.focus_reported and not handle.focused:
                    raise DesktopActionError(
                        "text entry requires a verified focused editable control"
                    )
                value = bindings.get("value")
                if not isinstance(value, str):
                    raise DesktopActionError("fill requires a text slot binding named value")
                if len(value.encode("utf-8")) > 4096:
                    raise DesktopActionError("fill text exceeds the supported bound")
                expected_text = value
            elif step.op == StepOp.PRESS:
                key = bindings.get("key")
                if key not in ("Tab", "Escape", "Enter"):
                    raise DesktopActionError("press key must be Tab, Escape or Enter")
                key_name = str(key)
            elif step.op == StepOp.SCROLL:
                delta = bindings.get("delta")
                if type(delta) is not int or delta == 0 or not (-5 <= delta <= 5):
                    raise DesktopActionError("scroll delta must be a signed 1..5 line delta")
                scroll_delta = delta
        else:
            raise DesktopActionError("operation is not supported by the desktop driver")

        deadline_ns = self._now_ns() + task.deadline_ms * 1_000_000
        if step.op == StepOp.POINT:
            if frame_id is None:
                raise DesktopActionError("point requires a frame")
            stored = self._frames.get(frame_id)
            if stored is None:
                raise DesktopStaleError("frame metadata is unavailable")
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
                frame=stored.frame,
            )
        else:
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
            observation_id=obs.id,
            window=window,
            layout=layout,
            session_fingerprint=self._last_session_fingerprint,
            window_key=window_key,
            snapshot_id=snapshot.snapshot_id,
            handle=handle,
            target_spec=spec,
            operation_id=operation_id,
            operation_read_only=operation_read_only,
            checks=tuple(task.checks),
            slot_bindings=slot_bindings,
            frame_id=frame_id,
            frame_transform=frame_transform,
            pixel_region=point_region,
            point_image=point_image,
            driver_point=driver_point,
            expected_text=expected_text,
            key_name=key_name,
            scroll_delta=scroll_delta,
        )
        return intent

    def policy_surface(
        self,
        observation: Observation,
        scope: Scope,
        intent: Intent,
        task: Task,
    ) -> Surface:
        del task
        if not isinstance(observation, Observation) or not isinstance(scope, Scope):
            raise ContractError("policy_surface requires an Observation and Scope")
        bound = self._bound.get(intent.action_id)
        snapshot = self.last_snapshot
        targets: dict[str, TargetSpec] = {}
        operations: dict[str, OperationSpec] = {}
        if snapshot is not None:
            for ref, handle in snapshot.by_ref.items():
                spec = self.profile.trusted_target(handle)
                opdef = (
                    self.profile.operation(spec.operation)
                    if spec is not None and spec.operation is not None
                    else None
                )
                targets[ref] = TargetSpec(
                    ref=ref,
                    role=handle.role,
                    label=spec.display_text(handle) if spec is not None else handle.label,
                    display_target=(spec.display_text(handle) if spec is not None else None),
                    visible=handle.visible,
                    enabled=handle.enabled,
                    field_kind=spec.field_kind if spec is not None else None,
                    click_effect=spec.click_effect if spec is not None else None,
                    effect=None,
                    tags=spec.tags if spec is not None else frozenset(),
                    form_submit=spec.form_submit if spec is not None else False,
                    autosave=spec.autosave if spec is not None else False,
                    autosave_effect=spec.autosave_effect if spec is not None else None,
                    reversible=spec.reversible if spec is not None else False,
                )
                if spec is not None and spec.operation is not None and opdef is not None:
                    operations[ref] = OperationSpec(
                        id=spec.operation,
                        effect=opdef.effect,
                        reversible=opdef.reversible,
                        known_effect=opdef.known_effect,
                        tags=opdef.tags,
                        role=handle.role,
                        field_kind=spec.field_kind,
                    )
        surface_ref = observation.surface
        targets.setdefault(
            surface_ref,
            TargetSpec(
                ref=surface_ref,
                role="window",
                label="Authorized window",
                display_target="Desktop window",
                visible=True,
                enabled=True,
                effect=Effect.READ,
            ),
        )
        if bound is not None and bound.operation_id is not None:
            opdef = self.profile.operation(bound.operation_id)
            if opdef is not None:
                extra_spec = OperationSpec(
                    id=opdef.id,
                    effect=opdef.effect,
                    reversible=opdef.reversible,
                    known_effect=opdef.known_effect,
                    tags=opdef.tags,
                )
                operations[bound.intent.target] = extra_spec
                if bound.intent.target not in targets:
                    targets[bound.intent.target] = TargetSpec(
                        ref=bound.intent.target,
                        role="region" if bound.pixel_region is not None else "window",
                        label=(
                            bound.pixel_region.id
                            if bound.pixel_region is not None
                            else "Authorized window"
                        ),
                        display_target=(
                            bound.pixel_region.id
                            if bound.pixel_region is not None
                            else "Desktop window"
                        ),
                        visible=True,
                        enabled=True,
                        click_effect=bound.pixel_region.effect
                        if bound.pixel_region is not None
                        else Effect.READ,
                        effect=opdef.effect,
                        tags=opdef.tags,
                        reversible=opdef.reversible,
                    )
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.DESKTOP,
            surface=surface_ref,
            targets=targets,
            operations=operations,
            profile=self.policy_profile,
            profile_path=self.profile.path,
            controller=self.controller,
            authority=self.authority,
            watchdog=self.watchdog_health,
            physical=True,
            attended=True,
            unattended=False,
            slot_bindings=dict(bound.slot_bindings) if bound is not None else {},
            resource_version=observation.revision,
            tags=frozenset(),
        )

    # -- dispatch/execution --------------------------------------------------
    def _read_window_state(
        self,
        window: WindowInfo,
        layout: DisplayLayout,
        deadline_ns: int,
        *,
        include_screenshot: bool,
    ) -> ParsedWindowState:
        result = self._cua_get_state(
            window.pid,
            window.window_id,
            deadline_ns,
            include_screenshot=include_screenshot,
        )
        return self._parse_state(result, window, layout, include_screenshot=include_screenshot)

    def _rebind_handle(
        self,
        bound: BoundIntent,
        handle: ElementHandle,
        deadline_ns: int,
    ) -> ElementHandle:
        current = self._handles.handle(handle.ref, bound.window_key)
        if (
            current is not None
            and current.element_token == handle.element_token
            and current.snapshot_id == handle.snapshot_id
        ):
            return handle
        self._handles.invalidate(bound.window.pid, bound.window.window_id)
        self._current_observation = None
        self._read_window_state(bound.window, bound.layout, deadline_ns, include_screenshot=False)
        rebound = self._handles.unique_stable_match(
            pid=bound.window.pid,
            window_id=bound.window.window_id,
            role=handle.role,
            label=handle.label,
            screenshot_bounds=handle.screenshot_bounds,
        )
        if rebound is None:
            raise DesktopStaleError(
                "handle could not be rebound to a unique stable control identity"
            )
        return rebound

    def _refresh_control_token(
        self,
        bound: BoundIntent,
        handle: ElementHandle,
        deadline_ns: int,
    ) -> ElementHandle:
        """Bind the freshest CUA element token for the same stable control.

        A trusted read between planning and input refreshes the server-side
        snapshot.  This re-reads the exact window and only accepts one unique
        visible/enabled control with the same role, label and bounds.
        """
        self._current_observation = None
        self._read_window_state(
            bound.window,
            bound.layout,
            deadline_ns,
            include_screenshot=True,
        )
        self._server_snapshot_refresh_required = False
        rebound = self._handles.unique_stable_match(
            pid=bound.window.pid,
            window_id=bound.window.window_id,
            role=handle.role,
            label=handle.label,
            screenshot_bounds=handle.screenshot_bounds,
        )
        if (
            rebound is None
            or not rebound.visible
            or not rebound.enabled
            or not rebound.element_token
        ):
            raise DesktopStaleError("control could not be uniquely rebound before desktop input")
        return rebound

    def _child_timeout_s(self, deadline_ns: int) -> float:
        remaining_ms = self._remaining_ms(deadline_ns)
        if remaining_ms <= 0:
            raise DesktopTimeout("desktop action deadline elapsed before input")
        return max(0.05, min(self._mcp_timeout_s, remaining_ms / 1000.0))

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        self._require_open()
        if not isinstance(intent, Intent):
            raise ContractError("intent must be an Intent")
        bound = self._bound.pop(intent.action_id, None)
        if bound is None:
            return _refused_result(intent, ErrorCode.REFUSAL)
        if not _same_intent(bound.intent, intent):
            return _refused_result(intent, ErrorCode.MISMATCH)
        if not isinstance(permit, SafetyPermit):
            return _refused_result(intent, ErrorCode.REFUSAL)
        gate = DispatchGate(self.controller, self.authority)

        async def _run() -> Result:
            return await asyncio.to_thread(self._execute, intent, bound)

        try:
            result: Result = await gate.handoff_async(intent, permit, _run)
            return result
        except StopRequested:
            return self._dispatch_exception_result(intent, bound, ErrorCode.INTERRUPTED)
        except (PermitError, ApprovalError, PolicyDenied, SafetyError):
            return _refused_result(intent, ErrorCode.REFUSAL)
        except DesktopTimeout:
            return self._dispatch_exception_result(intent, bound, ErrorCode.TIMEOUT)
        except DesktopBlockedError:
            return self._dispatch_exception_result(intent, bound, ErrorCode.BLOCKED)
        except DesktopAmbiguousError:
            return self._dispatch_exception_result(intent, bound, ErrorCode.AMBIGUOUS)
        except DesktopStaleError:
            return self._dispatch_exception_result(intent, bound, ErrorCode.STALE)
        except DesktopMismatchError:
            return self._dispatch_exception_result(intent, bound, ErrorCode.MISMATCH)
        except DesktopActionError:
            return self._dispatch_exception_result(intent, bound, ErrorCode.REFUSAL)
        except DesktopUnavailable:
            return self._dispatch_exception_result(intent, bound, ErrorCode.UNAVAILABLE)
        except DeskAgentError as exc:
            code = exc.code if exc.code != ErrorCode.OK else ErrorCode.UNCERTAIN
            return self._dispatch_exception_result(intent, bound, code)
        except Exception:
            return self._dispatch_exception_result(intent, bound, ErrorCode.UNCERTAIN)
        finally:
            self._tool_issued.discard(intent.action_id)

    def _dispatch_exception_result(
        self,
        intent: Intent,
        bound: BoundIntent,
        code: ErrorCode,
    ) -> Result:
        if self._mutation_issued(intent):
            self._invalidate_uncertain_state(bound.window)
            return _possible_result(intent, code)
        return _refused_result(intent, code)

    def _invalidate_uncertain_state(self, window: WindowInfo | None = None) -> None:
        if window is not None:
            self._handles.invalidate(window.pid, window.window_id)
        else:
            self._handles.invalidate_all()
        self._current_observation = None
        self._frames.clear()
        self._approved_point_anchors.clear()

    def _uncertain_finish(
        self,
        intent: Intent,
        bound: BoundIntent,
        code: ErrorCode,
    ) -> Result:
        self._invalidate_uncertain_state(bound.window)
        return _possible_result(intent, code)

    def _mutation_issued(self, intent: Intent) -> bool:
        return intent.action_id in self._tool_issued

    def _before_input_recheck(
        self,
        intent: Intent,
        bound: BoundIntent,
    ) -> WindowInfo:
        self.controller.require_active(intent.epoch)
        self._require_live(force=True)
        if self.probe.locked():
            raise DesktopBlockedError("screen is locked or lock state is unverifiable")
        fresh = self._verify_live_target(bound.window, bound.layout, bound.session_fingerprint)
        if self._scope is None or not self._authorized(self._scope, fresh):
            raise DesktopBlockedError("window is no longer authorized by scope")
        if self._blocked_modal_present(fresh):
            raise DesktopBlockedError("active modal window blocks input")
        self._verify_cua_listing(fresh, intent.deadline_ns)
        self.controller.require_active(intent.epoch)
        return fresh

    def _after_mutation_readback(
        self,
        intent: Intent,
        bound: BoundIntent,
    ) -> ParsedWindowState:
        try:
            return self._read_window_state(
                bound.window, bound.layout, intent.deadline_ns, include_screenshot=False
            )
        except DesktopTimeout as exc:
            raise DesktopTimeout("read-back timed out after input was issued") from exc

    def _fresh_fill_focus_handle(
        self,
        intent: Intent,
        bound: BoundIntent,
        handle: ElementHandle,
        fresh_window: WindowInfo,
    ) -> ElementHandle:
        """Require positive fresh focus evidence for the exact editable control."""
        if handle.focus_reported and not handle.focused:
            raise DesktopBlockedError("target editable control is not focused")
        probe_checker = getattr(self.probe, "focused_control_evidence", None)
        if callable(probe_checker):
            evidence: Any = None
            try:
                evidence = probe_checker(fresh_window.pid, fresh_window.bounds)
            except PlatformUnavailable:
                evidence = None
            except DesktopError:
                raise
            except Exception as exc:
                raise DesktopBlockedError("OS/AT-SPI focus evidence is unavailable") from exc
            if evidence is not None:
                matches = [
                    item
                    for item in evidence
                    if item.focused
                    and item.editable
                    and item.enabled
                    and item.showing
                    and normalize_role(item.role) == handle.role
                    and handle.screen_bounds is not None
                    and item.bounds == handle.screen_bounds
                ]
                if len(matches) == 1:
                    return handle
                raise DesktopBlockedError(
                    "OS/AT-SPI did not prove the exact editable control is focused"
                )
        # If Cua reports focus, require a fresh state read rather than trusting
        # a possibly stale observation snapshot.
        if handle.focus_reported and handle.focused:
            parsed = self._read_window_state(
                bound.window,
                bound.layout,
                intent.deadline_ns,
                include_screenshot=False,
            )
            del parsed
            self._current_observation = None
            rebound = self._handles.unique_stable_match(
                pid=bound.window.pid,
                window_id=bound.window.window_id,
                role=handle.role,
                label=handle.label,
                screenshot_bounds=handle.screenshot_bounds,
            )
            if (
                rebound is None
                or not rebound.editable
                or not rebound.focus_reported
                or not rebound.focused
            ):
                raise DesktopBlockedError(
                    "fresh CUA focus evidence did not confirm the exact editable control"
                )
            return rebound
        raise DesktopBlockedError(
            "positive focus evidence is unavailable for the exact editable control"
        )

    def _verify_point_fresh_patch(
        self,
        intent: Intent,
        bound: BoundIntent,
        fresh_window: WindowInfo,
    ) -> None:
        """Require fresh frame identity and a matching target patch before click."""
        if bound.frame_id is None or bound.pixel_region is None or bound.driver_point is None:
            raise DesktopBlockedError("coordinate click requires an authorized target area")
        if bound.frame_id not in self._approved_point_anchors:
            raise DesktopBlockedError("point frame has no validated fixture anchor")
        stored = self._frames.get(bound.frame_id)
        if stored is None or stored.raw_image is None:
            raise DesktopBlockedError("point frame image is no longer available")
        transform = stored.transform
        if (
            transform.crop_x != 0
            or transform.crop_y != 0
            or transform.crop_width != transform.window_width
            or transform.crop_height != transform.window_height
            or transform.encoded_width != transform.window_width
            or transform.encoded_height != transform.window_height
            or transform.driver_width <= 0
            or transform.driver_height <= 0
            or transform.window_width * transform.driver_height
            != transform.window_height * transform.driver_width
            or transform.rotation != 0
            or transform.driver_units != "window_pixels"
        ):
            raise DesktopBlockedError("point frame does not support fresh patch verification")
        fresh_result = self._cua_get_state(
            fresh_window.pid,
            fresh_window.window_id,
            intent.deadline_ns,
            include_screenshot=True,
        )
        fresh_parsed = self._parse_state(
            fresh_result,
            fresh_window,
            bound.layout,
            include_screenshot=True,
        )
        self._current_observation = None
        if fresh_parsed.raw_image is None or fresh_parsed.transform is None:
            raise DesktopBlockedError("fresh target screenshot is unavailable")
        fresh_transform = fresh_parsed.transform
        expected_ref = window_ref(fresh_window.pid, fresh_window.window_id)
        if (
            fresh_parsed.snapshot.pid != bound.window.pid
            or fresh_parsed.snapshot.window_id != bound.window.window_id
            or transform.window_id != expected_ref
            or fresh_transform.window_id != expected_ref
            or fresh_transform.session_id != transform.session_id
            or fresh_transform.window_width != transform.window_width
            or fresh_transform.window_height != transform.window_height
            or fresh_transform.driver_width != transform.driver_width
            or fresh_transform.driver_height != transform.driver_height
            or fresh_transform.scale != transform.scale
            or fresh_transform.rotation != 0
            or fresh_transform.driver_units != "window_pixels"
        ):
            self._invalidate_uncertain_state(bound.window)
            raise DesktopMismatchError("window frame identity changed before coordinate click")
        region = bound.pixel_region.bounds
        if (
            region.x < 0
            or region.y < 0
            or region.right > fresh_transform.driver_width
            or region.bottom > fresh_transform.driver_height
            or region.width <= 0
            or region.height <= 0
        ):
            self._invalidate_uncertain_state(bound.window)
            raise DesktopBlockedError("authorized target patch lies outside the window frame")
        if not region.contains(bound.driver_point[0], bound.driver_point[1]):
            self._invalidate_uncertain_state(bound.window)
            raise DesktopBlockedError("mapped point lies outside the authorized target patch")
        probe_object = self._probe
        region_mapper = (
            getattr(probe_object, "point_image_region", None) if probe_object is not None else None
        )
        if callable(region_mapper):
            try:
                image_region = region_mapper(fresh_transform, region)
            except Exception as exc:
                raise DesktopBlockedError("authorized patch could not be mapped to pixels") from exc
            if not isinstance(image_region, Rect):
                raise DesktopBlockedError("authorized patch mapping is malformed")
        else:
            image_region = region
        old_image = stored.raw_image
        fresh_image = fresh_parsed.raw_image
        if (
            old_image.width != fresh_transform.window_width
            or old_image.height != fresh_transform.window_height
            or fresh_image.width != fresh_transform.window_width
            or fresh_image.height != fresh_transform.window_height
            or old_image.channels != fresh_image.channels
        ):
            self._invalidate_uncertain_state(bound.window)
            raise DesktopBlockedError("fresh patch geometry or pixel format differs")
        if (
            image_region.x < 0
            or image_region.y < 0
            or image_region.right > old_image.width
            or image_region.bottom > old_image.height
        ):
            self._invalidate_uncertain_state(bound.window)
            raise DesktopBlockedError("authorized patch mapping lies outside the screenshot")
        channels = old_image.channels
        stride = old_image.width * channels
        for row in range(image_region.y, image_region.y + image_region.height):
            start_offset = row * stride + image_region.x * channels
            end_offset = start_offset + image_region.width * channels
            if (
                old_image.pixels[start_offset:end_offset]
                != fresh_image.pixels[start_offset:end_offset]
            ):
                self._invalidate_uncertain_state(bound.window)
                raise DesktopMismatchError("fresh target patch does not match the observed frame")

    def _execute(self, intent: Intent, bound: BoundIntent) -> Result:
        self._require_open()
        self.controller.require_active(intent.epoch)
        if self._scope is None:
            raise DesktopMismatchError("driver has no active scope")
        if (
            self._current_observation is None
            or self._current_observation.id != bound.observation_id
        ):
            return _refused_result(intent, ErrorCode.STALE)
        tool = _INPUT_TOOLS.get(intent.op)
        if tool is not None and tool not in self._manifest.allowed_tools:
            # Not reviewed for this host's driver build: nothing is sent.
            return _refused_result(intent, ErrorCode.REFUSAL)
        if self._remaining_ms(intent.deadline_ns) <= 0:
            return _refused_result(intent, ErrorCode.TIMEOUT)
        fresh_window = self._before_input_recheck(intent, bound)
        if not fresh_window.same_identity(bound.window):
            raise DesktopMismatchError("foreground window changed before action")
        if intent.op == StepOp.INSPECT:
            return _ok_result(intent)

        handle = bound.handle
        if intent.op == StepOp.POINT:
            if (
                bound.frame_id is None
                or bound.frame_transform is None
                or bound.pixel_region is None
                or bound.driver_point is None
            ):
                return _refused_result(intent, ErrorCode.REFUSAL)
            stored = self._frames.get(bound.frame_id)
            if stored is None or stored.transform != bound.frame_transform:
                return _refused_result(intent, ErrorCode.STALE)
            if bound.frame_id not in self._approved_point_anchors:
                return _refused_result(intent, ErrorCode.BLOCKED)
            region = bound.pixel_region
            if not region.contains(bound.driver_point[0], bound.driver_point[1]):
                return _refused_result(intent, ErrorCode.BLOCKED)
            client = self._ready_client_for_input(intent)
            fresh_window = self._before_input_recheck(intent, bound)
            try:
                self._verify_point_fresh_patch(intent, bound, fresh_window)
            except DesktopError:
                self._invalidate_uncertain_state(bound.window)
                raise
            fresh_window = self._before_input_recheck(intent, bound)
            client = self._ready_client_for_input(intent)
            timeout_s = self._child_timeout_s(intent.deadline_ns)
            self.controller.require_active(intent.epoch)
            self._tool_issued.add(intent.action_id)
            result = client.click(
                pid=fresh_window.pid,
                window_id=fresh_window.window_id,
                x=bound.driver_point[0],
                y=bound.driver_point[1],
                timeout_s=timeout_s,
            )
            return self._finish_tool_call(intent, bound, result, point=True)

        if handle is None:
            return _refused_result(intent, ErrorCode.REFUSAL)
        handle = self._rebind_handle(bound, handle, intent.deadline_ns)
        if intent.op == StepOp.FILL:
            if not handle.editable:
                return _refused_result(intent, ErrorCode.BLOCKED)
            if handle.focus_reported and not handle.focused:
                return _refused_result(intent, ErrorCode.BLOCKED)
            if bound.expected_text is None:
                return _refused_result(intent, ErrorCode.INVALID)
            client = self._ready_client_for_input(intent)
            fresh_window = self._before_input_recheck(intent, bound)
            handle = self._fresh_fill_focus_handle(intent, bound, handle, fresh_window)
            if self._server_snapshot_refresh_required:
                handle = self._refresh_control_token(bound, handle, intent.deadline_ns)
            if not handle.editable or (handle.focus_reported and not handle.focused):
                raise DesktopBlockedError(
                    "fresh CUA state did not preserve editable focus for text input"
                )
            fresh_window = self._before_input_recheck(intent, bound)
            client = self._ready_client_for_input(intent)
        else:
            if intent.op == StepOp.CLICK and self._server_snapshot_refresh_required:
                # A trusted read between planning and input refreshed the CUA
                # server snapshot.  Re-read the exact same stable control
                # identity and bind only its freshest element token before
                # delivering the click; never replay a stale token.
                handle = self._refresh_control_token(bound, handle, intent.deadline_ns)
            client = self._ready_client_for_input(intent)
            fresh_window = self._before_input_recheck(intent, bound)
            self.controller.require_active(intent.epoch)
        timeout_s = self._child_timeout_s(intent.deadline_ns)
        self.controller.require_active(intent.epoch)
        self._tool_issued.add(intent.action_id)
        if intent.op == StepOp.CLICK:
            result = client.click(
                pid=fresh_window.pid,
                window_id=fresh_window.window_id,
                element_token=handle.element_token,
                timeout_s=timeout_s,
            )
        elif intent.op == StepOp.FILL:
            assert bound.expected_text is not None
            result = client.type_text(
                pid=fresh_window.pid,
                window_id=fresh_window.window_id,
                element_token=handle.element_token,
                text=bound.expected_text,
                timeout_s=timeout_s,
            )
        elif intent.op == StepOp.PRESS:
            if bound.key_name is None:
                return _refused_result(intent, ErrorCode.INVALID)
            lookup = {"Tab": "tab", "Escape": "escape", "Enter": "enter"}
            result = client.press_key(
                pid=fresh_window.pid,
                window_id=fresh_window.window_id,
                key=lookup[bound.key_name],
                element_token=handle.element_token,
                timeout_s=timeout_s,
            )
        elif intent.op == StepOp.SCROLL:
            if bound.scroll_delta is None:
                return _refused_result(intent, ErrorCode.INVALID)
            delta = bound.scroll_delta
            direction = "down" if delta > 0 else "up"
            result = client.scroll(
                pid=fresh_window.pid,
                window_id=fresh_window.window_id,
                direction=direction,
                amount=abs(delta),
                timeout_s=timeout_s,
            )
        else:
            return _refused_result(intent, ErrorCode.REFUSAL)
        return self._finish_tool_call(intent, bound, result, point=False)

    def _ready_client_for_input(self, intent: Intent) -> CuaClient:
        client = self.client
        if client.dead:
            raise CuaSessionLost("CUA MCP session is no longer alive")
        self.controller.require_active(intent.epoch)
        if self._remaining_ms(intent.deadline_ns) <= 0:
            raise DesktopTimeout("desktop action deadline elapsed before input")
        return client

    def _finish_tool_call(
        self,
        intent: Intent,
        bound: BoundIntent,
        result: CuaToolResult,
        *,
        point: bool,
    ) -> Result:
        try:
            if not result.ok:
                raw_code = result.refusal_code or result.error_code
                if result.proven_refusal:
                    if raw_code in _MUTATION_REFUSAL_CODES:
                        self._handles.invalidate(bound.window.pid, bound.window.window_id)
                        self._current_observation = None
                        with contextlib.suppress(Exception):
                            self._read_window_state(
                                bound.window,
                                bound.layout,
                                intent.deadline_ns,
                                include_screenshot=False,
                            )
                        self._current_observation = None
                    code = cua_error_code(raw_code) if raw_code is not None else ErrorCode.REFUSAL
                    return _refused_result(intent, code)
                # Unproven / ambiguous / malformed / timeout-shaped failure after
                # sending: input may have landed, so reconcile independently and
                # never report NONE or retry.
                return self._uncertain_finish(
                    intent,
                    bound,
                    cua_error_code(raw_code) if raw_code is not None else ErrorCode.UNCERTAIN,
                )
            if result.effect is not None and result.effect.strip().lower() in (
                "possible",
                "uncertain",
                "unknown",
                "suspected_noop",
            ):
                return self._uncertain_finish(intent, bound, ErrorCode.UNCERTAIN)
            self.controller.require_active(intent.epoch)
            if self._remaining_ms(intent.deadline_ns) <= 0:
                return self._uncertain_finish(intent, bound, ErrorCode.TIMEOUT)
            try:
                parsed = self._after_mutation_readback(intent, bound)
            except DeskAgentError as exc:
                code = exc.code if exc.code != ErrorCode.OK else ErrorCode.UNAVAILABLE
                return self._uncertain_finish(intent, bound, code)
            self.controller.require_active(intent.epoch)
            self._current_observation = None
            if intent.op == StepOp.FILL:
                expected = bound.expected_text
                fields = self._extract_fields(
                    parsed.structured, bound.window, parsed.snapshot.snapshot_id
                )[0]
                field_name = (
                    "note"
                    if bound.target_spec is not None and bound.target_spec.field_kind == "note"
                    else "entry_text"
                )
                entry_text = fields.get(field_name)
                if (
                    expected is None
                    or entry_text != expected
                    or result.effect not in ("confirmed", None)
                ):
                    return self._uncertain_finish(intent, bound, ErrorCode.MISMATCH)
                if intent.effect == Effect.COMMIT:
                    verified, evidence = self._verify_checks(intent, bound.checks)
                    if not verified:
                        return self._uncertain_finish(intent, bound, ErrorCode.TIMEOUT)
                    return _ok_result(
                        intent,
                        effect=ResultEffect.CONFIRMED,
                        evidence_ref=evidence,
                    )
                return _ok_result(intent, effect=ResultEffect.CONFIRMED)
            if bound.operation_read_only or intent.effect == Effect.READ:
                del point
                return _ok_result(intent)
            verified, evidence = self._verify_checks(intent, bound.checks)
            if not verified:
                return self._uncertain_finish(intent, bound, ErrorCode.TIMEOUT)
            del point
            return _ok_result(
                intent,
                effect=ResultEffect.CONFIRMED,
                evidence_ref=evidence,
            )
        except StopRequested:
            return self._uncertain_finish(intent, bound, ErrorCode.INTERRUPTED)
        except DesktopTimeout:
            return self._uncertain_finish(intent, bound, ErrorCode.TIMEOUT)
        except CuaTimeoutError:
            return self._uncertain_finish(intent, bound, ErrorCode.TIMEOUT)
        except (CuaSessionLost, CuaProtocolError, CuaRpcError):
            return self._uncertain_finish(intent, bound, ErrorCode.UNAVAILABLE)
        except DesktopUnavailable:
            return self._uncertain_finish(intent, bound, ErrorCode.UNAVAILABLE)
        except DesktopError:
            return self._uncertain_finish(intent, bound, ErrorCode.UNCERTAIN)

    def _verify_checks(
        self,
        intent: Intent,
        checks: tuple[Check, ...],
    ) -> tuple[bool, str | None]:
        if not checks:
            return False, None
        assertion_deadline_ns = min(
            intent.deadline_ns,
            self._now_ns() + self._assertion_wait_ms * 1_000_000,
        )
        wall_deadline = (
            time.monotonic()
            + min(
                self._assertion_wait_ms,
                max(1, self._remaining_ms(intent.deadline_ns)),
            )
            / 1000.0
        )
        while True:
            self.controller.require_active(intent.epoch)
            all_pass = True
            evidence: str | None = None
            for check in checks:
                try:
                    verdict = self._read_check_sync(check, assertion_deadline_ns)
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
            time.sleep(min(0.05, max(0.0, (assertion_deadline_ns - now) / 1e9)))

    def _read_check_sync(self, check: Check, deadline: int) -> Verdict:
        self._require_open()
        if self._scope is None or self._last_window is None:
            raise DesktopMismatchError("check requires an active desktop session")
        spec = self.registry.get_reader(check.reader)
        if spec is None:
            raise ContractError("check reader is not registered")
        if check.field not in spec.fields and not self.registry.has_field(check.field):
            raise ContractError("check field is not registered for this reader")
        reader = self.readers.get(check.reader)
        if reader is None:
            raise DesktopUnavailable("check reader implementation is unavailable")
        if self._task is None:
            raise DesktopMismatchError("check requires a resolved task context")
        context = DesktopReadContext(
            scope=self._scope,
            task=self._task,
            driver=self,
            window=self._last_window,
            clock_ns=self._now_ns,
        )
        return cast(Verdict, self._run_coroutine_sync(reader.read(check, context, deadline)))

    @staticmethod
    def _run_coroutine_sync(coro: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        # Called from inside an async driver context; reader.read is pure local
        # fresh-state I/O and can be driven on a private loop in a worker thread.
        result: dict[str, Any] = {}
        error: dict[str, BaseException] = {}

        def _runner() -> None:
            try:
                result["value"] = asyncio.run(coro)
            except BaseException as exc:  # pragma: no cover - defensive bridge
                error["value"] = exc

        thread = threading.Thread(target=_runner, name="deskagent-read-check")
        thread.start()
        thread.join()
        if error:
            raise error["value"]
        return result.get("value")

    async def read(self, check: Check, deadline: int) -> Verdict:
        self._require_open()
        if not isinstance(check, Check):
            raise ContractError("check must be a Check")
        if type(deadline) is not int or deadline < 0:
            raise ValueError("deadline must be a non-negative integer")
        if deadline <= self._now_ns():
            raise DesktopTimeout("check deadline elapsed")
        return self._read_check_sync(check, deadline)

    # -- reader fields -------------------------------------------------------
    def _extract_fields(
        self,
        structured: Mapping[str, Any],
        window: WindowInfo,
        snapshot_id: str,
    ) -> tuple[dict[str, JsonScalar], frozenset[str]]:
        del snapshot_id
        elements_raw = structured.get("elements")
        elements = (
            [item for item in elements_raw if isinstance(item, Mapping)]
            if isinstance(elements_raw, list)
            else []
        )
        observations_raw = structured.get("observations")
        observations = (
            [item for item in observations_raw if isinstance(item, Mapping)]
            if isinstance(observations_raw, list)
            else []
        )
        entry_values: list[str] = []
        note_values: list[str] = []
        for element in elements:
            role = normalize_role(element.get("role"))
            actions_raw = element.get("actions")
            actions = (
                {normalize_role(action) for action in actions_raw}
                if isinstance(actions_raw, list)
                else set()
            )
            label_raw = element.get("label")
            label_text = label_raw.strip().lower() if isinstance(label_raw, str) else ""
            is_note = label_text in ("note", "note:")
            if role in ("text", "entry", "textbox", "text_box", "text_field") and (
                "activate" in actions or "press" in actions or "click" in actions
            ):
                value = element.get("value")
                if isinstance(value, str):
                    destination_value = value
                elif isinstance(label_raw, str):
                    destination_value = label_raw
                else:
                    destination_value = ""
                if is_note:
                    note_values.append(destination_value)
                else:
                    entry_values.append(destination_value)
        unknown: set[str] = set()
        entry_text: JsonScalar
        if len(set(entry_values)) == 1:
            entry_text = entry_values[0]
        elif len(set(entry_values)) > 1:
            entry_text = None
            unknown.add("entry_text")
        else:
            entry_text = ""
        note_value: JsonScalar = None
        if len(note_values) == 1 or (len(note_values) > 1 and len(set(note_values)) == 1):
            note_value = note_values[0]
        else:
            unknown.add("note")
        texts: list[str] = []
        for collection in (observations, elements):
            for item in collection:
                for key in ("label", "value", "description"):
                    value = item.get(key)
                    if isinstance(value, str) and value:
                        texts.append(value)
        record_ids: set[int] = set()
        selected: set[int] = set()
        for text in texts:
            for match in re.finditer(r"\(#([0-9]{1,12})\)\s*$", text):
                record_ids.add(int(match.group(1)))
            for match in re.finditer(r"Selected record #([0-9]{1,12})", text):
                selected.add(int(match.group(1)))
        ids_sorted = sorted(record_ids)
        fields: dict[str, JsonScalar] = {
            "entry_text": entry_text,
            "visible_record_ids": ",".join(str(item) for item in ids_sorted),
            "row_count": len(ids_sorted),
            "title": mask_text(window.title),
            "exists": True,
            "selected_record": (next(iter(selected)) if len(selected) == 1 else None),
            "note": note_value,
            "modal_open": False,
            "focused_window": None,
        }
        if len(selected) > 1:
            unknown.add("selected_record")
        try:
            if self.probe.locked():
                unknown.add("modal_open")
                unknown.add("focused_window")
            else:
                front = self.probe.front_window()
                fields["focused_window"] = (
                    window_ref(front.pid, front.window_id) if front is not None else None
                )
                lister = getattr(self.probe, "list_windows", None)
                if callable(lister):
                    modal = any(item.pid == window.pid and item.modal for item in lister())
                    fields["modal_open"] = modal
                else:
                    unknown.add("modal_open")
        except Exception:
            unknown.add("modal_open")
            unknown.add("focused_window")
        return fields, frozenset(unknown)

    def _read_reader_fields(
        self,
        scope: Scope,
        window: WindowInfo,
        deadline: int,
    ) -> tuple[dict[str, JsonScalar], frozenset[str], str]:
        self._require_open()
        if not self._authorized(scope, window):
            raise DesktopBlockedError("window is not authorized by scope")
        self._require_live(force=False)
        self.controller.require_active(self.controller.epoch)
        layout = self.probe.display_layout()
        if layout.fingerprint != (
            self._last_layout.fingerprint if self._last_layout else layout.fingerprint
        ):
            raise DesktopMismatchError("display configuration changed")
        fresh = self._verify_live_target(
            window,
            self._last_layout or layout,
            self._last_session_fingerprint or self._session_fingerprint(),
        )
        if not fresh.same_identity(window):
            raise DesktopMismatchError("window identity changed during check")
        result = self._cua_get_state(
            window.pid,
            window.window_id,
            deadline,
            include_screenshot=False,
        )
        parsed = self._parse_state(
            result, window, layout, include_screenshot=False, mutate_handles=False
        )
        self._server_snapshot_refresh_required = True
        fields, unknown = self._extract_fields(
            parsed.structured, window, parsed.snapshot.snapshot_id
        )
        return fields, unknown, parsed.snapshot.snapshot_id

    # -- vision frames -------------------------------------------------------
    @property
    def last_frame_id(self) -> str | None:
        if self._current_observation is None:
            return None
        return self._current_observation.frame_id

    @property
    def last_transform(self) -> FrameTransform | None:
        frame_id = self.last_frame_id
        if frame_id is None:
            return None
        stored = self._frames.get(frame_id)
        return stored.transform if stored is not None else None

    def frame_transform(self, frame_id: str) -> FrameTransform | None:
        stored = self._frames.get(frame_id)
        return stored.transform if stored is not None else None

    def raw_image(self, frame_id: str) -> RawImage | None:
        stored = self._frames.get(frame_id)
        return stored.raw_image if stored is not None else None

    def map_point(self, frame_id: str, x: int, y: int) -> tuple[int, int]:
        stored = self._frames.get(frame_id)
        if stored is None:
            raise DesktopStaleError("frame is not available")
        return stored.transform.map_pixel(x, y)

    def approve_point_anchor(
        self,
        frame_id: str,
        image_point: tuple[int, int],
        expected_driver_point: tuple[int, int],
        *,
        tolerance: int = 1,
    ) -> bool:
        """Validate a known fixture anchor before point input is enabled."""
        stored = self._frames.get(frame_id)
        if stored is None:
            return False
        probe_object = self._probe
        point_allowed = (
            getattr(probe_object, "point_input_allowed", None) if probe_object is not None else None
        )
        if callable(point_allowed):
            try:
                allowed = bool(point_allowed())
            except Exception:
                allowed = False
            if not allowed:
                return False
        try:
            mapped = stored.transform.map_pixel(image_point[0], image_point[1])
        except FrameError:
            return False
        if (
            abs(mapped[0] - expected_driver_point[0]) <= tolerance
            and abs(mapped[1] - expected_driver_point[1]) <= tolerance
        ):
            self._approved_point_anchors.add(frame_id)
            return True
        return False

    def prepare_overview(
        self,
        frame_id: str | None = None,
        *,
        max_size: tuple[int, int] = (1600, 900),
        sensitive_regions: Iterable[Any] = (),
        crop: SourceCrop | None = None,
    ) -> MaskedOverview | None:
        """Mask sensitive regions before resize; return None when uncertain."""
        selected = frame_id or self.last_frame_id
        if selected is None:
            return None
        stored = self._frames.get(selected)
        if stored is None or stored.raw_image is None or stored.metrics is None:
            return None
        overview = prepare_overview(
            stored.metrics,
            stored.raw_image,
            max_size=max_size,
            sensitive_regions=sensitive_regions,
            crop=crop,
        )
        if overview is None:
            return None
        try:
            validate_transform(
                overview.transform,
                expected_scale=stored.transform.scale,
                expected_units="window_pixels",
                max_width=max_size[0],
                max_height=max_size[1],
            )
        except FrameError:
            return None
        return overview

    def zoom_crop(
        self,
        *,
        x1: int | float,
        y1: int | float,
        x2: int | float,
        y2: int | float,
        deadline_ns: int | None = None,
        frame_id: str | None = None,
    ) -> CuaImage:
        self._require_open()
        if self._scope is None:
            raise DesktopMismatchError("zoom requires an active desktop session")
        window = self._last_window
        if window is None:
            raise DesktopMismatchError("zoom requires an observed authorized window")
        if self._last_layout is None or self._last_session_fingerprint is None:
            raise DesktopUnavailable("zoom session identity is unavailable")
        deadline = deadline_ns if deadline_ns is not None else self._now_ns() + 5_000_000_000
        parsed_frame = self._frames.get(frame_id) if frame_id is not None else None
        if parsed_frame is not None:
            try:
                max_w = parsed_frame.transform.encoded_width
                max_h = parsed_frame.transform.encoded_height
            except Exception:
                max_w = max_h = 0
            if any(
                not isinstance(value, (int, float)) or isinstance(value, bool)
                for value in (x1, y1, x2, y2)
            ):
                raise DesktopActionError("zoom coordinates must be numeric")
            if not (0 <= float(x1) < float(x2) <= max_w and 0 <= float(y1) < float(y2) <= max_h):
                raise DesktopActionError("zoom rectangle lies outside the issued frame")
        self._before_input_recheck_zoom(window, deadline)
        timeout_s = self._child_timeout_s(deadline)
        result = self.client.zoom(
            pid=window.pid,
            window_id=window.window_id,
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            timeout_s=timeout_s,
        )
        if not result.ok:
            code = result.refusal_code or result.error_code
            raise _desktop_error_for(cua_error_code(code), "CUA zoom was refused")
        if len(result.images) != 1:
            raise DesktopUnavailable("CUA zoom returned no unique image")
        return result.images[0]

    def _before_input_recheck_zoom(self, window: WindowInfo, deadline_ns: int) -> None:
        remaining_ms = self._remaining_ms(deadline_ns)
        if remaining_ms <= 0:
            raise DesktopTimeout("zoom deadline elapsed")
        self._require_live(force=True)
        if self.probe.locked():
            raise DesktopBlockedError("screen is locked or lock state is unverifiable")
        if self._last_layout is None or self._last_session_fingerprint is None:
            raise DesktopUnavailable("zoom session identity is unavailable")
        self.controller.require_active(self.controller.epoch)
        fresh = self._verify_live_target(window, self._last_layout, self._last_session_fingerprint)
        if not fresh.same_identity(window):
            raise DesktopMismatchError("window changed during zoom")
        if self._blocked_modal_present(fresh):
            raise DesktopBlockedError("modal window blocks zoom")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._bound.clear()
        self._current_observation = None
        self._frames.clear()
        self._handles.invalidate_all()
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.close()
        if self._watcher is not None:
            with contextlib.suppress(Exception):
                self._watcher.close()
            self._watcher = None
        if self._probe is not None:
            with contextlib.suppress(Exception):
                self._probe.close()

    async def __aenter__(self) -> CuaDriver:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        await self.close()


# Export aliases used by operators/tests.
DesktopDriver = CuaDriver
