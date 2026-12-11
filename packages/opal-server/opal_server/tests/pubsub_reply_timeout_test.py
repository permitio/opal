"""Deliveries to ``/ws`` peers, and peers that do not acknowledge them.

The server delivers a published message to every subscriber of its topics,
and a ``/ws`` peer acknowledges each one; opal-client does so at once. A
delivery to a peer runs apart from the publish and from the deliveries to
other subscribers, so a peer that does not acknowledge holds up nothing:
not the other subscribers of the same topic, not the publish (a scope sync
waits for its publishes), not other publishes on the worker's shared
publisher (``POST /data/config`` and the broadcaster keepalive share one).

A peer that does not acknowledge within ``OPAL_PUBSUB_CLIENT_REPLY_TIMEOUT``
seconds, or that has ``OPAL_PUBSUB_CLIENT_MAX_PENDING`` messages it has not
acknowledged, gets a WARNING and its connection closed; a client connects
again and fetches its policy and data. 0 disables either limit.
"""

import asyncio
import contextlib
import time
from typing import AsyncIterator, Optional

import httpx
import pytest
from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.schemas.data import DataSourceEntry, DataUpdate, ServerDataSourceConfig
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.topics.publisher import (
    PeriodicPublisher,
    ScopedServerSideTopicPublisher,
    ServerSideTopicPublisher,
)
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

# A short limit, for the tests where a peer times out.
REPLY_TIMEOUT = 0.5
# A limit no test reaches: what the test sees then is not due to the limit.
NEVER = 60.0
# Longer than any wait a test expects to end: a step still waiting by then is stuck.
STUCK_AFTER = 5
# How soon a delivery that does not wait for a silent peer arrives.
PROMPTLY = 1


def _signer() -> JWTSigner:
    return JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )


def _pubsub(reply_timeout: Optional[float] = NEVER, max_pending: int = 0) -> PubSub:
    return PubSub(
        signer=_signer(),
        client_reply_timeout=reply_timeout,
        client_max_pending=max_pending,
    )


class _NeverAcknowledges(RpcMethodsBase):
    async def notify(self, subscription=None, data=None):
        await asyncio.Event().wait()


class _Acknowledges(RpcMethodsBase):
    async def notify(self, subscription=None, data=None):
        return None


@contextlib.asynccontextmanager
async def _scoped_peer(
    host: str, methods: RpcMethodsBase, topics=(A_DATA,)
) -> AsyncIterator[WebSocketRpcClient]:
    """A WebSocketRpcClient on ``/ws`` with tenant-a's scoped client token.

    A peer that never acknowledges is stuck in its notify handler and
    does not read the server's close: the tests read the server's side,
    where a closed connection's subscriptions are gone.
    """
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
        yield client


async def _publish(pubsub: PubSub, topic: str):
    await pubsub.endpoint.publish([topic], {"topic": topic})


async def _timed(awaitable) -> float:
    start = time.monotonic()
    await asyncio.wait_for(awaitable, STUCK_AFTER)
    return time.monotonic() - start


# --- nothing waits for a peer that does not acknowledge -------------------------------


@pytest.mark.asyncio
async def test_a_publish_does_not_wait_for_a_peer_that_does_not_acknowledge():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):
            assert await _timed(_publish(pubsub, A_DATA)) < PROMPTLY


@pytest.mark.asyncio
async def test_the_other_subscribers_of_the_topic_get_the_message_promptly():
    """The silent peer subscribed first, so the library would call it first."""
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):
            token = _token(allowed_scopes=["tenant-a"])
            async with _peer(host, token, [A_DATA]) as other:
                await _publish(pubsub, A_DATA)
                start = time.monotonic()
                assert await other.topics_up_to(A_DATA) == [A_DATA]
                assert time.monotonic() - start < PROMPTLY


@pytest.mark.asyncio
async def test_a_scope_sync_publish_does_not_wait_for_a_silent_subscriber():
    """A scope sync publishes its policy notification with ``async with
    ScopedServerSideTopicPublisher``, which waits for the publish."""
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):

            async def notify_scope():
                async with ScopedServerSideTopicPublisher(
                    pubsub.endpoint, "tenant-a"
                ) as publisher:
                    await publisher.publish(["data:policy_data"], {"n": 1})

            assert await _timed(notify_scope()) < PROMPTLY


@pytest.mark.asyncio
async def test_a_peers_own_publishes_do_not_wait_for_its_silent_connection():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):
            async with _scoped_peer(host, _Acknowledges(), topics=()) as publisher:

                async def publish_all():
                    answers = await asyncio.gather(
                        *(
                            publisher.other.publish(
                                topics=[A_DATA], data={"n": n}, sync=True
                            )
                            for n in range(20)
                        )
                    )
                    assert {answer.result for answer in answers} == {True}

                assert await _timed(publish_all()) < PROMPTLY


