"""How long the server waits for a ``/ws`` peer to acknowledge a message.

The server notifies each subscriber of a topic in turn and waits for its
acknowledgement. opal-client acknowledges at once, and has the message by then.
A peer that does not acknowledge within ``OPAL_PUBSUB_CLIENT_REPLY_TIMEOUT``
seconds gets a WARNING naming the topic and its connection closed: a client
connects again and fetches its policy and data. 0 waits without a limit.

Every worker shares one publisher between ``POST /data/config`` and the
broadcaster keepalive, so the end-to-end test also covers the case where such
a peer is subscribed to its own scope's data topic while the keepalive runs:
other scopes' data updates must still be answered and delivered.
"""

import asyncio
import contextlib
from typing import AsyncIterator, Optional

import httpx
import pytest
from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.schemas.data import DataSourceEntry, DataUpdate, ServerDataSourceConfig
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.topics.publisher import PeriodicPublisher, ServerSideTopicPublisher
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.pubsub import PubSub
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    AUDIENCE,
    B_DATA,
    ISSUER,
    PRIVATE_KEY,
    _app,
    _peer,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

# A short limit, so that the tests do not wait long for a peer to time out.
REPLY_TIMEOUT = 0.5
# Longer than any wait a test expects to end: a step still waiting by then is stuck.
STUCK_AFTER = 5


def _signer() -> JWTSigner:
    return JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )


def _pubsub(reply_timeout: Optional[float]) -> PubSub:
    return PubSub(signer=_signer(), client_reply_timeout=reply_timeout)


class _NeverAcknowledges(RpcMethodsBase):
    async def notify(self, subscription=None, data=None):
        await asyncio.Event().wait()


class _Acknowledges(RpcMethodsBase):
    async def notify(self, subscription=None, data=None):
        return None


class _Peer:
    """A WebSocketRpcClient on ``/ws`` with tenant-a's scoped client token.

    A peer that never acknowledges is stuck in its notify handler, and
    does not read the server's close: the tests read the server's side,
    where the closed connection's subscriptions are gone.
    """

    def __init__(self, client: WebSocketRpcClient):
        self.client = client


@contextlib.asynccontextmanager
async def _scoped_peer(
    host: str, methods: RpcMethodsBase, topics=(A_DATA,)
) -> AsyncIterator[_Peer]:
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with WebSocketRpcClient(
        f"ws://{host}/ws",
        methods,
        retry_config=False,
        additional_headers=[get_authorization_header(token)],
    ) as client:
        if topics:
            answer = await client.other.subscribe(topics=list(topics))
            assert answer.result is True
        yield _Peer(client)


async def _publish(pubsub: PubSub, topic: str):
    await pubsub.endpoint.publish([topic], {"topic": topic})


# --- the limit on a peer's acknowledgement ----------------------------------------


@pytest.mark.asyncio
async def test_a_peer_that_does_not_acknowledge_is_disconnected_after_the_limit():
    pubsub = _pubsub(REPLY_TIMEOUT)
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _scoped_peer(host, _NeverAcknowledges()) as peer:
                await asyncio.wait_for(_publish(pubsub, A_DATA), STUCK_AFTER)
                await _wait_for(lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER)
    (line,) = [line for line in logs.text if "did not acknowledge" in line]
    assert "WARNING" in line
    assert A_DATA in line


@pytest.mark.asyncio
async def test_a_peer_that_acknowledges_stays_connected_and_gets_its_messages():
    pubsub = _pubsub(REPLY_TIMEOUT)
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(allowed_scopes=["tenant-a"]), [A_DATA]) as peer:
            for _ in range(3):
                await _publish(pubsub, A_DATA)
                await asyncio.sleep(REPLY_TIMEOUT)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]
            assert peer.connections == 1


