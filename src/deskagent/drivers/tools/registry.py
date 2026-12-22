"""Immutable local tool registry, profile loading and closed schema validation.

Registry entries are local reviewed data: nothing about an executable path,
verb, flag, URL or environment can be supplied by the planner.  Every value
bound to an operation is first resolved through the local slot store and then
validated against the operation's closed input schema and byte limits.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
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
)
from ...contracts.ports import Clock, Permit, RegisteredSpec
from ...contracts.types import (
    Check,
    JsonScalar,
    Lane,
    Observation,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    Task,
    Verdict,
    is_opaque_id,
    new_uuid4,
)
from ...resources import PROFILE_TOOLS_RESOURCE, resource_path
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
    WatchdogHealth,
    load_profile,
)
from ...state.db import JournalError
from ...state.receipts import ActionState, Journal, Receipt
from .workspace import (
    Workspace,
    WorkspaceDescriptor,
    WorkspacePublishedError,
    WorkspaceUncertainError,
    open_workspace,
    validate_relative_path,
)

__all__ = [
    "PINNED_MCP_SDK",
    "LocalSlotStore",
    "MCPConfig",
    "ProcessConfig",
    "ResolvedOperation",
    "ToolOperation",
    "ToolOutcome",
    "ToolPolicyError",
    "ToolProfile",
    "ToolProfileError",
    "ToolReaderSpec",
    "ToolRegistry",
    "ToolRegistryError",
    "ToolTimeoutError",
    "Toolkit",
    "ToolkitConfig",
    "ToolsDriver",
    "canonical_digest",
    "canonical_json_bytes",
    "default_tools_profile_path",
    "load_tools_profile",
    "mcp_schema_digest",
    "thaw",
]

PINNED_MCP_SDK = "2.4.0"
_SCHEMA_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ALLOWED_SCHEMA_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "enum",
        "pattern",
        "minItems",
        "maxItems",
    }
)
_ALLOWED_SCHEMA_TYPES = frozenset({"object", "array", "string", "integer", "boolean"})


class ToolRegistryError(ContractError):
    """A tool operation, binding or schema violated the local registry contract."""

    code = ErrorCode.INVALID


class ToolProfileError(ToolRegistryError):
    """The local tools profile or manifest is missing or malformed."""


class ToolPolicyError(ToolRegistryError):
    """An operation is not enabled or allowed by the active sandboxed profile."""

    code = ErrorCode.REFUSAL


class ToolTimeoutError(ToolRegistryError):
    """A local operation or observation deadline elapsed."""

    code = ErrorCode.TIMEOUT


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_json_bytes(value: Any) -> bytes:
    """Return deterministic compact UTF-8 JSON bytes for local bindings."""
    return _canonical_json(value)


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def thaw(value: Any) -> Any:
    """Return a mutable plain-JSON copy of frozen registry data."""
    if isinstance(value, Mapping):
        return {str(key): thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


def _validate_closed_schema(schema: Any, *, label: str, require_object: bool = True) -> None:
    if not isinstance(schema, Mapping):
        raise ToolProfileError(f"{label} schema must be an object")
    for key in schema:
        if key not in _ALLOWED_SCHEMA_KEYS:
            raise ToolProfileError(f"{label} schema uses unsupported keyword {key!r}")
    schema_type = schema.get("type")
    if schema_type not in _ALLOWED_SCHEMA_TYPES:
        raise ToolProfileError(f"{label} schema has an unsupported type")
    if require_object and schema_type != "object":
        raise ToolProfileError(f"{label} schema root must be an object")
    if schema_type == "object":
        if schema.get("additionalProperties") is not False:
            raise ToolProfileError(f"{label} object schema must set additionalProperties false")
        properties = schema.get("properties")
        if not isinstance(properties, Mapping):
            raise ToolProfileError(f"{label} object schema requires properties")
        required = schema.get("required")
        if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
            raise ToolProfileError(f"{label} object schema requires a required string list")
        if set(required) != set(properties) or len(set(required)) != len(required):
            raise ToolProfileError(f"{label} object schema must require every closed property")
        for name, subschema in properties.items():
            if not isinstance(name, str) or not is_opaque_id(name):
                raise ToolProfileError(f"{label} schema property name is not an opaque id")
            _validate_closed_schema(subschema, label=f"{label}.{name}", require_object=False)
    elif schema_type == "array":
        if "items" not in schema:
            raise ToolProfileError(f"{label} array schema requires items")
        _validate_closed_schema(schema["items"], label=f"{label}[]", require_object=False)
    else:
        if "properties" in schema or "required" in schema or "additionalProperties" in schema:
            raise ToolProfileError(f"{label} scalar schema cannot declare object keywords")
    if schema_type == "string":
        for bound in ("minLength", "maxLength"):
            if bound in schema and (type(schema[bound]) is not int or schema[bound] < 0):
                raise ToolProfileError(f"{label} {bound} must be a non-negative integer")
        if "pattern" in schema:
            if not isinstance(schema["pattern"], str):
                raise ToolProfileError(f"{label} pattern must be a string")
            try:
                re.compile(schema["pattern"])
            except re.error as exc:
                raise ToolProfileError(f"{label} pattern is not a valid regex") from exc
    if schema_type == "integer":
        for bound in ("minimum", "maximum"):
            if bound in schema and type(schema[bound]) is not int:
                raise ToolProfileError(f"{label} {bound} must be an integer")
    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list) or not enum:
            raise ToolProfileError(f"{label} enum must be a non-empty list")
    if schema_type == "array":
        for bound in ("minItems", "maxItems"):
            if bound in schema and (type(schema[bound]) is not int or schema[bound] < 0):
                raise ToolProfileError(f"{label} {bound} must be a non-negative integer")


def _strict_schema_check(schema: Mapping[str, Any], value: Any, path: str = "$") -> None:
    schema_type = schema["type"]
    if schema_type == "object":
        if not isinstance(value, Mapping):
            raise ToolRegistryError(f"{path} must be an object")
        properties = cast(Mapping[str, Mapping[str, Any]], schema["properties"])
        keys = set(value)
        if keys != set(properties):
            raise ToolRegistryError(f"{path} must bind exactly the closed operation parameters")
        for name, subschema in properties.items():
            _strict_schema_check(subschema, value[name], f"{path}.{name}")
        return
    if schema_type == "array":
        if not isinstance(value, (list, tuple)):
            raise ToolRegistryError(f"{path} must be an array")
        if len(value) > int(schema.get("maxItems", len(value))):
            raise ToolRegistryError(f"{path} exceeds its item limit")
        for index, item in enumerate(value):
            _strict_schema_check(schema["items"], item, f"{path}[{index}]")
        return
    if schema_type == "string":
        if type(value) is not str:
            raise ToolRegistryError(f"{path} must be a string")
        if "\x00" in value:
            raise ToolRegistryError(f"{path} must not contain NUL")
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ToolRegistryError(f"{path} must be valid UTF-8") from exc
        if len(encoded) > 4096:
            raise ToolRegistryError(f"{path} exceeds 4096 UTF-8 bytes")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise ToolRegistryError(f"{path} exceeds its maximum length")
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise ToolRegistryError(f"{path} is shorter than its minimum length")
        return
    if schema_type == "integer":
        if type(value) is not int:
            raise ToolRegistryError(f"{path} must be an integer")
        if "minimum" in schema and value < int(schema["minimum"]):
            raise ToolRegistryError(f"{path} is below its minimum")
        if "maximum" in schema and value > int(schema["maximum"]):
            raise ToolRegistryError(f"{path} is above its maximum")
        return
    if schema_type == "boolean":
        if type(value) is not bool:
            raise ToolRegistryError(f"{path} must be a boolean")
        return
    raise ToolRegistryError(f"{path} uses an unsupported schema type")


def _validate_value(operation: ToolOperation, bindings: Mapping[str, Any]) -> None:
    schema = cast(Mapping[str, Any], thaw(operation.input_schema))
    try:
        Draft202012Validator(schema).validate(dict(bindings))
    except jsonschema.ValidationError as exc:
        raise ToolRegistryError(
            "operation bindings do not satisfy the closed input schema"
        ) from exc
    _strict_schema_check(schema, dict(bindings))


@dataclass(frozen=True)
class ToolOperation:
    """Immutable registered local operation with closed schemas and limits."""

    id: str
    version: int
    backend: str
    scope: str
    required_capabilities: tuple[str, ...]
    effect: Effect
    timeout_ms: int
    idempotence: str
    verifier_id: str
    max_input_bytes: int
    max_output_bytes: int
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    params: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        if not is_opaque_id(self.id):
            raise ToolProfileError("operation id must be an opaque identifier")
        if type(self.version) is not int or self.version < 1:
            raise ToolProfileError("operation version must be a positive integer")
        if self.backend not in ("workspace", "process", "mcp"):
            raise ToolProfileError("operation backend must be workspace, process or mcp")
        if not is_opaque_id(self.scope) and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", self.scope
        ):
            raise ToolProfileError("operation scope must be an opaque identifier")
        if not self.required_capabilities or any(
            not isinstance(cap, str) or not is_opaque_id(cap) for cap in self.required_capabilities
        ):
            raise ToolProfileError("operation required_capabilities must be opaque identifiers")
        if not isinstance(self.effect, Effect) or self.effect == Effect.DENY:
            raise ToolProfileError("operation effect must be read, draft or commit")
        if self.backend == "workspace" and self.effect == Effect.COMMIT:
            raise ToolProfileError("workspace operations cannot have commit effect")
        if type(self.timeout_ms) is not int or not (1 <= self.timeout_ms <= 60000):
            raise ToolProfileError("operation timeout_ms must be in 1..60000")
        if not isinstance(self.idempotence, str) or not is_opaque_id(self.idempotence):
            raise ToolProfileError("operation idempotence must be an opaque identifier")
        if not is_opaque_id(self.verifier_id):
            raise ToolProfileError("operation verifier_id must be an opaque identifier")
        if type(self.max_input_bytes) is not int or not (1 <= self.max_input_bytes <= 65536):
            raise ToolProfileError("operation max_input_bytes must be in 1..65536")
        if type(self.max_output_bytes) is not int or not (1 <= self.max_output_bytes <= 65536):
            raise ToolProfileError("operation max_output_bytes must be in 1..65536")
        _validate_closed_schema(self.input_schema, label=f"{self.id}.input", require_object=True)
        _validate_closed_schema(self.output_schema, label=f"{self.id}.output", require_object=True)
        properties = cast(Mapping[str, Any], self.input_schema.get("properties", {}))
        object.__setattr__(self, "params", tuple(sorted(properties)))
        object.__setattr__(self, "input_schema", _freeze(thaw(self.input_schema)))
        object.__setattr__(self, "output_schema", _freeze(thaw(self.output_schema)))
        object.__setattr__(
            self,
            "required_capabilities",
            tuple(str(cap) for cap in self.required_capabilities),
        )

    def input_schema_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], thaw(self.input_schema))

    def output_schema_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], thaw(self.output_schema))

    def validate_bindings(self, bindings: Mapping[str, Any]) -> dict[str, JsonScalar]:
        if not isinstance(bindings, Mapping):
            raise ToolRegistryError("bindings must be a mapping")
        if len(bindings) != len(self.params) or set(bindings) != set(self.params):
            raise ToolRegistryError("bindings must match the closed operation parameters")
        normalized: dict[str, JsonScalar] = {}
        for name in self.params:
            value = bindings[name]
            if isinstance(value, (dict, list, tuple)):  # pragma: no branch
                raise ToolRegistryError("operation binding values must be closed JSON scalars")
            normalized[name] = cast(JsonScalar, value)
        encoded = canonical_json_bytes(normalized)
        if len(encoded) > self.max_input_bytes:
            raise ToolRegistryError("operation bindings exceed max_input_bytes")
        _validate_value(self, normalized)
        return normalized

    def validate_output(self, output: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(output, Mapping):
            raise ToolRegistryError("operation output must be an object")
        encoded = canonical_json_bytes(dict(output))
        if len(encoded) > self.max_output_bytes:
            raise ToolRegistryError("operation output exceeds max_output_bytes")
        schema = cast(Mapping[str, Any], thaw(self.output_schema))
        try:
            Draft202012Validator(schema).validate(dict(output))
        except jsonschema.ValidationError as exc:
            raise ToolRegistryError(
                "operation output does not satisfy the closed output schema"
            ) from exc
        normalized = cast(dict[str, Any], thaw(output))
        if set(normalized) != set(cast(Mapping[str, Any], schema["properties"]).keys()):
            raise ToolRegistryError("operation output does not match its closed output schema")
        _strict_schema_check(schema, normalized)
        return normalized


@dataclass(frozen=True)
class ToolReaderSpec:
    id: str
    fields: tuple[str, ...]
    subjects: tuple[str, ...]


@dataclass(frozen=True)
class ProcessConfig:
    enabled: bool
    allowed_profiles: tuple[str, ...]
    timeout_ms: int
    max_output_bytes: int


@dataclass(frozen=True)
class MCPConfig:
    enabled: bool
    allowed_profiles: tuple[str, ...]
    sdk_version: str
    schema_sha256: str
    schema_manifest: Mapping[str, Mapping[str, Any]]


@dataclass(frozen=True)
class ToolkitConfig:
    enabled: bool
    sandboxed: bool
    production: bool
    profile_name: str
    workspaces: tuple[WorkspaceDescriptor, ...]
    process: ProcessConfig
    mcp: MCPConfig


@dataclass(frozen=True)
class ToolProfile:
    id: str
    policy: PolicyProfile
    policy_path: Path
    config: ToolkitConfig
    operations: Mapping[str, ToolOperation]
    readers: Mapping[str, ToolReaderSpec]

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    @property
    def sandboxed(self) -> bool:
        return self.config.sandboxed

    @property
    def production(self) -> bool:
        return self.config.production

    def isolated_demo(
        self,
        *,
        workspaces: Sequence[WorkspaceDescriptor],
        profile_name: str = "isolated-demo",
        enable_process: bool = False,
        enable_mcp: bool = False,
        extra_operations: Sequence[ToolOperation] = (),
    ) -> ToolProfile:
        """Return an explicitly sandboxed demo profile from reviewed local data."""
        if not workspaces:
            raise ToolProfileError("isolated demo requires at least one workspace descriptor")
        operations = dict(self.operations)
        for operation in extra_operations:
            if operation.id in operations:
                raise ToolProfileError(f"duplicate operation id: {operation.id}")
            operations[operation.id] = operation
        config = replace(
            self.config,
            enabled=True,
            sandboxed=True,
            production=False,
            profile_name=profile_name,
            workspaces=tuple(workspaces),
            process=replace(
                self.config.process,
                enabled=enable_process,
                allowed_profiles=(profile_name,) if enable_process else (),
            ),
            mcp=replace(
                self.config.mcp,
                enabled=enable_mcp,
                allowed_profiles=(profile_name,) if enable_mcp else (),
            ),
        )
        return ToolProfile(
            id=self.id,
            policy=self.policy,
            policy_path=self.policy_path,
            config=config,
            operations=MappingProxyType(operations),
            readers=self.readers,
        )


def mcp_schema_digest(manifest: Mapping[str, Mapping[str, Any]]) -> str:
    """Canonical digest over tool names plus input/output schemas (never prose)."""
    tools: list[dict[str, Any]] = []
    for name in sorted(manifest):
        entry = manifest[name]
        if not isinstance(entry, Mapping):
            raise ToolProfileError("MCP schema manifest entry must be an object")
        if set(entry) != {"input_schema", "output_schema"}:
            raise ToolProfileError("MCP schema manifest entry must contain only closed schemas")
        tools.append(
            {
                "name": name,
                "inputSchema": cast(Mapping[str, Any], thaw(entry["input_schema"])),
                "outputSchema": cast(Mapping[str, Any], thaw(entry["output_schema"])),
            }
        )
    return canonical_digest({"tools": tools})


def _require_mapping(value: Any, *, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ToolProfileError(f"{label} must be an object")
    return cast(Mapping[str, Any], value)


def _require_bool(value: Any, *, label: str) -> bool:
    if type(value) is not bool:
        raise ToolProfileError(f"{label} must be a boolean")
    return value


def _require_int(value: Any, *, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not (minimum <= value <= maximum):
        raise ToolProfileError(f"{label} must be an integer in {minimum}..{maximum}")
    return value


def _require_string_list(value: Any, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ToolProfileError(f"{label} must be a list of strings")
    if len(set(value)) != len(value):
        raise ToolProfileError(f"{label} must not contain duplicates")
    return tuple(value)


def _parse_operation(data: Any) -> ToolOperation:
    entry = _require_mapping(data, label="operation")
    expected = {
        "id",
        "version",
        "backend",
        "scope",
        "required_capabilities",
        "effect",
        "timeout_ms",
        "idempotence",
        "verifier_id",
        "max_input_bytes",
        "max_output_bytes",
        "input_schema",
        "output_schema",
    }
    if set(entry) != expected:
        raise ToolProfileError("operation entry has missing or unknown fields")
    try:
        effect = Effect(str(entry["effect"]))
    except ValueError as exc:
        raise ToolProfileError("operation effect is not in the closed vocabulary") from exc
    return ToolOperation(
        id=cast(str, entry["id"]),
        version=cast(int, entry["version"]),
        backend=cast(str, entry["backend"]),
        scope=cast(str, entry["scope"]),
        required_capabilities=_require_string_list(
            entry["required_capabilities"], label="required_capabilities"
        ),
        effect=effect,
        timeout_ms=cast(int, entry["timeout_ms"]),
        idempotence=cast(str, entry["idempotence"]),
        verifier_id=cast(str, entry["verifier_id"]),
        max_input_bytes=cast(int, entry["max_input_bytes"]),
        max_output_bytes=cast(int, entry["max_output_bytes"]),
        input_schema=_require_mapping(entry["input_schema"], label="input_schema"),
        output_schema=_require_mapping(entry["output_schema"], label="output_schema"),
    )


def _parse_profile(raw: Any, path: Path) -> ToolProfile:
    root = _require_mapping(raw, label="tools profile")
    policy = load_profile(path)
    toolkit = _require_mapping(root.get("toolkit"), label="toolkit")
    enabled = _require_bool(toolkit.get("enabled"), label="toolkit.enabled")
    sandboxed = _require_bool(toolkit.get("sandboxed"), label="toolkit.sandboxed")
    production = _require_bool(toolkit.get("production"), label="toolkit.production")
    profile_name = toolkit.get("profile_name", "production" if production else "isolated-demo")
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise ToolProfileError("toolkit.profile_name must be a non-empty string")
    operations_raw = root.get("operations")
    if not isinstance(operations_raw, list) or not operations_raw:
        raise ToolProfileError("tools profile requires a non-empty operations list")
    operations: dict[str, ToolOperation] = {}
    for entry in operations_raw:
        operation = _parse_operation(entry)
        if operation.id in operations:
            raise ToolProfileError(f"duplicate operation id: {operation.id}")
        operations[operation.id] = operation
    readers_raw = root.get("readers")
    if not isinstance(readers_raw, list) or not readers_raw:
        raise ToolProfileError("tools profile requires a non-empty readers list")
    readers: dict[str, ToolReaderSpec] = {}
    for item in readers_raw:
        reader = _require_mapping(item, label="reader")
        reader_id = reader.get("id")
        if not isinstance(reader_id, str) or not is_opaque_id(reader_id):
            raise ToolProfileError("reader id must be an opaque identifier")
        if reader_id in readers:
            raise ToolProfileError(f"duplicate reader id: {reader_id}")
        fields = _require_string_list(reader.get("fields"), label="reader.fields")
        subjects = _require_string_list(reader.get("subjects"), label="reader.subjects")
        if not fields or not subjects:
            raise ToolProfileError("reader fields and subjects must be non-empty")
        if any(not is_opaque_id(field) for field in fields):
            raise ToolProfileError("reader field must be an opaque identifier")
        readers[reader_id] = ToolReaderSpec(id=reader_id, fields=fields, subjects=subjects)
    workspaces_raw = toolkit.get("workspaces")
    if not isinstance(workspaces_raw, list):
        raise ToolProfileError("toolkit.workspaces must be a list")
    workspaces: list[WorkspaceDescriptor] = []
    for item in workspaces_raw:
        descriptor = _require_mapping(item, label="workspace descriptor")
        if "id" not in descriptor or "root" not in descriptor:
            raise ToolProfileError("workspace descriptor requires id and root")
        root_path = descriptor["root"]
        if not isinstance(root_path, str):
            raise ToolProfileError("workspace descriptor root must be an absolute path string")
        workspaces.append(
            WorkspaceDescriptor(
                id=cast(str, descriptor["id"]),
                root=Path(root_path),
                draft_dir=cast(str, descriptor.get("draft_dir", "drafts")),
                scope=cast(str, descriptor.get("scope", "workspace")),
            )
        )
    process_raw = _require_mapping(toolkit.get("process"), label="toolkit.process")
    process = ProcessConfig(
        enabled=_require_bool(process_raw.get("enabled"), label="process.enabled"),
        allowed_profiles=_require_string_list(
            process_raw.get("allowed_profiles"), label="process.allowed_profiles"
        ),
        timeout_ms=_require_int(
            process_raw.get("timeout_ms"), label="process.timeout_ms", minimum=1, maximum=60000
        ),
        max_output_bytes=_require_int(
            process_raw.get("max_output_bytes"),
            label="process.max_output_bytes",
            minimum=1,
            maximum=65536,
        ),
    )
    mcp_raw = _require_mapping(toolkit.get("mcp"), label="toolkit.mcp")
    sdk_version = mcp_raw.get("sdk_version")
    if not isinstance(sdk_version, str) or not sdk_version:
        raise ToolProfileError("mcp.sdk_version must be a pinned string")
    if sdk_version != PINNED_MCP_SDK:
        raise ToolProfileError("mcp.sdk_version does not match the pinned official MCP SDK")
    schema_sha = mcp_raw.get("schema_sha256")
    if not isinstance(schema_sha, str) or _SCHEMA_DIGEST_RE.fullmatch(schema_sha) is None:
        raise ToolProfileError("mcp.schema_sha256 must be a lowercase sha256 digest")
    manifest_raw = _require_mapping(mcp_raw.get("schema_manifest"), label="mcp.schema_manifest")
    manifest: dict[str, Mapping[str, Any]] = {}
    for tool_name, schemas in manifest_raw.items():
        if not isinstance(tool_name, str) or not is_opaque_id(tool_name):
            raise ToolProfileError("MCP schema manifest tool name must be an opaque id")
        entry = _require_mapping(schemas, label=f"mcp.schema_manifest.{tool_name}")
        if set(entry) != {"input_schema", "output_schema"}:
            raise ToolProfileError(
                "MCP schema manifest entry must contain input and output schemas"
            )
        input_schema = _require_mapping(entry["input_schema"], label="MCP input schema")
        output_schema = _require_mapping(entry["output_schema"], label="MCP output schema")
        _validate_closed_schema(input_schema, label=f"MCP {tool_name} input")
        _validate_closed_schema(output_schema, label=f"MCP {tool_name} output")
        manifest[tool_name] = _freeze(
            {
                "input_schema": thaw(input_schema),
                "output_schema": thaw(output_schema),
            }
        )
    if mcp_schema_digest(manifest) != schema_sha:
        raise ToolProfileError("mcp.schema_sha256 does not match the local schema manifest")
    servers = mcp_raw.get("servers", {})
    if not isinstance(servers, Mapping) or servers:
        if not isinstance(servers, Mapping):
            raise ToolProfileError("mcp.servers must be an object")
        if production:
            raise ToolProfileError("production tools manifest must not define external MCP servers")
    mcp = MCPConfig(
        enabled=_require_bool(mcp_raw.get("enabled"), label="mcp.enabled"),
        allowed_profiles=_require_string_list(
            mcp_raw.get("allowed_profiles", []), label="mcp.allowed_profiles"
        ),
        sdk_version=sdk_version,
        schema_sha256=schema_sha,
        schema_manifest=MappingProxyType(manifest),
    )
    if production and (enabled or sandboxed or process.enabled or mcp.enabled):
        raise ToolProfileError("production tools manifest must be disabled by default")
    config = ToolkitConfig(
        enabled=enabled,
        sandboxed=sandboxed,
        production=production,
        profile_name=profile_name,
        workspaces=tuple(workspaces),
        process=process,
        mcp=mcp,
    )
    return ToolProfile(
        id=policy.id,
        policy=policy,
        policy_path=path,
        config=config,
        operations=MappingProxyType(operations),
        readers=MappingProxyType(readers),
    )


def default_tools_profile_path() -> Path:
    """Resolve the reviewed tools profile from checkout or installed wheel data."""
    try:
        return resource_path(PROFILE_TOOLS_RESOURCE)
    except (OSError, ValueError) as exc:
        raise ToolProfileError("tools profile is unavailable") from exc


def load_tools_profile(path: Path | str | None = None) -> ToolProfile:
    target = Path(path) if path is not None else default_tools_profile_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolProfileError("tools profile could not be loaded") from exc
    return _parse_profile(raw, target)


class LocalSlotStore:
    """Read-only view of authorized task slots used to resolve operation values."""

    def __init__(self, task: Task) -> None:
        if not isinstance(task, Task):
            raise ToolRegistryError("local slot store requires a validated Task")
        self._task = task
        self._slots = MappingProxyType(dict(task.slots))

    @property
    def task(self) -> Task:
        return self._task

    def value(self, slot_name: str) -> JsonScalar:
        slot = self._slots.get(slot_name)
        if slot is None:
            raise ToolRegistryError("slot is not authorized by the task")
        if slot.kind == SlotKind.SECRET_REF:
            raise ToolRegistryError("secret reference slots cannot become tool values")
        return slot.value

    def origin(self, slot_name: str) -> SlotOrigin:
        slot = self._slots.get(slot_name)
        if slot is None:
            raise ToolRegistryError("slot is not authorized by the task")
        return slot.origin

    def slot(self, slot_name: str) -> Slot:
        slot = self._slots.get(slot_name)
        if slot is None:
            raise ToolRegistryError("slot is not authorized by the task")
        return slot


@dataclass(frozen=True)
class ResolvedOperation:
    """Operation plus validated bindings resolved from local slots."""

    operation: ToolOperation
    bindings: Mapping[str, JsonScalar]
    bindings_digest: str
    scope: Scope
    workspace: WorkspaceDescriptor | None = None

    @property
    def params(self) -> tuple[str, ...]:
        return self.operation.params

    def value(self, name: str) -> JsonScalar:
        return self.bindings[name]

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation.id,
            "version": self.operation.version,
            "backend": self.operation.backend,
            "scope": self.operation.scope,
            "bindings": dict(self.bindings),
            "bindings_digest": self.bindings_digest,
            "workspace": self.workspace.id if self.workspace is not None else None,
        }


class ToolRegistry:
    """Ticket-01 Registry implementation plus local operation resolution."""

    def __init__(
        self,
        operations: Mapping[str, ToolOperation],
        readers: Mapping[str, ToolReaderSpec],
    ) -> None:
        self._operations = MappingProxyType(dict(operations))
        self._readers = MappingProxyType(dict(readers))

    @property
    def operations(self) -> Mapping[str, ToolOperation]:
        return self._operations

    @property
    def readers(self) -> Mapping[str, ToolReaderSpec]:
        return self._readers

    @property
    def operation_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._operations))

    def get_operation(self, operation_id: str) -> RegisteredSpec | None:
        operation = self._operations.get(operation_id)
        if operation is None:
            return None
        return RegisteredSpec(id=operation.id, params=operation.params)

    def get_skill(self, skill_id: str) -> RegisteredSpec | None:
        del skill_id
        return None

    def get_reader(self, reader_id: str) -> RegisteredSpec | None:
        reader = self._readers.get(reader_id)
        if reader is None:
            return None
        return RegisteredSpec(id=reader.id, params=reader.subjects, fields=reader.fields)

    def has_field(self, field_id: str) -> bool:
        return any(field_id in reader.fields for reader in self._readers.values())

    def resolve_operation(
        self,
        operation_id: str,
        bindings: Mapping[str, JsonScalar] | LocalSlotStore,
        scope: Scope,
    ) -> ResolvedOperation:
        """Resolve one registered operation with closed schema and scope checks."""
        if not isinstance(operation_id, str) or operation_id not in self._operations:
            raise ToolRegistryError("operation is not registered")
        if not isinstance(scope, Scope):
            raise ToolRegistryError("resolve_operation requires a validated Scope")
        operation = self._operations[operation_id]
        if isinstance(bindings, LocalSlotStore):
            raise ToolRegistryError(
                "bindings must be resolved to values before registry resolution"
            )
        normalized = operation.validate_bindings(bindings)
        digest = canonical_digest(
            {
                "operation": operation.id,
                "version": operation.version,
                "bindings": normalized,
                "scope_id": scope.id,
            }
        )
        return ResolvedOperation(
            operation=operation,
            bindings=MappingProxyType(normalized),
            bindings_digest=digest,
            scope=scope,
        )

    def resolve_slot_args(
        self,
        operation_id: str,
        args: Sequence[Any],
        scope: Scope,
        slot_store: LocalSlotStore,
    ) -> ResolvedOperation:
        """Resolve step args through the local slot store before registry validation."""
        if not isinstance(slot_store, LocalSlotStore):
            raise ToolRegistryError("slot_store must be a LocalSlotStore")
        if not isinstance(operation_id, str) or operation_id not in self._operations:
            raise ToolRegistryError("operation is not registered")
        bindings: dict[str, JsonScalar] = {}
        for arg in args:
            name = getattr(arg, "name", None)
            slot_name = getattr(arg, "slot", None)
            if not isinstance(name, str) or not isinstance(slot_name, str):
                raise ToolRegistryError("step argument is malformed")
            if name in bindings:
                raise ToolRegistryError("duplicate argument binding")
            if (
                name in ("path", "dest", "resource", "root", "source")
                and slot_store.origin(slot_name) == SlotOrigin.UNTRUSTED
            ):
                raise ToolRegistryError("untrusted slots cannot select tool paths")
            bindings[name] = slot_store.value(slot_name)
        return self.resolve_operation(operation_id, bindings, scope)

    def effect_for(self, operation_id: str) -> Effect:
        operation = self._operations.get(operation_id)
        if operation is None:
            raise ToolRegistryError("operation is not registered")
        return operation.effect

    def resolve_step_operation(self, operation_id: str, step_op: StepOp) -> ToolOperation:
        operation = self._operations.get(operation_id)
        if operation is None:
            raise ToolRegistryError("operation is not registered")
        if step_op != StepOp.INVOKE:
            raise ToolRegistryError("tool operations require the invoke step operation")
        return operation


@dataclass(frozen=True)
class ToolOutcome:
    """Contract Result plus local structured output, receipt and digest references."""

    result: Result
    output: dict[str, Any] | None = None
    receipt: Receipt | None = None
    digest: str | None = None
    reconciled: bool = False

    @property
    def action_id(self) -> str:
        return self.result.action_id

    @property
    def status(self) -> ResultStatus:
        return self.result.status

    @property
    def code(self) -> ErrorCode:
        return self.result.code

    @property
    def effect(self) -> ResultEffect:
        return self.result.effect

    @property
    def evidence_ref(self) -> str | None:
        return self.result.evidence_ref


@dataclass(frozen=True)
class _BoundInvocation:
    intent: Intent
    resolved: ResolvedOperation
    step: Step
    task: Task
    observation_id: str


@dataclass(frozen=True)
class _WriteAttribution:
    action_id: str
    workspace: Workspace
    ref: str
    digest: str
    size: int
    identity: tuple[int, int]
    output: dict[str, Any]


@dataclass(frozen=True)
class _BackendOutcome:
    status: ResultStatus
    code: ErrorCode
    effect: ResultEffect
    output: dict[str, Any] | None = None
    evidence_ref: str | None = None
    digest: str | None = None
    attribution: _WriteAttribution | None = None


class _ControllerClock:
    def __init__(self, controller: StopController) -> None:
        self._controller = controller

    def now_ns(self) -> int:
        return self._controller.now_ns()


def _local_evidence_ref(action_id: str) -> str:
    safe = action_id.replace("-", "")[:16]
    return f"tool:evidence:{safe}"


def _result(
    intent: Intent,
    *,
    status: ResultStatus,
    code: ErrorCode,
    effect: ResultEffect,
    evidence_ref: str | None = None,
) -> Result:
    return Result(
        action_id=intent.action_id,
        status=status,
        code=code,
        effect=effect,
        evidence_ref=evidence_ref,
    )


class Toolkit:
    """Ticket-07 typed local operations over real 01/03/04 contracts."""

    def __init__(
        self,
        profile: ToolProfile | None = None,
        *,
        controller: StopController | None = None,
        authority: PermitAuthority | None = None,
        clock: Clock | None = None,
        journal: Journal | None = None,
        process_adapters: Mapping[str, Any] | None = None,
        mcp_clients: Mapping[str, Any] | None = None,
        readers: Mapping[str, Any] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.profile = profile if profile is not None else load_tools_profile()
        if not isinstance(self.profile, ToolProfile):
            raise ToolRegistryError("Toolkit requires a ToolProfile")
        if controller is not None and not isinstance(controller, StopController):
            raise ToolRegistryError("controller must be a StopController")
        if clock is not None and not hasattr(clock, "now_ns"):
            raise ToolRegistryError("clock must provide now_ns")
        self.controller: StopController = (
            controller if controller is not None else StopController(clock=clock)
        )
        self._clock: Clock = clock if clock is not None else _ControllerClock(self.controller)
        if authority is not None:
            if not isinstance(authority, PermitAuthority):
                raise ToolRegistryError("authority must be a PermitAuthority")
            if authority.controller is not self.controller:
                raise ToolRegistryError("authority belongs to another controller")
            self.authority = authority
        else:
            self.authority = PermitAuthority(self.controller, clock=clock)
        if journal is not None and not isinstance(journal, Journal):
            raise ToolRegistryError("journal must be a ticket-04 Journal")
        self.journal: Journal | None = journal
        self.registry = ToolRegistry(self.profile.operations, self.profile.readers)
        self.process_adapters: dict[str, Any] = dict(process_adapters or {})
        self.mcp_clients: dict[str, Any] = dict(mcp_clients or {})
        from .readers import WorkspaceReader

        self.readers: dict[str, Any] = {"workspace_reader": WorkspaceReader()}
        if readers:
            self.readers.update(dict(readers))
        self._workspaces: dict[str, Workspace] = {}
        try:
            for descriptor in self.profile.config.workspaces:
                if descriptor.id in self._workspaces:
                    raise ToolPolicyError("duplicate workspace descriptor id")
                self._workspaces[descriptor.id] = open_workspace(descriptor)
        except BaseException:
            for workspace in self._workspaces.values():
                workspace.close()
            raise
        self.run_id = run_id if run_id is not None else new_uuid4()
        self._closed = False
        self._scope: Scope | None = None
        self._scopes: dict[str, Scope] = {}
        self._task: Task | None = None
        self._observation: Observation | None = None
        self._revision = 0
        self._bound: dict[str, _BoundInvocation] = {}
        self._resolved: dict[str, ResolvedOperation] = {}
        self._attributions: dict[str, _WriteAttribution] = {}
        self._subject_paths: dict[str, str] = {}
        self._reported_search: dict[str, tuple[Any, ...]] = {}
        self._last_outputs: dict[str, dict[str, Any]] = {}

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def workspaces(self) -> Mapping[str, Workspace]:
        return MappingProxyType(self._workspaces)

    @property
    def last_observation(self) -> Observation | None:
        return self._observation

    @property
    def last_outputs(self) -> Mapping[str, Mapping[str, Any]]:
        return MappingProxyType(self._last_outputs)

    def _now_ns(self) -> int:
        value = self._clock.now_ns()
        if type(value) is not int or value < 0:
            raise ToolRegistryError("monotonic clock must return non-negative integer nanoseconds")
        return value

    def _require_open(self) -> None:
        if self._closed:
            raise ToolRegistryError("toolkit is closed")

    def _select_workspace_descriptor(
        self, scope: Scope, operation_scope: str
    ) -> WorkspaceDescriptor:
        allowed_roots: list[Path] = []
        for root_text in scope.roots:
            if isinstance(root_text, str) and root_text and "\x00" not in root_text:
                try:
                    allowed_roots.append(Path(root_text).resolve(strict=False))
                except OSError:
                    continue
        for workspace in self._workspaces.values():
            descriptor = workspace.descriptor
            if descriptor.scope != operation_scope:
                continue
            try:
                workspace_root = descriptor.root.resolve(strict=False)
            except OSError:
                continue
            if any(
                workspace_root == allowed or allowed in workspace_root.parents
                for allowed in allowed_roots
            ):
                return descriptor
        raise ToolPolicyError("no scoped workspace descriptor is authorized by this scope")

    def _workspace_for_descriptor(self, descriptor: WorkspaceDescriptor) -> Workspace:
        workspace = self._workspaces.get(descriptor.id)
        if workspace is None:
            raise ToolPolicyError("workspace descriptor is not open")
        return workspace

    def _validate_workspace_bindings(
        self,
        operation: ToolOperation,
        bindings: Mapping[str, JsonScalar],
        descriptor: WorkspaceDescriptor,
    ) -> None:
        if operation.id == "workspace.read_text":
            validate_relative_path(bindings["resource"], label="resource")
        elif operation.id == "workspace.find_text":
            validate_relative_path(bindings["root"], label="root", allow_root=True)
        elif operation.id == "workspace.create_draft":
            parts = validate_relative_path(bindings["dest"], label="dest")
            draft_parts = descriptor.draft_parts
            if len(parts) <= len(draft_parts) or parts[: len(draft_parts)] != draft_parts:
                raise ToolPolicyError("draft destination is outside the designated draft directory")
            body = bindings["body"]
            if type(body) is not str:
                raise ToolRegistryError("draft body must be text")
            if len(body.encode("utf-8")) > descriptor.max_draft_bytes:
                raise ToolPolicyError("draft body exceeds the descriptor byte limit")

    def _enforce_backend_policy(
        self, operation: ToolOperation, descriptor: WorkspaceDescriptor | None
    ) -> None:
        if not self.profile.enabled:
            raise ToolPolicyError("tools profile is disabled by default")
        if operation.backend == "workspace":
            if descriptor is None:
                raise ToolPolicyError("workspace operation has no authorized workspace")
            return
        config = self.profile.config
        if operation.backend == "process":
            if not (
                config.sandboxed
                and config.process.enabled
                and config.profile_name in config.process.allowed_profiles
            ):
                raise ToolPolicyError(
                    "process backend is disabled outside a sandboxed allowlisted profile"
                )
            if "sandboxed_process_profile" not in operation.required_capabilities:
                raise ToolPolicyError("process operation lacks sandboxed capability requirement")
            adapter = self.process_adapters.get(operation.id)
            if adapter is None:
                raise ToolPolicyError("no fixed process adapter is configured for this operation")
            spec = getattr(adapter, "spec", None)
            if spec is None or getattr(spec, "operation_id", None) != operation.id:
                raise ToolPolicyError("process adapter operation identity mismatch")
            if tuple(sorted(param.name for param in spec.parameters)) != operation.params:
                raise ToolPolicyError("process adapter parameters do not match the registry schema")
            if (
                spec.timeout_ms > operation.timeout_ms
                or spec.timeout_ms > config.process.timeout_ms
            ):
                raise ToolPolicyError("process adapter timeout exceeds the reviewed limit")
            if spec.max_output_bytes > operation.max_output_bytes:
                raise ToolPolicyError("process adapter output cap exceeds the registry limit")
            return
        if operation.backend == "mcp":
            if not (
                config.sandboxed
                and config.mcp.enabled
                and config.profile_name in config.mcp.allowed_profiles
            ):
                raise ToolPolicyError(
                    "MCP backend is disabled outside a sandboxed allowlisted profile"
                )
            required = {"sandboxed_mcp_profile", "pinned_executable", "pinned_schema"}
            if not required <= set(operation.required_capabilities):
                raise ToolPolicyError("MCP operation lacks pinned sandbox capability requirements")
            client = self.mcp_clients.get(operation.id)
            if client is None:
                raise ToolPolicyError("no approved sandboxed MCP client is configured")
            spec = getattr(client, "spec", None)
            if spec is None or getattr(spec, "schema_sha256", None) != config.mcp.schema_sha256:
                raise ToolPolicyError("MCP server schema pin does not match the local manifest")
            if getattr(spec, "sdk_version", None) != config.mcp.sdk_version:
                raise ToolPolicyError("MCP SDK pin mismatch")
            if getattr(spec, "timeout_ms", 0) > operation.timeout_ms:
                raise ToolPolicyError("MCP server timeout exceeds the registry limit")
            return
        raise ToolPolicyError("unregistered operation backend")

    def _finalize_resolved(self, resolved: ResolvedOperation, scope: Scope) -> ResolvedOperation:
        scope_obj = scope
        self._scopes[scope_obj.id] = scope_obj
        operation = resolved.operation
        descriptor: WorkspaceDescriptor | None = None
        if operation.backend == "workspace":
            descriptor = self._select_workspace_descriptor(scope_obj, operation.scope)
            self._validate_workspace_bindings(operation, resolved.bindings, descriptor)
        self._enforce_backend_policy(operation, descriptor)
        if descriptor is not None:
            return replace(resolved, workspace=descriptor)
        return resolved

    def resolve_operation(
        self,
        operation_id: str,
        bindings: Mapping[str, JsonScalar],
        scope: Scope,
    ) -> ResolvedOperation:
        self._require_open()
        if not isinstance(scope, Scope):
            raise ToolRegistryError("resolve_operation requires a validated Scope")
        if not self.profile.enabled:
            raise ToolPolicyError("tools profile is disabled by default")
        registry_resolved = self.registry.resolve_operation(operation_id, bindings, scope)
        return self._finalize_resolved(registry_resolved, scope)

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        self._require_open()
        if not isinstance(scope, Scope):
            raise MismatchError("observe requires a validated Scope")
        if type(deadline) is not int or deadline < 0:
            raise ToolRegistryError("deadline must be a non-negative integer")
        self.controller.require_active(self.controller.epoch)
        now = self._now_ns()
        if deadline < now:
            raise ToolTimeoutError("observation deadline elapsed")
        self._scope = scope
        self._scopes[scope.id] = scope
        self._revision += 1
        observation = Observation(
            v=1,
            id=f"tools-obs-{self._revision}",
            run_id=self.run_id,
            lane=Lane.TOOL,
            scope_id=scope.id,
            surface="tools",
            revision=self._revision,
            observed_ns=now,
            nodes=[],
            facts={
                "state": "ready",
                "revision": self._revision,
                "count": len(self.registry.operations),
            },
            frame_id=None,
        )
        self._observation = observation
        return observation

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self._require_open()
        self.controller.require_active(self.controller.epoch)
        if (
            not isinstance(step, Step)
            or not isinstance(obs, Observation)
            or not isinstance(task, Task)
        ):
            raise ToolRegistryError("resolve requires Step, Observation and Task contracts")
        if self._observation is None or obs.id != self._observation.id:
            raise StaleObservationError("observation handle is not current")
        if self._scope is None or obs.scope_id != self._scope.id or task.scope_id != self._scope.id:
            raise MismatchError("observation, task and toolkit scope differ")
        if step.op != StepOp.INVOKE:
            raise ToolRegistryError("tool operations require an invoke step")
        operation = self.registry.operations.get(step.target)
        if operation is None:
            raise ToolRegistryError("operation is not registered")
        slot_store = LocalSlotStore(task)
        bound_operation = self.registry.resolve_slot_args(
            step.target, step.args, self._scope, slot_store
        )
        resolved = self._finalize_resolved(bound_operation, self._scope)
        action_id = new_uuid4()
        now = self._now_ns()
        deadline_ns = now + task.deadline_ms * 1_000_000
        intent = resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self.controller.epoch,
            action_id=action_id,
            deadline_ns=deadline_ns,
            effect=operation.effect,
            before=(),
            after=list(task.checks),
        )
        if dict(intent.bindings) != dict(resolved.bindings):
            raise ToolRegistryError("resolved slot bindings disagree with intent bindings")
        self._task = task
        self._resolved[action_id] = resolved
        self._bound[action_id] = _BoundInvocation(
            intent=intent,
            resolved=resolved,
            step=step,
            task=task,
            observation_id=obs.id,
        )
        return intent

    def policy_surface(
        self,
        observation: Observation,
        scope: Scope,
        intent: Intent,
        task: Task,
    ) -> Surface:
        self._require_open()
        if (
            not isinstance(scope, Scope)
            or not isinstance(intent, Intent)
            or not isinstance(task, Task)
        ):
            raise ToolRegistryError("policy_surface requires scope, intent and task contracts")
        if not isinstance(observation, Observation):
            raise ToolRegistryError("policy_surface requires an Observation")
        bound = self._bound.get(intent.action_id)
        if bound is not None:
            resolved = bound.resolved
            slot_bindings = {arg.name: arg.slot for arg in bound.step.args}
        else:
            resolved = self.resolve_operation(intent.target, dict(intent.bindings), scope)
            slot_bindings = {}
        operation = resolved.operation
        operation_spec = OperationSpec(
            id=operation.id,
            effect=operation.effect,
            reversible=(operation.effect == Effect.DRAFT),
            known_effect=True,
            tags=frozenset({operation.backend}),
            role="tool",
            parameters=operation.params,
        )
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.TOOL,
            surface="tools",
            origin=None,
            domain=None,
            targets={},
            operation=operation_spec,
            operations={operation.id: operation_spec},
            requested_rules=(),
            profile=self.profile.policy,
            profile_path=self.profile.policy_path,
            controller=self.controller,
            authority=self.authority,
            watchdog=WatchdogHealth.managed_ready(),
            physical=False,
            attended=True,
            unattended=False,
            slot_bindings=slot_bindings,
            resource_version=intent.revision,
            tags=frozenset(),
        )

    def _lookup_resolved(self, intent: Intent) -> ResolvedOperation:
        bound = self._bound.get(intent.action_id)
        if bound is not None:
            if bound.intent.model_dump(mode="json") != intent.model_dump(mode="json"):
                raise ToolRegistryError("intent changed after resolution")
            return bound.resolved
        cached = self._resolved.get(intent.action_id)
        if cached is not None:
            return cached
        scope = self._scopes.get(intent.scope_id)
        if scope is None:
            raise ToolRegistryError("intent scope has not been observed or resolved")
        resolved = self.resolve_operation(intent.target, dict(intent.bindings), scope)
        if resolved.operation.effect != intent.effect:
            raise ToolRegistryError("intent effect does not match the registered operation")
        self._resolved[intent.action_id] = resolved
        return resolved

    def _guard_for(self, intent: Intent) -> Callable[[], None]:
        def guard() -> None:
            self.controller.require_active(intent.epoch)
            if self._now_ns() > intent.deadline_ns:
                raise ToolTimeoutError("tool operation deadline elapsed")

        return guard

    async def _execute_backend(
        self, intent: Intent, resolved: ResolvedOperation, guard: Callable[[], None]
    ) -> _BackendOutcome:
        operation = resolved.operation
        try:
            if operation.backend == "workspace":
                descriptor = resolved.workspace
                if descriptor is None:
                    raise ToolPolicyError("workspace operation has no descriptor")
                workspace = self._workspace_for_descriptor(descriptor)
                if operation.id == "workspace.read_text":
                    result = workspace.read_text(resolved.bindings["resource"], guard=guard)
                    output = operation.validate_output(result.as_dict())
                    self._subject_paths["workspace:file"] = str(resolved.bindings["resource"])
                    self._last_outputs[operation.id] = output
                    return _BackendOutcome(
                        status=ResultStatus.OK,
                        code=ErrorCode.OK,
                        effect=ResultEffect.NONE,
                        output=output,
                        evidence_ref=result.ref,
                        digest=result.sha256,
                    )
                if operation.id == "workspace.find_text":
                    found = workspace.find_text(
                        resolved.bindings["root"],
                        resolved.bindings["query"],
                        deadline_ns=intent.deadline_ns,
                        guard=guard,
                        clock_ns=self._now_ns,
                    )
                    output = operation.validate_output(found.as_dict())
                    self._reported_search["workspace:search"] = found.results
                    self._last_outputs[operation.id] = output
                    digest = canonical_digest(output)
                    return _BackendOutcome(
                        status=ResultStatus.OK,
                        code=ErrorCode.OK,
                        effect=ResultEffect.NONE,
                        output=output,
                        evidence_ref=f"workspace:find:{digest[:24]}",
                        digest=digest,
                    )
                if operation.id == "workspace.create_draft":
                    try:
                        created = workspace.create_draft(
                            resolved.bindings["dest"], resolved.bindings["body"], guard=guard
                        )
                    except WorkspacePublishedError as exc:
                        published = exc.published
                        published_output = operation.validate_output(published.as_dict())
                        attribution = _WriteAttribution(
                            action_id=intent.action_id,
                            workspace=workspace,
                            ref=published.ref,
                            digest=published.sha256,
                            size=published.bytes,
                            identity=published.identity,
                            output=published_output,
                        )
                        return _BackendOutcome(
                            status=ResultStatus.UNKNOWN,
                            code=ErrorCode.UNCERTAIN,
                            effect=ResultEffect.POSSIBLE,
                            output=None,
                            evidence_ref=None,
                            digest=published.sha256,
                            attribution=attribution,
                        )
                    output = operation.validate_output(created.as_dict())
                    self._subject_paths["workspace:draft"] = str(resolved.bindings["dest"])
                    self._last_outputs[operation.id] = output
                    attribution = _WriteAttribution(
                        action_id=intent.action_id,
                        workspace=workspace,
                        ref=created.ref,
                        digest=created.sha256,
                        size=created.bytes,
                        identity=created.identity,
                        output=output,
                    )
                    return _BackendOutcome(
                        status=ResultStatus.OK,
                        code=ErrorCode.OK,
                        effect=ResultEffect.CONFIRMED,
                        output=output,
                        evidence_ref=created.receipt,
                        digest=created.sha256,
                        attribution=attribution,
                    )
                raise ToolPolicyError("workspace operation is not registered in the toolkit")
            if operation.backend == "process":
                adapter = self.process_adapters.get(operation.id)
                if adapter is None:
                    raise ToolPolicyError("no fixed process adapter is configured")
                outcome = await adapter.invoke(
                    operation.id,
                    resolved.bindings,
                    guard=guard,
                    deadline_ns=intent.deadline_ns,
                    clock_ns=self._now_ns,
                )
                raw_output = {
                    "stdout": outcome.stdout,
                    "stderr": outcome.stderr,
                    "returncode": outcome.returncode,
                }
                output = operation.validate_output(raw_output)
                if outcome.returncode != 0:
                    return _BackendOutcome(
                        status=ResultStatus.REFUSED,
                        code=ErrorCode.UNAVAILABLE,
                        effect=ResultEffect.NONE,
                        output=None,
                    )
                digest = canonical_digest(output)
                self._last_outputs[operation.id] = output
                return _BackendOutcome(
                    status=ResultStatus.OK,
                    code=ErrorCode.OK,
                    effect=ResultEffect.NONE,
                    output=output,
                    evidence_ref=f"process:output:{digest[:24]}",
                    digest=digest,
                )
            if operation.backend == "mcp":
                client = self.mcp_clients.get(operation.id)
                if client is None:
                    raise ToolPolicyError("no approved sandboxed MCP client is configured")
                output_raw = await client.invoke(
                    operation.id,
                    resolved.bindings,
                    guard=guard,
                    deadline_ns=intent.deadline_ns,
                    clock_ns=self._now_ns,
                )
                output = operation.validate_output(output_raw)
                digest = canonical_digest(output)
                self._last_outputs[operation.id] = output
                order_id = output.get("order_id")
                return _BackendOutcome(
                    status=ResultStatus.OK,
                    code=ErrorCode.OK,
                    effect=ResultEffect.NONE,
                    output=output,
                    evidence_ref=f"mcp:orders.lookup:{order_id}",
                    digest=digest,
                )
            raise ToolPolicyError("unregistered operation backend")
        except StopRequested:
            return _BackendOutcome(
                status=ResultStatus.REFUSED,
                code=ErrorCode.INTERRUPTED,
                effect=ResultEffect.NONE,
            )
        except WorkspaceUncertainError:
            return _BackendOutcome(
                status=ResultStatus.UNKNOWN,
                code=ErrorCode.UNCERTAIN,
                effect=ResultEffect.POSSIBLE,
            )
        except DeskAgentError as exc:
            code = exc.code
            if code == ErrorCode.UNCERTAIN:
                return _BackendOutcome(
                    status=ResultStatus.UNKNOWN,
                    code=code,
                    effect=ResultEffect.POSSIBLE,
                )
            return _BackendOutcome(
                status=ResultStatus.REFUSED,
                code=code,
                effect=ResultEffect.NONE,
            )
        except Exception:
            return _BackendOutcome(
                status=ResultStatus.UNKNOWN,
                code=ErrorCode.UNCERTAIN,
                effect=ResultEffect.POSSIBLE,
            )

    def _fail_journal_pre_dispatch(
        self, receipt: Receipt | None, *, reason: str, code: ErrorCode
    ) -> Receipt | None:
        if receipt is None or self.journal is None:
            return receipt
        try:
            current = self.journal.get_receipt(receipt.id)
        except JournalError:
            return receipt
        try:
            if current.state == ActionState.PREPARED:
                return self.journal.advance(
                    receipt.id,
                    ActionState.PREPARED,
                    ActionState.FAILED,
                    {"reason": reason, "code": code.value},
                )
            if current.state == ActionState.ISSUING:
                return self.journal.advance(
                    receipt.id,
                    ActionState.ISSUING,
                    ActionState.FAILED,
                    {
                        "read_back": True,
                        "evidence_ref": _local_evidence_ref(receipt.id),
                        "reason": reason,
                        "code": code.value,
                        "effect": "none",
                        "outcome": "failed",
                    },
                )
        except JournalError:
            return current
        return current

    @staticmethod
    def _failure_reason(code: ErrorCode) -> str:
        if code == ErrorCode.TIMEOUT:
            return "timeout"
        if code == ErrorCode.INTERRUPTED:
            return "interrupted"
        if code == ErrorCode.MISMATCH:
            return "mismatch"
        if code == ErrorCode.BLOCKED:
            return "blocked"
        return "refused"

    async def invoke(self, intent: Intent, permit: Permit) -> ToolOutcome:
        self._require_open()
        if not isinstance(intent, Intent):
            raise ToolRegistryError("invoke requires a validated Intent")
        try:
            self.controller.require_active(intent.epoch)
            resolved = self._lookup_resolved(intent)
        except StopRequested:
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.INTERRUPTED,
                    effect=ResultEffect.NONE,
                )
            )
        except DeskAgentError as exc:
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=exc.code,
                    effect=ResultEffect.NONE,
                )
            )
        if self._now_ns() > intent.deadline_ns:
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.TIMEOUT,
                    effect=ResultEffect.NONE,
                )
            )
        receipt: Receipt | None = None
        if self.journal is not None:
            try:
                receipt = self.journal.begin(
                    intent,
                    profile=self.profile.policy.id,
                    policy_rev=self.profile.policy.policy_revision,
                )
            except JournalError as exc:
                return ToolOutcome(
                    _result(
                        intent,
                        status=ResultStatus.REFUSED,
                        code=exc.code if exc.code != ErrorCode.INVALID else ErrorCode.BLOCKED,
                        effect=ResultEffect.NONE,
                    ),
                    receipt=None,
                )
        guard = self._guard_for(intent)
        backend_outcome: _BackendOutcome | None = None

        async def start() -> _BackendOutcome:
            self.controller.require_active(intent.epoch)
            if receipt is not None:
                assert self.journal is not None
                self.journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)
            self.controller.require_active(intent.epoch)
            return await self._execute_backend(intent, resolved, guard)

        try:
            backend_outcome = await DispatchGate(self.controller, self.authority).handoff_async(
                intent, permit, start
            )
        except StopRequested:
            updated = self._fail_journal_pre_dispatch(
                receipt, reason="interrupted", code=ErrorCode.INTERRUPTED
            )
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.INTERRUPTED,
                    effect=ResultEffect.NONE,
                ),
                receipt=updated,
            )
        except (PermitError, ApprovalError, PolicyDenied, SafetyError):
            updated = self._fail_journal_pre_dispatch(
                receipt, reason="refused", code=ErrorCode.REFUSAL
            )
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.REFUSAL,
                    effect=ResultEffect.NONE,
                ),
                receipt=updated,
            )
        except JournalError as exc:
            updated = self._fail_journal_pre_dispatch(
                receipt, reason="pre_dispatch_failure", code=ErrorCode.BLOCKED
            )
            del exc
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.BLOCKED,
                    effect=ResultEffect.NONE,
                ),
                receipt=updated,
            )
        except DeskAgentError as exc:
            updated = self._fail_journal_pre_dispatch(
                receipt, reason="pre_dispatch_failure", code=exc.code
            )
            return ToolOutcome(
                _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=exc.code,
                    effect=ResultEffect.NONE,
                ),
                receipt=updated,
            )
        outcome = backend_outcome
        if outcome.attribution is not None:
            self._attributions[intent.action_id] = outcome.attribution
        if outcome.status == ResultStatus.OK:
            stopped_after = self.controller.stopped or self.controller.epoch != intent.epoch
            if stopped_after:
                if resolved.operation.effect == Effect.READ:
                    outcome = _BackendOutcome(
                        status=ResultStatus.REFUSED,
                        code=ErrorCode.INTERRUPTED,
                        effect=ResultEffect.NONE,
                    )
                else:
                    outcome = _BackendOutcome(
                        status=ResultStatus.UNKNOWN,
                        code=ErrorCode.INTERRUPTED,
                        effect=ResultEffect.CONFIRMED,
                        output=outcome.output,
                        evidence_ref=outcome.evidence_ref,
                        digest=outcome.digest,
                        attribution=outcome.attribution,
                    )
        if outcome.output is not None:
            self._last_outputs[intent.target] = outcome.output
        if self.journal is None or receipt is None:
            result = _result(
                intent,
                status=outcome.status,
                code=outcome.code,
                effect=outcome.effect,
                evidence_ref=outcome.evidence_ref if outcome.status == ResultStatus.OK else None,
            )
            return ToolOutcome(result, output=outcome.output, receipt=None, digest=outcome.digest)
        return self._persist_outcome(intent, receipt, outcome)

    def _persist_outcome(
        self, intent: Intent, receipt: Receipt, outcome: _BackendOutcome
    ) -> ToolOutcome:
        assert self.journal is not None
        if outcome.status == ResultStatus.OK:
            effect_text = outcome.effect.value
            try:
                self.journal.advance(
                    receipt.id,
                    ActionState.ISSUING,
                    ActionState.ACK,
                    {"code": "OK", "effect": effect_text, "outcome": "ack"},
                )
            except JournalError:
                current = self._receipt_or_none(receipt.id) or receipt
                result = _result(
                    intent,
                    status=ResultStatus.UNKNOWN,
                    code=ErrorCode.UNCERTAIN,
                    effect=(
                        ResultEffect.CONFIRMED
                        if outcome.effect == ResultEffect.CONFIRMED
                        else ResultEffect.POSSIBLE
                    ),
                )
                return ToolOutcome(
                    result,
                    output=outcome.output,
                    receipt=current,
                    digest=outcome.digest,
                )
            evidence = outcome.evidence_ref or _local_evidence_ref(intent.action_id)
            try:
                verified = self.journal.advance(
                    receipt.id,
                    ActionState.ACK,
                    ActionState.VERIFIED,
                    {
                        "read_back": True,
                        "evidence_ref": evidence,
                        "code": "OK",
                        "effect": effect_text,
                        "outcome": "verified",
                    },
                )
            except JournalError:
                current = self._receipt_or_none(receipt.id) or receipt
                result = _result(
                    intent,
                    status=ResultStatus.UNKNOWN,
                    code=ErrorCode.UNCERTAIN,
                    effect=(
                        ResultEffect.CONFIRMED
                        if outcome.effect == ResultEffect.CONFIRMED
                        else ResultEffect.POSSIBLE
                    ),
                )
                return ToolOutcome(
                    result,
                    output=outcome.output,
                    receipt=current,
                    digest=outcome.digest,
                )
            result = _result(
                intent,
                status=ResultStatus.OK,
                code=ErrorCode.OK,
                effect=outcome.effect,
                evidence_ref=evidence,
            )
            return ToolOutcome(
                result,
                output=outcome.output,
                receipt=verified,
                digest=outcome.digest,
            )
        if outcome.status == ResultStatus.REFUSED:
            updated = self._fail_journal_pre_dispatch(
                receipt,
                reason=self._failure_reason(outcome.code),
                code=outcome.code,
            )
            result = _result(
                intent,
                status=ResultStatus.REFUSED,
                code=outcome.code,
                effect=ResultEffect.NONE,
            )
            return ToolOutcome(result, output=None, receipt=updated, digest=None)
        # Unknown/possible effect: record UNCERTAIN and leave for reconcile.
        updated = self._receipt_or_none(receipt.id) or receipt
        try:
            current = self.journal.get_receipt(receipt.id)
            if current.state == ActionState.ISSUING:
                reason = "timeout" if outcome.code == ErrorCode.TIMEOUT else "uncertain"
                updated = self.journal.advance(
                    receipt.id,
                    ActionState.ISSUING,
                    ActionState.UNCERTAIN,
                    {"reason": reason, "code": outcome.code.value},
                )
        except JournalError:
            pass
        result = _result(
            intent,
            status=ResultStatus.UNKNOWN,
            code=outcome.code,
            effect=outcome.effect,
        )
        return ToolOutcome(
            result,
            output=outcome.output,
            receipt=updated,
            digest=outcome.digest,
        )

    def _receipt_or_none(self, receipt_id: str) -> Receipt | None:
        if self.journal is None:
            return None
        try:
            return self.journal.get_receipt(receipt_id)
        except JournalError:
            return None

    def _block_receipt(self, receipt: Receipt | None) -> Receipt | None:
        if receipt is None or self.journal is None:
            return receipt
        try:
            current = self.journal.get_receipt(receipt.id)
        except JournalError:
            return receipt
        if current.state == ActionState.BLOCKED:
            return current
        if current.state in (
            ActionState.ISSUING,
            ActionState.ACK,
            ActionState.UNCERTAIN,
        ):
            try:
                return self.journal.advance(
                    receipt.id,
                    current.state,
                    ActionState.BLOCKED,
                    {"reason": "manual_reconciliation_required"},
                )
            except JournalError:
                return current
        return current

    def reconcile(self, receipt: Receipt | str) -> ToolOutcome:
        """Independently reconcile an issued write using prior receipt and target identity."""
        self._require_open()
        if isinstance(receipt, str):
            if self.journal is None:
                raise ToolRegistryError("reconcile by id requires a journal")
            resolved_receipt = self.journal.get_receipt(receipt)
        elif isinstance(receipt, Receipt):
            resolved_receipt = receipt
        else:
            raise ToolRegistryError("reconcile requires a Receipt or receipt id")
        action_id = resolved_receipt.id
        action_intent = self._bound.get(action_id)
        if action_intent is not None:
            intent = action_intent.intent
        else:
            intent = self._synthetic_intent(resolved_receipt)
        attribution = self._attributions.get(action_id)
        if attribution is None:
            blocked = self._block_receipt(resolved_receipt)
            result = _result(
                intent,
                status=ResultStatus.REFUSED,
                code=ErrorCode.BLOCKED,
                effect=ResultEffect.POSSIBLE,
            )
            return ToolOutcome(result, receipt=blocked, reconciled=True)
        if resolved_receipt.state == ActionState.BLOCKED:
            result = _result(
                intent,
                status=ResultStatus.REFUSED,
                code=ErrorCode.BLOCKED,
                effect=ResultEffect.POSSIBLE,
            )
            return ToolOutcome(result, receipt=resolved_receipt, reconciled=True)
        try:
            probe = attribution.workspace.probe(
                attribution.ref, max_bytes=max(attribution.size, 1) + 4096
            )
        except DeskAgentError:
            probe = None
        verified = (
            probe is not None
            and probe.exists
            and probe.regular
            and probe.nlink == 1
            and probe.dev == attribution.identity[0]
            and probe.ino == attribution.identity[1]
            and probe.size == attribution.size
            and probe.sha256 == attribution.digest
        )
        if not verified:
            blocked = self._block_receipt(resolved_receipt)
            result = _result(
                intent,
                status=ResultStatus.REFUSED,
                code=ErrorCode.BLOCKED,
                effect=ResultEffect.POSSIBLE,
            )
            return ToolOutcome(result, receipt=blocked, reconciled=True)
        evidence_ref = None
        if action_intent is not None and self._bound_resolved(action_id) is not None:
            created = attribution.output.get("receipt")
            if isinstance(created, str):
                evidence_ref = created
        if evidence_ref is None:
            evidence_ref = f"workspace:draft:{attribution.digest[:24]}"
        updated = resolved_receipt
        if self.journal is not None:
            current = self._receipt_or_none(resolved_receipt.id) or resolved_receipt
            if current.state == ActionState.VERIFIED:
                updated = current
            elif current.state in (
                ActionState.ISSUING,
                ActionState.ACK,
                ActionState.UNCERTAIN,
            ):
                try:
                    updated = self.journal.advance(
                        resolved_receipt.id,
                        current.state,
                        ActionState.VERIFIED,
                        {
                            "read_back": True,
                            "evidence_ref": evidence_ref,
                            "code": "OK",
                            "effect": "confirmed",
                            "outcome": "verified",
                        },
                    )
                except JournalError:
                    updated = current
            elif current.state == ActionState.BLOCKED:
                result = _result(
                    intent,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.BLOCKED,
                    effect=ResultEffect.POSSIBLE,
                )
                return ToolOutcome(result, receipt=current, reconciled=True)
        result = _result(
            intent,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref=evidence_ref,
        )
        return ToolOutcome(
            result,
            output=attribution.output,
            receipt=updated,
            digest=attribution.digest,
            reconciled=True,
        )

    def _bound_resolved(self, action_id: str) -> ResolvedOperation | None:
        bound = self._bound.get(action_id)
        return bound.resolved if bound is not None else None

    def _synthetic_intent(self, receipt: Receipt) -> Intent:
        bound = self._bound.get(receipt.id)
        if bound is not None:
            return bound.intent
        return Intent(
            run_id=self.run_id,
            action_id=receipt.id,
            epoch=0,
            lane=Lane.TOOL,
            op=StepOp.INVOKE,
            target=receipt.target_ref,
            bindings={},
            scope_id=self._scope.id if self._scope is not None else new_uuid4(),
            revision=0,
            before=[],
            after=[],
            effect=Effect.DRAFT,
            deadline_ns=self._now_ns(),
        )

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        outcome = await self.invoke(intent, permit)
        return outcome.result

    async def read(self, check: Check, deadline: int) -> Verdict:
        self._require_open()
        if not isinstance(check, Check):
            raise ToolRegistryError("read requires a validated Check")
        if type(deadline) is not int or deadline < 0:
            raise ToolRegistryError("deadline must be a non-negative integer")
        spec = self.registry.get_reader(check.reader)
        if spec is None:
            raise ToolRegistryError("check reader is not registered")
        if check.field not in spec.fields and not self.registry.has_field(check.field):
            raise ToolRegistryError("check field is not registered for this reader")
        reader = self.readers.get(check.reader)
        if reader is None:
            raise ToolRegistryError("reader implementation is unavailable")
        from .readers import ToolReadContext

        scope = self._scope
        if scope is None and self._scopes:
            scope = next(iter(self._scopes.values()))
        if scope is None:
            raise ToolRegistryError("toolkit has no active scope for read-back")
        workspace: Workspace | None = None
        try:
            descriptor = self._select_workspace_descriptor(scope, "workspace")
            workspace = self._workspace_for_descriptor(descriptor)
        except ToolPolicyError:
            workspace = None
        context = ToolReadContext(
            scope=scope,
            task=self._task,
            workspace=workspace,
            clock_ns=self._now_ns,
            subject_paths=dict(self._subject_paths),
            reported_search=dict(self._reported_search),
        )
        verdict: Verdict = await reader.read(check, context, deadline)
        return verdict

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for client in list(self.mcp_clients.values()):
            close = getattr(client, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    await close()
        for workspace in self._workspaces.values():
            workspace.close()


ToolsDriver = Toolkit
