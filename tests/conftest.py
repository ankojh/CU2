"""Shared offline test guards.

Every test runs with outbound network access disabled: creating an IPv4/IPv6
socket, resolving a host name or opening a connection raises immediately.
Local AF_UNIX socketpairs remain available for the asyncio event loop.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest

_REAL_SOCKET = socket.socket


@pytest.fixture(autouse=True)
def block_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Block network sockets and connections for the duration of each test."""

    def _guarded_socket(
        family: int = socket.AF_INET,
        type: int = socket.SOCK_STREAM,
        proto: int = 0,
        fileno: int | None = None,
    ) -> socket.socket:
        if family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError("network sockets are disabled during tests")
        return _REAL_SOCKET(family, type, proto, fileno)

    def _deny_connect(self: object, *args: object, **kwargs: object) -> None:
        raise AssertionError("outbound connections are disabled during tests")

    def _deny_lookup(*args: object, **kwargs: object) -> None:
        raise AssertionError("DNS lookups are disabled during tests")

    monkeypatch.setattr(socket, "socket", _guarded_socket)
    monkeypatch.setattr(socket, "create_connection", _deny_lookup)
    monkeypatch.setattr(socket, "getaddrinfo", _deny_lookup)
    monkeypatch.setattr(_REAL_SOCKET, "connect", _deny_connect)
    monkeypatch.setattr(_REAL_SOCKET, "connect_ex", _deny_connect)
    yield
