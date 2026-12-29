"""Fixtures that more than one opal_client test module uses."""

import socket
from typing import Any, Literal

import pytest
from opal_common.fetcher import fetch_targets

type _AddressInfo = list[
    tuple[Literal[socket.AddressFamily.AF_INET], socket.SocketKind, int, str, tuple[str, int]]
    | tuple[
        Literal[socket.AddressFamily.AF_INET6],
        socket.SocketKind,
        int,
        str,
        tuple[str, int, int, int] | tuple[int, bytes],
    ]
]

_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture
def loopback_name(monkeypatch: pytest.MonkeyPatch) -> str:
    """data.example resolves to 127.0.0.1."""

    def getaddrinfo(
        host: bytes | str | None, port: bytes | str | int | None, *args: Any, **kwargs: Any
    ) -> _AddressInfo:
        name = host.decode() if isinstance(host, bytes) else host
        if name == "data.example":
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("127.0.0.1", int(port or 0)),
                )
            ]
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return "data.example"


@pytest.fixture
def origin_not_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """127.0.0.1 counts as not local, so that it stands for an allowed private address.

    127.0.0.1 is where the test servers listen. Every other local host, localhost included,
    still counts.
    """
    is_local = fetch_targets.is_local_host
    monkeypatch.setattr(
        fetch_targets,
        "is_local_host",
        lambda host: host != "127.0.0.1" and is_local(host),
    )
