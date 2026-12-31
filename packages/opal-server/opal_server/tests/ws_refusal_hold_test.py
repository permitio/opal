"""A refused ``/ws`` handshake is answered after a few seconds, so a client cannot ask at once.

opal-client 0.9 connects again as soon as the server refuses its handshake, hundreds of times a
second, for as long as its token is refused. The server therefore lets each refused handshake wait
for its answer, up to a number of them at once.
"""

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager

import pytest
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.utils import get_authorization_header
from opal_server import pubsub as pubsub_module
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.tests.scoped_topic_subscriptions_test import (
    TIMEOUT,
    _app,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)
from opal_server.tests.ws_peer_leaves_logging_test import _scope, _Uvicorn
from starlette.types import Message
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

# Never over unless a test moves the clock on.
_HOLD = 3600.0
_REFUSED: Message = {"type": "websocket.close", "code": 1000, "reason": ""}
_ORIGIN = "https://elsewhere.example"
_TOO_MANY = "refused /ws connections wait for their answer"


@pytest.fixture(autouse=True)
def an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pubsub_module, "_REFUSAL_HOLD_SECONDS", _HOLD)


def _headers(token: str, **more: str) -> dict[str, str]:
    name, value = get_authorization_header(token)
    return {name: value, **more}


class _Peer:
    """A client in its handshake, and the route that serves it."""

    def __init__(self, pubsub: PubSub, headers: Mapping[str, str]) -> None:
        self.client = _Uvicorn()
        scope = _scope()
        scope["headers"] = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        self.serving = asyncio.create_task(
            _app(pubsub)(scope, self.client.receive, self.client.send)
        )

    async def answered(self) -> list[Message]:
        """What the client got, once the route is done with it."""
        await asyncio.wait_for(self.serving, TIMEOUT)
        return self.client.sent


@asynccontextmanager
async def _refused_peers(pubsub: PubSub, count: int) -> AsyncGenerator[list[_Peer]]:
    """``count`` peers with a token that is not valid, all of them waiting for their answer."""
    peers = [_Peer(pubsub, _headers("no token")) for _ in range(count)]
    try:
        await _wait_for(lambda: pubsub._held_refusals == count)
        yield peers
    finally:
        for peer in peers:
            peer.serving.cancel()
        await asyncio.gather(*(peer.serving for peer in peers), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["token", "listener", "origin"])
async def test_a_refused_handshake_is_answered_after_the_wait(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Mutation: without the wait, the client is refused before the clock moves."""
    monkeypatch.setattr(opal_server_config, "WS_ALLOWED_ORIGINS", ["https://opal.example"])
    headers = {
        "token": _headers("no token"),
        "listener": _headers(_token(peer_type="listener")),
        "origin": _headers(_token(peer_type="client"), Origin=_ORIGIN),
    }[why]
    clock = LoopClock()
    pubsub = _pubsub()

    peer = _Peer(pubsub, headers)
    await _wait_for(lambda: pubsub._held_refusals == 1)
    await loop_turns()
    assert peer.client.sent == []

    clock.advance(_HOLD + 1)
    assert await peer.answered() == [_REFUSED]
    assert pubsub._held_refusals == 0


@pytest.mark.asyncio
async def test_a_client_that_is_not_refused_does_not_wait() -> None:
    pubsub = _pubsub()
    peer = _Peer(pubsub, _headers(_token(peer_type="client")))

    await asyncio.wait_for(peer.client.accepted.wait(), TIMEOUT)

    peer.client.leave()
    await peer.answered()


@pytest.mark.asyncio
async def test_a_refused_client_that_leaves_waits_no_longer() -> None:
    """So a client that gives up takes no place among the waiting ones."""
    pubsub = _pubsub()
    async with _refused_peers(pubsub, 2) as [leaves, stays]:
        leaves.client.leave()

        assert await leaves.answered() == []
        assert pubsub._held_refusals == 1
        assert not stays.serving.done()


@pytest.mark.asyncio
async def test_a_server_that_stops_does_not_wait_for_refused_clients() -> None:
    """Uvicorn waits for each open handshake before the server's own shutdown."""
    pubsub = _pubsub()

    async def ask(host: str) -> None:
        async with connect(f"ws://{host}/ws", open_timeout=None):
            pass

    async with asyncio.timeout(TIMEOUT), _serving(_app(pubsub)) as host:
        asking = asyncio.create_task(ask(host))
        await _wait_for(lambda: pubsub._held_refusals == 1)
    with pytest.raises(InvalidStatus):
        await asyncio.wait_for(asking, TIMEOUT)
    assert pubsub._held_refusals == 0


@pytest.mark.asyncio
async def test_past_the_limit_a_client_is_refused_at_once_with_one_warning_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pubsub_module, "_MAX_HELD_REFUSALS", 2)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _refused_peers(pubsub, 2) as [first, _]:
            for _ in range(3):
                assert await _Peer(pubsub, _headers("no token")).answered() == [_REFUSED]

            first.client.leave()
            await first.answered()
            waits = _Peer(pubsub, _headers("no token"))
            await _wait_for(lambda: pubsub._held_refusals == 2)
            assert waits.client.sent == []
            waits.client.leave()
            await waits.answered()
    [line] = [line for line in logs.emitted if _TOO_MANY in line["message"]]
    assert line["level"].name == "WARNING"
    assert line["message"].startswith("2 ")


@pytest.mark.asyncio
async def test_a_wait_that_is_cancelled_frees_its_place() -> None:
    pubsub = _pubsub()
    async with _refused_peers(pubsub, 1) as [peer]:
        peer.serving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await peer.serving
        assert pubsub._held_refusals == 0
