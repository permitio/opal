"""A ``listener`` token may not connect to ``/ws``.

A ``listener`` token is for calling an opal-client's own API (its update
triggers, ``/callbacks``, ``/policy-store/config``); an opal-client connects
to opal-server's ``/ws`` with a ``client`` token, and a data source with a
``datasource`` token. With authentication on, the server refuses a
``listener`` token at the handshake, before the accept, which uvicorn answers
with 403, with scopes (``OPAL_SCOPES``) or without.
"""

from typing import TYPE_CHECKING

import pytest
import websockets
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    BOTH_MODES,
    _app,
    _pubsub,
    _serving,
    _token,
)

if TYPE_CHECKING:
    from opal_common.authentication.types import JWTClaims
    from opal_server.pubsub import PubSub
    from websockets.asyncio.client import ClientConnection

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")


async def _connect(host: str, token: str) -> ClientConnection:
    return await websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
    )


def _connections(pubsub: PubSub) -> int:
    return len(pubsub.endpoint.endpoint.manager.active_connections)


@pytest.mark.asyncio
@BOTH_MODES
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "listener"}, {"peer_type": "listener", "allowed_scopes": ["a"]}],
    ids=["listener", "scoped listener"],
)
async def test_a_listener_token_is_refused_at_the_handshake(
    monkeypatch: pytest.MonkeyPatch, *, scopes: bool, claims: JWTClaims
) -> None:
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
