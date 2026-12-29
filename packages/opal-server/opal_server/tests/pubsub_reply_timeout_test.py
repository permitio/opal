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
acknowledged, gets its connection closed with code 1013 by the pub/sub
library, which logs it; a client connects again and fetches its policy and
data. 0 disables either limit; the count limit is 0 by default. A negative
value of any of the ``OPAL_PUBSUB_CLIENT_*`` limits stops the start with a
message that names the setting.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from typing import Any, cast

import httpx
import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.schemas.data import DataSourceEntry, DataUpdate, ServerDataSourceConfig
from opal_common.tests.loop_clock import LoopClock, loop_turns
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

# A limit that runs out only once a test moves the loop's clock past it. The
# token of a test's peer lives 300 seconds, which such a move must not pass.
REPLY_TIMEOUT = 100.0
# A limit no test reaches: what the test sees then is not due to the limit.
NEVER = 200.0
# Longer than any wait a test expects to end, and well short of the limits
# above: a step still waiting by then is stuck.
STUCK_AFTER = 30


def _signer() -> JWTSigner:
    return JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )


def _pubsub(reply_timeout: float | None = NEVER, max_pending: int = 0) -> PubSub:
    return PubSub(
        signer=_signer(),
        client_reply_timeout=reply_timeout,
        client_max_pending=max_pending,
    )


class _NeverAcknowledges(RpcMethodsBase):
    async def notify(self, subscription: object = None, data: object = None) -> None:
        del subscription, data  # the server passes them by keyword; never acknowledged
        await asyncio.Event().wait()


class _Acknowledges(RpcMethodsBase):
    async def notify(self, subscription: object = None, data: object = None) -> None:
        del subscription, data  # the server passes them by keyword; acknowledged at once