# --- the limits that close such a peer ------------------------------------------------


@pytest.mark.asyncio
async def test_a_peer_that_does_not_acknowledge_is_disconnected_after_the_limit():
    pubsub = _pubsub(REPLY_TIMEOUT)
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _scoped_peer(host, _NeverAcknowledges()):
                await _publish(pubsub, A_DATA)
                await _wait_for(lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER)
    (line,) = [line for line in logs.text if "did not acknowledge" in line]
    assert "WARNING" in line
    assert A_DATA in line


@pytest.mark.asyncio
async def test_a_peer_with_too_many_unacknowledged_messages_is_disconnected():
    pubsub = _pubsub(NEVER, max_pending=5)
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _scoped_peer(host, _NeverAcknowledges()):
                for _ in range(6):
                    await _publish(pubsub, A_DATA)
                await _wait_for(lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER)
    (line,) = [line for line in logs.text if "not acknowledged" in line]
    assert "WARNING" in line
    assert "5 messages" in line


@pytest.mark.asyncio
async def test_a_peer_that_acknowledges_stays_connected_and_gets_its_messages():
    """More messages than the pending limit, each published once the peer has
    the one before: only its acknowledgements keep it under the limit.

    Published at once, as many stay unacknowledged as fit in a round
    trip, and that can be 5.
    """
    pubsub = _pubsub(REPLY_TIMEOUT, max_pending=5)
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(allowed_scopes=["tenant-a"]), [A_DATA]) as peer:
            for _ in range(20):
                await _publish(pubsub, A_DATA)
                assert await peer.topics_up_to(A_DATA) == [A_DATA]
            # Each delivery acknowledged: no reply timeout is left to run out.
            await _wait_for(lambda: not pubsub.notifier._pending, STUCK_AFTER)
            assert peer.connections == 1


@pytest.mark.asyncio
async def test_with_no_limits_a_silent_peer_stays_connected():
    pubsub = _pubsub(0, max_pending=0)
    async with _serving(_app(pubsub)) as host:
        async with _scoped_peer(host, _NeverAcknowledges()):
            for _ in range(10):
                await _publish(pubsub, A_DATA)
            await asyncio.sleep(REPLY_TIMEOUT * 3)
            assert A_DATA in _subscribed(pubsub)


def test_the_limits_come_from_the_config(monkeypatch):
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_REPLY_TIMEOUT", 7.5)
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_PENDING", 12)
    pubsub = PubSub(signer=_signer())
    assert (pubsub.client_reply_timeout, pubsub.client_max_pending) == (7.5, 12)
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_REPLY_TIMEOUT", 0)
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_PENDING", 0)
    pubsub = PubSub(signer=_signer())
    assert (pubsub.client_reply_timeout, pubsub.client_max_pending) == (None, None)


def test_the_default_limits():
    assert opal_server_config.PUBSUB_CLIENT_REPLY_TIMEOUT == 60
    assert opal_server_config.PUBSUB_CLIENT_MAX_PENDING == 1000


# --- end to end: POST /data/config with the shared publisher and the keepalive ------


def _update(topic: str, n: int) -> dict:
    entry = DataSourceEntry(
        url=f"https://example.invalid/data/{n}", topics=[topic], dst_path="/x"
    )
    return DataUpdate(entries=[entry], reason=f"update {n}").model_dump(mode="json")


@contextlib.asynccontextmanager
async def _server(pubsub: PubSub):
    """``/ws`` and ``POST /data/config`` on one worker, with one shared
    publisher behind both, as server.py wires them, and the keepalive on it."""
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
@pytest.mark.parametrize(
    "limits", [(0, 0), (NEVER, 0), (REPLY_TIMEOUT, 5)], ids=["none", "long", "short"]
)
async def test_a_silent_subscriber_does_not_hold_up_data_updates(limits):
    """Neither the other scopes' updates nor its own scope's other PDP."""
    async with _server(_pubsub(*limits)) as host:
        async with _peer(host, _token(peer_type="datasource"), [B_DATA]) as b_listener:
            async with _scoped_peer(host, _NeverAcknowledges()):
                token = _token(allowed_scopes=["tenant-a"])
                async with _peer(host, token, [A_DATA]) as a_peer:
                    assert await _post(host, _update(A_DATA, 1)) == 200
                    assert await asyncio.wait_for(
                        a_peer.topics_up_to(A_DATA), PROMPTLY
                    ) == [A_DATA]
                    await asyncio.sleep(0.5)  # the keepalive runs meanwhile
                    assert (
                        await asyncio.wait_for(
                            _post(host, _update(B_DATA, 2)), STUCK_AFTER
                        )
                        == 200
                    )
                    assert await asyncio.wait_for(
                        b_listener.topics_up_to(B_DATA), PROMPTLY
                    ) == [B_DATA]
