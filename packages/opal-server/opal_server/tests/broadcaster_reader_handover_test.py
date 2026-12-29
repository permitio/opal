"""A broadcast reader that is still ending when the next one starts.

A server worker reads the other workers' broadcasts while it has a
listener: each connected client is one. When the last listener leaves, the
broadcaster cancels its reader and forgets it at once, without waiting for
it to end. A listener that arrives meanwhile, such as the same client
reconnecting, starts a new reader. The old one may still be ending: it first
cancels and waits for the tasks it started, then marks the subscription lost
and disconnects its channel. The new reader must keep its own subscription
through that: the subscription counts as held, broadcasts of the other
workers reach the new listener, and this worker's publishes go out instead
of being held as in a gap.

The backbone is a fake, but the channel to it is the broadcaster library's
own ``Broadcast``, as on a server, so a channel that is disconnected stops
delivering to every subscription made on it.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Any, override

import pytest
from broadcaster import Broadcast, Event
from broadcaster._backends.base import BroadcastBackend
from broadcaster._base import Subscriber
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.pubsub_resilience import ReconnectingBroadcaster, StockBroadcaster
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub

TIMEOUT = 5.0
TOPIC = "policy_data"
OTHER_WORKER = "another-worker"


class _Backbone:
    """A fake backbone that, like Postgres LISTEN/NOTIFY, delivers to whoever listens now.

    A broadcast reaches the connections that are subscribed to its channel at
    that moment.
    """

    def __init__(self) -> None:
        self.connections: set[_Connection] = set()
        self.published: list[dict[str, Any]] = []
        # One entry for each subscription made on a channel, in order.
        self.subscriptions: asyncio.Queue[str] = asyncio.Queue()
        # While this is clear, a channel that disconnects waits; disconnecting is set then.
        self.may_disconnect = asyncio.Event()
        self.may_disconnect.set()
        self.disconnecting = asyncio.Event()

    def channel(self, _url: str) -> _Channel:
        return _Channel(self)

    def deliver(self, channel: str, message: str) -> None:
        self.published.append(json.loads(message))
        for connection in list(self.connections):
            connection.receive(channel, message)

    def broadcast_from_another_worker(self, channel: str, data: object) -> None:
        note = BroadcastNotification(notifier_id=OTHER_WORKER, topics=[TOPIC], data=data)
        self.deliver(channel, note.model_dump_json())

    async def next_subscription(self) -> None:
        await asyncio.wait_for(self.subscriptions.get(), TIMEOUT)


class _Connection(BroadcastBackend):
    """One channel's connection to the backbone."""

    def __init__(self, backbone: _Backbone) -> None:
        self._backbone = backbone
        self._channels: set[str] = set()
        self._inbox: asyncio.Queue[Event] = asyncio.Queue()

    @override
    async def connect(self) -> None:
        self._backbone.connections.add(self)

    @override
    async def disconnect(self) -> None:
        self._backbone.disconnecting.set()
        await self._backbone.may_disconnect.wait()
        self._backbone.connections.discard(self)

    @override
    async def subscribe(self, group: str) -> None:
        self._channels.add(group)

    @override
    async def unsubscribe(self, group: str) -> None:
        self._channels.discard(group)

    @override
    async def publish(self, channel: str, message: str) -> None:
        self._backbone.deliver(channel, message)

    @override
    async def next_published(self) -> Event:
        return await self._inbox.get()

    def receive(self, channel: str, message: str) -> None:
        if channel in self._channels:
            self._inbox.put_nowait(Event(channel=channel, message=message))


class _Channel(Broadcast):
    """The library's channel, on a connection to the fake backbone."""

    def __init__(self, backbone: _Backbone) -> None:
        self._backend = _Connection(backbone)
        self._subscribers = {}
        self._backbone = backbone

    @override
    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncGenerator[Subscriber]:
        async with super().subscribe(channel) as subscriber:
            self._backbone.subscriptions.put_nowait(channel)
            yield subscriber


def _server(
    monkeypatch: pytest.MonkeyPatch, backbone: _Backbone
) -> tuple[PubSub, ReconnectingBroadcaster]:
    """A server and its broadcaster, on ``backbone``.

    With the default freeze and resync, no backoff between the reader's
    attempts and no settle wait.
    """
    config = {
        "BROADCAST_FREEZE_ON_DISCONNECT": True,
        "BROADCAST_RESYNC_ON_RECONNECT": True,
        "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS": 0.0,
        "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS": 0.0,
        "BROADCAST_RESYNC_SETTLE_SECONDS": 0.0,
    }
    for name, value in config.items():
        monkeypatch.setattr(opal_server_config, name, value)
    pubsub = _pubsub(broadcaster_uri="memory://")
    broadcaster = pubsub.broadcaster
    assert isinstance(broadcaster, ReconnectingBroadcaster)
    broadcaster._broadcast_type = backbone.channel
    return pubsub, broadcaster


