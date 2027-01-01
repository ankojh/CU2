"""Scoped, sandboxed Chromium session management for the browser driver.

The module is safe to import without Playwright installed: the Playwright
package is imported only when a :class:`BrowserSession` is explicitly started.
A session owns a dedicated temporary profile, a minimal child environment, a
strict origin allowlist enforced both by Playwright routes and by a loopback
HTTP proxy, and a single tab with a fresh UUID.  No ambient browser profile,
credential, extension or remote debugging port is ever used.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import math
import os
import re
import select
import shutil
import socket
import socketserver
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlsplit, urlunsplit

from ...contracts.errors import DeskAgentError, ErrorCode
from ...contracts.types import is_opaque_id, new_uuid4
from ...resources import ORDERS_PROFILE_RESOURCE, resource_path

if TYPE_CHECKING:
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Frame,
        Page,
        Playwright,
        Request,
        Route,
        WebSocketRoute,
    )

__all__ = [
    "DEFAULT_ASSERTION_WAIT_MS",
    "DEFAULT_NAVIGATION_TIMEOUT_MS",
    "DEFAULT_TARGET_WAIT_MS",
    "ORDERS_PROFILE_RESOURCE",
    "AllowlistProxy",
    "BlockedProxyRequest",
    "BrowserBlockedError",
    "BrowserConfigurationError",
    "BrowserError",
    "BrowserSession",
    "BrowserSessionConfig",
    "BrowserTimeout",
    "BrowserUnavailableError",
    "NetworkAllowlist",
    "OperationDefinition",
    "Origin",
    "ReaderDefinition",
    "RequestPolicy",
    "SearchEvidenceSnapshot",
    "SearchResponseRecord",
    "SecurityEvent",
    "SiteProfile",
    "TargetDefinition",
    "load_orders_profile",
    "load_site_profile",
    "normalize_origin",
    "normalize_url",
    "origin_of",
    "parse_origin",
    "parse_site_profile",
    "site_profile_path",
    "validate_upstream_overrides",
]

DEFAULT_TARGET_WAIT_MS = 1500
DEFAULT_ASSERTION_WAIT_MS = 5000
DEFAULT_NAVIGATION_TIMEOUT_MS = 10000
_DEFAULT_PORTS = {"http": 80, "https": 443}
_ALLOWED_EFFECTS = frozenset({"read", "draft", "commit", "deny"})
_ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HOST_RE = re.compile(r"^[a-z0-9._:-]+$")
_WINDOW_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class BrowserError(DeskAgentError):
    """Base error for the scoped browser driver."""

    code = ErrorCode.UNAVAILABLE


class BrowserConfigurationError(BrowserError):
    """The browser session/profile configuration is missing or malformed."""

    code = ErrorCode.INVALID


class BrowserBlockedError(BrowserError):
    """A security boundary blocked a request, frame, navigation or action."""

    code = ErrorCode.BLOCKED


class BrowserUnavailableError(BrowserError):
    """The session or browser is closed, unavailable or failed to start."""

    code = ErrorCode.UNAVAILABLE


class BrowserTimeout(BrowserError):
    """A bounded browser operation exceeded its caller-capped deadline."""

    code = ErrorCode.TIMEOUT


@dataclass(frozen=True)
class Origin:
    """Normalized scheme, lowercase host and effective port."""

    scheme: str
    host: str
    port: int

    @property
    def default_port(self) -> bool:
        return self.port == _DEFAULT_PORTS.get(self.scheme)

    def normalized(self) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        if self.default_port:
            return f"{self.scheme}://{host}"
        return f"{self.scheme}://{host}:{self.port}"

    def as_tuple(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)

    def __str__(self) -> str:
        return self.normalized()


def _validate_origin_parts(scheme: str, host: str, port: int) -> Origin:
    if scheme not in _DEFAULT_PORTS:
        raise ValueError("origin scheme must be http or https")
    lowered = host.strip().lower().rstrip(".")
    if not lowered or not _HOST_RE.fullmatch(lowered):
        raise ValueError("origin host is malformed")
    if ".." in lowered or "/" in lowered or "\\" in lowered:
        raise ValueError("origin host is malformed")
    if type(port) is not int or not (1 <= port <= 65535):
        raise ValueError("origin port is out of range")
    return Origin(scheme=scheme, host=lowered, port=port)


def parse_origin(value: str, *, websocket: bool = False) -> Origin:
    """Parse and normalize an http(s) URL/scope origin.

    WebSocket URLs map ``ws`` to ``http`` and ``wss`` to ``https`` so that a
    WebSocket is allowed only when its normalized origin is in the scope.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("origin must be non-empty text")
    text = value.strip()
    if _WINDOW_CONTROL_RE.search(text) or text.startswith("//"):
        raise ValueError("origin contains control characters or is scheme-relative")
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise ValueError("origin is not a valid URL") from exc
    scheme = parsed.scheme.lower()
    if websocket:
        if scheme == "ws":
            scheme = "http"
        elif scheme == "wss":
            scheme = "https"
    if scheme not in _DEFAULT_PORTS:
        raise ValueError("only http and https origins are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("origin must not contain user information")
    host = parsed.hostname
    if host is None:
        raise ValueError("origin is missing a host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("origin port is invalid") from exc
    effective_port = _DEFAULT_PORTS[scheme] if port is None else port
    return _validate_origin_parts(scheme, host, effective_port)


def normalize_origin(value: str) -> str:
    """Return the canonical ``scheme://host[:port]`` origin for a URL."""
    return parse_origin(value).normalized()


def origin_of(url: str, *, websocket: bool = False) -> Origin | None:
    """Return the normalized origin of *url*, or None for disallowed schemes."""
    try:
        return parse_origin(url, websocket=websocket)
    except ValueError:
        return None


def normalize_url(url: str) -> str:
    """Return a canonical absolute http(s) URL with normalized origin and no fragment."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be non-empty text")
    if _WINDOW_CONTROL_RE.search(url):
        raise ValueError("url contains control characters")
    parsed = urlsplit(url.strip())
    origin = parse_origin(url)
    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    query = parsed.query
    return urlunsplit((origin.scheme, parsed.netloc.lower(), path, query, ""))


class NetworkAllowlist:
    """Strict origin allowlist keyed by normalized scheme, host and port."""

    def __init__(self, origins: Iterable[str]) -> None:
        parsed: set[Origin] = set()
        for item in origins:
            parsed.add(parse_origin(item))
        if not parsed:
            raise BrowserConfigurationError("at least one authorized origin is required")
        self._origins = frozenset(parsed)

    @property
    def origins(self) -> tuple[str, ...]:
        return tuple(sorted(item.normalized() for item in self._origins))

    def allows_origin(self, origin: Origin | str) -> bool:
        candidate = parse_origin(origin) if isinstance(origin, str) else origin
        return candidate in self._origins

    def allows_url(self, url: str, *, websocket: bool = False) -> bool:
        origin = origin_of(url, websocket=websocket)
        return origin is not None and origin in self._origins

    def origin_for(self, url: str, *, websocket: bool = False) -> Origin | None:
        origin = origin_of(url, websocket=websocket)
        if origin is None or origin not in self._origins:
            return None
        return origin


@dataclass(frozen=True)
class BlockedProxyRequest:
    """Sanitized record of a request rejected by the allowlist proxy."""

    method: str
    origin: str
    reason: str


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sock = cast(socket.socket, self.request)
        server = cast(_ProxyTCPServer, self.server)
        proxy: AllowlistProxy = server.proxy
        try:
            sock.settimeout(10.0)
            buffer = b""
            while b"\r\n\r\n" not in buffer and len(buffer) < 65536:
                chunk = sock.recv(8192)
                if not chunk:
                    return
                buffer += chunk
            if b"\r\n\r\n" not in buffer:
                _send_proxy_error(sock, 400, "Bad Request")
                return
            head, _separator, rest = buffer.partition(b"\r\n\r\n")
            lines = head.split(b"\r\n")
            if not lines:
                return
            request_line = lines[0].decode("latin-1", errors="replace")
            parts = request_line.split(" ")
            if len(parts) < 3:
                _send_proxy_error(sock, 400, "Bad Request")
                return
            method, target, version = parts[0], parts[1], parts[2]
            if method.upper() == "CONNECT":
                host, port = _split_connect_target(target)
                origin: Origin | None = None
                if host is not None and port is not None:
                    for scheme in ("https", "http"):
                        with contextlib.suppress(ValueError):
                            candidate = _validate_origin_parts(scheme, host, port)
                            if proxy.allowlist.allows_origin(candidate):
                                origin = candidate
                                break
                if origin is None:
                    proxy.record_blocked(method, _sanitize_target(target))
                    _send_proxy_error(sock, 403, "Forbidden")
                    return
                _tunnel(sock, origin, proxy, initial=b"", connect=True)
                return

            origin, payload = _rewrite_http_request(method, target, version, lines, rest)
            if origin is None:
                proxy.record_blocked(method, _sanitize_target(target))
                _send_proxy_error(sock, 403, "Forbidden")
                return
            if not proxy.allowlist.allows_origin(origin):
                proxy.record_blocked(method, origin.normalized())
                _send_proxy_error(sock, 403, "Forbidden")
                return
            _tunnel(sock, origin, proxy, initial=payload, connect=False)
        except OSError:
            return
        except Exception:
            with contextlib.suppress(OSError):
                _send_proxy_error(sock, 502, "Bad Gateway")


def _send_proxy_error(sock: socket.socket, status: int, reason: str) -> None:
    body = f"{status} {reason}\n".encode("ascii")
    response = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii") + body
    with contextlib.suppress(OSError):
        sock.sendall(response)
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_WR)


def _sanitize_target(target: str) -> str:
    if "://" in target:
        with contextlib.suppress(ValueError):
            return parse_origin(target).normalized()
    return target.split("?", 1)[0][:120]


def _split_connect_target(target: str) -> tuple[str | None, int | None]:
    text = target.strip()
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None, None
        host = text[1:end]
        remainder = text[end + 1 :]
        if not remainder.startswith(":"):
            return None, None
        try:
            return host, int(remainder[1:])
        except ValueError:
            return None, None
    host, sep, port_text = text.rpartition(":")
    if not sep or not host:
        return None, None
    try:
        return host, int(port_text)
    except ValueError:
        return None, None


def _rewrite_http_request(
    method: str,
    target: str,
    version: str,
    lines: list[bytes],
    rest: bytes,
) -> tuple[Origin | None, bytes]:
    if target.startswith("http://") or target.startswith("https://"):
        try:
            origin = parse_origin(target)
        except ValueError:
            return None, b""
        parsed = urlsplit(target)
        path = parsed.path or "/"
        query = parsed.query
        origin_target = f"{path}?{query}" if query else path
        header_lines = [line.decode("latin-1", errors="replace") for line in lines[1:]]
        rebuilt = [f"{method} {origin_target} {version}", *header_lines]
        payload = ("\r\n".join(rebuilt) + "\r\n\r\n").encode("latin-1") + rest
        return origin, payload
    host_header = ""
    for raw_line in lines[1:]:
        decoded = raw_line.decode("latin-1", errors="replace")
        name, sep, value = decoded.partition(":")
        if sep and name.strip().lower() == "host":
            host_header = value.strip()
            break
    if not host_header:
        return None, b""
    try:
        origin = parse_origin("http://" + host_header)
    except ValueError:
        return None, b""
    payload = ("\r\n".join(line.decode("latin-1") for line in lines) + "\r\n\r\n").encode(
        "latin-1"
    ) + rest
    return origin, payload


def _open_upstream(
    origin: Origin, *, host: str | None = None, port: int | None = None
) -> socket.socket:
    # DNS is resolved only for origins the operator explicitly allowed.
    target_host = host if host is not None else origin.host
    target_port = port if port is not None else origin.port
    return socket.create_connection((target_host, target_port), timeout=10.0)


def _tunnel(
    client: socket.socket,
    origin: Origin,
    proxy: AllowlistProxy,
    *,
    initial: bytes,
    connect: bool,
) -> None:
    upstream: socket.socket | None = None
    try:
        upstream_host, upstream_port = proxy.upstream_for(origin)
        upstream = _open_upstream(origin, host=upstream_host, port=upstream_port)
        if connect:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        elif initial:
            upstream.sendall(initial)
        proxy.record_allowed()
        sockets = [client, upstream]
        while True:
            readable, _, _ = select.select(sockets, [], [], 30.0)
            if not readable:
                break
            for current in readable:
                data = current.recv(65536)
                if not data:
                    with contextlib.suppress(OSError):
                        if current is client:
                            upstream.shutdown(socket.SHUT_WR)
                        else:
                            client.shutdown(socket.SHUT_WR)
                    sockets.remove(current)
                    if not sockets:
                        return
                    continue
                target = upstream if current is client else client
                target.sendall(data)
    except OSError:
        with contextlib.suppress(OSError):
            _send_proxy_error(client, 502, "Bad Gateway")
    finally:
        if upstream is not None:
            with contextlib.suppress(OSError):
                upstream.close()


class _ProxyTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], proxy: AllowlistProxy) -> None:
        self.proxy = proxy
        super().__init__(server_address, _ProxyHandler)


class AllowlistProxy:
    """Loopback HTTP/CONNECT proxy that refuses origins outside the allowlist.

    Chromium is configured to send even loopback traffic through this proxy.
    Off-scope requests are rejected before any outbound socket is opened, so a
    sentinel origin never sees the connection even if a page-level route would
    be bypassed by browser internals.
    """

    def __init__(
        self,
        allowlist: NetworkAllowlist,
        upstream_overrides: Mapping[str, str] | None = None,
    ) -> None:
        self.allowlist = allowlist
        validated = validate_upstream_overrides(upstream_overrides)
        self._upstream_overrides: dict[str, tuple[str, int]] = {}
        for key, value in validated.items():
            host, _, port_text = value.rpartition(":")
            self._upstream_overrides[key] = (host, int(port_text))
        self._lock = threading.Lock()
        self._blocked: list[BlockedProxyRequest] = []
        self._allowed = 0
        self._server = _ProxyTCPServer(("127.0.0.1", 0), self)
        self._thread: threading.Thread | None = None

    def upstream_for(self, origin: Origin) -> tuple[str, int]:
        override = self._upstream_overrides.get(origin.normalized())
        if override is not None:
            return override
        return origin.host, origin.port

    def record_blocked(self, method: str, origin: str) -> None:
        with self._lock:
            if len(self._blocked) >= 500:
                return
            self._blocked.append(
                BlockedProxyRequest(method=method.upper(), origin=origin, reason="off_scope")
            )

    def record_allowed(self) -> None:
        with self._lock:
            self._allowed += 1

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def blocked_requests(self) -> tuple[BlockedProxyRequest, ...]:
        with self._lock:
            return tuple(self._blocked)

    @property
    def allowed_count(self) -> int:
        with self._lock:
            return self._allowed

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="deskagent-browser-proxy",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._server.shutdown()
        with contextlib.suppress(Exception):
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


@dataclass(frozen=True)
class OperationDefinition:
    id: str
    effect: str
    known_effect: bool = True
    reversible: bool = False
    read_only: bool = False
    tags: frozenset[str] = field(default_factory=frozenset)
    description: str = ""


@dataclass(frozen=True)
class ReaderDefinition:
    id: str
    fields: tuple[str, ...]
    subjects: tuple[str, ...] = ()


@dataclass(frozen=True)
class TargetDefinition:
    id: str
    role: str
    name: str | None = None
    control_type: str | None = None
    requires_row_key: bool = False
    row_key_attr: str | None = None
    row_key_pattern: str | None = None
    exact_record_id: bool = False
    actions: tuple[str, ...] = ()
    operation: str | None = None
    click_effect: str | None = None
    fill_effect: str | None = None
    press_effect: str | None = None
    field_kind: str | None = None
    form_submit: bool = False
    autosave: bool = False
    autosave_effect: str | None = None
    reversible: bool = False
    result_assertion: str | None = None
    tags: frozenset[str] = field(default_factory=frozenset)
    display_label: str | None = None

    def matches(self, recipe: Any) -> bool:
        role = str(getattr(recipe, "role", ""))
        name = str(getattr(recipe, "name", ""))
        control_type = str(getattr(recipe, "control_type", ""))
        row_key = getattr(recipe, "row_key", None)
        row_attr = getattr(recipe, "row_attr", None)
        if role != self.role:
            return False
        if self.name is not None and name != self.name:
            return False
        if self.control_type is not None and control_type != self.control_type:
            return False
        if self.requires_row_key:
            if not isinstance(row_key, str) or not row_key:
                return False
            if not isinstance(row_attr, str) or not row_attr:
                return False
            if self.row_key_attr is not None and row_attr != self.row_key_attr:
                return False
            return not (
                self.row_key_pattern is not None
                and re.fullmatch(self.row_key_pattern, row_key) is None
            )
        return row_key is None

    def effect_for_action(self, action: str) -> str:
        if action == "inspect":
            return "read"
        if action == "scroll":
            return "read"
        if action == "click":
            return self.click_effect or "commit"
        if action == "fill":
            return self.fill_effect or "draft"
        if action == "press":
            return self.press_effect or self.click_effect or "commit"
        return "deny"


@dataclass(frozen=True)
class RequestPolicy:
    allowed_requests: Mapping[str, tuple[str, ...]] | None = None
    blocked_prefixes: tuple[str, ...] = ()

    def allows(self, method: str, path: str) -> bool:
        upper = method.upper()
        if not path.startswith("/"):
            path = "/" + path
        if any(path.startswith(prefix) for prefix in self.blocked_prefixes):
            return False
        if self.allowed_requests is not None:
            allowed_paths = self.allowed_requests.get(upper)
            return allowed_paths is not None and path in allowed_paths
        return upper in {"GET", "HEAD", "POST"}


@dataclass(frozen=True)
class SiteProfile:
    id: str
    targets: tuple[TargetDefinition, ...]
    operations: Mapping[str, OperationDefinition]
    readers: Mapping[str, ReaderDefinition]
    request_policy: RequestPolicy | None = None
    allow_websockets: bool = False
    source_path: str | None = None

    def trusted_target(self, recipe: Any) -> TargetDefinition | None:
        for target in self.targets:
            if target.matches(recipe):
                return target
        return None

    def operation(self, operation_id: str) -> OperationDefinition | None:
        return self.operations.get(operation_id)

    def reader(self, reader_id: str) -> ReaderDefinition | None:
        return self.readers.get(reader_id)


def _require_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not is_opaque_id(value):
        raise BrowserConfigurationError(f"{label} must be an opaque identifier")
    return value


def _optional_string(data: Mapping[str, Any], key: str, *, label: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise BrowserConfigurationError(f"{label}.{key} must be non-empty text or null")
    return value


def _bool_value(data: Mapping[str, Any], key: str, *, label: str, default: bool = False) -> bool:
    value = data.get(key, default)
    if type(value) is not bool:
        raise BrowserConfigurationError(f"{label}.{key} must be a boolean")
    return value


def _string_list(data: Mapping[str, Any], key: str, *, label: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise BrowserConfigurationError(f"{label}.{key} must be a list of strings")
    return tuple(item.strip() for item in value if item.strip())


def _parse_effect(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or value.strip().lower() not in _ALLOWED_EFFECTS:
        raise BrowserConfigurationError(f"{label} must be read, draft, commit or deny")
    return value.strip().lower()


def parse_site_profile(data: Any, *, source_path: str | None = None) -> SiteProfile:
    """Validate and parse a packaged or operator site profile."""
    if not isinstance(data, dict):
        raise BrowserConfigurationError("site profile must be a JSON object")
    version = data.get("v")
    if type(version) is not int or version != 1:
        raise BrowserConfigurationError("site profile version must be integer 1")
    profile_id = _require_id(data.get("id"), "site profile id")
    allow_websockets = _bool_value(data, "allow_websockets", label="site profile")

    operations: dict[str, OperationDefinition] = {}
    raw_operations = data.get("operations", [])
    if not isinstance(raw_operations, list):
        raise BrowserConfigurationError("site profile operations must be a list")
    for index, item in enumerate(raw_operations):
        label = f"operations[{index}]"
        if not isinstance(item, dict):
            raise BrowserConfigurationError(f"{label} must be an object")
        op_id = _require_id(item.get("id"), f"{label}.id")
        effect = _parse_effect(item.get("effect"), label=f"{label}.effect")
        op = OperationDefinition(
            id=op_id,
            effect=effect,
            known_effect=_bool_value(item, "known_effect", label=label, default=True),
            reversible=_bool_value(item, "reversible", label=label),
            read_only=_bool_value(item, "read_only", label=label),
            tags=frozenset(_string_list(item, "tags", label=label)),
            description=str(item.get("description", "")),
        )
        if op_id in operations:
            raise BrowserConfigurationError(f"duplicate operation id: {op_id}")
        operations[op_id] = op

    readers: dict[str, ReaderDefinition] = {}
    raw_readers = data.get("readers", [])
    if not isinstance(raw_readers, list):
        raise BrowserConfigurationError("site profile readers must be a list")
    for index, item in enumerate(raw_readers):
        label = f"readers[{index}]"
        if not isinstance(item, dict):
            raise BrowserConfigurationError(f"{label} must be an object")
        reader_id = _require_id(item.get("id"), f"{label}.id")
        fields = _string_list(item, "fields", label=label)
        subjects = _string_list(item, "subjects", label=label)
        if not fields:
            raise BrowserConfigurationError(f"{label}.fields must not be empty")
        for field_name in fields:
            _require_id(field_name, f"{label}.field")
        if reader_id in readers:
            raise BrowserConfigurationError(f"duplicate reader id: {reader_id}")
        readers[reader_id] = ReaderDefinition(id=reader_id, fields=fields, subjects=subjects)

    targets: list[TargetDefinition] = []
    raw_targets = data.get("targets", [])
    if not isinstance(raw_targets, list):
        raise BrowserConfigurationError("site profile targets must be a list")
    for index, item in enumerate(raw_targets):
        label = f"targets[{index}]"
        if not isinstance(item, dict):
            raise BrowserConfigurationError(f"{label} must be an object")
        target_id = _require_id(item.get("id"), f"{label}.id")
        role = item.get("role")
        if not isinstance(role, str) or not role.strip():
            raise BrowserConfigurationError(f"{label}.role must be non-empty text")
        actions = _string_list(item, "actions", label=label)
        if not actions:
            raise BrowserConfigurationError(f"{label}.actions must not be empty")
        for action in actions:
            if action not in {"click", "fill", "press", "scroll", "inspect"}:
                raise BrowserConfigurationError(f"{label}.actions contains unknown action")
        operation_id = _optional_string(item, "operation", label=label)
        if operation_id is not None and operation_id not in operations:
            raise BrowserConfigurationError(f"{label}.operation is not a declared operation")
        click_effect = (
            _parse_effect(item["click_effect"], label=f"{label}.click_effect")
            if item.get("click_effect") is not None
            else None
        )
        fill_effect = (
            _parse_effect(item["fill_effect"], label=f"{label}.fill_effect")
            if item.get("fill_effect") is not None
            else None
        )
        press_effect = (
            _parse_effect(item["press_effect"], label=f"{label}.press_effect")
            if item.get("press_effect") is not None
            else None
        )
        autosave_effect = (
            _parse_effect(item["autosave_effect"], label=f"{label}.autosave_effect")
            if item.get("autosave_effect") is not None
            else None
        )
        requires_row_key = _bool_value(item, "requires_row_key", label=label)
        row_key_attr = _optional_string(item, "row_key_attr", label=label)
        row_key_pattern = _optional_string(item, "row_key_pattern", label=label)
        if row_key_pattern is not None:
            try:
                re.compile(row_key_pattern)
            except re.error as exc:
                raise BrowserConfigurationError(f"{label}.row_key_pattern is invalid") from exc
        if requires_row_key and row_key_attr is None:
            raise BrowserConfigurationError(f"{label}.row_key_attr is required for row targets")
        result_assertion = _optional_string(item, "result_assertion", label=label)
        if result_assertion not in (None, "status_loaded", "modal_closed", "independent_read"):
            raise BrowserConfigurationError(f"{label}.result_assertion is not supported")
        target = TargetDefinition(
            id=target_id,
            role=role.strip().lower(),
            name=_optional_string(item, "name", label=label),
            control_type=_optional_string(item, "control_type", label=label),
            requires_row_key=requires_row_key,
            row_key_attr=row_key_attr,
            row_key_pattern=row_key_pattern,
            exact_record_id=_bool_value(item, "exact_record_id", label=label),
            actions=actions,
            operation=operation_id,
            click_effect=click_effect,
            fill_effect=fill_effect,
            press_effect=press_effect,
            field_kind=_optional_string(item, "field_kind", label=label),
            form_submit=_bool_value(item, "form_submit", label=label),
            autosave=_bool_value(item, "autosave", label=label),
            autosave_effect=autosave_effect,
            reversible=_bool_value(item, "reversible", label=label),
            result_assertion=result_assertion,
            tags=frozenset(_string_list(item, "tags", label=label)),
            display_label=_optional_string(item, "display_label", label=label),
        )
        targets.append(target)

    request_policy: RequestPolicy | None = None
    raw_policy = data.get("request_policy")
    if raw_policy is not None:
        if not isinstance(raw_policy, dict):
            raise BrowserConfigurationError("request_policy must be an object")
        allowed: dict[str, tuple[str, ...]] | None = None
        raw_allowed = raw_policy.get("allowed_requests")
        if raw_allowed is not None:
            if not isinstance(raw_allowed, dict):
                raise BrowserConfigurationError("request_policy.allowed_requests must be an object")
            parsed_allowed: dict[str, tuple[str, ...]] = {}
            for method, paths in raw_allowed.items():
                if not isinstance(method, str) or method.upper() not in _ALLOWED_METHODS:
                    raise BrowserConfigurationError("request_policy contains an unknown method")
                parsed_allowed[method.upper()] = _string_list(
                    {"paths": paths}, "paths", label="request_policy.allowed_requests"
                )
            allowed = parsed_allowed
        request_policy = RequestPolicy(
            allowed_requests=allowed,
            blocked_prefixes=_string_list(raw_policy, "blocked_prefixes", label="request_policy"),
        )
    elif (
        data.get("allowed_requests") is not None or data.get("blocked_request_prefixes") is not None
    ):
        raw_allowed = data.get("allowed_requests", {})
        if not isinstance(raw_allowed, dict):
            raise BrowserConfigurationError("allowed_requests must be an object")
        parsed_allowed_forms: dict[str, tuple[str, ...]] = {}
        for method, paths in raw_allowed.items():
            if not isinstance(method, str) or method.upper() not in _ALLOWED_METHODS:
                raise BrowserConfigurationError("allowed_requests contains an unknown method")
            parsed_allowed_forms[method.upper()] = _string_list(
                {"paths": paths}, "paths", label="allowed_requests"
            )
        request_policy = RequestPolicy(
            allowed_requests=parsed_allowed_forms,
            blocked_prefixes=_string_list(data, "blocked_request_prefixes", label="profile"),
        )

    return SiteProfile(
        id=profile_id,
        targets=tuple(targets),
        operations=operations,
        readers=readers,
        request_policy=request_policy,
        allow_websockets=allow_websockets,
        source_path=source_path,
    )


def site_profile_path(name: str = "orders") -> Path:
    """Resolve a bundled site profile (only ``orders`` is shipped)."""
    if name != "orders":
        raise BrowserConfigurationError("unknown site profile")
    try:
        return resource_path(ORDERS_PROFILE_RESOURCE)
    except (OSError, ValueError) as exc:
        raise BrowserConfigurationError("orders site profile is unavailable") from exc


def load_site_profile(path: Path | str | None = None) -> SiteProfile:
    target = Path(path) if path is not None else site_profile_path("orders")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrowserConfigurationError("site profile could not be loaded") from exc
    return parse_site_profile(raw, source_path=str(target))


def load_orders_profile() -> SiteProfile:
    """Load the packaged trusted orders target definitions (checkout or wheel)."""
    return load_site_profile(site_profile_path("orders"))


@dataclass(frozen=True)
class SearchResponseRecord:
    """Sanitized page-driven orders search/status response evidence (RAM only)."""

    seq: int
    action_id: str
    context_id: str
    tab_id: str
    document_generation: int
    origin: str
    method: str
    path: str
    request_query: str | None
    request_token: str | None
    status_code: int
    kind: str
    response_query: str | None
    response_token: str | None
    result_ids: tuple[int, ...]
    revision: int | None
    captured_ns: int


@dataclass(frozen=True)
class SearchEvidenceSnapshot:
    """Current page identity plus only records captured for its active action."""

    action_id: str | None
    context_id: str
    tab_id: str
    document_generation: int
    origin: str
    records: tuple[SearchResponseRecord, ...]


@dataclass
class _SearchRequestMeta:
    action_id: str
    capture_epoch: int
    context_id: str
    tab_id: str
    document_generation: int
    origin: str
    method: str
    path: str
    request_query: str | None
    request_token: str | None


@dataclass(frozen=True)
class _SelectRequestMeta:
    action_id: str
    capture_epoch: int
    context_id: str
    tab_id: str
    document_generation: int
    origin: str
    method: str
    path: str
    order_id: int
    revision: int


@dataclass(frozen=True)
class _SelectResponseRecord:
    seq: int
    action_id: str
    context_id: str
    tab_id: str
    document_generation: int
    origin: str
    method: str
    path: str
    request_order_id: int
    request_revision: int
    status_code: int
    kind: str
    response_code: str | None


_SEARCH_RENDER_VERIFY_SCRIPT = r"""({query, ids}) => {
  const visible = (el) => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    let node = el;
    while (node && node.nodeType === Node.ELEMENT_NODE) {
      if (node.hidden || node.getAttribute('aria-hidden') === 'true' ||
          node.hasAttribute('inert')) return false;
      try {
        const style = getComputedStyle(node);
        if (style.display === 'none' || style.visibility === 'hidden' ||
            style.visibility === 'collapse' || parseFloat(style.opacity) === 0) return false;
      } catch (e) { return false; }
      node = node.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const queryInputs = Array.from(document.querySelectorAll('input#query, input[name="query"]'));
  const visibleQueries = queryInputs.filter((el) => visible(el) && !el.disabled && !el.readOnly);
  const queryOk = visibleQueries.length === 1 && visibleQueries[0].value === query;
  const rows = new Set();
  for (const container of document.querySelectorAll('#results, [role="list"]')) {
    if (!visible(container)) continue;
    for (const el of container.querySelectorAll('[data-order-id]')) {
      if (visible(el)) rows.add(el);
    }
  }
  const rendered = [];
  for (const el of rows) {
    const raw = el.getAttribute('data-order-id') || '';
    if (!/^[1-9][0-9]{0,8}$/.test(raw)) return {ok: false, queryOk, idsOk: false, rendered: 0};
    rendered.push(Number(raw));
  }
  rendered.sort((a, b) => a - b);
  const expected = ids.slice().sort((a, b) => a - b);
  const idsOk = expected.length > 0 && expected.length === rendered.length &&
    expected.every((item, index) => item === rendered[index]);
  return {ok: queryOk && idsOk && rendered.length === expected.length,
          queryOk, idsOk, rendered: rendered.length};
}"""


_UPSTREAM_LOOPBACK_ORIGIN_RE = re.compile(r"^http://127\.0\.0\.1:([1-9][0-9]{0,4})$")
_UPSTREAM_ENDPOINT_RE = re.compile(r"^127\.0\.0\.1:([1-9][0-9]{0,4})$")


def validate_upstream_overrides(overrides: Mapping[str, str] | None) -> dict[str, str]:
    """Validate reviewed loopback browser request-routing overrides.

    Only an explicit ``http://127.0.0.1:<port>`` fixture origin may be routed
    to an owned ``127.0.0.1:<port>`` replay endpoint.  Invalid entries reject
    the launch before any browser process starts; an override is never
    ignored and there is no direct fallback to the original service.
    """
    if overrides is None:
        return {}
    if not isinstance(overrides, Mapping):
        raise BrowserConfigurationError("upstream_overrides must be a mapping")
    normalized: dict[str, str] = {}
    for raw_origin, raw_endpoint in overrides.items():
        if not isinstance(raw_origin, str) or not isinstance(raw_endpoint, str):
            raise BrowserConfigurationError(
                "upstream_overrides must map loopback HTTP origins to loopback endpoints"
            )
        origin_match = _UPSTREAM_LOOPBACK_ORIGIN_RE.fullmatch(raw_origin)
        endpoint_match = _UPSTREAM_ENDPOINT_RE.fullmatch(raw_endpoint)
        if origin_match is None or endpoint_match is None:
            raise BrowserConfigurationError(
                "upstream_overrides require http://127.0.0.1:<port> origins and "
                "127.0.0.1:<port> owned replay endpoints"
            )
        origin_port = int(origin_match.group(1))
        endpoint_port = int(endpoint_match.group(1))
        if not (1 <= origin_port <= 65535 and 1 <= endpoint_port <= 65535):
            raise BrowserConfigurationError("upstream_overrides ports must be 1..65535")
        try:
            parsed = parse_origin(raw_origin)
        except ValueError as exc:
            raise BrowserConfigurationError(
                "upstream_overrides origin is not a loopback HTTP origin"
            ) from exc
        if parsed.scheme != "http" or parsed.host != "127.0.0.1" or parsed.port != origin_port:
            raise BrowserConfigurationError(
                "upstream_overrides origin is not a loopback HTTP origin"
            )
        normalized[f"http://127.0.0.1:{origin_port}"] = f"127.0.0.1:{endpoint_port}"
    return normalized


@dataclass(frozen=True)
class BrowserSessionConfig:
    origins: tuple[str, ...]
    headless: bool = False
    site_profile: SiteProfile | None = None
    start_path: str = "/"
    start_url: str | None = None
    target_wait_ms: int = DEFAULT_TARGET_WAIT_MS
    assertion_wait_ms: int = DEFAULT_ASSERTION_WAIT_MS
    navigation_timeout_ms: int = DEFAULT_NAVIGATION_TIMEOUT_MS
    locale: str = "en-US"
    viewport_width: int = 1280
    viewport_height: int = 900
    upstream_overrides: Mapping[str, str] = field(default_factory=dict)
    # Left, top, page width and page height of a visible window, so that two
    # windows can stand side by side. Headless sessions ignore it.
    window_frame: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        if self.window_frame is not None:
            if len(self.window_frame) != 4 or any(
                type(value) is not int or not low <= value <= 10_000
                for value, low in zip(self.window_frame, (0, 0, 500, 300), strict=True)
            ):
                raise BrowserConfigurationError("window_frame must be left, top, width and height")
            if not self.headless:
                object.__setattr__(self, "viewport_width", self.window_frame[2])
                object.__setattr__(self, "viewport_height", self.window_frame[3])
        object.__setattr__(
            self,
            "upstream_overrides",
            validate_upstream_overrides(self.upstream_overrides),
        )


@dataclass(frozen=True)
class SecurityEvent:
    kind: str
    origin: str = ""
    method: str = ""
    detail: str = ""


_SAFE_BROWSER_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "LD_LIBRARY_PATH",
    "FONTCONFIG_FILE",
    "FONTCONFIG_PATH",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "PLAYWRIGHT_BROWSERS_PATH",
    "LIBGL_ALWAYS_SOFTWARE",
)
_SENSITIVE_ENV_FRAGMENTS = (
    "SECRET",
    "TOKEN",
    "KEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "AUTH",
    "COOKIE",
    "SESSION",
    "ANTHROPIC",
    "OPENAI",
    "AWS_",
    "GOOGLE_",
    "GITHUB_",
)

_BROWSER_ARGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--disable-default-apps",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    # This replaces Playwright's own list, because Chromium keeps only the last
    # one. The second line names the features with which a full Chromium contacts
    # Google or retries over HTTPS by itself. The proxy refuses those requests,
    # and navigate() would take the refusal for a page that left its origins.
    "--disable-features=Translate,OptimizationHints,MediaRouter,InterestFeedContentSuggestions,"
    "AimEnabled,AutofillServerCommunication,HttpsFirstBalancedModeAutoEnable,HttpsUpgrades,"
    "LensOverlay,NetworkTimeServiceQuerying,PreconnectToSearch",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--disable-notifications",
    "--dns-prefetch-disable",
    "--metrics-recording-only",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--proxy-bypass-list=<-loopback>",
)


def _browser_env(session_root: Path) -> dict[str, str | float | bool]:
    """Minimal isolated child environment with no ambient credentials."""
    env: dict[str, str | float | bool] = {}
    for key in _SAFE_BROWSER_ENV_KEYS:
        value = os.environ.get(key)
        if not value:
            continue
        upper = key.upper()
        if any(fragment in upper for fragment in _SENSITIVE_ENV_FRAGMENTS):
            continue
        env[key] = value
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["LC_ALL"] = "C.UTF-8"
    home = session_root / "home"
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(session_root / "config")
    env["XDG_CACHE_HOME"] = str(session_root / "cache")
    env["XDG_DATA_HOME"] = str(session_root / "data")
    env["XDG_STATE_HOME"] = str(session_root / "state")
    env["TMPDIR"] = str(session_root / "tmp")
    return env


def _portable_surface_hash(*parts: object) -> str:
    payload = "|".join(str(part) for part in parts).encode("utf-8")
    return "s" + hashlib.sha256(payload).hexdigest()[:20]


_CHROMIUM_PROFILE_RE = re.compile(
    r"--user-data-dir=(/.*?/playwright_chromiumdev_profile-[A-Za-z0-9]+)(?= |$)"
)


def _strict_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


class BrowserSession:
    """One dedicated browser context and tab with a strict origin boundary."""

    def __init__(self, config: BrowserSessionConfig) -> None:
        try:
            self._allowlist = NetworkAllowlist(config.origins)
        except (ValueError, BrowserConfigurationError) as exc:
            raise BrowserConfigurationError(str(exc)) from exc
        for name in ("target_wait_ms", "assertion_wait_ms", "navigation_timeout_ms"):
            value = getattr(config, name)
            if type(value) is not int or value <= 0:
                raise BrowserConfigurationError(f"{name} must be a positive integer")
        if config.viewport_width <= 0 or config.viewport_height <= 0:
            raise BrowserConfigurationError("viewport dimensions must be positive")
        self.config = config
        self.context_id = new_uuid4()
        self.run_id = new_uuid4()
        self._tab_id: str | None = None
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._cdp_session: Any = None
        self._browser_pid: int | None = None
        self._proxy: AllowlistProxy | None = None
        self._session_root: Path | None = None
        self._chromium_profile: Path | None = None
        self._started = False
        self._closed = False
        self._main_generation = 0
        self._current_origin: Origin | None = None
        self._last_allowed_url: str | None = None
        self._initial_url = self._resolve_initial_url()
        self._events: list[SecurityEvent] = []
        self._event_lock = threading.Lock()
        self._event_counts: Counter[str] = Counter()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._search_capture_lock = threading.Lock()
        self._search_capture_epoch = 0
        self._search_action_id: str | None = None
        self._search_requests: dict[int, _SearchRequestMeta] = {}
        self._search_records: list[SearchResponseRecord] = []
        self._search_capture_tasks: set[asyncio.Task[Any]] = set()
        self._select_requests: dict[int, _SelectRequestMeta] = {}
        self._select_records: list[_SelectResponseRecord] = []
        self._select_request_count = 0
        self._profile_clean = False
        self._closed_pages = 0
        self._browser_env_snapshot: dict[str, str | float | bool] = {}
        self._launch_args = tuple(_BROWSER_ARGS)
        if config.window_frame is not None and not config.headless:
            left, top = config.window_frame[:2]
            self._launch_args += (f"--window-position={left},{top}",)
        # Set by a driver that reports target bounds; only then is the page's
        # place inside its window measured.
        self.measure_page_top = False
        self._page_top: float | None = None
        self._window_height: float | None = None

    def _resolve_initial_url(self) -> str | None:
        if self.config.start_url is not None:
            try:
                normalized = normalize_url(self.config.start_url)
            except ValueError as exc:
                raise BrowserConfigurationError("start_url is not a valid http(s) URL") from exc
            if not self._allowlist.allows_url(normalized):
                raise BrowserConfigurationError("start_url is outside the authorized origins")
            return normalized
        if not self.config.start_path.startswith("/") or self.config.start_path.startswith("//"):
            raise BrowserConfigurationError("start_path must be a single-slash absolute path")
        base = self._allowlist.origins[0]
        return base.rstrip("/") + self.config.start_path

    @property
    def allowlist(self) -> NetworkAllowlist:
        return self._allowlist

    @property
    def sandbox_enabled(self) -> bool:
        """The browser sandbox is always enabled; no argv can disable it."""
        return True

    @property
    def browser_args(self) -> tuple[str, ...]:
        return self._launch_args

    @property
    def browser_env(self) -> dict[str, str | float | bool]:
        return dict(self._browser_env_snapshot)

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        return self._allowlist.origins

    @property
    def tab_id(self) -> str:
        if self._tab_id is None:
            raise BrowserUnavailableError("browser tab has not been created")
        return self._tab_id

    @property
    def profile_dir(self) -> Path | None:
        return self._session_root

    @property
    def started(self) -> bool:
        return self._started

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def profile_clean(self) -> bool:
        return self._profile_clean

    @property
    def proxy(self) -> AllowlistProxy | None:
        return self._proxy

    @property
    def page(self) -> Page:
        if self._page is None or self._page.is_closed():
            raise BrowserUnavailableError("browser page is not available")
        return self._page

    @property
    def context(self) -> BrowserContext:
        if self._context is None:
            raise BrowserUnavailableError("browser context is not available")
        return self._context

    @property
    def current_origin(self) -> Origin | None:
        return self._current_origin

    @property
    def current_url(self) -> str | None:
        if self._page is None or self._page.is_closed():
            return None
        return self._page.url

    @property
    def main_document_generation(self) -> int:
        return self._main_generation

    @property
    def open_page_count(self) -> int:
        if self._context is None or self._closed:
            return 0
        try:
            return len(self._context.pages)
        except Exception:
            return 0

    @property
    def security_events(self) -> tuple[SecurityEvent, ...]:
        with self._event_lock:
            return tuple(self._events)

    @property
    def event_counts(self) -> dict[str, int]:
        with self._event_lock:
            return dict(self._event_counts)

    def _record_event(
        self, kind: str, *, origin: str = "", method: str = "", detail: str = ""
    ) -> None:
        with self._event_lock:
            self._event_counts[kind] += 1
            if len(self._events) < 500:
                safe_origin = origin[:160]
                self._events.append(
                    SecurityEvent(
                        kind=kind,
                        origin=safe_origin,
                        method=method.upper()[:16],
                        detail=detail[:120],
                    )
                )

    def bump_document_generation(self) -> int:
        self._main_generation += 1
        return self._main_generation

    def _now_ns(self) -> int:
        return time.monotonic_ns()

    async def __aenter__(self) -> BrowserSession:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        await self.close()

    async def start(self) -> None:
        if self._closed:
            raise BrowserUnavailableError("browser session is closed")
        if self._started:
            return
        from playwright.async_api import async_playwright

        self._session_root = Path(tempfile.mkdtemp(prefix="deskagent-browser-"))
        os.chmod(self._session_root, 0o700)
        for sub in ("home", "config", "cache", "data", "state", "tmp", "downloads"):
            path = self._session_root / sub
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        self._proxy = AllowlistProxy(self._allowlist)
        self._proxy.start()
        self._browser_env_snapshot = _browser_env(self._session_root)
        try:
            starting = asyncio.ensure_future(async_playwright().start())
            try:
                self._playwright = await asyncio.shield(starting)
            except asyncio.CancelledError:
                # The helper process may exist already: take hold of it, so that
                # the teardown below ends it.
                with contextlib.suppress(Exception):
                    self._playwright = await asyncio.wait_for(starting, timeout=5.0)
                raise
            self._browser = await self._playwright.chromium.launch(
                headless=self.config.headless,
                chromium_sandbox=True,
                env=self._browser_env_snapshot,
                args=list(self._launch_args),
                proxy={"server": self._proxy.endpoint, "bypass": ""},
                timeout=self.config.navigation_timeout_ms * 2,
            )
            self._chromium_profile = await self._find_chromium_profile()
            self._context = await self._browser.new_context(
                accept_downloads=False,
                service_workers="block",
                permissions=[],
                viewport={
                    "width": self.config.viewport_width,
                    "height": self.config.viewport_height,
                },
                screen={
                    "width": self.config.viewport_width,
                    "height": self.config.viewport_height,
                },
                locale=self.config.locale,
                timezone_id="UTC",
                color_scheme="light",
                reduced_motion="reduce",
                device_scale_factor=1,
                ignore_https_errors=False,
                bypass_csp=False,
                offline=False,
                strict_selectors=True,
                storage_state=None,
            )
            # Routes must exist before the first page is created.
            await self._context.route("**/*", self._handle_route)
            await self._context.route_web_socket("**/*", self._handle_websocket)
            self._started = True
            await self._create_page_and_navigate()
        except asyncio.CancelledError:
            self._started = False
            await self._teardown()
            raise
        except Exception as exc:
            self._started = False
            await self._teardown()
            if isinstance(exc, BrowserError):
                raise
            raise BrowserUnavailableError(
                f"browser session failed to start: {type(exc).__name__}"
            ) from exc

    async def _find_chromium_profile(self) -> Path | None:
        """Return the profile directory that Playwright made for this browser.

        It lies in the system's temporary directory, not below the session root,
        and Playwright can leave it there when the browser dies.
        """
        if self._browser is None:
            return None
        try:
            async with asyncio.timeout(2.0):
                cdp = await self._browser.new_browser_cdp_session()
                info = await cdp.send("SystemInfo.getInfo")
                await cdp.detach()
        except Exception:
            return None
        line = info.get("commandLine") if isinstance(info, Mapping) else None
        found = _CHROMIUM_PROFILE_RE.search(line) if isinstance(line, str) else None
        return Path(found.group(1)) if found is not None else None

    async def _remove_profiles(self) -> None:
        """Delete this session's own directories; a dying browser may still write."""
        paths = [item for item in (self._session_root, self._chromium_profile) if item is not None]
        for attempt in range(10):
            if attempt:
                await asyncio.sleep(0.05)
            for path in paths:
                if not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
            self._profile_clean = not any(path.exists() for path in paths)
            if self._profile_clean:
                return

    async def _create_page_and_navigate(self) -> None:
        if self._context is None:
            raise BrowserUnavailableError("browser context is unavailable")
        with contextlib.suppress(Exception):
            self._context.remove_listener("page", self._on_context_page)
        page = await self._context.new_page()
        self._cdp_session = None
        self._page = page
        self._tab_id = new_uuid4()
        self.bump_document_generation()
        self._clear_search_capture()
        self._attach_page(page)
        self._context.on("page", self._on_context_page)
        if self.measure_page_top and not self.config.headless:
            await self._measure_page_top(page)
        if self._initial_url is not None:
            await self.navigate(self._initial_url)

    async def _measure_page_top(self, page: Page) -> None:
        """Measure how far below the window's top edge the page begins.

        Playwright sizes the window with a guess for the browser's toolbar, so
        window height minus viewport height is some points off. This runs on the
        new blank page, before any site is loaded.
        """
        self._page_top = None
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1.0):
                await page.evaluate(
                    "addEventListener('mousemove', e => {"
                    " window.pageTop = e.screenY - e.clientY - window.screenY; }, {once: true})"
                )
                await page.mouse.move(0, 0)
                top = await page.evaluate("window.pageTop")
            if type(top) in (int, float) and 0 <= top <= 300:
                self._page_top = float(top)

    def _attach_page(self, page: Page) -> None:
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        page.on("filechooser", self._on_filechooser)
        page.on("framenavigated", self._on_frame_navigated)
        page.on("framedetached", self._on_frame_detached)
        page.on("close", self._on_page_close)
        page.on("request", self._on_page_request)
        page.on("response", self._on_page_response)

    def begin_search_capture(self, action_id: str) -> None:
        """Clear/invalidate stale search evidence before a new local action."""
        with self._search_capture_lock:
            self._search_capture_epoch += 1
            self._search_action_id = action_id
            self._search_requests.clear()
            self._search_records.clear()
            self._select_requests.clear()
            self._select_records.clear()
            self._select_request_count = 0

    def _clear_search_capture(self) -> None:
        with self._search_capture_lock:
            self._search_capture_epoch += 1
            self._search_requests.clear()
            self._search_records.clear()
            self._search_action_id = None
            self._select_requests.clear()
            self._select_records.clear()
            self._select_request_count = 0

    def _search_meta_matches_current(self, meta: _SearchRequestMeta | _SelectRequestMeta) -> bool:
        if self._closed or self._page is None or self._page.is_closed():
            return False
        if self._current_origin is None:
            return False
        if self._search_action_id != meta.action_id:
            return False
        if self._search_capture_epoch != meta.capture_epoch:
            return False
        if self.context_id != meta.context_id or self._tab_id != meta.tab_id:
            return False
        if self._main_generation != meta.document_generation:
            return False
        return self._current_origin.normalized() == meta.origin

    def _on_page_request(self, request: Any) -> None:
        try:
            if self._closed or self._page is None or request.frame != self._page.main_frame:
                return
            method = str(request.method).upper()
            url = str(request.url)
            parsed = urlsplit(url)
            path = parsed.path or "/"
            is_search = (method == "POST" and path == "/api/search") or (
                method == "GET" and path == "/api/search/status"
            )
            is_select = method == "POST" and path == "/api/select"
            if not (is_search or is_select):
                return
            origin = origin_of(url)
            if origin is None or not self._allowlist.allows_origin(origin):
                return
            with self._search_capture_lock:
                action_id = self._search_action_id
                if action_id is None:
                    return
                epoch = self._search_capture_epoch
            if self._current_origin is None or origin != self._current_origin:
                return
            if is_select:
                raw_body = request.post_data
                if not isinstance(raw_body, str):
                    return
                try:
                    select_body = json.loads(raw_body)
                except (TypeError, ValueError):
                    return
                if not isinstance(select_body, dict) or set(select_body) != {
                    "order_id",
                    "revision",
                }:
                    return
                order_id = select_body.get("order_id")
                revision = select_body.get("revision")
                if (
                    type(order_id) is not int
                    or order_id <= 0
                    or type(revision) is not int
                    or revision < 0
                ):
                    return
                select_meta = _SelectRequestMeta(
                    action_id=action_id,
                    capture_epoch=epoch,
                    context_id=self.context_id,
                    tab_id=self._tab_id or "",
                    document_generation=self._main_generation,
                    origin=origin.normalized(),
                    method=method,
                    path=path,
                    order_id=order_id,
                    revision=revision,
                )
                with self._search_capture_lock:
                    if action_id != self._search_action_id or epoch != self._search_capture_epoch:
                        return
                    self._select_requests[id(request)] = select_meta
                    self._select_request_count += 1
                return
            request_query: str | None = None
            request_token: str | None = None
            if method == "POST":
                raw_body = request.post_data
                if not isinstance(raw_body, str):
                    return
                try:
                    body = json.loads(raw_body)
                except (TypeError, ValueError):
                    return
                if not isinstance(body, dict):
                    return
                query_value = body.get("query")
                if not isinstance(query_value, str) or not query_value.strip():
                    return
                if len(query_value.encode("utf-8")) > 512:
                    return
                request_query = query_value
            else:
                values = parse_qs(parsed.query).get("token", [])
                if len(values) != 1 or not values[0]:
                    return
                if len(values[0]) > 256 or _WINDOW_CONTROL_RE.search(values[0]):
                    return
                request_token = values[0]
            meta = _SearchRequestMeta(
                action_id=action_id,
                capture_epoch=epoch,
                context_id=self.context_id,
                tab_id=self._tab_id or "",
                document_generation=self._main_generation,
                origin=origin.normalized(),
                method=method,
                path=path,
                request_query=request_query,
                request_token=request_token,
            )
            with self._search_capture_lock:
                if action_id != self._search_action_id or epoch != self._search_capture_epoch:
                    return
                self._search_requests[id(request)] = meta
        except Exception:
            return

    def _on_page_response(self, response: Any) -> None:
        try:
            request = response.request
            with self._search_capture_lock:
                meta = self._search_requests.pop(id(request), None)
                select_meta = self._select_requests.pop(id(request), None)
            if meta is not None:
                self._schedule_search_capture(meta, response)
            if select_meta is not None:
                self._schedule_select_capture(select_meta, response)
        except Exception:
            return

    def _schedule_search_capture(self, meta: _SearchRequestMeta, response: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            await self._capture_search_response(meta, response)

        task: asyncio.Task[Any] = loop.create_task(_runner())
        self._tasks.add(task)
        self._search_capture_tasks.add(task)

        def _done(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            self._search_capture_tasks.discard(done)
            if not done.cancelled():
                with contextlib.suppress(Exception):
                    done.result()

        task.add_done_callback(_done)

    def _schedule_select_capture(self, meta: _SelectRequestMeta, response: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            await self._capture_select_response(meta, response)

        task: asyncio.Task[Any] = loop.create_task(_runner())
        self._tasks.add(task)
        self._search_capture_tasks.add(task)

        def _done(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            self._search_capture_tasks.discard(done)
            if not done.cancelled():
                with contextlib.suppress(Exception):
                    done.result()

        task.add_done_callback(_done)

    async def _capture_select_response(self, meta: _SelectRequestMeta, response: Any) -> None:
        try:
            status = int(response.status)
            response_url = str(response.url)
            parsed = urlsplit(response_url)
            origin = origin_of(response_url)
            if origin is None or origin.normalized() != meta.origin:
                return
            if (parsed.path or "/") != meta.path:
                return
            raw = await response.body()
            if not isinstance(raw, (bytes, bytearray)) or len(raw) > 64 * 1024:
                return
            payload = json.loads(bytes(raw).decode("utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        response_code = payload.get("code")
        kind = "other"
        safe_code: str | None = None
        if isinstance(response_code, str) and len(response_code) <= 64:
            safe_code = response_code
        if status == 409 and response_code == "STALE":
            kind = "stale"
        with self._search_capture_lock:
            if not self._search_meta_matches_current(meta):
                return
            if self._current_origin is None or self._current_origin.normalized() != meta.origin:
                return
            self._select_records.append(
                _SelectResponseRecord(
                    seq=len(self._select_records),
                    action_id=meta.action_id,
                    context_id=meta.context_id,
                    tab_id=meta.tab_id,
                    document_generation=meta.document_generation,
                    origin=meta.origin,
                    method=meta.method,
                    path=meta.path,
                    request_order_id=meta.order_id,
                    request_revision=meta.revision,
                    status_code=status,
                    kind=kind,
                    response_code=safe_code,
                )
            )

    def has_definite_stale_select(self, *, action_id: str, expected_order_id: int) -> bool:
        """Return True only for an action-correlated definite 409 STALE select.

        Requires exactly one same-frame scoped POST /api/select for this action
        with matching request order/revision and a fully parsed 409 STALE
        response; any pending/missing/malformed/duplicate evidence is False.
        """
        if self._closed or self._page is None or self._page.is_closed():
            return False
        if self._current_origin is None:
            return False
        with self._search_capture_lock:
            if self._search_action_id != action_id:
                return False
            if self._select_request_count != 1:
                return False
            if self._select_requests:
                return False
            if len(self._select_records) != 1:
                return False
            record = self._select_records[0]
        if self._tab_id is None or self._current_origin is None:
            return False
        return bool(
            record.action_id == action_id
            and record.context_id == self.context_id
            and record.tab_id == self._tab_id
            and record.document_generation == self._main_generation
            and record.origin == self._current_origin.normalized()
            and record.method == "POST"
            and record.path == "/api/select"
            and record.request_order_id == expected_order_id
            and type(record.request_revision) is int
            and record.request_revision >= 0
            and record.status_code == 409
            and record.kind == "stale"
            and record.response_code == "STALE"
        )

    async def _capture_search_response(self, meta: _SearchRequestMeta, response: Any) -> None:
        try:
            status = int(response.status)
            response_url = str(response.url)
            parsed = urlsplit(response_url)
            origin = origin_of(response_url)
            if origin is None or origin.normalized() != meta.origin:
                return
            if (parsed.path or "/") != meta.path:
                return
            raw = await response.body()
            if not isinstance(raw, (bytes, bytearray)) or len(raw) > 256 * 1024:
                return
            payload = json.loads(bytes(raw).decode("utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        body_status = payload.get("status")
        kind = "invalid"
        response_query: str | None = None
        response_token: str | None = None
        result_ids: tuple[int, ...] = ()
        revision: int | None = None
        if body_status == "ready":
            query_value = payload.get("query")
            results = payload.get("results")
            rev = payload.get("revision")
            if not isinstance(query_value, str) or len(query_value.encode("utf-8")) > 512:
                return
            response_query = query_value
            if type(rev) is int and rev >= 0:
                revision = rev
            if isinstance(results, list) and results:
                ids: list[int] = []
                valid = True
                for row in results:
                    if not isinstance(row, dict):
                        valid = False
                        break
                    row_id = row.get("id")
                    if type(row_id) is not int or row_id <= 0:
                        valid = False
                        break
                    ids.append(row_id)
                if valid and len(set(ids)) == len(ids):
                    result_ids = tuple(ids)
                    kind = "ready"
        elif body_status == "pending":
            token_value = payload.get("token")
            if isinstance(token_value, str) and token_value and len(token_value) <= 256:
                response_token = token_value
                kind = "pending"
                query_value = payload.get("query")
                if isinstance(query_value, str) and len(query_value.encode("utf-8")) <= 512:
                    response_query = query_value
        with self._search_capture_lock:
            if not self._search_meta_matches_current(meta):
                return
            # Revalidate current page/context/session/generation while locked.
            if self._current_origin is None or self._current_origin.normalized() != meta.origin:
                return
            self._search_records.append(
                SearchResponseRecord(
                    seq=len(self._search_records),
                    action_id=meta.action_id,
                    context_id=meta.context_id,
                    tab_id=meta.tab_id,
                    document_generation=meta.document_generation,
                    origin=meta.origin,
                    method=meta.method,
                    path=meta.path,
                    request_query=meta.request_query,
                    request_token=meta.request_token,
                    status_code=status,
                    kind=kind,
                    response_query=response_query,
                    response_token=response_token,
                    result_ids=result_ids,
                    revision=revision,
                    captured_ns=time.monotonic_ns(),
                )
            )

    async def settle_search_capture(self, timeout_s: float = 2.0) -> None:
        """Await already-scheduled response decoders; never creates requests."""
        await asyncio.sleep(0)
        pending = list(self._search_capture_tasks)
        if pending:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=timeout_s
                )

    def search_evidence_snapshot(self) -> SearchEvidenceSnapshot | None:
        """Return current page identity plus records captured for its active action."""
        if self._closed or self._page is None or self._page.is_closed():
            return None
        if self._current_origin is None or self._tab_id is None:
            return None
        with self._search_capture_lock:
            action_id = self._search_action_id
            epoch = self._search_capture_epoch
            records = tuple(
                record
                for record in self._search_records
                if action_id is not None
                and record.action_id == action_id
                and record.context_id == self.context_id
                and record.tab_id == self._tab_id
                and record.document_generation == self._main_generation
                and record.origin == self._current_origin.normalized()
            )
            del epoch
            return SearchEvidenceSnapshot(
                action_id=action_id,
                context_id=self.context_id,
                tab_id=self._tab_id,
                document_generation=self._main_generation,
                origin=self._current_origin.normalized(),
                records=records,
            )

    async def verify_rendered_search(
        self,
        expected_query: str,
        expected_ids: tuple[int, ...],
        *,
        snapshot: SearchEvidenceSnapshot,
        timeout_ms: int,
    ) -> bool:
        """Verify active query and visible result IDs in the same live page."""
        if self._closed or self._page is None or self._page.is_closed():
            return False
        if self._current_origin is None or self._tab_id != snapshot.tab_id:
            return False
        if self._main_generation != snapshot.document_generation:
            return False
        if self._current_origin.normalized() != snapshot.origin:
            return False
        timeout_s = max(0.05, min(timeout_ms, 5000) / 1000.0)
        try:
            result = await asyncio.wait_for(
                self._page.evaluate(
                    _SEARCH_RENDER_VERIFY_SCRIPT,
                    {"query": expected_query, "ids": list(expected_ids)},
                ),
                timeout=timeout_s,
            )
        except Exception:
            return False
        if self._closed or self._page is None or self._page.is_closed():
            return False
        if self._current_origin is None or self._current_origin.normalized() != snapshot.origin:
            return False
        if self._tab_id != snapshot.tab_id or self._main_generation != snapshot.document_generation:
            return False
        if not isinstance(result, dict):
            return False
        if result.get("ok") is not True:
            return False
        if result.get("queryOk") is not True or result.get("idsOk") is not True:
            return False
        return result.get("rendered") == len(expected_ids)

    def _schedule(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with contextlib.suppress(Exception):
                coro.close()
            return

        async def _runner() -> None:
            await coro

        task: asyncio.Task[None] = loop.create_task(_runner())
        self._tasks.add(task)

        def _done(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if not done.cancelled():
                with contextlib.suppress(Exception):
                    done.result()

        task.add_done_callback(_done)

    def _on_dialog(self, dialog: Any) -> None:
        dialog_type = str(getattr(dialog, "type", "dialog"))
        self._record_event("dialog_dismissed", detail=dialog_type)

        async def _dismiss() -> None:
            with contextlib.suppress(Exception):
                await dialog.dismiss()

        self._schedule(_dismiss())

    def _on_download(self, download: Any) -> None:
        suggested = str(getattr(download, "suggested_filename", ""))[:80]
        self._record_event("download_blocked", detail=suggested)

        async def _cancel() -> None:
            with contextlib.suppress(Exception):
                await download.cancel()
            with contextlib.suppress(Exception):
                await download.delete()

        self._schedule(_cancel())

    def _on_filechooser(self, chooser: Any) -> None:
        self._record_event("upload_blocked")
        self._record_event("filechooser_blocked")

        async def _clear() -> None:
            with contextlib.suppress(Exception):
                await chooser.set_files([])

        self._schedule(_clear())

    async def _on_context_page(self, page: Page) -> None:
        if self._page is not None and page is self._page:
            return
        url = ""
        with contextlib.suppress(Exception):
            url = page.url
        origin = origin_of(url) if url else None
        self._record_event("popup_blocked", origin=origin.normalized() if origin else "")
        with contextlib.suppress(Exception):
            await page.close()

    def _on_frame_navigated(self, frame: Any) -> None:
        try:
            main = self._page is not None and frame == self._page.main_frame
        except Exception:
            return
        if main:
            self.bump_document_generation()
            self._clear_search_capture()
            url = str(getattr(frame, "url", ""))
            if url and not url.startswith(("about:blank", "about:srcdoc")):
                origin = origin_of(url)
                if origin is None or not self._allowlist.allows_origin(origin):
                    safe = origin.normalized() if origin else url.split(":", 1)[0][:32]
                    self._record_event("blocked_navigation", origin=safe)
        else:
            url = str(getattr(frame, "url", ""))
            if url and not url.startswith(("about:blank", "about:srcdoc")):
                origin = origin_of(url)
                if origin is None or not self._allowlist.allows_origin(origin):
                    safe = origin.normalized() if origin else url.split(":", 1)[0][:32]
                    self._record_event("blocked_frame", origin=safe)

    def _on_frame_detached(self, frame: Any) -> None:
        del frame

    def _on_page_close(self, page: Any) -> None:
        if page is self._page:
            self._closed_pages += 1
            self._clear_search_capture()

    async def ensure_page(self) -> Page:
        """Return the live dedicated tab, restoring it if the old tab closed."""
        if self._closed:
            raise BrowserUnavailableError("browser session is closed")
        if not self._started:
            await self.start()
        if self._page is not None and not self._page.is_closed():
            return self._page
        self._record_event("tab_restored")
        await self._create_page_and_navigate()
        return self.page

    async def navigate(self, url: str, *, timeout_ms: int | None = None) -> None:
        if self._closed:
            raise BrowserUnavailableError("browser session is closed")
        try:
            normalized = normalize_url(url)
        except ValueError as exc:
            self._record_event("blocked_navigation", detail="invalid_url")
            raise BrowserBlockedError("navigation URL is invalid") from exc
        origin = self._allowlist.origin_for(normalized)
        if origin is None:
            self._record_event("blocked_navigation", origin=_sanitize_target(normalized))
            raise BrowserBlockedError("navigation URL is outside authorized origins")
        self._clear_search_capture()
        page = await self.ensure_page()
        timeout = timeout_ms or self.config.navigation_timeout_ms
        blocked_before = self.event_counts.get("blocked_navigation", 0)
        proxy_blocked_before = len(self._proxy.blocked_requests) if self._proxy is not None else 0
        try:
            await page.goto(normalized, wait_until="domcontentloaded", timeout=timeout)
        except Exception as exc:
            self._record_event("navigation_failed", origin=origin.normalized())
            raise BrowserBlockedError("navigation failed or was blocked") from exc
        proxy_blocked_after = len(self._proxy.blocked_requests) if self._proxy is not None else 0
        if (
            self.event_counts.get("blocked_navigation", 0) > blocked_before
            or proxy_blocked_after > proxy_blocked_before
        ):
            if self.event_counts.get("blocked_navigation", 0) <= blocked_before:
                self._record_event("blocked_navigation", origin=_sanitize_target(page.url))
            raise BrowserBlockedError("navigation was blocked by the origin allowlist")
        final_url = page.url
        final_origin = origin_of(final_url)
        if final_origin is None or not self._allowlist.allows_origin(final_origin):
            self._record_event("blocked_navigation", origin=_sanitize_target(final_url))
            raise BrowserBlockedError("navigation ended outside authorized origins")
        self._current_origin = final_origin
        self._last_allowed_url = final_url

    async def recover_to_allowed(self) -> bool:
        """Return to the last allowed URL after an unexpected out-of-scope surface."""
        target = self._last_allowed_url or self._initial_url
        if target is None or self._closed:
            return False
        with contextlib.suppress(Exception):
            await self.navigate(target)
            return True
        return False

    async def _handle_route(self, route: Route, request: Request) -> None:
        url = request.url
        method = request.method.upper()
        origin = origin_of(url)
        if origin is None or not self._allowlist.allows_origin(origin):
            safe = origin.normalized() if origin else _sanitize_target(url)
            if request.is_navigation_request():
                try:
                    is_main = self._page is not None and request.frame == self._page.main_frame
                except Exception:
                    is_main = False
                self._record_event(
                    "blocked_navigation" if is_main else "blocked_frame",
                    origin=safe,
                    method=method,
                )
            self._record_event("request_blocked", origin=safe, method=method)
            with contextlib.suppress(Exception):
                await route.abort("blockedbyclient")
            return
        parsed = urlsplit(url)
        path = parsed.path or "/"
        profile = self.config.site_profile
        if profile is None:
            allowed = method in {"GET", "HEAD", "OPTIONS"}
        elif profile.request_policy is not None:
            allowed = profile.request_policy.allows(method, path)
        else:
            allowed = method in {"GET", "HEAD", "POST"}
        if not allowed:
            self._record_event("request_blocked_policy", origin=origin.normalized(), method=method)
            with contextlib.suppress(Exception):
                await route.abort("blockedbyclient")
            return
        override = self.config.upstream_overrides.get(origin.normalized())
        if override is not None:
            parsed_url = urlsplit(url)
            path_query = (parsed_url.path or "/") + (
                f"?{parsed_url.query}" if parsed_url.query else ""
            )
            try:
                body_bytes: bytes | None = None
                if request.method.upper() not in ("GET", "HEAD"):
                    post_data = request.post_data
                    body_bytes = (
                        post_data.encode("utf-8") if isinstance(post_data, str) else post_data
                    )
                headers_in = {
                    key: value
                    for key, value in request.headers.items()
                    if key.lower()
                    not in ("host", "content-length", "connection", "accept-encoding")
                }

                def _fetch_owned() -> tuple[int, dict[str, str], bytes]:
                    host, _, port_text = override.rpartition(":")
                    conn = http.client.HTTPConnection(host, int(port_text), timeout=15.0)
                    try:
                        conn.request(
                            request.method.upper(),
                            path_query,
                            body=body_bytes,
                            headers=headers_in,
                        )
                        resp = conn.getresponse()
                        data = resp.read(8 * 1024 * 1024)
                        response_headers = {
                            k.lower(): v
                            for k, v in resp.getheaders()
                            if k.lower() not in ("transfer-encoding", "connection")
                        }
                        return int(resp.status), response_headers, data
                    finally:
                        conn.close()

                status_code, response_headers, response_body = await asyncio.to_thread(_fetch_owned)
                await route.fulfill(
                    status=status_code,
                    headers=response_headers,
                    body=response_body,
                )
            except Exception:
                with contextlib.suppress(Exception):
                    await route.abort("failed")
            return
        with contextlib.suppress(Exception):
            await route.continue_()

    async def _handle_websocket(self, websocket: WebSocketRoute) -> None:
        url = getattr(websocket, "url", "")
        origin = self._allowlist.origin_for(url, websocket=True)
        profile = self.config.site_profile
        allowed = origin is not None and profile is not None and profile.allow_websockets
        if not allowed:
            safe = origin.normalized() if origin is not None else _sanitize_target(str(url))
            self._record_event("websocket_blocked", origin=safe)
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason="blocked")
            return
        with contextlib.suppress(Exception):
            websocket.connect_to_server()

    async def trusted_get_json(
        self,
        path: str,
        *,
        timeout_ms: int = DEFAULT_ASSERTION_WAIT_MS,
    ) -> tuple[int, Any]:
        """Issue an out-of-page authorized read against the current allowed origin.

        The request uses the dedicated context's own cookie jar (the fixture's
        HttpOnly session cookie) without touching the DOM or trusting page toast
        messages.  Only an absolute path on the current allowlisted origin is
        accepted.
        """
        if self._closed or self._context is None or self._current_origin is None:
            raise BrowserUnavailableError("browser session is not available")
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise BrowserBlockedError("trusted read path must be absolute and origin-relative")
        if _WINDOW_CONTROL_RE.search(path):
            raise BrowserBlockedError("trusted read path contains control characters")
        url = self._current_origin.normalized().rstrip("/") + path
        if not self._allowlist.allows_url(url):
            raise BrowserBlockedError("trusted read URL is outside authorized origins")
        timeout = max(1, int(timeout_ms))
        requested = urlsplit(path)
        requested_path = requested.path or "/"
        requested_query = requested.query
        try:
            response = await self._context.request.get(
                url,
                timeout=timeout,
                headers={"Accept": "application/json"},
                fail_on_status_code=False,
                max_redirects=0,
            )
        except Exception as exc:
            self._record_event("trusted_read_blocked", origin=self._current_origin.normalized())
            raise BrowserBlockedError("trusted read request failed or was redirected") from exc
        status = int(response.status)
        final_url = str(response.url)
        final_origin = origin_of(final_url)
        final_parts = urlsplit(final_url)
        if (
            status in range(300, 400)
            or final_origin is None
            or final_origin != self._current_origin
            or (final_parts.path or "/") != requested_path
            or final_parts.query != requested_query
        ):
            self._record_event(
                "trusted_read_blocked",
                origin=final_origin.normalized() if final_origin is not None else "",
                method="GET",
                detail=f"status_{status}",
            )
            raise BrowserBlockedError("trusted read returned rejected evidence")
        text = await response.text()
        try:
            payload: Any = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        return status, payload

    def frame_for_path(self, path: str) -> Frame | None:
        if self._page is None or self._page.is_closed():
            return None
        if path == "main":
            return self._page.main_frame
        parts = path.split("/")
        if not parts or parts[0] != "main":
            return None
        frame = self._page.main_frame
        try:
            for part in parts[1:]:
                if not part.isdigit():
                    return None
                children = list(frame.child_frames)
                index = int(part)
                if index < 0 or index >= len(children):
                    return None
                frame = children[index]
        except Exception:
            return None
        return frame

    def frame_path_for(self, frame: Frame) -> str | None:
        if self._page is None:
            return None
        try:
            if frame == self._page.main_frame:
                return "main"
            parts: list[str] = []
            current = frame
            while current != self._page.main_frame:
                parent = current.parent_frame
                if parent is None:
                    return None
                siblings = list(parent.child_frames)
                if current not in siblings:
                    return None
                parts.append(str(siblings.index(current)))
                current = parent
            return "/".join(["main", *reversed(parts)])
        except Exception:
            return None

    def frame_origin(self, frame: Frame) -> Origin | None:
        """Resolve the normalized origin of a frame, inheriting about:blank/srcdoc."""
        try:
            url = frame.url
        except Exception:
            return None
        if url.startswith(("about:blank", "about:srcdoc")):
            parent = frame.parent_frame
            if parent is None:
                return None
            return self.frame_origin(parent)
        if url.startswith(("chrome-error://", "chrome://", "edge://")):
            return None
        origin = origin_of(url)
        if origin is None or not self._allowlist.allows_origin(origin):
            return None
        return origin

    async def browser_window_rect(self, *, timeout_ms: int = 150) -> dict[str, float] | None:
        """Return the browser window rectangle from CDP when headed, else None.

        In headless mode no window exists and screen position is never guessed.
        Uses Playwright's private CDP session rather than any remote debugging port.
        """
        if self.config.headless or self._closed or self._context is None or self._page is None:
            return None
        if self._page.is_closed():
            return None
        timeout_s = max(0.01, min(timeout_ms, 500) / 1000.0)
        try:
            async with asyncio.timeout(timeout_s):
                if self._cdp_session is None:
                    self._cdp_session = await self._context.new_cdp_session(self._page)
                result = await self._cdp_session.send("Browser.getWindowForTarget")
                if not isinstance(result, Mapping):
                    return None
                raw_bounds = result.get("bounds")
                if not isinstance(raw_bounds, Mapping):
                    window_id = result.get("windowId")
                    if type(window_id) is not int:
                        return None
                    bounds_reply = await self._cdp_session.send(
                        "Browser.getWindowBounds", {"windowId": window_id}
                    )
                    raw_bounds = (
                        bounds_reply.get("bounds") if isinstance(bounds_reply, Mapping) else None
                    )
        except Exception:
            return None
        if not isinstance(raw_bounds, Mapping):
            return None
        fx = _strict_finite_float(raw_bounds.get("left"))
        fy = _strict_finite_float(raw_bounds.get("top"))
        fw = _strict_finite_float(raw_bounds.get("width"))
        fh = _strict_finite_float(raw_bounds.get("height"))
        if fx is None or fy is None or fw is None or fh is None:
            return None
        if (
            fw <= 0
            or fh <= 0
            or abs(fx) > 100_000
            or abs(fy) > 100_000
            or fw > 100_000
            or fh > 100_000
        ):
            return None
        self._window_height = fh
        return {"x": fx, "y": fy, "width": fw, "height": fh}

    async def browser_pid(self, *, timeout_ms: int = 150) -> int | None:
        """Return Chromium's browser-process PID from CDP when headed, else None.

        Read once per session via ``SystemInfo.getProcessInfo`` (the single entry
        with ``type == "browser"``). Never called in headless mode.
        """
        if self.config.headless or self._closed or self._browser is None:
            return None
        if self._browser_pid is not None:
            return self._browser_pid
        timeout_s = max(0.01, min(timeout_ms, 500) / 1000.0)
        try:
            async with asyncio.timeout(timeout_s):
                cdp = await self._browser.new_browser_cdp_session()
                try:
                    result = await cdp.send("SystemInfo.getProcessInfo")
                finally:
                    with contextlib.suppress(Exception):
                        await cdp.detach()
        except Exception:
            return None
        raw_result: Any = result
        if not isinstance(raw_result, Mapping):
            return None
        process_info = raw_result.get("processInfo")
        if not isinstance(process_info, list):
            return None
        matches = [
            entry
            for entry in process_info
            if isinstance(entry, Mapping) and entry.get("type") == "browser"
        ]
        if len(matches) != 1:
            return None
        raw_pid = matches[0].get("id")
        if type(raw_pid) is not int or raw_pid <= 0 or raw_pid > 2_147_483_647:
            return None
        if raw_pid == os.getpid():
            return None
        self._browser_pid = raw_pid
        return raw_pid

    async def browser_viewport_size(self, *, timeout_ms: int = 150) -> dict[str, float] | None:
        """Return the visible page size in CSS pixels from CDP when headed, else None.

        Uses ``Page.getLayoutMetrics`` (``cssVisualViewport``) on the session's
        private page CDP session. Never called in headless mode. With a measured
        page top, the height is the part of the window that the page really has.
        """
        if self.config.headless or self._closed or self._context is None or self._page is None:
            return None
        if self._page.is_closed():
            return None
        timeout_s = max(0.01, min(timeout_ms, 500) / 1000.0)
        try:
            async with asyncio.timeout(timeout_s):
                if self._cdp_session is None:
                    self._cdp_session = await self._context.new_cdp_session(self._page)
                result = await self._cdp_session.send("Page.getLayoutMetrics")
        except Exception:
            return None
        if not isinstance(result, Mapping):
            return None
        viewport = result.get("cssVisualViewport")
        if not isinstance(viewport, Mapping):
            return None
        fw = _strict_finite_float(viewport.get("clientWidth"))
        fh = _strict_finite_float(viewport.get("clientHeight"))
        if fw is None or fh is None:
            return None
        if self._page_top is not None and self._window_height is not None:
            fh = self._window_height - self._page_top
        if not (math.isfinite(fw) and math.isfinite(fh)):
            return None
        if fw <= 0 or fh <= 0 or fw > 100_000 or fh > 100_000:
            return None
        return {"width": fw, "height": fh}

    async def _teardown(self) -> None:
        try:
            for task in list(self._tasks):
                task.cancel()
            if self._tasks:
                with contextlib.suppress(Exception):
                    await asyncio.gather(*list(self._tasks), return_exceptions=True)
                self._tasks.clear()
            if self._context is not None:
                with contextlib.suppress(Exception):
                    pages = list(self._context.pages)
                    for page in pages:
                        with contextlib.suppress(Exception):
                            await page.close()
                    await self._context.close()
                self._closed_pages = 0
            if self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close()
            if self._playwright is not None:
                with contextlib.suppress(Exception):
                    await self._playwright.stop()
        except asyncio.CancelledError:
            # Cleanup was cut short: stopping Playwright still ends its browser.
            if self._playwright is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._playwright.stop(), timeout=2.0)
            raise
        finally:
            self._cdp_session = None
            self._browser_pid = None
            self._context = None
            self._browser = None
            self._playwright = None
            self._page = None
            try:
                if self._proxy is not None:
                    self._proxy.close()
                    self._proxy = None
            finally:
                if self._session_root is not None:
                    await self._remove_profiles()

    async def close(self) -> None:
        if self._closed:
            return
        self._clear_search_capture()
        await self._teardown()
        self._closed = True
        self._started = False


def surface_seed(*parts: object) -> str:
    """Stable opaque identifier helper shared with the observer."""
    return _portable_surface_hash(*parts)
