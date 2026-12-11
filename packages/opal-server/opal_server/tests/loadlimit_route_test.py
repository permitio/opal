"""``OPAL_CLIENT_LOAD_LIMIT_NOTATION`` limits ``GET /loadlimit``, not ``/ws``.

opal-client with ``OPAL_WAIT_ON_SERVER_LOAD`` asks ``GET /loadlimit`` until it
answers 200 before it connects; the setting rate-limits that route, across
all callers of a server worker, so only clients that wait on it are spread
out. ``/ws`` itself is not limited.
"""

import pytest
import websockets
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.utils import get_authorization_header
from opal_server.loadlimiting import init_loadlimit_router
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _pubsub,
    _serving,
    _token,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)


def _loadlimit_client(notation) -> TestClient:
    app = FastAPI()
    app.include_router(init_loadlimit_router(notation))
    return TestClient(app)


def test_the_loadlimit_route_is_rate_limited_across_callers():
    first = _loadlimit_client("2 per minute")
    assert [first.get("/loadlimit").status_code for _ in range(3)] == [200, 200, 429]


def test_without_a_notation_the_loadlimit_route_always_answers():
    client = _loadlimit_client(None)
    assert {client.get("/loadlimit").status_code for _ in range(10)} == {200}


@pytest.mark.asyncio
async def test_ws_itself_is_not_limited():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        for _ in range(5):
            peer = await websockets.connect(
                f"ws://{host}/ws",
                additional_headers=[
                    get_authorization_header(_token(peer_type="client"))
                ],
            )
            await peer.close()