class _AcknowledgesOnceReleased(RpcMethodsBase):
    """A peer that acknowledges nothing until ``release`` is set, then everything.

    The RPC library reads a peer's messages one at a time, so while the
    first waits the rest stay unread, as with an opal-client 0.9 that
    takes a burst of updates slower than they come. The channel shares
    ``release`` and ``received`` with this object: it holds a shallow copy.
    ``received`` keeps each message's ``n``.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.received: list[int] = []

    async def notify(self, subscription: object = None, data: object = None) -> None:
        del subscription  # the server passes it by keyword; only the data is kept
        await self.release.wait()
        self.received.append(cast(dict[str, int], data)["n"])


@contextlib.asynccontextmanager
async def _scoped_peer(
    host: str, methods: RpcMethodsBase, topics: tuple[str, ...] = (A_DATA,)
) -> AsyncGenerator[WebSocketRpcClient]:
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


async def _publish(pubsub: PubSub, topic: str) -> None:
    await pubsub.endpoint.publish([topic], {"topic": topic})


def _subscribers(pubsub: PubSub, topic: str) -> int:
    """How many connected clients the server holds a subscription to ``topic`` for."""
    clients = pubsub.client_tracker.clients().values()
    return sum(1 for client in clients if topic in client.subscribed_topics)


# --- nothing waits for a peer that does not acknowledge -------------------------------
#
# The silent peer's delivery ends only at its reply timeout, NEVER: what waited
# for it would be stuck.


@pytest.mark.asyncio
async def test_a_publish_does_not_wait_for_a_peer_that_does_not_acknowledge() -> None:
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, _NeverAcknowledges()):
        await asyncio.wait_for(_publish(pubsub, A_DATA), STUCK_AFTER)


@pytest.mark.asyncio
async def test_the_other_subscribers_of_the_topic_get_the_message() -> None:
    """The silent peer subscribed first, so the library would call it first."""
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, _NeverAcknowledges()):
        token = _token(allowed_scopes=["tenant-a"])
        async with _peer(host, token, [A_DATA]) as other:
            await asyncio.wait_for(_publish(pubsub, A_DATA), STUCK_AFTER)
            assert await other.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
async def test_a_scope_sync_publish_does_not_wait_for_a_silent_subscriber() -> None:
    """A scope sync's publish does not wait for a silent subscriber.

    A scope sync publishes its policy notification with ``async with
    ScopedServerSideTopicPublisher``, which waits for the publish.
    """
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, _NeverAcknowledges()):

        async def notify_scope() -> None:
            async with ScopedServerSideTopicPublisher(pubsub.endpoint, "tenant-a") as publisher:
                await publisher.publish(["data:policy_data"], {"n": 1})

        await asyncio.wait_for(notify_scope(), STUCK_AFTER)


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_on")
async def test_a_peers_own_publishes_do_not_wait_for_its_silent_connection() -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _scoped_peer(host, _NeverAcknowledges()),
        _scoped_peer(host, _Acknowledges(), topics=()) as publisher,
    ):

        async def publish_all() -> None:
            answers = await asyncio.gather(
                *(
                    publisher.other.publish(topics=[A_DATA], data={"n": n}, sync=True)
                    for n in range(20)
                )
            )
            assert {answer.result for answer in answers} == {True}

        await asyncio.wait_for(publish_all(), STUCK_AFTER)


# --- the limits that close such a peer ------------------------------------------------


@pytest.mark.asyncio
async def test_a_peer_that_acknowledges_stays_connected_and_gets_its_messages() -> None:
    """Only its acknowledgements keep a peer under the pending limit.

    More messages than the pending limit, each published once the peer has
    the one before: only its acknowledgements keep it under the limit.

    Published at once, as many stay unacknowledged as fit in a round
    trip, and that can be 5.
    """
    pubsub = _pubsub(NEVER, max_pending=5)
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(allowed_scopes=["tenant-a"]), [A_DATA]) as peer,
    ):
        for _ in range(20):
            await _publish(pubsub, A_DATA)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]
        assert peer.connections == 1
        assert A_DATA in _subscribed(pubsub)


@pytest.mark.asyncio
async def test_with_no_limits_a_silent_peer_stays_connected() -> None:
    """The peer keeps its subscription after ``REPLY_TIMEOUT`` with ten deliveries waiting.

    ``REPLY_TIMEOUT`` is longer than the default limit.
    """
    clock = LoopClock()
    pubsub = _pubsub(0, max_pending=0)
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, _NeverAcknowledges()):
        for _ in range(10):
            await _publish(pubsub, A_DATA)
        await loop_turns()
        clock.advance(REPLY_TIMEOUT)
        await loop_turns()
        await _publish(pubsub, A_DATA)
        await loop_turns()
        assert A_DATA in _subscribed(pubsub)


def test_the_limits_come_from_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_REPLY_TIMEOUT", 7.5)
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_PENDING", 12)
    pubsub = PubSub(signer=_signer())
    assert (pubsub.client_reply_timeout, pubsub.client_max_pending) == (7.5, 12)
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_REPLY_TIMEOUT", 0)
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_PENDING", 0)
    pubsub = PubSub(signer=_signer())
    assert (pubsub.client_reply_timeout, pubsub.client_max_pending) == (None, None)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("PUBSUB_CLIENT_REPLY_TIMEOUT", -1.0),
        ("PUBSUB_CLIENT_MAX_PENDING", -1),
        ("PUBSUB_CLIENT_MAX_PENDING_BYTES", -1),
        ("PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE", -1),
        ("PUBSUB_CLIENT_MAX_TOPICS", -1),
        ("PUBSUB_CLIENT_MAX_TOPIC_LENGTH", -1),
    ],
)
def test_a_negative_limit_stops_the_start_naming_its_setting(
    monkeypatch: pytest.MonkeyPatch, setting: str, value: float
) -> None:
    """The pub/sub library's own message names no setting, or nothing refuses the value at start.

    A negative limit on the topics of one call would refuse every call of every peer.
    """
    monkeypatch.setattr(opal_server_config, setting, value)

    with pytest.raises(
        ValueError, match=rf"^OPAL_{setting} must be 0 \(no limit\) or more, got -1"
    ):
        PubSub(signer=_signer())


def test_the_default_limits() -> None:
    assert opal_server_config.PUBSUB_CLIENT_REPLY_TIMEOUT == 60
    assert opal_server_config.PUBSUB_CLIENT_MAX_PENDING == 0


@pytest.mark.asyncio
async def test_by_default_a_peer_that_acknowledges_a_burst_late_stays_and_gets_it_all() -> None:
    """1,500 messages left unacknowledged do not close a peer under the default limits.

    A burst of data updates on one scope comes faster than opal-client 0.9
    acknowledges it; once the burst is sent, the peer acknowledges every
    message, well within the reply timeout.
    """
    burst = 1500
    pubsub = PubSub(signer=_signer())
    peer = _AcknowledgesOnceReleased()
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, peer):
        for n in range(burst):
            await pubsub.endpoint.publish([A_DATA], {"n": n})
        assert peer.received == []
        peer.release.set()
        await _wait_for(lambda: len(peer.received) == burst, STUCK_AFTER)
        assert sorted(peer.received) == list(range(burst))
        assert A_DATA in _subscribed(pubsub)


# --- end to end: POST /data/config with the shared publisher and the keepalive ------


def _update(topic: str, n: int) -> dict[str, Any]:
    entry = DataSourceEntry(url=f"https://example.invalid/data/{n}", topics=[topic], dst_path="/x")
    return DataUpdate(entries=[entry], reason=f"update {n}").model_dump(mode="json")


@contextlib.asynccontextmanager
async def _server(pubsub: PubSub) -> AsyncGenerator[tuple[str, asyncio.Queue[object]]]:
    """``/ws`` and ``POST /data/config`` on one worker, with one shared publisher behind both.

    That is as server.py wires them, and with the keepalive on the publisher.

    Yields its address, and a queue that gets an item at each keepalive.
    """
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
        publisher,
        0.1,
        opal_server_config.BROADCAST_KEEPALIVE_TOPIC,
    )
    keepalives: asyncio.Queue[object] = asyncio.Queue()

    async def note_keepalive(_subscription: Subscription, data: object) -> None:
        keepalives.put_nowait(data)

    await pubsub.endpoint.subscribe([opal_server_config.BROADCAST_KEEPALIVE_TOPIC], note_keepalive)
    async with _serving(app) as host:
        keepalive.start()
        try:
            yield host, keepalives
        finally:
            await keepalive.stop()


async def _post(host: str, body: dict[str, Any]) -> int:
    headers = dict([get_authorization_header(_token(peer_type="datasource"))])
    async with httpx.AsyncClient(base_url=f"http://{host}") as http:
        response = await http.post(opal_server_config.DATA_CONFIG_ROUTE, json=body, headers=headers)
    return response.status_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "subscribers"),
    [((0, 0), 2), ((NEVER, 0), 2), ((REPLY_TIMEOUT, 5), 1)],
    ids=["none", "long", "short"],
)
async def test_a_silent_subscriber_does_not_hold_up_data_updates(
    limits: tuple[float, int], subscribers: int
) -> None:
    """Neither the other scopes' updates nor its own scope's other PDP.

    The second update comes after ``REPLY_TIMEOUT``, which closes the silent peer under the short
    limit only, and after two more keepalives.
    """
    clock = LoopClock()
    pubsub = _pubsub(*limits)
    async with (
        _server(pubsub) as (host, keepalives),
        _peer(host, _token(peer_type="datasource"), [B_DATA]) as b_listener,
        _scoped_peer(host, _NeverAcknowledges()),
    ):
        token = _token(allowed_scopes=["tenant-a"])
        async with _peer(host, token, [A_DATA]) as a_peer:
            assert await _post(host, _update(A_DATA, 1)) == 200
            assert await a_peer.topics_up_to(A_DATA) == [A_DATA]
            await loop_turns()
            clock.advance(REPLY_TIMEOUT)
            await _wait_for(lambda: _subscribers(pubsub, A_DATA) == subscribers, STUCK_AFTER)
            while not keepalives.empty():
                keepalives.get_nowait()
            for _ in range(2):
                await asyncio.wait_for(keepalives.get(), STUCK_AFTER)
            assert _subscribers(pubsub, A_DATA) == subscribers
            assert await _post(host, _update(B_DATA, 2)) == 200
            assert await b_listener.topics_up_to(B_DATA) == [B_DATA]
