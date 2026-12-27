"""Shared offline test guards.

Every test runs with outbound network access disabled: creating an IPv4/IPv6
socket, resolving a host name or opening a connection raises immediately.
Local AF_UNIX socketpairs remain available for the asyncio event loop.

Fixture tests that genuinely need loopback HTTP declare the explicit
``allow_loopback`` marker. Even then only numeric loopback destinations
(``127.0.0.1`` / ``::1``) are permitted; DNS, external addresses and every
other outbound connection remain blocked.
"""

from __future__ import annotations

import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_REAL_SOCKET = socket.socket
_REAL_CONNECT = _REAL_SOCKET.connect
_REAL_CONNECT_EX = _REAL_SOCKET.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


def _is_loopback_address(address: object) -> bool:
    if isinstance(address, tuple) and address:
        host = address[0]
        return isinstance(host, str) and host in _LOOPBACK_HOSTS
    return False


@pytest.fixture
def short_tmp_path() -> Iterator[Path]:
    """A temporary directory whose Unix socket paths fit macOS's 104-byte limit."""
    with tempfile.TemporaryDirectory(prefix="da-", dir="/tmp") as tmp:
        yield Path(tmp).resolve()


@pytest.fixture(autouse=True)
def block_outbound_network(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Block network sockets and connections; allow only explicit loopback when marked."""
    allow_loopback = request.node.get_closest_marker("allow_loopback") is not None

    def _guarded_socket(
        family: int = socket.AF_INET,
        type: int = socket.SOCK_STREAM,
        proto: int = 0,
        fileno: int | None = None,
    ) -> socket.socket:
        if family in (socket.AF_INET, socket.AF_INET6):
            if not allow_loopback:
                raise AssertionError("network sockets are disabled during tests")
            return _REAL_SOCKET(family, type, proto, fileno)
        return _REAL_SOCKET(family, type, proto, fileno)

    def _deny_connect(self: object, *args: object, **kwargs: object) -> None:
        raise AssertionError("outbound connections are disabled during tests")

    def _guarded_connect(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> None:
        if allow_loopback and _is_loopback_address(address):
            _REAL_CONNECT(self, address, *args, **kwargs)
            return
        raise AssertionError("only explicit loopback connections are permitted in fixture tests")

    def _guarded_connect_ex(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> int:
        if allow_loopback and _is_loopback_address(address):
            return int(_REAL_CONNECT_EX(self, address, *args, **kwargs))
        raise AssertionError("only explicit loopback connections are permitted in fixture tests")

    def _deny_lookup(*args: object, **kwargs: object) -> Any:
        raise AssertionError("DNS lookups are disabled during tests")

    def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if allow_loopback and isinstance(host, str) and host in _LOOPBACK_HOSTS:
            return _REAL_GETADDRINFO(host, *args, **kwargs)
        raise AssertionError("DNS lookups are disabled during tests")

    def _guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> socket.socket:
        if allow_loopback and _is_loopback_address(address):
            return _REAL_CREATE_CONNECTION(address, *args, **kwargs)
        raise AssertionError("only explicit loopback connections are permitted in fixture tests")

    monkeypatch.setattr(socket, "socket", _guarded_socket)
    monkeypatch.setattr(socket, "create_connection", _guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    monkeypatch.setattr(_REAL_SOCKET, "connect", _guarded_connect)
    monkeypatch.setattr(_REAL_SOCKET, "connect_ex", _guarded_connect_ex)
    yield
