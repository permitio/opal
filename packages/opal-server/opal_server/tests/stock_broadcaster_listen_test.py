"""The stock broadcaster lets a worker's first client in once the backbone took its subscription.

With ``OPAL_BROADCAST_RECONNECT_ENABLED`` off, a worker reads the other
workers' broadcasts while it has a client. The listening channel's connect
can succeed on a connection that is dead: Postgres's pool hands out an idle
one without a round trip. The subscription on it then fails, or never
answers. The client must be asked to come back (1013) rather than be let in
with a reader that never reads, which would leave it without the other
workers' updates.
"""

import asyncio
from typing import override

import pytest
from broadcaster import Broadcast, Event
from broadcaster._backends.base import BroadcastBackend
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from opal_common.utils import get_authorization_header
from opal_server import pubsub_resilience
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.pubsub_resilience import StockBroadcaster
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _peer,
    _pubsub,
    _serving,
    _token,
)
from websockets.asyncio.client import connect

STUCK_AFTER = 30
BROADCASTER_DOWN = "the server cannot connect to its broadcaster; try again later"
TOPIC = "policy_data"


class _Backbone:
    """A backbone that takes a subscription, refuses it (``reset``) or never answers (``hang``)."""

    def __init__(self, subscribe: str) -> None:
        self.subscribe = subscribe
        self.listening: list[_Connection] = []
        self.disconnected = asyncio.Event()

    def channel(self, _url: str) -> Broadcast:
        return _Channel(self)

    def broadcast_from_another_worker(self, channel: str, data: object) -> None:
        note = BroadcastNotification(notifier_id="another-worker", topics=[TOPIC], data=data)
        for connection in self.listening:
            connection.inbox.put_nowait(Event(channel=channel, message=note.model_dump_json()))


class _Connection(BroadcastBackend):
    """A connection that connects without a round trip, as a pooled one does."""

    def __init__(self, backbone: _Backbone) -> None:
        self._backbone = backbone
        self.inbox: asyncio.Queue[Event] = asyncio.Queue()

    @override
    async def connect(self) -> None:
        pass

    @override
    async def disconnect(self) -> None:
        if self in self._backbone.listening:
            self._backbone.listening.remove(self)
        self._backbone.disconnected.set()

    @override
    async def subscribe(self, group: str) -> None:
        if self._backbone.subscribe == "reset":
            raise ConnectionResetError(104, "Connection reset by peer")
        if self._backbone.subscribe == "hang":
            await asyncio.Event().wait()
        self._backbone.listening.append(self)

    @override
    async def unsubscribe(self, group: str) -> None:
        pass

    @override
    async def publish(self, channel: str, message: str) -> None:
        pass

    @override
    async def next_published(self) -> Event:
        return await self.inbox.get()


class _Channel(Broadcast):
    """The library's channel, on a connection of the fake backbone."""

    def __init__(self, backbone: _Backbone) -> None:
        self._backend = _Connection(backbone)
        self._subscribers = {}


def _stock(monkeypatch: pytest.MonkeyPatch, backbone: _Backbone) -> tuple[PubSub, StockBroadcaster]:
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    pubsub = _pubsub(broadcaster_uri="memory://")
    broadcaster = pubsub.broadcaster
    assert isinstance(broadcaster, StockBroadcaster)
    broadcaster._broadcast_type = backbone.channel
    return pubsub, broadcaster


@pytest.mark.asyncio
@pytest.mark.parametrize("subscribe", ["reset", "hang"])
async def test_a_client_whose_listener_the_backbone_does_not_take_is_asked_to_come_back(
    monkeypatch: pytest.MonkeyPatch, subscribe: str
) -> None:
    monkeypatch.setattr(pubsub_resilience, "LISTEN_TIMEOUT_SECONDS", 0.2)
    backbone = _Backbone(subscribe)
    pubsub, broadcaster = _stock(monkeypatch, backbone)
    headers = [get_authorization_header(_token())]

    async with (
        _serving(_app(pubsub)) as host,
        connect(f"ws://{host}/ws", additional_headers=headers) as peer,
    ):
        await asyncio.wait_for(peer.wait_closed(), STUCK_AFTER)

    assert (peer.close_code, peer.close_reason) == (1013, BROADCASTER_DOWN)
    await asyncio.wait_for(backbone.disconnected.wait(), STUCK_AFTER)
    assert broadcaster.get_reader_task() is None
    assert broadcaster.listening_broadcast_channel is None


@pytest.mark.asyncio
async def test_the_next_client_gets_the_other_workers_updates_once_the_backbone_takes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backbone = _Backbone("reset")
    pubsub, broadcaster = _stock(monkeypatch, backbone)
    headers = [get_authorization_header(_token())]

    async with _serving(_app(pubsub)) as host:
        async with connect(f"ws://{host}/ws", additional_headers=headers) as refused:
            await asyncio.wait_for(refused.wait_closed(), STUCK_AFTER)
        backbone.subscribe = "take"
        async with _peer(host, _token(), [TOPIC]) as peer:
            backbone.broadcast_from_another_worker(broadcaster._channel, {"n": 1})
            assert await peer.topics_up_to(TOPIC) == [TOPIC]

    assert refused.close_code == 1013
