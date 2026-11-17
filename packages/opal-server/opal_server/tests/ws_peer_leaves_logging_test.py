"""A ``/ws`` peer that leaves is logged at DEBUG, without a traceback.

The route runs under an ASGI server, here a stand-in for uvicorn's side of
one websocket: once the client is gone, uvicorn's send raises
``ClientDisconnected``. An exception that escapes the route is what uvicorn
logs as "Exception in ASGI application", with its traceback; one in the RPC
endpoint's main loop is its "Failed to serve", with its traceback.

A message on its way to a peer whose connection is closing (the peer left,
or the server closed it, as the resync after a backbone gap does) fails to
send; that is the peer leaving, logged at DEBUG, not a failure to deliver.
"""

import asyncio
import logging
from typing import Any, Optional

import pytest
from fastapi import FastAPI
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.pubsub import PubSub, _PeerNotifier
from opal_server.pubsub_resilience import SafeConnectionManager
from starlette.websockets import WebSocketDisconnect, WebSocketState
from uvicorn.protocols.utils import ClientDisconnected

_ADDRESS = ("10.0.0.1", 4242)
_HANDSHAKE_LEFT = "A pub/sub peer 10.0.0.1:4242 left during the websocket handshake"
_DELIVERY_FAILED = "Failed to deliver a message on topic"
_PEER_LEFT = "A pub/sub peer left before a message on topic"
TOPIC = "policy_data"


class _NoAuth:
    """A signer with no keys: every client is authenticated."""

    enabled = False


class _KeysButNoToken:
    """A signer with keys, for a client that sends no token."""

    enabled = True


class _Uvicorn:
    """Uvicorn's side of one websocket client: the messages it hands the route,
    and what the route sends it."""

    def __init__(self, *, gone: bool = False) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.sent = []
        self.gone = gone
        self.accepted = asyncio.Event()

    async def receive(self):
        return await self.inbox.get()

    async def send(self, message) -> None:
        if self.gone:
            raise ClientDisconnected()
        self.sent.append(message)
        if message["type"] == "websocket.accept":
            self.accepted.set()

    def leave(self, code: int = 1006) -> None:
        self.gone = True
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": code})


def _scope():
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


def _serve(signer) -> tuple:
    pubsub = PubSub(signer=signer, broadcaster_uri=None)
    app = FastAPI()
    app.include_router(pubsub.pubsub_router)
    return pubsub, app


@pytest.fixture
def library_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger="fastapi_ws_rpc"):
        yield caplog


def _errors(logs, library_logs):
    ours = [
        r["message"]
        for r in logs.emitted
        if r["level"].no >= logging.ERROR or r["exception"] is not None
    ]
    theirs = [
        r.getMessage()
        for r in library_logs.records
        if r.levelno >= logging.ERROR or r.exc_info
    ]
    return ours + theirs


# --- the route ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_client_that_leaves_ends_the_route_without_an_error(library_logs):
    pubsub, app = _serve(_NoAuth())
    client = _Uvicorn()

    with capture_records() as logs:
        serving = asyncio.create_task(app(_scope(), client.receive, client.send))
        await asyncio.wait_for(client.accepted.wait(), 5)
        client.leave()
        await asyncio.wait_for(serving, 5)

    assert _errors(logs, library_logs) == []
    assert pubsub.endpoint.endpoint.manager.active_connections == []


@pytest.mark.asyncio
async def test_a_client_gone_during_the_handshake_is_one_debug_line(library_logs):
    pubsub, app = _serve(_NoAuth())
    client = _Uvicorn(gone=True)

    with capture_records() as logs:
        await asyncio.wait_for(app(_scope(), client.receive, client.send), 5)

    assert _errors(logs, library_logs) == []
    [line] = starting_with(logs.emitted, _HANDSHAKE_LEFT)
    assert line["level"].name == "DEBUG"
    assert [r for r in logs.emitted if r["level"].no >= logging.WARNING] == []
    assert "Failed to serve" not in library_logs.text
    assert "Client connected" not in library_logs.text
    assert pubsub.endpoint.endpoint.manager.active_connections == []
    assert pubsub.client_tracker.clients() == {}


@pytest.mark.asyncio
async def test_a_client_with_no_token_is_still_refused_before_the_handshake():
    """A close before the accept is what uvicorn answers with 403."""
    pubsub, app = _serve(_KeysButNoToken())
    client = _Uvicorn()

    await asyncio.wait_for(app(_scope(), client.receive, client.send), 5)

    assert client.sent == [{"type": "websocket.close", "code": 1000, "reason": ""}]
    assert pubsub.endpoint.endpoint.manager.active_connections == []


