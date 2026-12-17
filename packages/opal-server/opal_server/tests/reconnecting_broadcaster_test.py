"""Unit tests for ReconnectingBroadcaster.

The tests drive the broadcaster against an in-memory, fault-injectable backbone so
they are deterministic and require no real Postgres/Redis. The key invariant under
test is that a transient backbone disconnect must NOT complete the reader task (which
is what cancels every client websocket in production). Two tests drive the real
``PubSubEndpoint.main_loop`` with an idle client websocket across a backbone drop:
with this broadcaster the client stays connected, and with the stock EventBroadcaster
(the negative control) it is cancelled.
"""

import asyncio
import json
import re
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Never, Self, cast, override

import pytest
from broadcaster import Event
from fastapi import WebSocketDisconnect
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    WebSocketRpcEventNotifier,
)
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import loop_turns
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server import pubsub_resilience
from opal_server.pubsub_resilience import (
    FreezablePubSubEndpoint,
    ReconnectingBroadcaster,
)
from opal_server.tests.broadcaster_held_order_test import _clock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from fastapi import WebSocket
    from fastapi_websocket_pubsub.event_notifier import EventNotifier
    from opal_common.tests.log_capture import CapturedRecords

_END = object()
_FAIL = object()

# Longer than any wait a test expects to end.
STUCK_AFTER = 30
# A wait that ends only once a test moves the clock past it.
AN_HOUR = 3600


def _noop_listening_context() -> AbstractAsyncContextManager[None]:
    """Stand-in for the broadcaster's pinned listening context that does nothing.

    Stand-in for the broadcaster's pinned listening context that does
    nothing, so a unit test can exercise the recovery loop without a real
    backbone reader.
    """

    @asynccontextmanager
    async def _ctx() -> AsyncGenerator[None]:
        yield

    return _ctx()


def _event(message: str) -> Event:
    """A broadcast on the test channel that carries ``message``."""
    return Event(channel="test", message=message)


class FakeNotifier:
    def __init__(self) -> None:
        self.notified: list[tuple[list[str], object, str | None]] = []

    async def notify(
        self, topics: Iterable[str], data: object, notifier_id: str | None = None
    ) -> None:
        self.notified.append((list(topics), data, notifier_id))

    def gen_subscriber_id(self) -> str:
        # PubSubEndpoint.__init__ mints a server id from the notifier.
        return "fake-subscriber-id"

    async def subscribe(self, *args: Any, **kwargs: Any) -> None:
        # The broadcaster's sharing context registers itself on the notifier
        # (EventBroadcaster._subscribe_to_all_topics); a no-op suffices here.
        pass

    async def unsubscribe(self, *args: Any, **kwargs: Any) -> None:
        # The sharing context's __aexit__ unsubscribes after every delivered
        # publish; without this the teardown path raises AttributeError (swallowed
        # upstream) instead of unwinding cleanly.
        pass


class FakeBus:
    """A controllable in-memory broadcast backbone for a single channel."""

    def __init__(
        self,
        *,
        fail_connect: bool = False,
        fail_connect_times: int = 0,
        fail_subscribe_times: int = 0,
        connect_gate: asyncio.Event | None = None,
        fail_publish_after: int | None = None,
    ) -> None:
        self.fail_connect = fail_connect  # permanently refuse to connect
        self.fail_connect_times = fail_connect_times  # refuse the first N connects, then succeed
        self.fail_subscribe_times = fail_subscribe_times  # fail the first N subscribes
        self.connect_gate = connect_gate  # asyncio.Event; if set, connect awaits it (slow connect)
        # publish raises once this many payloads have published (transport fails mid-drain)
        self.fail_publish_after = fail_publish_after
        self.connects = 0
        self.subscribes = 0
        self.disconnects = 0
        self.published: list[str] = []  # payloads published via the replay/flush path
        self.queue: asyncio.Queue[object] = asyncio.Queue()

    def channel_factory(self, _url: str) -> _FakeChannel:
        return _FakeChannel(self)

    async def drop(self) -> None:
        """Simulate the backbone closing the read connection."""
        await self.queue.put(_END)

    async def fail_read(self) -> None:
        """Simulate the backbone read connection failing with an error."""
        await self.queue.put(_FAIL)

    async def push(self, topics: list[str], data: object, notifier_id: str) -> None:
        note = BroadcastNotification(notifier_id=notifier_id, topics=topics, data=data)
        await self.queue.put(_event(note.model_dump_json()))


class _FakeChannel:
    def __init__(self, bus: FakeBus) -> None:
        self._bus = bus

    async def connect(self) -> None:
        self._bus.connects += 1
        if self._bus.connect_gate is not None:
            await self._bus.connect_gate.wait()
        if self._bus.fail_connect or self._bus.connects <= self._bus.fail_connect_times:
            msg = "backbone refused connection"
            raise ConnectionError(msg)

    async def disconnect(self) -> None:
        self._bus.disconnects += 1

    def subscribe(self, channel: str) -> _FakeSubscription:
        del channel  # one channel only
        return _FakeSubscription(self._bus)

    # The replay/flush path uses the channel as an async context manager and publishes.
    async def __aenter__(self) -> Self:
        if self._bus.fail_connect:
            msg = "backbone down"
            raise ConnectionError(msg)
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def publish(self, _channel: str, payload: str) -> None:
        if (
            self._bus.fail_publish_after is not None
            and len(self._bus.published) >= self._bus.fail_publish_after
        ):
            msg = "publish failed"
            raise ConnectionError(msg)
        self._bus.published.append(payload)


class _SlowToDisconnectBus(FakeBus):
    """A backbone on which closing the listener's connection takes until ``let_disconnect``.

    A backbone on which closing the listener's connection takes until
    ``let_disconnect`` is set, as a close on a dead connection may.
    """

    def __init__(self) -> None:
        super().__init__()
        self.let_disconnect = asyncio.Event()
        self.disconnects_started = 0

    @override
    def channel_factory(self, _url: str) -> _FakeChannel:
        return _SlowToDisconnectChannel(self)


class _SlowToDisconnectChannel(_FakeChannel):
    _bus: _SlowToDisconnectBus

    @override
    async def disconnect(self) -> None:
        self._bus.disconnects_started += 1
        await self._bus.let_disconnect.wait()
        await super().disconnect()


class _FakeSubscription:
    def __init__(self, bus: FakeBus) -> None:
        self._bus = bus

    async def __aenter__(self) -> _FakeSubscriber:
        self._bus.subscribes += 1
        if self._bus.subscribes <= self._bus.fail_subscribe_times:
            msg = "subscribe failed"
            raise ConnectionError(msg)
        return _FakeSubscriber(self._bus)

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _SlowToUnsubscribeBus(FakeBus):
    """A backbone on which ending the listener's subscription takes until ``let_unsubscribe``.

    A backbone on which ending the listener's subscription takes until
    ``let_unsubscribe`` is set.
    """

    def __init__(self) -> None:
        super().__init__()
        self.let_unsubscribe = asyncio.Event()
        self.unsubscribes_started = 0

    @override
    def channel_factory(self, _url: str) -> _FakeChannel:
        return _SlowToUnsubscribeChannel(self)


class _SlowToUnsubscribeChannel(_FakeChannel):
    _bus: _SlowToUnsubscribeBus

    @override
    def subscribe(self, channel: str) -> _FakeSubscription:
        del channel  # one channel only
        return _SlowToUnsubscribeSubscription(self._bus)


