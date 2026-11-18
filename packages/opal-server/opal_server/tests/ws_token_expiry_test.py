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
from typing import Optional
from uuid import uuid4

import jwt
import pytest
import websockets
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.utils import get_authorization_header
from opal_server.pubsub import _expiry_of
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _app,
    _pubsub,
    _serving,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

# How long the short-lived tokens here live: long enough to connect on a
# loaded machine before they expire.
LIFETIME = 3.0
# Time for the server to answer a close it was due to send.
SLACK = 3.0


def _token_expiring_in(seconds: Optional[float], exp_form=float) -> str:
    """A client token that expires ``seconds`` from now (none for None), its
    ``exp`` claim written by ``exp_form``."""
    now = int(time.time())
    claims = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "peer_type": "client",
    }
    if seconds is not None:
        claims["exp"] = exp_form(time.time() + seconds)
    return jwt.encode(claims, PRIVATE_KEY, algorithm="RS256")


async def _connect(host: str, token: str):
    return await websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
    )


def _connections(pubsub) -> int:
    return len(pubsub.endpoint.endpoint.manager.active_connections)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exp_form", [float, lambda at: str(int(at))], ids=["number", "numeric string"]
)
async def test_the_connection_closes_when_the_token_expires(exp_form):
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            peer = await _connect(host, _token_expiring_in(LIFETIME, exp_form))
            await _wait_for(lambda: _connections(pubsub) == 1)
            started = time.monotonic()
            await asyncio.wait_for(peer.wait_closed(), LIFETIME + SLACK)
            took = time.monotonic() - started
            await _wait_for(lambda: _connections(pubsub) == 0)
    assert peer.close_code == 1008
    assert peer.close_reason == "token expired"
    assert 0.5 <= took <= LIFETIME + SLACK
    [line] = starting_with(logs.emitted, "Closing a /ws connection")
    assert line["level"].name == "INFO"
    assert "token expired" in line["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [None, 3600], ids=["no exp", "exp in an hour"])
async def test_a_connection_whose_token_is_valid_stays_open(seconds):
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        peer = await _connect(host, _token_expiring_in(seconds))
        try:
            await _wait_for(lambda: _connections(pubsub) == 1)
            await asyncio.sleep(1.5)
            assert peer.close_code is None
            assert _connections(pubsub) == 1
        finally:
            await peer.close()


@pytest.mark.asyncio
async def test_a_peer_that_leaves_first_leaves_no_timer_behind():
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            peer = await _connect(host, _token_expiring_in(LIFETIME))
            await _wait_for(lambda: _connections(pubsub) == 1)
            await peer.close()
            await _wait_for(lambda: _connections(pubsub) == 0)
            await asyncio.sleep(LIFETIME + 0.5)
    assert not starting_with(logs.emitted, "Closing a /ws connection")


# The verifier holds a token to its ``exp`` in whole seconds: ``int(exp)``.
@pytest.mark.parametrize(
    "claims,expected",
    [
        ({}, None),
        ({"exp": 1700000000}, 1700000000),
        ({"exp": 1700000000.5}, 1700000000),
        ({"exp": "1700000000"}, 1700000000),
    ],
    ids=["none", "int", "float", "numeric string"],
)
def test_exp_is_read_as_the_verifier_reads_it(claims, expected):
    assert _expiry_of(claims) == expected


@pytest.mark.parametrize(
    "exp", ["soon", "1700000000.5", [1], None, float("inf")], ids=repr
)
def test_an_exp_that_cannot_be_read_is_an_error(exp):
    with pytest.raises(ValueError, match="exp"):
        _expiry_of({"exp": exp})