class _AcceptCounter:
    def __init__(self, state: WebSocketState) -> None:
        self.application_state = state
        self.accepts = 0

    async def accept(self) -> None:
        self.accepts += 1
        self.application_state = WebSocketState.CONNECTED


@pytest.mark.asyncio
async def test_the_connection_manager_accepts_only_a_socket_not_yet_accepted():
    manager = SafeConnectionManager()
    fresh = _AcceptCounter(WebSocketState.CONNECTING)
    accepted = _AcceptCounter(WebSocketState.CONNECTED)

    await manager.connect(fresh)
    await manager.connect(accepted)

    assert (fresh.accepts, accepted.accepts) == (1, 0)
    assert manager.active_connections == [fresh, accepted]


# --- deliveries to a peer that is leaving ------------------------------------------


class _Socket:
    """The part of a peer's starlette websocket a delivery reads: its state."""

    def __init__(self, state: WebSocketState = WebSocketState.CONNECTED) -> None:
        self.application_state = state
        self.client_state = WebSocketState.CONNECTED


class _Channel:
    """The part of a ``/ws`` peer's RPC channel the notifier reads."""

    def __init__(self, websocket: Optional[_Socket]) -> None:
        self.id = "peer-1"
        self.context = {"claims": {}}
        if websocket is not None:
            self.context["peer_websocket"] = websocket

    def isClosed(self) -> bool:
        return False


async def _deliver(channel: _Channel, error: Exception) -> None:
    """Deliver one message to ``channel``'s peer, whose send raises ``error``,
    and wait for the delivery to end."""
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)

    async def send(subscription: Subscription, data: Any) -> None:
        raise error

    await notifier.subscribe("subscriber-1", [TOPIC], send, channel)
    await notifier.notify([TOPIC], {"x": 1})
    while notifier._tasks:
        await asyncio.sleep(0)


def _starlette_closed_send_error() -> RuntimeError:
    """What starlette raises for a send after the server sent its close: its
    ``WebSocketDisconnected`` (a ``RuntimeError``) where it has one."""
    import starlette.websockets as websockets

    error_type = getattr(websockets, "WebSocketDisconnected", RuntimeError)
    return error_type('Cannot call "send" once a close message has been sent.')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,error",
    [
        pytest.param(
            WebSocketState.DISCONNECTED,
            _starlette_closed_send_error(),
            id="closed by the server",
        ),
        pytest.param(
            WebSocketState.DISCONNECTED, WebSocketDisconnect(1006), id="dropped"
        ),
        pytest.param(
            WebSocketState.CONNECTED, WebSocketDisconnect(1006), id="disconnect"
        ),
        pytest.param(WebSocketState.CONNECTED, ClientDisconnected(), id="client gone"),
    ],
)
async def test_a_send_to_a_peer_that_is_leaving_is_one_debug_line(state, error):
    with capture_records() as logs:
        await _deliver(_Channel(_Socket(state)), error)

    assert not starting_with(logs.emitted, _DELIVERY_FAILED)
    [line] = starting_with(logs.emitted, _PEER_LEFT)
    assert line["level"].name == "DEBUG"
    assert line["exception"] is None
    assert line["message"].startswith(f"{_PEER_LEFT} {TOPIC} reached it: ")
    assert [r for r in logs.emitted if r["level"].no >= logging.WARNING] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("websocket", [_Socket(), None], ids=["connected", "unknown"])
async def test_a_failure_to_deliver_to_a_connected_peer_is_still_an_error(websocket):
    with capture_records() as logs:
        await _deliver(_Channel(websocket), _starlette_closed_send_error())

    [line] = starting_with(logs.emitted, _DELIVERY_FAILED)
    assert line["level"].name == "ERROR"
    assert line["exception"] is not None
    assert not starting_with(logs.emitted, _PEER_LEFT)


@pytest.mark.asyncio
async def test_any_other_failure_to_deliver_is_still_an_error():
    with capture_records() as logs:
        await _deliver(
            _Channel(_Socket(WebSocketState.DISCONNECTED)), ValueError("bad data")
        )

    [line] = starting_with(logs.emitted, _DELIVERY_FAILED)
    assert line["level"].name == "ERROR"
    assert line["exception"] is not None