class _SlowToUnsubscribeSubscription(_FakeSubscription):
    _bus: _SlowToUnsubscribeBus

    @override
    async def __aexit__(self, *exc: object) -> bool:
        self._bus.unsubscribes_started += 1
        await self._bus.let_unsubscribe.wait()
        return False


class _FakeSubscriber:
    def __init__(self, bus: FakeBus) -> None:
        self._bus = bus

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> object:
        item = await self._bus.queue.get()
        if item is _END:
            raise StopAsyncIteration
        if item is _FAIL:
            msg = "backbone read failed"
            raise ConnectionError(msg)
        return item


class FakeWebSocket:
    """A websocket whose receive blocks until close — an idle, connected client."""

    def __init__(self) -> None:
        self.client = SimpleNamespace(host="test-client", port=12345)
        self._closed = asyncio.Event()

    async def accept(self) -> None:
        pass

    async def send_text(self, data: str) -> None:
        pass

    async def send_bytes(self, data: bytes) -> None:
        pass

    async def receive_text(self) -> Never:
        await self._closed.wait()
        raise WebSocketDisconnect

    async def receive_bytes(self) -> Never:
        await self._closed.wait()
        raise WebSocketDisconnect

    async def close(self, code: int = 1000) -> None:
        del code  # any close ends the receive
        self._closed.set()


async def _wait_for(predicate: Callable[[], object], deadline_seconds: float = STUCK_AFTER) -> None:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + deadline_seconds
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    msg = "condition not met within timeout"
    raise AssertionError(msg)


@pytest.mark.asyncio
async def test_reader_reconnects_and_stays_pending() -> None:
    bus = FakeBus()
    notifier = FakeNotifier()
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=notifier,
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    task = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        assert bus.connects == 1

        await bus.drop()  # the backbone connection closes

        await _wait_for(lambda: bus.subscribes >= 2)  # reader reconnected
        assert bus.connects == 2
        # The whole point: the reader task survives a transient disconnect.
        assert not task.done()

        # After reconnect, a broadcast from another server is still delivered.
        await bus.push(["policy_data"], {"x": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.notified)
        assert notifier.notified[0][0] == ["policy_data"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_reader_gives_up_after_max_retries() -> None:
    bus = FakeBus(fail_connect=True)
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_max_retries=3,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    task = await broadcaster.start_reader_task()
    # Exhausting retries completes the task cleanly (no escaping exception), which lets
    # the existing ignore_broadcaster_disconnected=False path restart the worker.
    await asyncio.wait_for(task, STUCK_AFTER)
    assert task.done()
    assert task.exception() is None
    assert bus.connects == 3


async def _serve_one_client(
    endpoint: PubSubEndpoint, websocket: FakeWebSocket
) -> asyncio.Task[None]:
    return asyncio.create_task(endpoint.main_loop(cast("WebSocket", websocket)))


async def _shutdown(websocket: FakeWebSocket, client_task: asyncio.Task[None]) -> None:
    await websocket.close()
    client_task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await client_task


@pytest.mark.asyncio
async def test_client_not_cancelled_when_backbone_drops_with_reconnect() -> None:
    notifier = WebSocketRpcEventNotifier()
    bus = FakeBus()
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=notifier,
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0.01,
        reconnect_backoff_max=0.05,
    )
    endpoint = PubSubEndpoint(
        notifier=notifier,
        broadcaster=broadcaster,
        ignore_broadcaster_disconnected=False,
    )
    websocket = FakeWebSocket()
    client_task = await _serve_one_client(endpoint, websocket)
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        connects_before = bus.connects

        bus.fail_connect = True  # backbone outage
        await bus.drop()
        # The reader keeps trying to reconnect instead of dying...
        await _wait_for(lambda: bus.connects >= connects_before + 3)
        # ...so the client websocket loop survives the outage.
        assert not client_task.done()

        bus.fail_connect = False
        await _wait_for(lambda: bus.subscribes >= 2)  # reader reconnected
        assert not client_task.done()
    finally:
        await _shutdown(websocket, client_task)


@pytest.mark.asyncio
async def test_client_cancelled_when_backbone_drops_without_reconnect() -> None:
    # Negative control: the stock EventBroadcaster reproduces the production bug — the
    # shared reader task completes on a backbone drop and the client loop is cancelled.
    notifier = WebSocketRpcEventNotifier()
    bus = FakeBus()
    broadcaster = EventBroadcaster(
        "memory://",
        notifier=notifier,
        channel="test",
        broadcast_type=bus.channel_factory,
    )
    endpoint = PubSubEndpoint(
        notifier=notifier,
        broadcaster=broadcaster,
        ignore_broadcaster_disconnected=False,
    )
    websocket = FakeWebSocket()
    client_task = await _serve_one_client(endpoint, websocket)
    try:
        await _wait_for(lambda: bus.subscribes >= 1)

        bus.fail_connect = True
        await bus.drop()
        # The client loop ends (gets cancelled) because the shared reader died.
        await _wait_for(client_task.done)
        assert client_task.done()
        assert bus.connects == 1  # never reconnected
    finally:
        await _shutdown(websocket, client_task)


def _make_broadcaster() -> ReconnectingBroadcaster:
    return ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
    )


def test_is_reader_healthy_idle_when_no_listeners() -> None:
    # No clients depend on the reader; its absence is expected idleness, not a fault.
    broadcaster = _make_broadcaster()
    broadcaster._listen_count = 0
    broadcaster._subscription_task = None
    assert broadcaster.is_reader_healthy() is True


@pytest.mark.asyncio
async def test_is_reader_healthy_with_live_pending_reader() -> None:
    # Listeners present and the reader is a live, pending task (this also models the
    # mid-reconnect state ReconnectingBroadcaster keeps pending across a backbone gap).
    broadcaster = _make_broadcaster()
    broadcaster._listen_count = 1
    task = asyncio.create_task(asyncio.sleep(60))
    broadcaster._subscription_task = task
    try:
        assert broadcaster.is_reader_healthy() is True
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_is_reader_healthy_false_when_reader_missing() -> None:
    # Listeners present but the reader task is None: leaked listen-count / never-started.
    broadcaster = _make_broadcaster()
    broadcaster._listen_count = 1
    broadcaster._subscription_task = None
    assert broadcaster.is_reader_healthy() is False


@pytest.mark.asyncio
async def test_is_reader_healthy_false_when_reader_done() -> None:
    # Listeners present but the reader task completed: it crashed or gave up retrying.
    broadcaster = _make_broadcaster()
    broadcaster._listen_count = 1

    async def _noop() -> None:
        return None

    task = asyncio.create_task(_noop())
    await task
    broadcaster._subscription_task = task
    assert task.done()
    assert broadcaster.is_reader_healthy() is False