def _hold_the_first_reader_ending(
    monkeypatch: pytest.MonkeyPatch, broadcaster: ReconnectingBroadcaster
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the first reader that ends where it waits for the tasks it started.

    As a reader with a delivery still running is held there.

    Returns:
        An event set once that reader is held, and the event that lets it go
        on.
    """
    held = asyncio.Event()
    release = asyncio.Event()
    cancel_pending_tasks = broadcaster._cancel_pending_tasks

    async def held_once(tasks: set[asyncio.Task[None]]) -> None:
        if not held.is_set():
            held.set()
            await release.wait()
        await cancel_pending_tasks(tasks)

    monkeypatch.setattr(broadcaster, "_cancel_pending_tasks", held_once)
    return held, release


@asynccontextmanager
async def _handover(
    monkeypatch: pytest.MonkeyPatch, backbone: _Backbone, broadcaster: ReconnectingBroadcaster
) -> AsyncGenerator[None]:
    """The worker's only listener leaves and a new one arrives while the old reader is ending.

    The block runs once the old reader has ended and the new one has
    subscribed, with the new listener still there.
    """
    held, release = _hold_the_first_reader_ending(monkeypatch, broadcaster)
    first = broadcaster.get_listening_context()
    await first.__aenter__()
    old_reader = broadcaster.get_reader_task()
    await backbone.next_subscription()

    await first.__aexit__(None, None, None)
    await asyncio.wait_for(held.wait(), TIMEOUT)
    second = broadcaster.get_listening_context()
    await second.__aenter__()
    new_reader = broadcaster.get_reader_task()
    assert new_reader is not old_reader
    try:
        # The new reader's first step was queued before the old reader is let
        # go, so it runs first: it starts while the old reader is held.
        release.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(old_reader, TIMEOUT)
        await backbone.next_subscription()
        yield
    finally:
        await second.__aexit__(None, None, None)
        with suppress(asyncio.CancelledError):
            await new_reader


@pytest.mark.asyncio
async def test_the_old_reader_closes_its_own_connection_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old reader closes its own connection only.

    Mutation: an old reader that closes no connection leaves its own open
    for good; one that closes the shared channel leaves none.
    """
    backbone = _Backbone()
    _, broadcaster = _server(monkeypatch, backbone)
    async with _handover(monkeypatch, backbone, broadcaster):
        assert len(backbone.connections) == 1


@pytest.mark.asyncio
async def test_a_reader_that_ends_with_no_new_listener_marks_the_subscription_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that ends with no new listener marks the subscription lost.

    The last listener leaves and none comes: once the old reader has
    ended, the worker holds no subscription and is in no gap.

    Mutation: letting only the broadcaster's current reader clear the flag
    leaves it set after a reader the last listener's leave cancelled.
    """
    backbone = _Backbone()
    _, broadcaster = _server(monkeypatch, backbone)
    listener = broadcaster.get_listening_context()
    await listener.__aenter__()
    reader = broadcaster.get_reader_task()
    await backbone.next_subscription()

    await listener.__aexit__(None, None, None)
    with suppress(asyncio.CancelledError):
        await asyncio.wait_for(reader, TIMEOUT)

    assert broadcaster._backbone_connected is False
    assert broadcaster.is_in_backbone_gap() is False
    assert backbone.connections == set()


@pytest.mark.asyncio
async def test_the_new_listener_gets_the_other_workers_broadcasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new listener gets the other workers' broadcasts.

    Mutation: letting the old reader disconnect the channel the new one
    subscribed on stops every broadcast from reaching this worker.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    received: list[Any] = []
    arrived = asyncio.Event()

    async def on_update(_subscription: Subscription, data: object) -> None:
        received.append(data)
        arrived.set()

    await pubsub.endpoint.subscribe([TOPIC], on_update)
    async with _handover(monkeypatch, backbone, broadcaster):
        backbone.broadcast_from_another_worker(broadcaster._channel, {"n": 1})
        try:
            await asyncio.wait_for(arrived.wait(), TIMEOUT)
        except TimeoutError:
            pytest.fail(f"no broadcast of another worker arrived in {TIMEOUT:g}s")

    assert received == [{"n": 1}]


@pytest.mark.asyncio
async def test_a_publish_of_the_worker_goes_out_and_is_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: a worker left in a gap holds every publish of its own."""
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    async with _handover(monkeypatch, backbone, broadcaster):
        await pubsub.endpoint.publish([TOPIC], {"n": 2})

        assert [note["data"] for note in backbone.published] == [{"n": 2}]
        assert list(broadcaster._outbound_buffer) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("one_gives_up", [False, True], ids=["next listener", "the one after it"])
async def test_the_stock_broadcasters_next_listener_gets_broadcasts_too(
    monkeypatch: pytest.MonkeyPatch, *, one_gives_up: bool
) -> None:
    """With ``OPAL_BROADCAST_RECONNECT_ENABLED`` off, where one reader follows another.

    The library's reader closes whichever channel the broadcaster has when it
    ends, so the next reader starts once the old one has ended. A listener
    that leaves while it waits for that takes nothing from the one after it.
    """
    backbone = _Backbone()
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    pubsub = _pubsub(broadcaster_uri="memory://")
    broadcaster = pubsub.broadcaster
    assert isinstance(broadcaster, StockBroadcaster)
    broadcaster._broadcast_type = backbone.channel
    received: asyncio.Queue[object] = asyncio.Queue()

    async def on_update(_subscription: Subscription, data: object) -> None:
        received.put_nowait(data)

    await pubsub.endpoint.subscribe([TOPIC], on_update)
    async with broadcaster.get_listening_context():
        await backbone.next_subscription()
        old_reader = broadcaster.get_reader_task()
        backbone.may_disconnect.clear()
    await asyncio.wait_for(backbone.disconnecting.wait(), TIMEOUT)

    if one_gives_up:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await broadcaster.get_listening_context().__aenter__()
    asyncio.get_running_loop().call_soon(backbone.may_disconnect.set)
    async with broadcaster.get_listening_context():
        await asyncio.wait({old_reader}, timeout=TIMEOUT)
        await backbone.next_subscription()
        backbone.broadcast_from_another_worker(broadcaster._channel, {"n": 1})
        assert await asyncio.wait_for(received.get(), TIMEOUT) == {"n": 1}