@pytest.mark.asyncio
async def test_with_no_limit_the_server_waits_for_the_acknowledgement():
    pubsub = _pubsub(0)
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):
            delivery = asyncio.create_task(_publish(pubsub, A_DATA))
            await asyncio.sleep(REPLY_TIMEOUT * 3)
            assert not delivery.done()
            assert A_DATA in _subscribed(pubsub)
        await asyncio.wait_for(delivery, STUCK_AFTER)


@pytest.mark.asyncio
async def test_the_limit_comes_from_the_config(monkeypatch):
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_REPLY_TIMEOUT", 7.5)
    assert PubSub(signer=_signer()).client_reply_timeout == 7.5
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_REPLY_TIMEOUT", 0)
    assert PubSub(signer=_signer()).client_reply_timeout is None


@pytest.mark.asyncio
async def test_publishes_waiting_on_a_silent_subscriber_end_with_the_limit():
    """A peer's own publishes on its topic, while another of its connections
    is subscribed there and never acknowledges: each delivery ends once the
    silent connection is closed, so none of them stays pending."""
    pubsub = _pubsub(REPLY_TIMEOUT)
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):
            async with _scoped_peer(host, _Acknowledges(), topics=()) as publisher:
                answers = await asyncio.wait_for(
                    asyncio.gather(
                        *(
                            publisher.client.other.publish(
                                topics=[A_DATA], data={"n": n}, sync=True
                            )
                            for n in range(20)
                        )
                    ),
                    STUCK_AFTER,
                )
                assert {answer.result for answer in answers} == {True}
                assert A_DATA not in _subscribed(pubsub)
                again = await asyncio.wait_for(
                    publisher.client.other.publish(topics=[A_DATA], data={}),
                    STUCK_AFTER,
                )
                assert again.result is True


# --- end to end: POST /data/config with the shared publisher and the keepalive ------


def _update(topic: str, n: int) -> dict:
    entry = DataSourceEntry(
        url=f"https://example.invalid/data/{n}", topics=[topic], dst_path="/x"
    )
    return DataUpdate(entries=[entry], reason=f"update {n}").model_dump(mode="json")


@contextlib.asynccontextmanager
async def _server(reply_timeout: Optional[float]):
    """``/ws`` and ``POST /data/config`` on one worker, with one shared
    publisher behind both, as server.py wires them, and the keepalive on it."""
    pubsub = _pubsub(reply_timeout)
    publisher = ServerSideTopicPublisher(pubsub.endpoint)
    app = _app(pubsub)
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(publisher),
            ServerDataSourceConfig(
                config=None, external_source_url="https://example.invalid/config"
            ),
            JWTAuthenticator(_signer()),
        )
    )
    keepalive = PeriodicPublisher(
        publisher, 0.1, opal_server_config.BROADCAST_KEEPALIVE_TOPIC
    )
    async with _serving(app) as host:
        keepalive.start()
        try:
            yield host
        finally:
            await keepalive.stop()


async def _post(host: str, body: dict) -> int:
    headers = dict([get_authorization_header(_token(peer_type="datasource"))])
    async with httpx.AsyncClient(base_url=f"http://{host}") as http:
        response = await http.post(
            opal_server_config.DATA_CONFIG_ROUTE, json=body, headers=headers
        )
    return response.status_code


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_timeout", [0, REPLY_TIMEOUT], ids=["no limit", "limit"])
async def test_a_silent_subscriber_does_not_hold_up_other_scopes_data_updates(
    reply_timeout,
):
    async with _server(reply_timeout) as host:
        async with _peer(host, _token(peer_type="datasource"), [B_DATA]) as listener:
            async with _scoped_peer(host, _NeverAcknowledges()):
                assert (
                    await asyncio.wait_for(_post(host, _update(A_DATA, 1)), STUCK_AFTER)
                    == 200
                )
                await asyncio.sleep(0.5)  # the keepalive runs meanwhile
                assert (
                    await asyncio.wait_for(_post(host, _update(B_DATA, 2)), STUCK_AFTER)
                    == 200
                )
                assert await listener.topics_up_to(B_DATA) == [B_DATA]