@pytest.mark.asyncio
async def test_reader_survives_slow_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    # A slow (but not failed) backbone connect must keep the reader pending. Completing
    # the reader task is exactly what cancels every client websocket in production, so a
    # slow connection must never be mistaken for a dead reader.
    clock = _clock(monkeypatch)
    gate = asyncio.Event()
    bus = FakeBus(connect_gate=gate)
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    task = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.connects >= 1)  # connect started, but gated (slow)
        clock.advance(AN_HOUR)
        await loop_turns()
        assert not task.done()  # still pending mid-connect
        assert bus.subscribes == 0  # not subscribed until the connect completes
        assert broadcaster.is_reader_healthy() is True  # healthy while connecting slowly
        gate.set()  # the slow connection finally completes
        await _wait_for(lambda: bus.subscribes >= 1)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_reader_reconnects_when_subscribe_fails() -> None:
    # connect succeeds but subscribe fails once (a partial connection). The reader must
    # treat it like any backbone error and reconnect, then deliver.
    bus = FakeBus(fail_subscribe_times=1)
    notifier = FakeNotifier()
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=notifier,
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    task = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.subscribes >= 2)  # first subscribe failed, then retried
        assert not task.done()
        await bus.push(["policy_data"], {"x": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.notified)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def _waiting_to_reconnect(
    bus: FakeBus, notifier: FakeNotifier | None = None, **kwargs: Any
) -> ReconnectingBroadcaster:
    """A broadcaster that waits at least 30 seconds before it connects again.

    A broadcaster whose reader, once its subscription ends, waits at
    least 30 seconds before it connects again.
    """
    return ReconnectingBroadcaster(
        "memory://",
        notifier=notifier or FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=60,
        reconnect_backoff_max=60,
        **kwargs,
    )


async def _end_tasks(*tasks: Any) -> None:
    """Cancel and await each task given that is still running."""
    for task in tasks:
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


class _StuckNotifier(FakeNotifier):
    """A notifier whose deliveries to this worker's clients run until cancelled.

    With ``slow_to_stop``, a cancelled delivery ends only once ``let_stop``
    is set, like a send to a client that takes a while to wind down.
    """

    def __init__(self, *, slow_to_stop: bool = False) -> None:
        super().__init__()
        self.deliveries: list[asyncio.Task[object]] = []
        self.let_stop = asyncio.Event()
        self._slow_to_stop = slow_to_stop

    @override
    async def notify(
        self, topics: Iterable[str], data: object, notifier_id: str | None = None
    ) -> None:
        del topics, data, notifier_id  # a delivery here only waits to be cancelled
        delivery = asyncio.current_task()
        assert delivery is not None, "a notify runs in a task"
        self.deliveries.append(delivery)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if self._slow_to_stop:
                await self.let_stop.wait()
            raise


@pytest.mark.asyncio
@pytest.mark.parametrize("subscription_ends", ["drop", "fail_read"])
async def test_a_reader_cancelled_while_it_waits_to_reconnect_stops_all_its_tasks(
    subscription_ends: str,
) -> None:
    """A reader cancelled while it waits to reconnect stops all its tasks.

    A reader whose subscription closed or failed with an error, cancelled
    in the backoff that follows, cancels both its recovery and its delivery
    to this worker's clients, ends only after both have ended, and says why
    at INFO.

    The recovery replays a broadcast held from before the first subscription
    and waits out a long settle time first, so it is still running when the
    subscription ends and the reader starts to wait.

    Mutations: awaiting the backoff outside the reader's cancel handling
    fails here, and so does cancelling the reader's tasks without waiting
    for them.
    """
    bus = FakeBus()
    notifier = _StuckNotifier()
    broadcaster = _waiting_to_reconnect(bus, notifier=notifier, resync_settle_seconds=60)
    await broadcaster._buffer_outbound("policy_data", {"n": 1}, ConnectionError("down"))
    reader = await broadcaster.start_reader_task()
    recovery = None
    try:
        await _wait_for(lambda: broadcaster._recovery_task is not None)
        recovery = broadcaster._recovery_task
        assert recovery is not None, "the wait above ends once the recovery started"
        await bus.push(["policy_data"], {"n": 2}, notifier_id="other-server")
        await _wait_for(lambda: notifier.deliveries)
        [delivery] = notifier.deliveries
        await getattr(bus, subscription_ends)()
        # The fake disconnect does not yield: once it ran, the reader waits.
        await _wait_for(lambda: bus.disconnects >= 1)
        ended = []
        recovery.add_done_callback(lambda _: ended.append("recovery"))
        delivery.add_done_callback(lambda _: ended.append("delivery"))
        reader.add_done_callback(lambda _: ended.append("reader"))

        with capture_records() as logs:
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader

        assert recovery.cancelled()
        assert delivery.cancelled()
        assert sorted(ended[:2]) == ["delivery", "recovery"]
        assert ended[2:] == ["reader"]
        assert starting_with(logs.deployed, "Broadcaster listener cancelled; stopping")
    finally:
        await _end_tasks(reader, recovery, *notifier.deliveries)


@pytest.mark.asyncio
async def test_a_reader_cancelled_while_it_waits_to_give_up_stops_its_delivery() -> None:
    """A reader cancelled while it waits to give up stops its delivery.

    A reader whose read failed with an error, and that has no retry left,
    waits until it has run for the maximum backoff before it gives up.
    Cancelled in that wait, it cancels its delivery to this worker's clients,
    ends only once that delivery has ended, says why at INFO, and does not
    fire the give-up hook.

    Mutation: waiting to give up outside the reader's cancel handling fails
    here.
    """
    bus = FakeBus()
    notifier = _StuckNotifier()
    broadcaster = _waiting_to_reconnect(bus, notifier=notifier, reconnect_max_retries=1)
    gave_up = []

    async def on_give_up() -> None:
        gave_up.append(None)

    broadcaster.set_give_up_callback(on_give_up)
    reader = await broadcaster.start_reader_task()
    try:
        with capture_records() as logs:
            await _wait_for(lambda: bus.subscribes >= 1)
            await bus.push(["policy_data"], {"n": 1}, notifier_id="other-server")
            await _wait_for(lambda: notifier.deliveries)
            [delivery] = notifier.deliveries
            await bus.fail_read()
            await _wait_for(lambda: starting_with(logs.deployed, "Restarting the worker in"))
            ended = []
            delivery.add_done_callback(lambda _: ended.append("delivery"))
            reader.add_done_callback(lambda _: ended.append("reader"))

            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader

        assert delivery.cancelled()
        assert ended == ["delivery", "reader"]
        assert starting_with(logs.deployed, "Broadcaster listener cancelled")
        assert gave_up == []
    finally:
        await _end_tasks(reader, *notifier.deliveries)


@pytest.mark.asyncio
async def test_a_reader_cancelled_while_it_closes_its_connection_stops_its_delivery() -> None:
    """A reader cancelled while it closes its connection stops its delivery.

    A reader whose subscription closed is cancelled while it closes its
    connection to the backbone, which is slow. It cancels its delivery to
    this worker's clients and ends only once that delivery has ended.

    Mutation: closing the connection outside the reader's cancel handling
    fails here.
    """
    bus = _SlowToDisconnectBus()
    notifier = _StuckNotifier()
    broadcaster = _waiting_to_reconnect(bus, notifier=notifier)
    reader = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        await bus.push(["policy_data"], {"n": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.deliveries)
        [delivery] = notifier.deliveries
        await bus.drop()
        await _wait_for(lambda: bus.disconnects_started >= 1)
        ended = []
        delivery.add_done_callback(lambda _: ended.append("delivery"))
        reader.add_done_callback(lambda _: ended.append("reader"))

        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader

        assert delivery.cancelled()
        assert ended == ["delivery", "reader"]
    finally:
        bus.let_disconnect.set()
        await _end_tasks(reader, *notifier.deliveries)


@pytest.mark.asyncio
async def test_a_reader_cancelled_in_its_backoff_leaves_the_next_readers_deliveries() -> None:
    """A reader cancelled in its backoff stops only the tasks it started.

    The reader that replaces it starts before it has ended, as when the last
    client leaves and the next one connects at once, and delivers a broadcast
    while the cancelled reader still waits for its own delivery to stop. That
    new delivery runs on.

    Mutation: stopping tasks until the broadcaster tracks none, rather than
    the ones the reader started, fails here.
    """
    bus = FakeBus()
    notifier = _StuckNotifier(slow_to_stop=True)
    broadcaster = _waiting_to_reconnect(bus, notifier=notifier)
    first = await broadcaster.start_reader_task()
    second = None
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        await bus.push(["policy_data"], {"n": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.deliveries)
        [old_delivery] = notifier.deliveries
        await bus.drop()
        # The fake disconnect does not yield: once it ran, the reader waits.
        await _wait_for(lambda: bus.disconnects >= 1)

        # What the listening context does as the last client leaves and the next
        # one connects. No step here yields, so the cancelled reader runs first,
        # then the new one, which finds a broadcast waiting.
        first.cancel()
        broadcaster._subscription_task = None
        second = await broadcaster.start_reader_task()
        await bus.push(["policy_data"], {"n": 2}, notifier_id="other-server")
        await _wait_for(lambda: len(notifier.deliveries) == 2)
        new_delivery = notifier.deliveries[1]
        assert old_delivery.cancelling()
        assert not first.done()

        notifier.let_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert old_delivery.cancelled()
        assert not new_delivery.done()
        assert not new_delivery.cancelling()
        assert not second.done()
    finally:
        notifier.let_stop.set()
        await _end_tasks(first, second, *notifier.deliveries)


@pytest.mark.asyncio
async def test_a_reader_cancelled_as_it_unsubscribes_leaves_the_next_readers_deliveries() -> None:
    """A reader cancelled while it reads is slow to end its subscription.

    The reader that replaces it starts meanwhile, as when the last client leaves and the next one
    connects at once, and delivers a broadcast. The cancelled reader stops its own delivery only;
    the new one runs on.

    Mutation: keeping the tasks of every reader in one set fails here.
    """
    bus = _SlowToUnsubscribeBus()
    notifier = _StuckNotifier()
    broadcaster = _waiting_to_reconnect(bus, notifier=notifier)
    first = await broadcaster.start_reader_task()
    second = None
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        await bus.push(["policy_data"], {"n": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.deliveries)
        [old_delivery] = notifier.deliveries

        # What the listening context does as the last client leaves and the next
        # one connects.
        first.cancel()
        broadcaster._subscription_task = None
        second = await broadcaster.start_reader_task()
        await _wait_for(lambda: bus.unsubscribes_started >= 1 and bus.subscribes >= 2)
        await bus.push(["policy_data"], {"n": 2}, notifier_id="other-server")
        await _wait_for(lambda: len(notifier.deliveries) == 2)
        new_delivery = notifier.deliveries[1]

        bus.let_unsubscribe.set()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert old_delivery.cancelled()
        assert not new_delivery.done()
        assert not second.done()
    finally:
        bus.let_unsubscribe.set()
        await _end_tasks(first, second, *notifier.deliveries)


@pytest.mark.asyncio
async def test_a_reader_cancelled_again_while_it_stops_its_tasks_ends_after_them() -> None:
    """A reader cancelled again while it stops its tasks ends after them.

    A reader cancelled in its backoff, and cancelled again while it waits
    for its delivery to stop, as at shutdown just after the last client left,
    still ends only once that delivery has ended.

    Mutation: waiting for the reader's tasks in a way that a second cancel
    cuts short, such as ``asyncio.wait``, fails here.
    """
    bus = FakeBus()
    notifier = _StuckNotifier(slow_to_stop=True)
    broadcaster = _waiting_to_reconnect(bus, notifier=notifier)
    reader = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        await bus.push(["policy_data"], {"n": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.deliveries)
        [delivery] = notifier.deliveries
        await bus.drop()
        # The fake disconnect does not yield: once it ran, the reader waits.
        await _wait_for(lambda: bus.disconnects >= 1)
        ended = []
        delivery.add_done_callback(lambda _: ended.append("delivery"))
        reader.add_done_callback(lambda _: ended.append("reader"))

        reader.cancel()
        await _wait_for(delivery.cancelling)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader

        assert delivery.cancelled()
        assert ended == ["delivery", "reader"]
    finally:
        notifier.let_stop.set()
        await _end_tasks(reader, *notifier.deliveries)


@pytest.mark.asyncio
async def test_skips_own_broadcasts() -> None:
    # A broadcast tagged with our own notifier id must not be re-delivered to our local
    # notifier (it was already delivered locally when first published).
    notifier = FakeNotifier()
    broadcaster = ReconnectingBroadcaster("memory://", notifier=notifier, channel="test")
    own = BroadcastNotification(notifier_id=broadcaster._id, topics=["policy_data"], data={"x": 1})
    await broadcaster._handle_broadcast_event(_event(own.model_dump_json()))
    assert notifier.notified == []

    other = BroadcastNotification(notifier_id="other-server", topics=["policy_data"], data={"x": 2})
    await broadcaster._handle_broadcast_event(_event(other.model_dump_json()))
    await _wait_for(lambda: notifier.notified)
    assert notifier.notified[0][0] == ["policy_data"]


_FAKE_AUTH_HEADER = "Bearer FAKE-KEY-123"
_UPDATE_WITH_HEADERS = {
    "entries": [
        {
            "url": "https://data.example.com/v1",
            "config": {"headers": {"Authorization": _FAKE_AUTH_HEADER}},
        }
    ]
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        # valid JSON missing ``topics``: the error quotes the whole object
        json.dumps({"notifier_id": "other-server", "data": _UPDATE_WITH_HEADERS}),
        # wrong type for ``notifier_id``: the error quotes that value
        json.dumps(
            {
                "notifier_id": _UPDATE_WITH_HEADERS,
                "topics": ["policy_data"],
                "data": {},
            }
        ),
        # truncated JSON: the error quotes the raw message
        json.dumps(
            {
                "notifier_id": "other-server",
                "topics": ["policy_data"],
                "data": _UPDATE_WITH_HEADERS,
            }
        )[:-5],
    ],
    ids=["missing_topics", "wrong_notifier_id_type", "truncated_json"],
)
async def test_malformed_broadcast_log_hides_payload(message: str) -> None:
    notifier = FakeNotifier()
    broadcaster = ReconnectingBroadcaster("memory://", notifier=notifier, channel="test")
    with capture_logs() as logs:
        await broadcaster._handle_broadcast_event(_event(message))

    assert notifier.notified == []
    assert any("Dropping malformed incoming broadcast" in line for line in logs.text), logs.text
    assert _FAKE_AUTH_HEADER not in logs.combined


@pytest.mark.asyncio
async def test_recovery_reruns_for_gap_during_late_phase() -> None:
    # F2: a gap that lands during the LATE recovery phase (after the flush, while the
    # reconnect hook runs) must still be flushed/resynced by exactly one more loop —
    # not dropped because a recovery was already in flight.
    broadcaster = _make_broadcaster()
    broadcaster._resync_settle_seconds = 0
    fire_count = 0
    release_first_fire = asyncio.Event()

    async def on_reconnect() -> None:
        nonlocal fire_count
        fire_count += 1
        if fire_count == 1:
            # A gap arriving during the first recovery's late (fire) phase routes to the
            # in-flight recovery (which is broadcaster._recovery_task) and sets the flag.
            broadcaster._schedule_gap_recovery()
            # Block until the test confirms the rerun was requested mid-iteration.
            await release_first_fire.wait()

    broadcaster.set_reconnect_callback(on_reconnect)
    # Isolate the rerun-loop semantics from the real listening-context pin (which is
    # covered by test_recovery_pins_reader_across_client_recycle).
    broadcaster.get_listening_context = _noop_listening_context

    # Start the recovery through the scheduler so broadcaster._recovery_task is the live
    # task — that is what the nested _schedule_gap_recovery sees as "already in flight".
    broadcaster._schedule_gap_recovery()
    recovery = broadcaster._recovery_task
    assert recovery is not None, "scheduling the recovery starts it"
    await _wait_for(lambda: fire_count == 1)
    # The gap during the late phase requested a rerun on the live recovery.
    assert broadcaster._recovery_rerun_requested is True
    release_first_fire.set()

    await asyncio.wait_for(recovery, STUCK_AFTER)
    # The recovery looped exactly once more: the hook fired twice, then settled.
    assert fire_count == 2
    assert broadcaster._recovery_rerun_requested is False


@pytest.mark.asyncio
async def test_reconnect_listeners_run_after_recovery_and_a_raising_one_is_logged() -> None:
    """Reconnect listeners run after the recovery, and a raising one is logged.

    Listeners run after the reconnect callback, in the order added; one that
    raises is logged and the next still runs; a removed one no longer runs, and
    removing it twice is harmless.
    """
    broadcaster = _make_broadcaster()
    broadcaster._resync_settle_seconds = 0
    broadcaster.get_listening_context = _noop_listening_context
    calls = []

    async def on_reconnect() -> None:
        calls.append("callback")

    async def raising() -> Never:
        calls.append("raising")
        msg = "listener broke"
        raise RuntimeError(msg)

    async def second() -> None:
        calls.append("second")

    async def removed() -> None:
        calls.append("removed")

    broadcaster.set_reconnect_callback(on_reconnect)
    broadcaster.add_reconnect_listener(raising)
    broadcaster.add_reconnect_listener(second)
    remove = broadcaster.add_reconnect_listener(removed)
    remove()
    remove()

    with capture_logs() as logs:
        await broadcaster._recover_after_gap()

    assert calls == ["callback", "raising", "second"]
    errors = [
        json.loads(line)["record"]
        for line in logs.serialized
        if json.loads(line)["record"]["level"]["name"] == "ERROR"
    ]
    assert len(errors) == 1
    assert "listener" in errors[0]["message"]
    assert "listener broke" in errors[0]["exception"]["value"]


@pytest.mark.asyncio
async def test_reconnect_listeners_run_without_a_reconnect_callback() -> None:
    broadcaster = _make_broadcaster()
    broadcaster._resync_settle_seconds = 0
    broadcaster.get_listening_context = _noop_listening_context
    calls = []

    async def listener() -> None:
        calls.append("listener")

    broadcaster.add_reconnect_listener(listener)
    await broadcaster._recover_after_gap()
    assert calls == ["listener"]


@pytest.mark.asyncio
async def test_reader_recovers_within_max_retries() -> None:
    # max_retries=5 but only 3 transient failures, then success: the reader recovers and
    # resets its attempt counter (a later drop gets the full budget again, not give-up).
    bus = FakeBus(fail_connect_times=3)
    notifier = FakeNotifier()
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=notifier,
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_max_retries=5,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    task = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.subscribes >= 1)
        assert bus.connects >= 4  # 3 failures + a success
        assert not task.done()
        await bus.push(["policy_data"], {"x": 1}, notifier_id="other-server")
        await _wait_for(lambda: notifier.notified)
        # Counter reset: a later drop gets the full retry budget again.
        await bus.drop()
        await _wait_for(lambda: bus.subscribes >= 2)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_recovery_pins_reader_across_client_recycle() -> None:
    # The resync closes every client (driving the client-held listen count to 0), but
    # _recover_after_gap pins its own listening context for the whole recovery, so the
    # reader must NOT be cancelled while the recycle happens.
    bus = FakeBus()
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        resync_settle_seconds=0,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    # One connected client holds the listening context (this also starts the reader).
    client_ctx = broadcaster.get_listening_context()
    await client_ctx.__aenter__()
    reader = broadcaster.get_reader_task()
    await _wait_for(lambda: bus.subscribes >= 1)

    observed = {}

    async def on_reconnect() -> None:
        # The resync closes the only client: drop its listening context.
        await client_ctx.__aexit__(None, None, None)
        # The pin in _recover_after_gap must hold the count, keeping the reader alive.
        observed["reader_alive"] = not reader.done()

    broadcaster.set_reconnect_callback(on_reconnect)

    await broadcaster._recover_after_gap()

    assert observed["reader_alive"] is True
    # The pin is released and no client remains, so the reader is cancelled by the
    # listener count reaching zero — drain it.
    if not reader.done():
        reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader


def _count_gap_recoveries(broadcaster: ReconnectingBroadcaster) -> list[int]:
    """Replace _schedule_gap_recovery with a no-op counter of the gap recoveries.

    Replace _schedule_gap_recovery with a no-op counter so a test can assert
    whether a (re)connect treated itself as a gap, without running the real
    recovery machinery.
    """
    scheduled: list[int] = []
    broadcaster._schedule_gap_recovery = lambda: scheduled.append(1)
    return scheduled


@pytest.mark.asyncio
async def test_fresh_reader_task_does_not_recover_on_first_connect() -> None:
    # F1: gap detection is reader-task-local. When the last client disconnects the
    # upstream cancels the reader and clears _subscription_task; the NEXT client starts a
    # fresh reader task, whose first connect must NOT be treated as a gap (no spurious
    # flush + client-recycling resync). Only a reconnect WITHIN a task's own loop is a gap.
    bus = FakeBus()
    notifier = FakeNotifier()
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=notifier,
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )
    scheduled = _count_gap_recoveries(broadcaster)

    # First reader task: its initial connect is not a gap.
    first = await broadcaster.start_reader_task()
    await _wait_for(lambda: bus.subscribes >= 1)
    assert scheduled == []

    # The last client disconnects: upstream cancels the reader and resets the handle.
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    broadcaster._subscription_task = None

    # A new client arrives: a FRESH reader task starts. Its first connect must NOT
    # schedule a gap recovery, even though a prior connection existed on this instance.
    second = await broadcaster.start_reader_task()
    assert second is not first
    await _wait_for(lambda: bus.subscribes >= 2)
    # A broadcast it delivers comes after all it does on a connect.
    await bus.push(["policy_data"], {"x": 1}, notifier_id="other-server")
    await _wait_for(lambda: notifier.notified)
    assert scheduled == []  # fresh task starts clean — no stale-instance-flag recovery

    try:
        # A real backbone gap WITHIN this task's loop (a drop + reconnect) does recover.
        await bus.drop()
        await _wait_for(lambda: bus.subscribes >= 3)
        await _wait_for(lambda: len(scheduled) == 1)
    finally:
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second


@pytest.mark.asyncio
async def test_flap_loop_counts_toward_give_up() -> None:
    # F3(b): a connect-OK / instant-close flap loop must increment the attempt counter
    # (the subscriber never sustains a read), so reconnect_max_retries trips and the
    # reader completes — rather than looping forever because a connect resets the counter.
    bus = FakeBus()
    give_up = []

    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_max_retries=3,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )

    async def on_give_up() -> None:
        give_up.append(1)

    broadcaster.set_give_up_callback(on_give_up)

    # Each subscribe connects fine, then the subscriber ends immediately (a flap): the
    # shared read queue is pre-loaded with _END markers, so every session reads one _END
    # and stops without ever sustaining a read. Three such flaps exhaust max_retries=3.
    for _ in range(5):
        await bus.drop()

    task = await broadcaster.start_reader_task()

    # Three sub-threshold sessions exhaust the retry budget and the reader returns.
    await asyncio.wait_for(task, STUCK_AFTER)
    assert task.done()
    assert task.exception() is None
    assert give_up == [1]  # the give-up hook fired exactly once (on the returning path)


@pytest.mark.asyncio
async def test_losing_quiet_subscriptions_that_held_is_no_failed_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Losing quiet subscriptions that held is no failed attempt.

    A subscription that held, healthy but carrying no broadcast, and then was
    lost is a reconnect that worked: the attempts start over, so the backoff
    does not grow and reconnect_max_retries does not trip.
    """
    clock = _clock(monkeypatch)
    bus = FakeBus()
    give_up = []
    attempts = []
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_max_retries=3,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0.1,
        # No client listens here, so a recovery that ended would stop the reader.
        resync_settle_seconds=AN_HOUR,
    )
    real_backoff = broadcaster._backoff_seconds
    monkeypatch.setattr(
        broadcaster,
        "_backoff_seconds",
        lambda attempt: attempts.append(attempt) or real_backoff(attempt),
    )

    async def on_give_up() -> None:
        give_up.append(1)

    broadcaster.set_give_up_callback(on_give_up)
    task = await broadcaster.start_reader_task()
    try:
        for lost in range(1, 5):
            await _wait_for(lambda lost=lost: bus.subscribes == lost)
            clock.advance(1.5 * pubsub_resilience.MIN_HELD_SUBSCRIPTION_SECONDS)
            await bus.drop()
        await _wait_for(lambda: bus.subscribes == 5)
        assert not task.done()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert give_up == []
    assert attempts == [0, 0, 0, 0]


@pytest.mark.parametrize("attempt", [0, 1, 2, 7, 30, 1024, 1025, 1026, 100_000])
def test_the_backoff_stays_within_its_bounds_however_many_attempts(attempt: int) -> None:
    """The backoff stays within its bounds however many attempts.

    From attempt 7 the doubled minimum is past the maximum, so the wait
    is the maximum with equal jitter: at least half of it. With max retries
    0 the reader retries for as long as the backbone is down; past attempt
    1024 (about 6.5 hours of 30-second waits) the uncapped power no longer
    fits a float.

    Mutations: computing the uncapped power fails here, and so does full
    jitter (anywhere from 0 to the maximum).
    """
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        reconnect_backoff_min=0.5,
        reconnect_backoff_max=30.0,
    )
    lowest = 15.0 if attempt >= 7 else 0.0
    for _ in range(20):
        seconds = broadcaster._backoff_seconds(attempt)
        assert lowest <= seconds <= 30.0


@pytest.mark.asyncio
async def test_a_reader_retrying_forever_outlives_a_thousand_failed_attempts() -> None:
    """A reader retrying forever outlives a thousand failed attempts.

    With reconnect_max_retries 0 (retry forever) the reader keeps retrying
    through any number of failed attempts, such as hours of a backbone down.

    The backoff settings are floats, as the server reads them.
    """
    bus = FakeBus(fail_connect=True)
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0.0,
        reconnect_backoff_max=0.0,
    )
    with capture_records():
        task = await broadcaster.start_reader_task()
        try:
            await _wait_for(lambda: bus.connects > 1100 or task.done())
            assert not task.done()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_give_up_hook_not_fired_on_cancellation() -> None:
    # F3(a): the give-up hook is for give-up (return), NOT clean shutdown (cancellation).
    bus = FakeBus()
    give_up = []
    broadcaster = ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )

    async def on_give_up() -> None:
        give_up.append(1)

    broadcaster.set_give_up_callback(on_give_up)

    task = await broadcaster.start_reader_task()
    await _wait_for(lambda: bus.subscribes >= 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await loop_turns()
    assert give_up == []  # cancellation must not look like a give-up


# ---------------------------------------------------------------------------
# Fleet-consistency freeze (backbone gap tracking + FreezablePubSubEndpoint)
# ---------------------------------------------------------------------------


def _reconnecting(
    bus: FakeBus, notifier: EventNotifier | FakeNotifier | None = None
) -> ReconnectingBroadcaster:
    return ReconnectingBroadcaster(
        "memory://",
        notifier=notifier or FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_backoff_min=0,
        reconnect_backoff_max=0,
    )


@pytest.mark.asyncio
async def test_is_in_backbone_gap_lifecycle() -> None:
    """A GAP is: had a live subscription, lost it, reader still retrying.

    Neither 'never started' nor 'never yet connected' nor 'reconnected' is a gap.
    """
    bus = FakeBus()
    broadcaster = _reconnecting(bus)
    assert not broadcaster.is_in_backbone_gap()  # never started -> not a gap
    task = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: broadcaster._backbone_connected)
        assert not broadcaster.is_in_backbone_gap()  # subscribed -> not a gap

        # Backbone drops and stays unavailable: block re-subscribes, then close the read.
        bus.fail_subscribe_times = 10_000
        await bus.drop()
        await _wait_for(broadcaster.is_in_backbone_gap)  # GAP: had one, lost it

        # Backbone returns: allow re-subscribes -> gap ends.
        bus.fail_subscribe_times = 0
        await _wait_for(lambda: not broadcaster.is_in_backbone_gap())
        assert broadcaster._backbone_connected
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_reader_restart_does_not_inherit_gap_state() -> None:
    """A restarted reader does not inherit the gap state.

    A RESTARTED reader (previous one cancelled when the last listener left) must
    start with a clean slate: its pre-first-subscribe window is 'never connected',
    not a gap — a first connect fires no resync, so freezing there would LOSE
    publishes rather than defer them.
    """
    bus = FakeBus()
    broadcaster = _reconnecting(bus)
    task = await broadcaster.start_reader_task()
    await _wait_for(lambda: broadcaster._backbone_connected)  # session established
    # Last listener leaves: upstream cancels the reader and clears the task slot.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    broadcaster._subscription_task = None
    # Backbone is down when a new listener restarts the reader.
    bus.fail_subscribe_times = 10_000
    task2 = await broadcaster.start_reader_task()
    try:
        await _wait_for(lambda: bus.subscribes >= 2)  # new reader is retrying
        assert not broadcaster.is_in_backbone_gap()  # clean slate: NOT a gap
    finally:
        task2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task2


def _endpoint(
    broadcaster: EventBroadcaster | None,
    notifier: FakeNotifier,
    *,
    freeze: bool = True,
    exempt: Iterable[str] = (),
) -> FreezablePubSubEndpoint:
    return FreezablePubSubEndpoint(
        broadcaster=broadcaster,
        notifier=notifier,
        freeze_on_disconnect=freeze,
        freeze_exempt_topics=exempt,
    )


def _fabricate_gap(broadcaster: ReconnectingBroadcaster) -> asyncio.Task[None]:
    """Put a broadcaster into the mid-gap state without driving a real backbone.

    Put a broadcaster into the mid-gap state (had a session, lost it, reader
    pending) without driving a real backbone.

    Returns the dummy reader task — pass it to ``_unwind_gap`` in the test's
    cleanup.
    """
    dummy = asyncio.get_running_loop().create_task(asyncio.sleep(60))
    broadcaster._subscription_task = dummy
    broadcaster._had_backbone_connection = True
    broadcaster._backbone_connected = False
    # In the real reader every gap opens on a connected -> disconnected edge, which
    # bumps the generation — mirror that so episode accounting sees a distinct gap.
    broadcaster._gap_generation += 1
    return dummy


async def _unwind_gap(dummy: asyncio.Task[None]) -> None:
    """Cancel the fabricated dummy reader task and await it.

    Cancel the fabricated dummy reader task AND await it, so no cancelled
    task outlives the test (pytest-asyncio teardown warnings).
    """
    dummy.cancel()
    with suppress(asyncio.CancelledError):
        await dummy


FREEZING = "Broadcaster backbone gap; freezing publish"
_GAP_WARNING = re.compile(rf"{re.escape(FREEZING)}|Backbone recovered; froze \d+ publish\(es\)")


def _recovered(count: int) -> str:
    return f"Backbone recovered; froze {count} publish(es)"


def _gap_warnings(logs: CapturedRecords) -> list[str]:
    """The WARNING lines that open and close a freeze episode, cut to their leading words.

    The WARNING lines that open and close a freeze episode, in the order
    they were logged, each cut to its leading words.
    """
    return [
        match[0]
        for record in logs.emitted
        if record["level"].name == "WARNING" and (match := _GAP_WARNING.match(record["message"]))
    ]


@pytest.mark.asyncio
async def test_would_freeze_matrix() -> None:
    """Freeze only when: enabled AND ReconnectingBroadcaster AND mid-GAP AND a non-exempt topic.

    Everything else delegates normally.
    """
    bus = FakeBus()
    topics = ["policy_data"]

    # never-started reader -> NOT a gap -> no freeze (healthy idle worker must not drop)
    b = _reconnecting(bus)
    assert _endpoint(b, FakeNotifier()).would_freeze(topics) is False
    # reader running but never yet connected (boot / backbone down from the start) -> no
    # freeze: no resync fires on a FIRST connect, so a frozen publish would be lost.
    dummy = _fabricate_gap(b)
    b._had_backbone_connection = False
    try:
        assert _endpoint(b, FakeNotifier()).would_freeze(topics) is False
        # a real gap (had a session, lost it) -> FREEZE
        b._had_backbone_connection = True
        endpoint = _endpoint(b, FakeNotifier())
        assert endpoint.would_freeze(topics) is True
        assert endpoint.would_freeze("policy_data") is True  # a single topic, unlisted
        assert endpoint.would_freeze(["tenant-a:data:policy_data"]) is True
        # exempt topics keep flowing mid-gap: "__" internals and the explicit exempt set
        assert endpoint.would_freeze(["__opal_stats_server_keepalive"]) is False
        assert _endpoint(b, FakeNotifier(), exempt=["webhook"]).would_freeze(["webhook"]) is False
        # a mixed list containing any non-exempt topic still freezes (consistency wins)
        assert endpoint.would_freeze(["__opal_stats_wakeup", "policy_data"]) is True
        # an EMPTY topic list must not slip past the gate (all([]) is True)
        assert endpoint.would_freeze([]) is True
        assert endpoint.would_freeze(None) is True
        # freeze disabled -> never
        assert _endpoint(b, FakeNotifier(), freeze=False).would_freeze(topics) is False
        # reconnected -> never
        b._backbone_connected = True
        assert _endpoint(b, FakeNotifier()).would_freeze(topics) is False
        b._backbone_connected = False
    finally:
        await _unwind_gap(dummy)
    # no broadcaster (single worker) -> never
    assert _endpoint(None, FakeNotifier()).would_freeze(topics) is False
    # stock (non-reconnecting) broadcaster -> never (legacy drop-on-disconnect path)
    stock = EventBroadcaster(
        "memory://",
        notifier=cast("EventNotifier", FakeNotifier()),
        channel="test",
        broadcast_type=bus.channel_factory,
    )
    assert _endpoint(stock, FakeNotifier()).would_freeze(topics) is False


@pytest.mark.asyncio
async def test_publish_is_suppressed_during_gap() -> None:
    """Mid-gap, a publish is suppressed, with one WARNING per gap and one after it.

    Mid-gap, publish must not deliver to clients at all (notifier
    untouched) and warns on the gap's first frozen publish only; after the
    gap the next publish delivers and warns how many the gap froze, once.
    """
    notifier = FakeNotifier()
    b = _reconnecting(FakeBus())
    dummy = _fabricate_gap(b)
    endpoint = _endpoint(b, notifier)
    try:
        with capture_records() as logs:
            await endpoint.publish(["policy_data"], {"x": 1})
            await endpoint.publish(["policy_data"], {"x": 2})
            assert notifier.notified == []  # frozen: nothing reached the clients
            assert _gap_warnings(logs) == [FREEZING]
            # gap ends -> publish flows again and the gap's count is told once
            b._backbone_connected = True
            await endpoint.publish(["policy_data"], {"x": 3})
            await endpoint.publish(["policy_data"], {"x": 4})
        assert [d for _, d, _ in notifier.notified] == [{"x": 3}, {"x": 4}]
        assert _gap_warnings(logs) == [FREEZING, _recovered(2)]
    finally:
        await _unwind_gap(dummy)


@pytest.mark.asyncio
async def test_exempt_publish_mid_gap_delivers_without_ending_episode() -> None:
    """An exempt publish mid-gap is delivered without ending the freeze episode.

    An exempt (internal/webhook) publish during the gap is delivered but
    must NOT end the freeze episode or log the 'recovered' summary — the gap
    is still open, so the next frozen publish counts in the same episode.
    """
    notifier = FakeNotifier()
    b = _reconnecting(FakeBus())
    dummy = _fabricate_gap(b)
    endpoint = _endpoint(b, notifier, exempt=["webhook"])
    try:
        with capture_records() as logs:
            await endpoint.publish(["policy_data"], {"x": 1})  # frozen
            await endpoint.publish(["webhook"], {"w": 1})  # exempt -> delivered
            await endpoint.publish(["__opal_stats_wakeup"], {"s": 1})  # exempt
            assert [t for t, _, _ in notifier.notified] == [
                ["webhook"],
                ["__opal_stats_wakeup"],
            ]
            await endpoint.publish(["policy_data"], {"x": 2})  # frozen, same gap
            # episode still open: exempt deliveries mid-gap must not end it
            assert _gap_warnings(logs) == [FREEZING]
            b._backbone_connected = True
            await endpoint.publish(["policy_data"], {"x": 3})
        assert _gap_warnings(logs) == [FREEZING, _recovered(2)]
    finally:
        await _unwind_gap(dummy)


@pytest.mark.asyncio
async def test_back_to_back_gaps_get_separate_episodes() -> None:
    """Back-to-back gaps get separate freeze episodes.

    Gap A ends and gap B opens before any out-of-gap publish is delivered
    (recovery itself never publishes — the resync closes client sockets and
    clients refetch): the first frozen publish of gap B must open a FRESH
    episode (flushing A's pending summary), not inherit A's count and log the
    gap-B WARNING at DEBUG.
    """
    notifier = FakeNotifier()
    b = _reconnecting(FakeBus())
    endpoint = _endpoint(b, notifier)
    dummy = _fabricate_gap(b)
    try:
        with capture_records() as logs:
            await endpoint.publish(["policy_data"], {"x": 1})  # frozen in gap A
            await endpoint.publish(["policy_data"], {"x": 2})  # frozen in gap A
            # Gap A recovers, then gap B opens, with NO publish delivered in between —
            # as in the real reader, the connected -> disconnected edge bumps the
            # generation.
            b._backbone_connected = True
            b._backbone_connected = False
            b._gap_generation += 1
            await endpoint.publish(["policy_data"], {"x": 3})  # first freeze of gap B
            # Gap A's count is told as gap B opens, and gap B warns afresh.
            assert _gap_warnings(logs) == [FREEZING, _recovered(2), FREEZING]
            assert notifier.notified == []  # nothing was ever delivered to clients
            b._backbone_connected = True
            await endpoint.publish(["policy_data"], {"x": 4})
        # Fresh episode: gap B froze one publish, not three.
        assert _gap_warnings(logs) == [
            FREEZING,
            _recovered(2),
            FREEZING,
            _recovered(1),
        ]
    finally:
        await _unwind_gap(dummy)


@pytest.mark.asyncio
async def test_publish_delivers_when_not_freezing() -> None:
    """With no broadcaster (nothing to freeze), publish delegates and delivers."""
    notifier = FakeNotifier()
    endpoint = _endpoint(None, notifier)
    await endpoint.publish(["policy_data"], {"x": 1})
    assert notifier.notified
    assert notifier.notified[0][0] == ["policy_data"]


@pytest.mark.asyncio
async def test_notify_alias_is_frozen() -> None:
    """``endpoint.notify`` is frozen like ``publish``.

    The library aliases ``notify = publish`` at class level (binding the
    BASE publish); the subclass must re-bind it or ``endpoint.notify(...)``
    bypasses the freeze gate.
    """
    notifier = FakeNotifier()
    b = _reconnecting(FakeBus())
    dummy = _fabricate_gap(b)
    endpoint = _endpoint(b, notifier)
    try:
        await endpoint.notify(["policy_data"], {"x": 1})
        assert notifier.notified == []  # frozen like publish: no client got it
    finally:
        await _unwind_gap(dummy)


FROZEN_PUBLISHES = "opal_server.broadcast.frozen_publishes"


@pytest.fixture
def frozen_counts(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The ``kind`` tag of each ``opal_server.broadcast.frozen_publishes`` count sent.

    The ``kind`` tag of each ``opal_server.broadcast.frozen_publishes``
    count sent through the metrics facade.
    """
    kinds: list[str | None] = []

    def increment(metric: str, tags: dict[str, str] | None = None) -> None:
        if metric == FROZEN_PUBLISHES:
            kinds.append((tags or {}).get("kind"))

    monkeypatch.setattr(metrics, "increment", increment)
    return kinds


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topics", "kind"),
    [
        pytest.param(["policy_data"], "data", id="data-topic"),
        pytest.param(["policy_data", "policy_data/users"], "data", id="data-topics"),
        pytest.param(["tenant-a:data:policy_data"], "data", id="scope-data-topic"),
        pytest.param(["policy:."], "policy", id="policy-topic"),
        pytest.param(["policy:rbac", "policy:abac"], "policy", id="policy-topics"),
        pytest.param(["tenant-a:policy:."], "policy", id="scope-policy-topic"),
        pytest.param(["policy:.", "policy_data"], "other", id="policy-and-data"),
        pytest.param([], "other", id="no-topics"),
    ],
)
async def test_a_frozen_publish_is_counted_by_kind(
    frozen_counts: list[str | None], topics: list[str], kind: str
) -> None:
    """A frozen publish is counted by its kind.

    Each publish a gap freezes counts once, tagged with what it carried
    as its topics' shape says: an operator alerts on frozen data updates.
    """
    b = _reconnecting(FakeBus())
    dummy = _fabricate_gap(b)
    endpoint = _endpoint(b, FakeNotifier())
    try:
        await endpoint.publish(topics, {"x": 1})
        await endpoint.publish(topics, {"x": 2})
    finally:
        await _unwind_gap(dummy)
    assert frozen_counts == [kind, kind]


@pytest.mark.asyncio
async def test_a_publish_no_gap_freezes_is_not_counted(frozen_counts: list[str | None]) -> None:
    """A publish no gap freezes is not counted.

    Exempt topics mid-gap, any topic outside a gap, and any topic with the
    freeze off are delivered, so none of them counts as frozen.
    """
    notifier = FakeNotifier()
    b = _reconnecting(FakeBus())
    dummy = _fabricate_gap(b)
    try:
        exempting = _endpoint(b, notifier, exempt=["webhook"])
        await exempting.publish(["webhook"], {"w": 1})
        await exempting.publish(["__opal_stats_wakeup"], {"s": 1})
        await _endpoint(b, notifier, freeze=False).publish(["policy_data"], {"x": 1})
        b._backbone_connected = True
        await _endpoint(b, notifier).publish(["policy_data"], {"x": 2})
    finally:
        await _unwind_gap(dummy)
    assert len(notifier.notified) == 4
    assert frozen_counts == []


# --- giving up, and the worker restart it causes -------------------------------


def _worker_broadcaster(bus: FakeBus, backoff_max: float) -> ReconnectingBroadcaster:
    """A new worker's broadcaster with OPAL_BROADCAST_RECONNECT_MAX_RETRIES=1."""
    return ReconnectingBroadcaster(
        "memory://",
        notifier=FakeNotifier(),
        channel="test",
        broadcast_type=bus.channel_factory,
        reconnect_max_retries=1,
        reconnect_backoff_min=0.01,
        reconnect_backoff_max=backoff_max,
    )


@pytest.mark.asyncio
async def test_workers_restart_at_most_once_per_max_backoff_with_the_backbone_down() -> None:
    """Workers restart at most once per maximum backoff with the backbone down.

    Each restart's new worker counts its attempts from 0 and makes its first
    without a backoff, so with one retry and the backbone down, workers that
    gave up at once restarted several times a second.
    """
    bus = FakeBus(fail_connect=True)
    backoff_max = 0.1
    window = 0.5
    loop = asyncio.get_running_loop()
    deadline = loop.time() + window
    restarts = 0
    while loop.time() < deadline:
        broadcaster = _worker_broadcaster(bus, backoff_max)
        task = await broadcaster.start_reader_task()
        await asyncio.wait_for(task, STUCK_AFTER)
        restarts += 1

    assert restarts <= window / backoff_max + 1
    assert bus.connects == restarts


@pytest.mark.asyncio
async def test_a_worker_that_gives_up_early_says_when_it_restarts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _clock(monkeypatch)
    bus = FakeBus(fail_connect=True)
    broadcaster = _worker_broadcaster(bus, backoff_max=AN_HOUR)
    give_up = []

    async def on_give_up() -> None:
        give_up.append(1)

    broadcaster.set_give_up_callback(on_give_up)

    with capture_records() as logs:
        task = await broadcaster.start_reader_task()
        await _wait_for(lambda: starting_with(logs.deployed, "Restarting the worker in"))
        clock.advance(AN_HOUR)
        await asyncio.wait_for(task, STUCK_AFTER)

    [line] = starting_with(logs.deployed, "Restarting the worker in")
    assert line["level"].name == "INFO"
    assert line["message"].endswith(
        "s: while the backbone is down, a worker restarts at most once every "
        "3600s (OPAL_BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS)"
    )
    assert give_up == [1]


@pytest.mark.asyncio
async def test_a_worker_up_longer_than_the_max_backoff_gives_up_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _clock(monkeypatch)
    bus = FakeBus()
    broadcaster = _worker_broadcaster(bus, backoff_max=AN_HOUR)
    give_up = []

    async def on_give_up() -> None:
        give_up.append(1)

    broadcaster.set_give_up_callback(on_give_up)
    task = await broadcaster.start_reader_task()
    await _wait_for(lambda: bus.subscribes == 1)
    await bus.push(["policy_data"], {"x": 1}, notifier_id="other-server")
    clock.advance(AN_HOUR)

    with capture_records() as logs:
        bus.fail_connect = True
        await bus.drop()
        await asyncio.wait_for(task, STUCK_AFTER)

    assert give_up == [1]
    assert bus.connects == 2
    assert not starting_with(logs.emitted, "Restarting the worker in")
