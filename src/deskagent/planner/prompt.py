"""Static prompt, provider-compatible strict schema and request shaping for ticket 05.

The static prefix is intentionally byte-stable: one system text block ending in
the five-minute ephemeral cache breakpoint and one custom client tool whose
closed schema is derived from the ticket-01 :class:`Proposal` model. Provider
unsupported keywords are removed for the wire schema while the local Pydantic
and cross-field validation remains the authority.

Importing this module performs no network, credential, display or profile I/O.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..contracts.actions import Proposal
from ..contracts.errors import DeskAgentError, ErrorCode
from ..resources import PROMPT_V1_RESOURCE, resource_path

__all__ = [
    "ABSOLUTE_TIMEOUT_LOW_S",
    "ABSOLUTE_TIMEOUT_MEDIUM_S",
    "CACHE_CONTROL",
    "CONNECT_TIMEOUT_S",
    "EFFORT_LOW",
    "EFFORT_MEDIUM",
    "ENVELOPE_MARGIN_TOKENS",
    "JITTER_MAX_S",
    "MAX_INPUT_TOKENS",
    "MODEL",
    "NEAR_CAP_TOKENS",
    "PROMPT_VERSION",
    "STANDARD_API_BASE_URL",
    "STREAM_IDLE_TIMEOUT_S",
    "SYSTEM_PROMPT_PATH",
    "TOOL_DESCRIPTION",
    "TOOL_NAME",
    "VISUAL_TOKEN_RESERVE",
    "Effort",
    "EffortSettings",
    "PlannerConfigurationError",
    "PlannerError",
    "PlannerInputOverflowError",
    "StrictSchemaError",
    "build_count_params",
    "build_stream_params",
    "cache_control",
    "conservative_input_bound",
    "default_system_prompt_path",
    "effort_settings",
    "load_system_prompt",
    "max_tokens_for_effort",
    "propose_tool",
    "provider_schema",
    "stable_prefix_bytes",
    "stable_prefix_fingerprint",
    "system_blocks",
    "verify_provider_schema",
]


class PlannerError(DeskAgentError):
    """Base error for planner configuration, transport and outcome failures."""

    code = ErrorCode.UNAVAILABLE


class PlannerConfigurationError(PlannerError):
    """Planner configuration or static schema setup was invalid."""

    code = ErrorCode.INVALID


class StrictSchemaError(PlannerConfigurationError):
    """The derived tool schema is outside the provider's strict schema subset."""


class PlannerInputOverflowError(PlannerError):
    """The request cannot fit the 16,384-token input cap after bounded trimming."""

    code = ErrorCode.INVALID


MODEL = "claude-haiku-5-5"
STANDARD_API_BASE_URL = "https://api.anthropic.com"
PROMPT_VERSION = "v1"


def default_system_prompt_path() -> Path:
    """Location of the canonical prompt in a checkout or bundled wheel data."""
    try:
        return resource_path(PROMPT_V1_RESOURCE)
    except (OSError, ValueError) as exc:
        raise PlannerConfigurationError("static system prompt is unavailable") from exc


SYSTEM_PROMPT_PATH = default_system_prompt_path()

TOOL_NAME = "propose"
TOOL_DESCRIPTION = "Return one bounded proposal. The controller checks and executes it."
CACHE_CONTROL: dict[str, str] = {"type": "ephemeral", "ttl": "5m"}

EFFORT_LOW: Literal["low"] = "low"
EFFORT_MEDIUM: Literal["medium"] = "medium"
Effort = Literal["low", "medium"]

MAX_INPUT_TOKENS = 16_384
VISUAL_TOKEN_RESERVE = 4_784
ENVELOPE_MARGIN_TOKENS = 1_024
NEAR_CAP_TOKENS = MAX_INPUT_TOKENS - 2_048

CONNECT_TIMEOUT_S = 2.0
STREAM_IDLE_TIMEOUT_S = 5.0
ABSOLUTE_TIMEOUT_LOW_S = 12.0
ABSOLUTE_TIMEOUT_MEDIUM_S = 25.0
JITTER_MAX_S = 0.4

MAX_TOKENS_LOW = 1_024
MAX_TOKENS_MEDIUM = 2_048


