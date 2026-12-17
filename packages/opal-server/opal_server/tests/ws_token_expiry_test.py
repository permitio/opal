"""A ``/ws`` connection ends when its token expires.

The server checks a peer's token when it connects. With authentication on,
a token with an ``exp`` claim holds the connection open until then: at
``exp`` the server closes it with code 1008, and the peer has to connect
again with a token that is still valid. A token without ``exp`` keeps its
connection as long as the peer stays. ``exp`` is read as the verifier reads
it, a numeric string included.
"""

import asyncio
import time
from typing import TYPE_CHECKING
from uuid import uuid4

import jwt
import pytest
import websockets
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.utils import get_authorization_header
from opal_server.pubsub import _close_when_expired, _expiry_of
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _app,
    _pubsub,
    _serving,
    _wait_for,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from opal_server.pubsub import PubSub
    from websockets.asyncio.client import ClientConnection

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

# How long the tokens here live, in seconds. The server waits for a token's
# expiry on the event loop's clock, which the tests move on.
LIFETIME = 3600
# Longer than any wait a test expects to end.
STUCK_AFTER = 30


def _token_expiring_in(seconds: float | None, exp_form: Callable[[float], object] = float) -> str:
    """A client token that expires ``seconds`` from now.

    It expires ``seconds`` from now (none for None), its ``exp`` claim
    written by ``exp_form``.
    """
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "peer_type": "client",
    }
    if seconds is not None:
        claims["exp"] = exp_form(time.time() + seconds)
    return jwt.encode(claims, PRIVATE_KEY, algorithm="RS256")


async def _connect(host: str, token: str) -> ClientConnection:
    return await websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
    )


def _connections(pubsub: PubSub) -> int:
    return len(pubsub.endpoint.endpoint.manager.active_connections)


def _expiry_waits() -> int:
    """How many connections the server is due to close at their expiry."""
    return sum(
        getattr(task.get_coro(), "__name__", None) == _close_when_expired.__name__
        for task in asyncio.all_tasks()
    )


async def _still_open(peer: ClientConnection) -> None:
    """Assert that the server keeps ``peer``'s connection open.

    Let the server send a close it is due to send, then wait for its answer
    to a ping, which none comes to after a close.
    """
    await loop_turns()
    await asyncio.wait_for(await peer.ping(), STUCK_AFTER)
    assert peer.close_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exp_form", [float, lambda at: str(int(at))], ids=["number", "numeric string"]
)
async def test_the_connection_closes_when_the_token_expires(
    exp_form: Callable[[float], object],
) -> None:
    """It is open a minute before the expiry, and closed at it."""
    clock = LoopClock()
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            peer = await _connect(host, _token_expiring_in(LIFETIME, exp_form))
            await _wait_for(lambda: _connections(pubsub) == 1)
            clock.advance(LIFETIME - 60)
            await _still_open(peer)
            clock.advance(60)
            await asyncio.wait_for(peer.wait_closed(), STUCK_AFTER)
            await _wait_for(lambda: _connections(pubsub) == 0)
    assert peer.close_code == 1008
    assert peer.close_reason == "token expired"
    [line] = starting_with(logs.emitted, "Closing a /ws connection")
    assert line["level"].name == "INFO"
    assert "token expired" in line["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seconds", "after"),
    [(None, 365 * 24 * 3600), (LIFETIME, LIFETIME / 2)],
    ids=["no exp", "exp in an hour"],
)
async def test_a_connection_whose_token_is_valid_stays_open(
    seconds: float | None, after: float
) -> None:
    """``after`` that many seconds: a year, or half of the token's hour."""
    clock = LoopClock()
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        peer = await _connect(host, _token_expiring_in(seconds))
        try:
            await _wait_for(lambda: _connections(pubsub) == 1)
            clock.advance(after)
            await _still_open(peer)
            assert _connections(pubsub) == 1
        finally:
            await peer.close()


@pytest.mark.asyncio
async def test_a_peer_that_leaves_first_leaves_no_timer_behind() -> None:
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            peer = await _connect(host, _token_expiring_in(LIFETIME))
            await _wait_for(lambda: _connections(pubsub) == 1)
            assert _expiry_waits() == 1
            await peer.close()
            await _wait_for(lambda: _connections(pubsub) == 0)
            await _wait_for(lambda: _expiry_waits() == 0, STUCK_AFTER)
    assert not starting_with(logs.emitted, "Closing a /ws connection")


# The verifier holds a token to its ``exp`` in whole seconds: ``int(exp)``.
@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({}, None),
        ({"exp": 1700000000}, 1700000000),
        ({"exp": 1700000000.5}, 1700000000),
        ({"exp": "1700000000"}, 1700000000),
    ],
    ids=["none", "int", "float", "numeric string"],
)
def test_exp_is_read_as_the_verifier_reads_it(
    claims: dict[str, object], expected: int | None
) -> None:
    assert _expiry_of(claims) == expected


@pytest.mark.parametrize("exp", ["soon", "1700000000.5", [1], None, float("inf")], ids=repr)
def test_an_exp_that_cannot_be_read_is_an_error(exp: object) -> None:
    with pytest.raises(ValueError, match="exp"):
        _expiry_of({"exp": exp})
