"""A ``/ws`` peer that goes away does not make the endpoint raise.

When a peer's connection is already gone (it dropped, or it closed
first), the endpoint's final close has nothing to close: it must not
raise, so the server logs no "Exception in ASGI application" for an
ordinary disconnect.
"""

import logging
from typing import TYPE_CHECKING

import pytest
import websockets
from opal_common.utils import get_authorization_header
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)

if TYPE_CHECKING:
    from opal_server.pubsub import PubSub
    from websockets.asyncio.client import ClientConnection

ASGI_ERROR = "Exception in ASGI application"


async def _connect(host: str) -> ClientConnection:
    header = get_authorization_header(_token(peer_type="client"))
    return await websockets.connect(f"ws://{host}/ws", additional_headers=[header])


def _endpoint_count(pubsub: PubSub) -> int:
    return len(pubsub.endpoint.endpoint.manager.active_connections)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["dropped", "closed"])
async def test_a_peer_that_goes_away_leaves_no_asgi_error(
    how: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        peer = await _connect(host)
        await _wait_for(lambda: _endpoint_count(pubsub) == 1)
        if how == "dropped":
            peer.transport.abort()
        else:
            await peer.close()
        await _wait_for(lambda: _endpoint_count(pubsub) == 0)
        # Leaving the block stops the server, which first waits for the /ws
        # request to end, and so for any error it logs.
    assert not [r for r in caplog.records if ASGI_ERROR in r.getMessage()]
