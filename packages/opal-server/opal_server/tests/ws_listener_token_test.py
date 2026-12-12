"""A ``listener`` token may not connect to ``/ws``.

A ``listener`` token is for calling an opal-client's own API (its update
triggers, ``/callbacks``, ``/policy-store/config``); an opal-client connects
to opal-server's ``/ws`` with a ``client`` token, and a data source with a
``datasource`` token. With authentication on, the server refuses a
``listener`` token at the handshake, before the accept, which uvicorn answers
with 403, with scopes (``OPAL_SCOPES``) or without.
"""

import pytest
import websockets
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    BOTH_MODES,
    _app,
    _pubsub,
    _pubsub_without_auth,
    _serving,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)


async def _connect(host: str, token: str):
    return await websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
    )


def _connections(pubsub) -> int:
    return len(pubsub.endpoint.endpoint.manager.active_connections)


@pytest.mark.asyncio
@BOTH_MODES
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "listener"}, {"peer_type": "listener", "allowed_scopes": ["a"]}],
    ids=["listener", "scoped listener"],
)
async def test_a_listener_token_is_refused_at_the_handshake(
    monkeypatch, scopes, claims
):
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
                await _connect(host, _token(**claims))
    assert refused.value.response.status_code == 403
    assert _connections(pubsub) == 0
    [line] = starting_with(logs.emitted, "Refused a /ws connection")
    assert line["level"].name == "WARNING"
    assert "listener" in line["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client"},
        {"peer_type": "client", "allowed_scopes": ["a"]},
        {"peer_type": "datasource"},
        {},
    ],
    ids=["client", "scoped client", "datasource", "no peer_type"],
)
async def test_other_tokens_still_connect(claims):
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        peer = await _connect(host, _token(**claims))
        try:
            await _wait_for(lambda: _connections(pubsub) == 1)
        finally:
            await peer.close()


@pytest.mark.asyncio
async def test_with_authentication_off_any_peer_connects():
    pubsub = _pubsub_without_auth()
    async with _serving(_app(pubsub)) as host:
        peer = await _connect(host, _token(peer_type="listener"))
        try:
            await _wait_for(lambda: _connections(pubsub) == 1)
        finally:
            await peer.close()
