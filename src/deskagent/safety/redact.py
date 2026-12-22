"""Safe observation egress, masking and raw-content-free logging for ticket 03.

``redact(obs, scope)`` returns a :class:`SafeObservation` containing only
allowlisted scalar fields, visible non-sensitive controls, masked labels and
optionally a PNG whose sensitive/unrelated regions were blacked out.  If an
image cannot be mapped to an authorized scoped window and masked with certainty,
it is omitted and operator help is requested.  Local secrets and canary-like
values are masked in text and checked after pixel masking.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
import struct
import threading
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..contracts.types import (
    Frame,
    JsonScalar,
    Lane,
    Node,
    Observation,
    Scope,
)
from .policy import PolicyProfile, load_profile

__all__ = [
    "EncodedImage",
    "RawImage",
    "Region",
    "SafeImage",
    "SafeNode",
    "SafeObservation",
    "clear_local_secrets",
    "log_safe",
    "mask_text",
    "redact",
    "redact_for_log",
    "register_local_secret",
    "safe_log_record",
    "unregister_local_secret",
]

_REDACTED = "[REDACTED]"
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_MAX_IMAGE_PIXELS = 16_000_000
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z0-9_-]*canary[A-Za-z0-9_-]*", re.IGNORECASE),
    re.compile(
        r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{4,}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{4,}\b", re.IGNORECASE),
    re.compile(
        r"\b(?:secret|token|password|passwd|passphrase|api[_-]?key|private[_-]?key)"
        r"\s*[:=]\s*\S+",
        re.IGNORECASE,
    ),
    re.compile(r"\b[A-Z0-9_-]*(?:SECRET|CANARY|PASSWORD|API_KEY|ACCESS_TOKEN)[A-Z0-9_-]*\b"),
)
_SENSITIVE_WORD_RE = re.compile(
    r"(password|passcode|passphrase|secret|api[_ -]?key|access[_ -]?token|"
    r"credit[_ -]?card|cvv|one[_ -]?time[_ -]?code|\bcvv\b|permission|keychain|"
    r"terminal|shell|credential|protected[_ -]?os|system[_ -]?settings|"
    r"enter[_ -]?token|otp)",
    re.IGNORECASE,
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LOCAL_SECRETS_LOCK = threading.RLock()
_LOCAL_SECRETS: set[str] = set()


def register_local_secret(value: str) -> None:
    """Register a local secret value to mask from all subsequent egress/logs."""
    if isinstance(value, str) and value:
        with _LOCAL_SECRETS_LOCK:
            _LOCAL_SECRETS.add(value)


def unregister_local_secret(value: str) -> None:
    with _LOCAL_SECRETS_LOCK:
        _LOCAL_SECRETS.discard(value)


def clear_local_secrets() -> None:
    with _LOCAL_SECRETS_LOCK:
        _LOCAL_SECRETS.clear()


def _active_secrets(extra: Iterable[str] = ()) -> tuple[str, ...]:
    with _LOCAL_SECRETS_LOCK:
        values = set(_LOCAL_SECRETS)
    for value in extra:
        if isinstance(value, str) and value:
            values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


def _contains_secret(text: str, secrets: tuple[str, ...]) -> bool:
    if any(secret and secret in text for secret in secrets):
        return True
    return any(pattern.search(text) is not None for pattern in _SECRET_PATTERNS)


def mask_text(text: Any, *, extra_secrets: Iterable[str] = ()) -> str:
    """Mask local secrets and canary/token patterns; never raises on raw text."""
    if not isinstance(text, str):
        return _REDACTED
    result = _ANSI_ESCAPE_RE.sub("", text)
    result = _CONTROL_CHARS_RE.sub("", result)
    for secret in _active_secrets(extra_secrets):
        if not secret:
            continue
        if len(secret) >= 3:
            result = result.replace(secret, _REDACTED)
        elif result == secret:
            result = _REDACTED
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub(_REDACTED, result)
    return result


@dataclass(frozen=True)
class Region:
    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        for name in ("x", "y", "width", "height"):
            value = getattr(self, name)
            if type(value) is not int:
                raise ValueError(f"region {name} must be an integer")

    def clipped(self, width: int, height: int) -> Region | None:
        x0 = max(0, self.x)
        y0 = max(0, self.y)
        x1 = min(width, self.x + max(0, self.width))
        y1 = min(height, self.y + max(0, self.height))
        if x1 <= x0 or y1 <= y0:
            return None
        return Region(x=x0, y=y0, width=x1 - x0, height=y1 - y0)


def _coerce_region(value: Region | tuple[int, int, int, int] | Mapping[str, int] | Any) -> Region:
    if isinstance(value, Region):
        return value
    if isinstance(value, Mapping) and all(key in value for key in ("x", "y", "width", "height")):
        return Region(
            x=int(value["x"]),
            y=int(value["y"]),
            width=int(value["width"]),
            height=int(value["height"]),
        )
    if isinstance(value, (tuple, list)) and len(value) == 4:
        return Region(x=int(value[0]), y=int(value[1]), width=int(value[2]), height=int(value[3]))
    raise ValueError("redaction region must be Region, mapping or four-item sequence")


@dataclass(frozen=True)
class RawImage:
    """Unencoded pixel buffer; channels must be 3 (RGB) or 4 (RGBA)."""

    width: int
    height: int
    pixels: bytes = field(repr=False)
    channels: int = 4

    def __post_init__(self) -> None:
        if type(self.width) is not int or type(self.height) is not int:
            raise ValueError("image dimensions must be integers")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("image dimensions must be positive")
        if self.channels not in (3, 4):
            raise ValueError("image channels must be 3 or 4")
        if not isinstance(self.pixels, (bytes, bytearray)):
            raise ValueError("image pixels must be bytes")
        expected = self.width * self.height * self.channels
        if len(self.pixels) != expected:
            raise ValueError("image pixel buffer length does not match dimensions")


@dataclass(frozen=True)
class EncodedImage:
    """Already-encoded bytes which cannot be reliably region-masked here."""

    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class SafeImage:
    mime: str
    data: bytes = field(repr=False)
    width: int
    height: int
    masked_regions: int = 0
    sha256: str = ""

    def __repr__(self) -> str:
        return (
            f"SafeImage(mime={self.mime!r}, width={self.width}, height={self.height}, "
            f"bytes={len(self.data)}, masked_regions={self.masked_regions})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mime": self.mime,
            "width": self.width,
            "height": self.height,
            "masked_regions": self.masked_regions,
            "sha256": self.sha256,
            "base64": base64.b64encode(self.data).decode("ascii"),
        }


@dataclass(frozen=True)
class SafeNode:
    ref: str
    role: str
    label: str
    enabled: bool
    bounds: tuple[int, int, int, int] | None
    actions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "role": self.role,
            "label": self.label,
            "enabled": self.enabled,
            "visible": True,
            "bounds": list(self.bounds) if self.bounds is not None else None,
            "actions": list(self.actions),
        }


@dataclass(frozen=True)
class SafeObservation:
    v: int
    id: str
    run_id: str
    lane: Lane
    scope_id: str
    surface: str
    revision: int
    observed_ns: int
    nodes: tuple[SafeNode, ...]
    facts: Mapping[str, JsonScalar]
    frame_id: str | None
    encoded_image: SafeImage | None = None
    image_omitted: bool = False
    operator_help: str | None = None
    dropped_nodes: int = 0
    dropped_fields: tuple[str, ...] = ()
    redaction_count: int = 0

    def __repr__(self) -> str:
        return (
            f"SafeObservation(id={self.id!r}, revision={self.revision}, "
            f"nodes={len(self.nodes)}, facts={len(self.facts)}, "
            f"image={'present' if self.encoded_image else 'omitted' if self.image_omitted else 'none'}, "
            f"operator_help={self.operator_help is not None})"
        )

    __str__ = __repr__

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "v": self.v,
            "id": self.id,
            "run_id": self.run_id,
            "lane": self.lane.value,
            "scope_id": self.scope_id,
            "surface": self.surface,
            "revision": self.revision,
            "observed_ns": self.observed_ns,
            "nodes": [node.to_dict() for node in self.nodes],
            "facts": dict(self.facts),
            "frame_id": self.frame_id,
            "image_omitted": self.image_omitted,
            "operator_help": self.operator_help,
        }
        if self.encoded_image is not None:
            payload["image"] = self.encoded_image.to_dict()
        return payload

    def encode(self) -> bytes:
        return json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _encode_png(width: int, height: int, channels: int, pixels: bytes) -> bytes:
    color_type = 6 if channels == 4 else 2
    stride = width * channels
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)
        start = y * stride
        raw_rows.extend(pixels[start : start + stride])
    header = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
        + _png_chunk(b"IEND", b"")
    )


def _block_tokens(value: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return {part for part in re.split(r"[^a-z0-9]+", spaced.lower()) if part}


def _is_sensitive_node(
    node: Node,
    profile: PolicyProfile,
    secrets: tuple[str, ...],
) -> bool:
    role_tokens = _block_tokens(node.role)
    label_tokens = _block_tokens(node.label)
    sensitive = (
        profile.blocked_field_kinds
        | profile.blocked_roles
        | profile.blocked_surface_tags
        | profile.protected_os_surfaces
        | {
            "password",
            "secret",
            "token",
            "credential",
            "permission",
            "keychain",
            "terminal",
            "shell",
        }
    )
    if role_tokens & sensitive or label_tokens & sensitive:
        return True
    if _SENSITIVE_WORD_RE.search(node.label) or _SENSITIVE_WORD_RE.search(node.role):
        return True
    if _contains_secret(node.label, secrets):
        return True
    for action in node.actions:
        action_tokens = _block_tokens(action)
        if action_tokens & {"secret", "password", "credential", "permission", "shell"}:
            return True
    return False


def _node_bounds(node: Node) -> Region | None:
    if node.bounds is None or len(node.bounds) != 4:
        return None
    x, y, width, height = node.bounds
    if width <= 0 or height <= 0:
        return None
    return Region(x=x, y=y, width=width, height=height)


def _hash_file_safe(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mask_pixels(
    image: RawImage,
    mask_regions: tuple[Region, ...],
    safe_regions: tuple[Region, ...] | None,
) -> bytes:
    width, height, channels = image.width, image.height, image.channels
    stride = width * channels
    output = bytearray(width * height * channels)
    if safe_regions is None:
        output[:] = image.pixels
    else:
        for region in safe_regions:
            clipped = region.clipped(width, height)
            if clipped is None:
                continue
            for y in range(clipped.y, clipped.y + clipped.height):
                start = (y * width + clipped.x) * channels
                length = clipped.width * channels
                output[start : start + length] = image.pixels[start : start + length]
    fill = b"\x00\x00\x00\xff" if channels == 4 else b"\x00\x00\x00"
    for region in mask_regions:
        clipped = region.clipped(width, height)
        if clipped is None:
            continue
        block = fill * clipped.width
        for y in range(clipped.y, clipped.y + clipped.height):
            start = (y * width + clipped.x) * channels
            output[start : start + clipped.width * channels] = block
    del stride
    return bytes(output)


def _bytes_contain_secret(data: bytes, secrets: tuple[str, ...]) -> bool:
    lowered = data.lower()
    for secret in secrets:
        if not secret:
            continue
        encoded = secret.encode("utf-8")
        if len(encoded) >= 3 and encoded.lower() in lowered:
            return True
    try:
        text = data.decode("latin-1")
    except UnicodeDecodeError:
        return True
    return any(pattern.search(text) is not None for pattern in _SECRET_PATTERNS)


def _safe_observation(
    *,
    obs: Observation,
    nodes: tuple[SafeNode, ...],
    facts: Mapping[str, JsonScalar],
    encoded_image: SafeImage | None,
    image_omitted: bool,
    operator_help: str | None,
    dropped_nodes: int,
    dropped_fields: tuple[str, ...],
    redaction_count: int,
) -> SafeObservation:
    return SafeObservation(
        v=1,
        id=obs.id,
        run_id=obs.run_id,
        lane=obs.lane,
        scope_id=obs.scope_id,
        surface=obs.surface,
        revision=obs.revision,
        observed_ns=obs.observed_ns,
        nodes=nodes,
        facts=dict(facts),
        frame_id=obs.frame_id,
        encoded_image=encoded_image,
        image_omitted=image_omitted,
        operator_help=operator_help,
        dropped_nodes=dropped_nodes,
        dropped_fields=dropped_fields,
        redaction_count=redaction_count,
    )


def redact(
    obs: Observation,
    scope: Scope,
    *,
    frame: Frame | None = None,
    image: RawImage | EncodedImage | bytes | bytearray | None = None,
    profile: PolicyProfile | None = None,
    secret_values: Iterable[str] = (),
    redaction_regions: Iterable[Region] = (),
    safe_regions: Iterable[Region] | None = None,
    safe_fields: Iterable[str] | None = None,
) -> SafeObservation:
    """Build safe model egress; fail closed to operator help for images."""
    if not isinstance(obs, Observation):
        raise TypeError("obs must be an Observation")
    if not isinstance(scope, Scope):
        raise TypeError("scope must be a Scope")
    try:
        active_profile = profile if profile is not None else load_profile()
    except Exception:
        active_profile = None
    secrets = _active_secrets(secret_values)
    redactions = 0
    dropped_fields: list[str] = []
    image_requested = image is not None

    if active_profile is None or obs.scope_id != scope.id:
        help_message = (
            "operator help required: redaction policy unavailable"
            if active_profile is None
            else "operator help required: observation scope does not match"
        )
        return _safe_observation(
            obs=obs,
            nodes=(),
            facts={},
            encoded_image=None,
            image_omitted=image_requested,
            operator_help=help_message,
            dropped_nodes=len(obs.nodes),
            dropped_fields=tuple(sorted(obs.facts)),
            redaction_count=0,
        )

    allowed_fields = set(active_profile.safe_fields)
    if safe_fields is not None:
        allowed_fields |= {str(item) for item in safe_fields}
    allowed_actions = set(active_profile.safe_actions)
    safe_facts: dict[str, JsonScalar] = {}
    for key in sorted(obs.facts):
        value = obs.facts[key]
        if key not in allowed_fields:
            dropped_fields.append(key)
            continue
        if isinstance(value, str):
            masked = mask_text(value, extra_secrets=secrets)
            if masked != value:
                redactions += 1
            if _contains_secret(masked, secrets):
                dropped_fields.append(key)
                continue
            safe_facts[key] = masked
        else:
            safe_facts[key] = value

    safe_nodes: list[SafeNode] = []
    sensitive_bounds: list[Region] = []
    dropped_nodes = 0
    for node in obs.nodes:
        sensitive = _is_sensitive_node(node, active_profile, secrets)
        bounds = _node_bounds(node)
        if not node.visible or sensitive:
            dropped_nodes += 1
            if bounds is not None:
                sensitive_bounds.append(bounds)
            if node.label and _contains_secret(node.label, secrets):
                redactions += 1
            continue
        if (
            frame is not None
            and bounds is not None
            and obs.frame_id == frame.id
            and (
                bounds.x >= frame.encoded_width
                or bounds.y >= frame.encoded_height
                or bounds.x + bounds.width <= 0
                or bounds.y + bounds.height <= 0
            )
        ):
            dropped_nodes += 1
            sensitive_bounds.append(bounds)
            continue
        label = mask_text(node.label, extra_secrets=secrets)
        if label != node.label:
            redactions += 1
            if bounds is not None:
                sensitive_bounds.append(bounds)
        if _contains_secret(label, secrets):
            dropped_nodes += 1
            continue
        actions: list[str] = []
        for action in node.actions:
            if action not in allowed_actions:
                continue
            if _contains_secret(action, secrets):
                continue
            actions.append(action)
        safe_nodes.append(
            SafeNode(
                ref=node.ref,
                role=node.role,
                label=label,
                enabled=node.enabled,
                bounds=tuple(node.bounds) if node.bounds is not None else None,  # type: ignore[arg-type]
                actions=tuple(actions),
            )
        )

    encoded_image: SafeImage | None = None
    image_omitted = False
    operator_help: str | None = None
    if image_requested:
        raw_image: RawImage | None = None
        if isinstance(image, RawImage):
            raw_image = image
        if frame is None or obs.frame_id is None or frame.id != obs.frame_id:
            image_omitted = True
            operator_help = "operator help required: image window binding could not be established"
        elif frame.window_id not in scope.windows:
            image_omitted = True
            operator_help = "operator help required: image belongs to an unrelated window"
        elif raw_image is None:
            image_omitted = True
            operator_help = "operator help required: encoded image cannot be region-masked"
        elif raw_image.width != frame.encoded_width or raw_image.height != frame.encoded_height:
            image_omitted = True
            operator_help = "operator help required: image dimensions do not match the issued frame"
        elif (
            raw_image.width * raw_image.height > _MAX_IMAGE_PIXELS
            or len(raw_image.pixels) > _MAX_IMAGE_BYTES
        ):
            image_omitted = True
            operator_help = "operator help required: image exceeds safe masking limits"
        else:
            mask_regions = list(sensitive_bounds)
            mask_regions.extend(_coerce_region(region) for region in redaction_regions)
            safe_region_tuple: tuple[Region, ...] | None = None
            if safe_regions is not None:
                safe_region_tuple = tuple(_coerce_region(region) for region in safe_regions)
                if not safe_region_tuple:
                    image_omitted = True
                    operator_help = "operator help required: no authorized image region"
            if not image_omitted:
                try:
                    masked_pixels = _mask_pixels(raw_image, tuple(mask_regions), safe_region_tuple)
                    png_data = _encode_png(
                        raw_image.width,
                        raw_image.height,
                        raw_image.channels,
                        masked_pixels,
                    )
                    if _bytes_contain_secret(masked_pixels, secrets) or _bytes_contain_secret(
                        png_data, secrets
                    ):
                        image_omitted = True
                        operator_help = (
                            "operator help required: image masking could not be established"
                        )
                    else:
                        encoded_image = SafeImage(
                            mime="image/png",
                            data=png_data,
                            width=raw_image.width,
                            height=raw_image.height,
                            masked_regions=len(mask_regions),
                            sha256=_hash_file_safe(png_data),
                        )
                except Exception:
                    image_omitted = True
                    operator_help = "operator help required: image masking could not be established"

    return _safe_observation(
        obs=obs,
        nodes=tuple(safe_nodes),
        facts=safe_facts,
        encoded_image=encoded_image,
        image_omitted=image_omitted,
        operator_help=operator_help,
        dropped_nodes=dropped_nodes,
        dropped_fields=tuple(sorted(set(dropped_fields))),
        redaction_count=redactions,
    )


_SAFE_LOG_KEYS = {
    "action_id",
    "run_id",
    "task_id",
    "epoch",
    "effect",
    "code",
    "reason",
    "state",
    "allowed",
    "duration_ms",
    "latency_ms",
    "count",
    "round",
    "mode",
    "backend",
    "status",
    "operator",
    "phase",
    "operation_id",
}
_EVENT_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")


def redact_for_log(value: Any) -> Any:
    """Convert arbitrary data to a scalar safe for logs; never returns raw containers."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        masked = mask_text(value)
        return masked[:200]
    return _REDACTED


def safe_log_record(event: str, **fields: Any) -> dict[str, Any]:
    """Allowlist-only log record builder; raw content fields are discarded."""
    record: dict[str, Any] = {
        "event": event if isinstance(event, str) and _EVENT_RE.match(event) else "event"
    }
    for key, value in fields.items():
        if key not in _SAFE_LOG_KEYS:
            continue
        record[key] = redact_for_log(value)
    return record


def log_safe(logger: logging.Logger, event: str, **fields: Any) -> dict[str, Any]:
    """Log only allowlisted metadata with secrets masked; never log raw content."""
    record = safe_log_record(event, **fields)
    logger.info("%s", json.dumps(record, sort_keys=True, separators=(",", ":")))
    return record