@dataclass(frozen=True)
class EffortSettings:
    """Wire settings for one bounded reasoning effort level."""

    effort: Effort
    max_tokens: int
    thinking: Mapping[str, str]
    output_config: Mapping[str, str]
    tool_choice: Mapping[str, str]


def effort_settings(effort: str) -> EffortSettings:
    """Return the fixed wire settings for a routine or medium decision."""
    if effort == EFFORT_LOW:
        max_tokens = MAX_TOKENS_LOW
    elif effort == EFFORT_MEDIUM:
        max_tokens = MAX_TOKENS_MEDIUM
    else:
        raise PlannerConfigurationError("effort must be 'low' or 'medium'")
    return EffortSettings(
        effort=effort,
        max_tokens=max_tokens,
        thinking={"type": "adaptive"},
        output_config={"effort": effort},
        tool_choice={"type": "auto"},
    )


def max_tokens_for_effort(effort: str) -> int:
    return effort_settings(effort).max_tokens


def load_system_prompt(path: Path | None = None) -> str:
    """Load the static prompt text without mutating its bytes."""
    target = path if path is not None else SYSTEM_PROMPT_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlannerConfigurationError("static system prompt could not be read") from exc
    if not text.strip():
        raise PlannerConfigurationError("static system prompt is empty")
    if "\x00" in text:
        raise PlannerConfigurationError("static system prompt contains NUL")
    return text


def cache_control() -> dict[str, str]:
    return dict(CACHE_CONTROL)


def system_blocks(system_text: str | None = None) -> list[dict[str, Any]]:
    """Return the single static system text block ending in the cache breakpoint."""
    text = load_system_prompt() if system_text is None else system_text
    return [{"type": "text", "text": text, "cache_control": cache_control()}]


# Provider strict-schema subset: explicit simple patterns (lookaround is not
# supported by the provider grammar engine); semantic ``..``/``://`` refusals
# stay in local validation.
_PROVIDER_PATTERN_MAP: dict[str, str] = {
    r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
    r"^(?!.*\.\.)(?!.*://)[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$": (
        r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
    ),
}
_UNSUPPORTED_NUMERIC_KEYS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
    }
)
_ALLOWED_SCHEMA_KEYS = frozenset(
    {
        "$defs",
        "$ref",
        "additionalProperties",
        "anyOf",
        "allOf",
        "const",
        "default",
        "description",
        "enum",
        "items",
        "minItems",
        "pattern",
        "properties",
        "required",
        "title",
        "type",
    }
)
_UNSUPPORTED_REGEX_RE = re.compile(r"\(\?|\\[1-9]|\\[bB]")
_REF_RE = re.compile(r"^#/\$defs/([A-Za-z0-9_.-]+)$")


