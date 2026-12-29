"""The server speaks the wire of the pub/sub clients that PDPs still run.

opal-client 0.8.0 runs fastapi_websocket_pubsub 0.3.7 and fastapi_websocket_rpc 0.1.28 on
pydantic v1; opal-client 0.8.1 to 0.9.x run pubsub 1.0 and rpc 0.1.28 or 0.1.29 on pydantic v1,
and opal-client 0.10.0 the same on pydantic v2. Each frame here is one that such a client sends, as
pydantic v1 writes it (``"response": null`` included). Those clients read a reply's ``result``,
``result_type`` and ``call_id``, a ``notify`` call's ``subscription["topic"]`` and ``data``, and
ignore the keys their models do not have. Their keepalive is a ``_ping_`` call that must answer
``"pong"``. They connect again after any close, whatever its code.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

import pytest
import websockets
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.tests.scoped_topic_subscriptions_test import (
    TIMEOUT,
    _app,
    _pubsub,
    _serving,
    _token,
)
from websockets.asyncio.client import ClientConnection

TOPIC = "policy_data"
# What a reply of these servers holds, and so what the clients' RpcResponse requires.
REPLY_KEYS = {"result", "result_type", "call_id"}
# A request of these servers; the clients' RpcRequest ignores typed_results.
REQUEST_KEYS = {"method", "arguments", "call_id", "typed_results"}


def _request(method: str, call_id: str, **arguments: object) -> str:
    return json.dumps(
        {
            "request": {"method": method, "arguments": arguments, "call_id": call_id},
            "response": None,
        }
    )


def _reply(call_id: str) -> str:
    """The reply of such a client to a ``notify``: its method returns None, sent as text."""
    return json.dumps(
        {
            "request": None,
            "response": {"result": "None", "result_type": "str", "call_id": call_id},
        }
    )


async def _receive(peer: ClientConnection) -> dict[str, object]:
    message = json.loads(await asyncio.wait_for(peer.recv(), TIMEOUT))
    assert isinstance(message, dict)
    return cast("dict[str, object]", message)


async def _answer_to(
    peer: ClientConnection, method: str, call_id: str, **arguments: object
) -> tuple[object, object]:
    """Make a call as such a client does; the reply's result and result type."""
    await peer.send(_request(method, call_id, **arguments))
    message = await _receive(peer)
    response = message["response"]
    assert isinstance(response, dict)
    assert set(response) == REPLY_KEYS
    assert response["call_id"] == call_id
    return response["result"], response["result_type"]


@asynccontextmanager
async def _old_client(host: str, **claims: object) -> AsyncGenerator[ClientConnection]:
    async with websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(_token(**claims))]
    ) as peer:
        yield peer


@asynccontextmanager
async def _served(pubsub: PubSub, **claims: object) -> AsyncGenerator[ClientConnection]:
    """One such client of a server of its own."""
    async with _serving(_app(pubsub)) as host, _old_client(host, **claims) as peer:
        yield peer


async def _notified(peer: ClientConnection) -> tuple[str, dict[str, object]]:
    """The call ID and arguments of the next ``notify`` the server sends the peer."""
    request = (await _receive(peer))["request"]
    assert isinstance(request, dict)
    assert set(request) <= REQUEST_KEYS
    assert request["method"] == "notify"
    arguments = request["arguments"]
    call_id = request["call_id"]
    assert isinstance(arguments, dict)
    assert isinstance(call_id, str)
    return call_id, cast("dict[str, object]", arguments)


@pytest.mark.asyncio
async def test_the_handshake_ping_and_the_keepalive_answer_pong() -> None:
    async with _served(_pubsub(), peer_type="client") as peer:
        for call_id in ("1", "2"):
            assert await _answer_to(peer, "_ping_", call_id) == ("pong", "str")


@pytest.mark.asyncio
async def test_a_subscribe_is_answered_true() -> None:
    async with _served(_pubsub(), peer_type="client") as peer:
        assert await _answer_to(peer, "subscribe", "1", topics=[TOPIC]) == (True, "bool")


@pytest.mark.asyncio
async def test_a_notify_has_the_old_shape_and_the_old_reply_acknowledges_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With one message allowed pending, the next arrives only if the last was acknowledged.

    Unacknowledged, the server would close the connection with 1013 instead. The server reads
    the reply before the ping after it, so the pong comes once the reply is read.
    """
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_PENDING", 1)
    pubsub = _pubsub()
    async with _served(pubsub, peer_type="client") as peer:
        await _answer_to(peer, "subscribe", "1", topics=[TOPIC])

        for number in range(3):
            update = {"entries": [number]}
            await pubsub.endpoint.publish([TOPIC], update)
            call_id, arguments = await _notified(peer)
            assert set(arguments) == {"subscription", "data"}
            subscription = arguments["subscription"]
            assert isinstance(subscription, dict)
            assert set(subscription) == {"id", "subscriber_id", "topic", "notifier_id"}
            assert subscription["topic"] == TOPIC
            assert arguments["data"] == update
            await peer.send(_reply(call_id))
            assert await _answer_to(peer, "_ping_", f"ping-{number}") == ("pong", "str")


@pytest.mark.asyncio
async def test_a_datasource_publish_with_the_old_keywords_reaches_an_old_subscriber() -> None:
    async with (
        _serving(_app(_pubsub())) as host,
        _old_client(host, peer_type="client") as subscriber,
        _old_client(host, peer_type="datasource") as datasource,
    ):
        await _answer_to(subscriber, "subscribe", "1", topics=[TOPIC])
        update = {"entries": []}
        published = await _answer_to(
            datasource, "publish", "1", topics=[TOPIC], data=update, sync=True, notifier_id=None
        )
        assert published == (True, "bool")
        _, arguments = await _notified(subscriber)
        assert arguments["data"] == update
