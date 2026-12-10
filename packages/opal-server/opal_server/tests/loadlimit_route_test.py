"""``OPAL_CLIENT_LOAD_LIMIT_NOTATION`` limits ``GET /loadlimit``, not ``/ws``.

opal-client with ``OPAL_WAIT_ON_SERVER_LOAD`` asks ``GET /loadlimit`` until it
answers 200 before it connects; the setting rate-limits that route, across
all callers of a server worker, so only clients that wait on it are spread
out. ``/ws`` itself is not limited.

With authentication on, the route needs a valid token, and a request without
one answers 401 before the limiter counts it: only token holders can use up
the limit. Each case runs on the router alone and on the server's own app.
"""

from typing import Callable, Optional

import pytest
import websockets
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.utils import get_authorization_header
from opal_server.loadlimiting import init_loadlimit_router
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _pubsub,
    _serving,
    _token,
)
from opal_server.tests.token_route_master_token_test import _signer

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:The `copy` method is deprecated:DeprecationWarning"
    ),
    # server.py registers its startup and shutdown callbacks with on_event,
    # which FastAPI deprecates; building a server here is not what is tested.
    pytest.mark.filterwarnings(r"ignore:\s*on_event is deprecated:DeprecationWarning"),
]

LIMIT = "2 per minute"

Build = Callable[[Optional[str], bool], TestClient]


def _router_client(notation: Optional[str], with_keys: bool) -> TestClient:
    app = FastAPI()
    authenticator = JWTAuthenticator(_signer(with_keys))
    app.include_router(init_loadlimit_router(notation, authenticator))
    return TestClient(app)


def _server_client(notation: Optional[str], with_keys: bool) -> TestClient:
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys),
        loadlimit_notation=notation,
    )
    return TestClient(server.app)


@pytest.fixture(params=[_router_client, _server_client], ids=["router", "server"])
def build(request) -> Build:
    return request.param


def _with_a_client_token() -> dict:
    """A fresh client token each call, so each request is its own caller."""
    return {"Authorization": f"Bearer {_token(peer_type='client')}"}


def test_without_a_token_the_route_answers_401_before_the_limit_counts_it(build):
    client = build(LIMIT, True)

    without_a_token = [client.get("/loadlimit").status_code for _ in range(10)]
    with_a_bad_token = client.get(
        "/loadlimit", headers={"Authorization": "Bearer not-a-token"}
    ).status_code

    assert without_a_token == [401] * 10
    assert with_a_bad_token == 401
    assert client.get("/loadlimit", headers=_with_a_client_token()).status_code == 200


def test_with_a_token_the_route_is_rate_limited_across_callers(build):
    client = build(LIMIT, True)
    statuses = [
        client.get("/loadlimit", headers=_with_a_client_token()).status_code
        for _ in range(3)
    ]
    assert statuses == [200, 200, 429]


def test_with_authentication_off_the_route_is_rate_limited_without_a_token(build):
    client = build(LIMIT, False)
    assert [client.get("/loadlimit").status_code for _ in range(3)] == [200, 200, 429]


def test_without_a_limit_or_authentication_the_route_always_answers(build):
    client = build(None, False)
    assert {client.get("/loadlimit").status_code for _ in range(10)} == {200}


def test_without_a_limit_and_with_authentication_on_the_route_needs_a_token(build):
    client = build(None, True)
    assert client.get("/loadlimit").status_code == 401
    assert {
        client.get("/loadlimit", headers=_with_a_client_token()).status_code
        for _ in range(10)
    } == {200}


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