def _strip_unsupported_schema_keywords(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in {"$schema"} or key in _UNSUPPORTED_NUMERIC_KEYS:
                continue
            if key == "pattern" and isinstance(item, str):
                mapped = _PROVIDER_PATTERN_MAP.get(item, item)
                if _UNSUPPORTED_REGEX_RE.search(mapped):
                    raise StrictSchemaError("schema pattern uses an unsupported regex feature")
                out[key] = mapped
                continue
            if key in {"minItems", "maxItems"}:
                # Provider only accepts minItems 0 or 1 and no maxItems.
                if key == "maxItems":
                    continue
                if item not in (0, 1):
                    continue
                out[key] = item
                continue
            out[key] = _strip_unsupported_schema_keywords(item)
        return out
    if isinstance(value, list):
        return [_strip_unsupported_schema_keywords(item) for item in value]
    return value


def _schema_root() -> dict[str, Any]:
    raw = Proposal.model_json_schema(mode="validation")
    cleaned = _strip_unsupported_schema_keywords(raw)
    if not isinstance(cleaned, dict):  # pragma: no cover - defensive
        raise StrictSchemaError("derived schema root must be an object")
    return cleaned


def _verify_strict_node(
    node: Any,
    *,
    defs: Mapping[str, Any],
    path: str,
    ref_stack: tuple[str, ...],
    union_counter: list[int],
) -> None:
    if not isinstance(node, dict):
        raise StrictSchemaError(f"{path}: schema node must be an object")
    unknown = set(node) - _ALLOWED_SCHEMA_KEYS
    if unknown:
        raise StrictSchemaError(
            f"{path}: unsupported strict schema keywords: {', '.join(sorted(unknown))}"
        )
    if "oneOf" in node or "not" in node:  # pragma: no cover - not allowed by keys
        raise StrictSchemaError(f"{path}: oneOf/not are not supported")
    if "pattern" in node:
        pattern = node["pattern"]
        if not isinstance(pattern, str) or _UNSUPPORTED_REGEX_RE.search(pattern):
            raise StrictSchemaError(f"{path}: pattern is outside the strict regex subset")
    if "$ref" in node:
        ref = node["$ref"]
        if not isinstance(ref, str):
            raise StrictSchemaError(f"{path}: $ref must be a string")
        match = _REF_RE.fullmatch(ref)
        if match is None:
            raise StrictSchemaError(f"{path}: only internal $defs references are allowed")
        name = match.group(1)
        if name not in defs:
            raise StrictSchemaError(f"{path}: $ref points to an unknown definition")
        if name in ref_stack:
            raise StrictSchemaError(f"{path}: recursive schemas are not supported")
        _verify_strict_node(
            defs[name],
            defs=defs,
            path=f"$defs.{name}",
            ref_stack=(*ref_stack, name),
            union_counter=union_counter,
        )
        return
    if "anyOf" in node:
        if "type" in node or "properties" in node:
            raise StrictSchemaError(f"{path}: anyOf cannot share a node with type/properties")
        branches = node["anyOf"]
        if not isinstance(branches, list) or not branches:
            raise StrictSchemaError(f"{path}: anyOf must contain schemas")
        union_counter[0] += 1
        if union_counter[0] > 16:
            raise StrictSchemaError("strict schema has more than 16 union parameters")
        for index, branch in enumerate(branches):
            _verify_strict_node(
                branch,
                defs=defs,
                path=f"{path}.anyOf[{index}]",
                ref_stack=ref_stack,
                union_counter=union_counter,
            )
        return
    if "allOf" in node:
        branches = node["allOf"]
        if not isinstance(branches, list):
            raise StrictSchemaError(f"{path}: allOf must be a list")
        for index, branch in enumerate(branches):
            _verify_strict_node(
                branch,
                defs=defs,
                path=f"{path}.allOf[{index}]",
                ref_stack=ref_stack,
                union_counter=union_counter,
            )
    node_type = node.get("type")
    if node_type == "object" or "properties" in node:
        if node.get("additionalProperties") is not False:
            raise StrictSchemaError(f"{path}: object schemas require additionalProperties: false")
        properties = node.get("properties")
        if not isinstance(properties, dict):
            raise StrictSchemaError(f"{path}: object schema requires properties")
        required = node.get("required")
        if not isinstance(required, list) or set(required) != set(properties):
            raise StrictSchemaError(
                f"{path}: every property must be required for a closed proposal schema"
            )
        for name, child in properties.items():
            _verify_strict_node(
                child,
                defs=defs,
                path=f"{path}.properties.{name}",
                ref_stack=ref_stack,
                union_counter=union_counter,
            )
    if "items" in node:
        _verify_strict_node(
            node["items"],
            defs=defs,
            path=f"{path}.items",
            ref_stack=ref_stack,
            union_counter=union_counter,
        )
    if "minItems" in node and node["minItems"] not in (0, 1):
        raise StrictSchemaError(f"{path}: minItems may only be 0 or 1")
    if "enum" in node:
        values = node["enum"]
        if not isinstance(values, list) or not values:
            raise StrictSchemaError(f"{path}: enum must be a non-empty list")
        if any(isinstance(item, (dict, list)) for item in values):
            raise StrictSchemaError(f"{path}: enum values must be scalars")


def provider_schema() -> dict[str, Any]:
    """Return a fresh provider-compatible closed schema derived from ticket 01."""
    return copy.deepcopy(_schema_root())


def propose_tool() -> dict[str, Any]:
    """Return the stable custom client tool definition with strict mode enabled."""
    return {
        "name": TOOL_NAME,
        "description": TOOL_DESCRIPTION,
        "strict": True,
        "input_schema": provider_schema(),
    }


def verify_provider_schema(tool: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate the strict schema subset and return the verified tool definition.

    This is a local structural setup check; it performs no network call.
    """
    candidate = copy.deepcopy(dict(tool)) if tool is not None else propose_tool()
    if set(candidate) != {"name", "description", "strict", "input_schema"}:
        raise StrictSchemaError("tool definition has unexpected or missing fields")
    if candidate["name"] != TOOL_NAME:
        raise StrictSchemaError("tool name must be propose")
    if candidate["description"] != TOOL_DESCRIPTION:
        raise StrictSchemaError("tool description must match the registered description")
    if candidate["strict"] is not True:
        raise StrictSchemaError("propose tool must set strict: true")
    schema = candidate["input_schema"]
    if not isinstance(schema, dict):
        raise StrictSchemaError("tool input_schema must be an object")
    defs = schema.get("$defs", {})
    if not isinstance(defs, dict):
        raise StrictSchemaError("$defs must be an object")
    union_counter = [0]
    _verify_strict_node(
        schema,
        defs=defs,
        path="$",
        ref_stack=(),
        union_counter=union_counter,
    )
    if schema.get("type") != "object":
        raise StrictSchemaError("tool input_schema root must be an object")
    if union_counter[0] > 16:
        raise StrictSchemaError("strict schema has too many union parameters")
    return candidate


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def stable_prefix_bytes(system_text: str | None = None) -> bytes:
    """Return the exact byte-stable tools+system prefix for hashing and counting."""
    text = load_system_prompt() if system_text is None else system_text
    return _canonical_json(
        {
            "tools": [propose_tool()],
            "system": system_blocks(text),
        }
    )


def stable_prefix_fingerprint(system_text: str | None = None) -> str:
    return hashlib.sha256(stable_prefix_bytes(system_text)).hexdigest()


def conservative_input_bound(fixed_prefix_tokens: int, dynamic_json_bytes: int) -> int:
    """Conservative pre-send bound: fixed count + UTF-8 bytes + visual + envelope.

    UTF-8 byte count is an upper bound on dynamic text tokens; the full 4,784 visual
    token reserve and the envelope margin are always held back even when no image
    is attached, so an attached masked image can never silently exceed the cap.
    """
    if type(fixed_prefix_tokens) is not int or fixed_prefix_tokens < 0:
        raise PlannerConfigurationError("fixed prefix token count must be non-negative")
    if type(dynamic_json_bytes) is not int or dynamic_json_bytes < 0:
        raise PlannerConfigurationError("dynamic byte count must be non-negative")
    return fixed_prefix_tokens + dynamic_json_bytes + VISUAL_TOKEN_RESERVE + ENVELOPE_MARGIN_TOKENS


def build_stream_params(
    *,
    system_text: str,
    messages: list[dict[str, Any]],
    effort: str,
) -> dict[str, Any]:
    """Build a fresh one-turn messages.stream parameter mapping.

    The ticket JSON contract fields come first; no beta flags, sampling controls,
    endpoint overrides or forced prefill are included.
    """
    settings = effort_settings(effort)
    return {
        "model": MODEL,
        "max_tokens": settings.max_tokens,
        "thinking": dict(settings.thinking),
        "output_config": dict(settings.output_config),
        "tool_choice": dict(settings.tool_choice),
        "system": system_blocks(system_text),
        "tools": [propose_tool()],
        "messages": messages,
    }


def build_count_params(
    *,
    system_text: str,
    messages: list[dict[str, Any]],
    effort: str,
    include_cache_control: bool = True,
) -> dict[str, Any]:
    """Build parameters for the official token-count endpoint on redacted data."""
    settings = effort_settings(effort)
    blocks = system_blocks(system_text)
    if not include_cache_control:
        for block in blocks:
            block.pop("cache_control", None)
    return {
        "model": MODEL,
        "thinking": dict(settings.thinking),
        "output_config": dict(settings.output_config),
        "tool_choice": dict(settings.tool_choice),
        "system": blocks,
        "tools": [propose_tool()],
        "messages": messages,
    }
