"""A ``/ws`` peer that leaves is logged at DEBUG, without a traceback.

The route runs under an ASGI server, here a stand-in for uvicorn's side of
one websocket: once the client is gone, uvicorn's send raises
``ClientDisconnected``. An exception that escapes the route is what uvicorn
logs as "Exception in ASGI application", with its traceback; one in the RPC
endpoint's main loop is its "Failed to serve", with its traceback.
"""

import asyncio
import logging
from collections.abc import Iterator
from typing import cast

import pytest
from fastapi import FastAPI
from opal_common.authentication.signer import JWTSigner
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_server.pubsub import PubSub
from starlette.types import Message, Scope
from uvicorn.protocols.utils import ClientDisconnected

_ADDRESS = ("10.0.0.1", 4242)
_HANDSHAKE_LEFT = "A pub/sub peer 10.0.0.1:4242 left during the websocket handshake"


class _NoAuth:
    """A signer with no keys: every client is authenticated."""

    enabled = False

    def is_before_cutoff(self, _claims: object) -> bool:
        return False


class _KeysButNoToken:
    """A signer with keys, for a client that sends no token."""

    enabled = True


class _Uvicorn:
    """Uvicorn's side of one websocket client.

    Uvicorn's side of one websocket client: the messages it hands the route,
    and what the route sends it.
    """

    def __init__(self, *, gone: bool = False) -> None:
        self.inbox: asyncio.Queue[Message] = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.sent: list[Message] = []
        self.gone = gone
        self.accepted = asyncio.Event()

    async def receive(self) -> Message:
        return await self.inbox.get()

    async def send(self, message: Message) -> None:
        if self.gone:
            raise ClientDisconnected
        self.sent.append(message)
        if message["type"] == "websocket.accept":
            self.accepted.set()

    def leave(self, code: int = 1006) -> None:
        self.gone = True
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": code})


def _scope() -> Scope:
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "http_version": "1.1",
        "path": "/ws",
        "raw_path": b"/ws",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"opal-server")],
        "client": _ADDRESS,
        "server": ("opal-server", 7002),
        "subprotocols": [],
    }


def _serve(signer: _NoAuth | _KeysButNoToken) -> tuple[PubSub, FastAPI]:
    pubsub = PubSub(signer=cast(JWTSigner, signer), broadcaster_uri=None)
    app = FastAPI()
    app.include_router(pubsub.pubsub_router)
    return pubsub, app


@pytest.fixture
def library_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    with caplog.at_level(logging.DEBUG, logger="fastapi_ws_rpc"):
        yield caplog


def _errors(logs: CapturedRecords, library_logs: pytest.LogCaptureFixture) -> list[str]:
    ours = [
        str(r["message"])
        for r in logs.emitted
        if r["level"].no >= logging.ERROR or r["exception"] is not None
    ]
    theirs = [
        r.getMessage()
        for r in library_logs.records
        if r.levelno >= logging.ERROR or (r.exc_info is not None and r.exc_info is not False)
    ]
    return ours + theirs


# --- the route ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_client_that_leaves_ends_the_route_without_an_error(
    library_logs: pytest.LogCaptureFixture,
) -> None:
    pubsub, app = _serve(_NoAuth())
    client = _Uvicorn()

    with capture_records() as logs:
        serving = asyncio.create_task(app(_scope(), client.receive, client.send))
        await asyncio.wait_for(client.accepted.wait(), 30)
        client.leave()
        await asyncio.wait_for(serving, 30)

    assert _errors(logs, library_logs) == []
    assert pubsub.endpoint.endpoint.manager.active_connections == []


@pytest.mark.asyncio
async def test_a_client_gone_during_the_handshake_is_one_debug_line(
    library_logs: pytest.LogCaptureFixture,
) -> None:
    pubsub, app = _serve(_NoAuth())
    client = _Uvicorn(gone=True)

    with capture_records() as logs:
        await asyncio.wait_for(app(_scope(), client.receive, client.send), 30)

    assert _errors(logs, library_logs) == []
    [line] = starting_with(logs.emitted, _HANDSHAKE_LEFT)
    assert line["level"].name == "DEBUG"
    assert [r for r in logs.emitted if r["level"].no >= logging.WARNING] == []
    assert "Failed to serve" not in library_logs.text
    assert "Client connected" not in library_logs.text
    assert pubsub.endpoint.endpoint.manager.active_connections == []
    assert pubsub.client_tracker.clients() == {}


@pytest.mark.asyncio
async def test_a_client_with_no_token_is_still_refused_before_the_handshake() -> None:
    """A close before the accept is what uvicorn answers with 403."""
    pubsub, app = _serve(_KeysButNoToken())
    client = _Uvicorn()

    await asyncio.wait_for(app(_scope(), client.receive, client.send), 30)

    assert client.sent == [{"type": "websocket.close", "code": 1000, "reason": ""}]
    assert pubsub.endpoint.endpoint.manager.active_connections == []
