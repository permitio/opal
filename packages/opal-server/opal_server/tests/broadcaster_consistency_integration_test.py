"""Multi-instance consistency tests for the resilient broadcaster.

These wire two independent ``ReconnectingBroadcaster`` instances (modelling two
OPAL server workers/pods) to a single shared in-memory backbone with NOTIFY-like
semantics (only currently-subscribed peers receive a publish) and fault injection.
They assert the property that matters operationally: after a backbone outage during
which an update is published, **all instances converge to the same state** — via the
replay buffer (B) when possible, and via the resync hook (A) when delivery could not
be guaranteed.
"""

import asyncio
import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self

import pytest
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    WebSocketRpcEventNotifier,
)
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import pubsub_resilience
from opal_server.pubsub_resilience import ReconnectingBroadcaster

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi_websocket_pubsub.event_broadcaster import EventBroadcasterContextManager
    from fastapi_websocket_pubsub.event_notifier import Subscription

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

CHANNEL = "EventNotifier"
_CLOSED = object()


class _Event:
    def __init__(self, message: str) -> None:
        self.message = message


class InMemoryBackbone:
    """A tiny stand-in for the broadcaster.Broadcast backbone, shared by all channel instances.

    Like Postgres LISTEN/NOTIFY: a publish only reaches peers that are
    subscribed at that moment; nothing is queued for absent peers.
    """

    def __init__(self) -> None:
        self.faulted = False
        self._subscribers: dict[str, set[asyncio.Queue[object]]] = {}

    def factory(self, _url: str) -> _Channel:
        return _Channel(self)

    def subscriber_count(self, channel: str = CHANNEL) -> int:
        return len(self._subscribers.get(channel, ()))

    def fault(self) -> None:
        self.faulted = True
        for queues in self._subscribers.values():
            for queue in list(queues):
                queue.put_nowait(_CLOSED)

    def recover(self) -> None:
        self.faulted = False

    def _subscribe(self, channel: str, queue: asyncio.Queue[object]) -> None:
        self._subscribers.setdefault(channel, set()).add(queue)

    def _unsubscribe(self, channel: str, queue: asyncio.Queue[object]) -> None:
        self._subscribers.get(channel, set()).discard(queue)

    def _deliver(self, channel: str, message: str) -> None:
        for queue in list(self._subscribers.get(channel, ())):
            queue.put_nowait(_Event(message))


class _Channel:
    def __init__(self, bus: InMemoryBackbone) -> None:
        self._bus = bus

    async def connect(self) -> None:
        if self._bus.faulted:
            msg = "backbone down"
            raise ConnectionError(msg)

    async def disconnect(self) -> None:
        pass

    async def __aenter__(self) -> Self:
        if self._bus.faulted:
            msg = "backbone down"
            raise ConnectionError(msg)
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def publish(self, channel: str, message: str) -> None:
        if self._bus.faulted:
            msg = "backbone down"
            raise ConnectionError(msg)
        self._bus._deliver(channel, message)

    def subscribe(self, channel: str) -> _Subscription:
        return _Subscription(self._bus, channel)


class _Subscription:
    def __init__(self, bus: InMemoryBackbone, channel: str) -> None:
        self._bus = bus
        self._channel = channel
        self._queue: asyncio.Queue[object] = asyncio.Queue()

    async def __aenter__(self) -> _Subscriber:
        self._bus._subscribe(self._channel, self._queue)
        return _Subscriber(self._queue)

    async def __aexit__(self, *exc: object) -> bool:
        self._bus._unsubscribe(self._channel, self._queue)
        return False


class _Subscriber:
    def __init__(self, queue: asyncio.Queue[object]) -> None:
        self._queue = queue

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> object:
        item = await self._queue.get()
        if item is _CLOSED:
            raise StopAsyncIteration
        return item


class Instance:
    """One server worker: its own notifier, reconnecting broadcaster and a recorder.

    The recorder stands in for 'the state this worker's clients would have received'.
    """

    def __init__(self, bus: InMemoryBackbone, name: str, **broadcaster_kwargs: Any) -> None:
        self.name = name
        self.notifier = WebSocketRpcEventNotifier()
        self.broadcaster = ReconnectingBroadcaster(
            "memory://",
            notifier=self.notifier,
            channel=CHANNEL,
            broadcast_type=bus.factory,
            reconnect_backoff_min=0.01,
            reconnect_backoff_max=0.02,
            **broadcaster_kwargs,
        )
        self.store: list[tuple[str, object]] = []
        self._reader: asyncio.Task[None] | None = None
        self._listen_ctx: EventBroadcasterContextManager | None = None

    async def start(self) -> None:
        async def record(subscription: Subscription, data: object) -> None:
            self.store.append((subscription.topic, data))

        await self.notifier.subscribe(f"{self.name}-store", ALL_TOPICS, record)
        # Share this worker's local notifications with the backbone, and listen.
        await self.broadcaster._subscribe_to_all_topics()
        # Hold a listening context like a connected client would, so the reader is tied
        # to a non-zero listener count (as in production) and the recovery pin cannot
        # cancel it when that pin releases.
        listen_ctx = self.broadcaster.get_listening_context()
        self._listen_ctx = listen_ctx
        await listen_ctx.__aenter__()
        self._reader = self.broadcaster.get_reader_task()

    async def publish(self, topic: str, data: object) -> None:
        await self.notifier.notify([topic], data, notifier_id=f"{self.name}-publisher")

    async def stop(self) -> None:
        if self._listen_ctx is not None:
            with contextlib.suppress(Exception):
                await self._listen_ctx.__aexit__(None, None, None)
            self._listen_ctx = None
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader


async def _wait_for(predicate: Callable[[], object], within: float = 30.0) -> None:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + within
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    msg = "condition not met within timeout"
    raise AssertionError(msg)


@pytest.mark.asyncio
async def test_instances_converge_after_backbone_outage() -> None:
    """An update published while the backbone is DOWN reaches the other instance later.

    It must reach the other instance once the backbone recovers (replay
    buffer path).
    """
    bus = InMemoryBackbone()
    a = Instance(bus, "A", resync_settle_seconds=0.05, replay_buffer_size=100)
    b = Instance(bus, "B", resync_settle_seconds=0.05, replay_buffer_size=100)
    await a.start()
    await b.start()
    try:
        await _wait_for(lambda: bus.subscriber_count() == 2)

        # Baseline: while connected, an update on A reaches B.
        await a.publish("policy_data", {"u": 1})
        await _wait_for(lambda: ("policy_data", {"u": 1}) in b.store)

        # Backbone drops; readers lose their subscriptions.
        bus.fault()
        await _wait_for(lambda: bus.subscriber_count() == 0)

        # Update during the outage: A's local store sees it, B does not (yet).
        await a.publish("policy_data", {"u": 2})
        await _wait_for(lambda: ("policy_data", {"u": 2}) in a.store)
        # A's broadcast of it has failed, and is held for the replay.
        await _wait_for(lambda: a.broadcaster._outbound_buffer)
        assert ("policy_data", {"u": 2}) not in b.store  # inconsistent *during* outage

        # Backbone recovers: A replays the buffered update; B converges.
        bus.recover()
        await _wait_for(lambda: ("policy_data", {"u": 2}) in b.store)

        # CONSISTENCY: both instances now hold the same updates.
        for store in (a.store, b.store):
            assert ("policy_data", {"u": 1}) in store
            assert ("policy_data", {"u": 2}) in store
    finally:
        await a.stop()
        await b.stop()


@pytest.mark.asyncio
async def test_resync_is_single_flight_across_a_flap_during_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second disconnect during the settle window spawns no second concurrent recovery.

    A second concurrent recovery would corrupt the buffer / double-resync.

    Under the single-flight rerun semantics (F2) the second gap, landing while the
    first recovery is still in its settle sleep, requests exactly one rerun: the hook
    fires once for the gap and once for the rerun (2), never three concurrent
    recoveries, and never zero (F8 — the old ``<= 2`` assertion passed even with 0).
    """
    # The clock of the loop's sleeps and of the broadcaster's own readings.
    clock = LoopClock()
    monkeypatch.setattr(pubsub_resilience, "time", SimpleNamespace(monotonic=clock.time))
    bus = InMemoryBackbone()
    # A settle that ends only once the test moves the clock past it, so the second
    # gap lands while the first recovery is still pending.
    settle = 3600
    a = Instance(bus, "A", resync_settle_seconds=settle, replay_buffer_size=100)
    calls: list[int] = []

    async def on_reconnect() -> None:
        calls.append(1)

    a.broadcaster.set_reconnect_callback(on_reconnect)
    await a.start()
    try:
        await _wait_for(lambda: bus.subscriber_count() == 1)
        # First gap.
        bus.fault()
        await _wait_for(lambda: bus.subscriber_count() == 0)
        bus.recover()
        await _wait_for(lambda: bus.subscriber_count() == 1)
        # Second gap while the first recovery is still inside its settle sleep.
        bus.fault()
        await _wait_for(lambda: bus.subscriber_count() == 0)
        bus.recover()
        await _wait_for(lambda: bus.subscriber_count() == 1)
        # The first settle ends: the hook fires once, as the overlapping flap started
        # no concurrent recovery.
        await loop_turns()
        clock.advance(settle)
        await _wait_for(lambda: calls)
        assert len(calls) == 1
        # The rerun for the in-settle gap settles again, fires, and is the only one.
        await loop_turns()
        clock.advance(settle)
        recovery = a.broadcaster._recovery_task
        assert recovery is not None
        await _wait_for(recovery.done)
        assert len(calls) == 2
        # The rerun flag is cleared once the recovery loop drains.
        assert a.broadcaster._recovery_rerun_requested is False
    finally:
        await a.stop()
