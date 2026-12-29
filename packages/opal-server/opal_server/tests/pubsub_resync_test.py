"""What a worker does with its ``/ws`` clients around a broadcaster backbone gap.

A worker whose broadcaster gave up on the backbone closes its clients with code 1013.

The clients of a worker miss the other workers' publishes during a gap. Once the backbone is
back and the broadcaster sent what it held, the worker closes each client with code 1012
and no reason, as before (``OPAL_BROADCAST_RESYNC_ON_RECONNECT``, on by default): a client
connects again and fetches its policy and data, once for an outage, also one that flaps. A
client that stopped reading, whose close cannot be written, is given up after a while, so the
other clients and the broadcaster's later reconnect hooks do not wait for it. A publish made
during the gap reaches the other workers once the backbone is back, as the
broadcaster held it; with ``OPAL_BROADCAST_FREEZE_ON_DISCONNECT`` on, the server's publishes
freeze instead, and reach no client after the gap either, but only with the resync on. A peer
that leaves with messages it did not acknowledge is counted.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import pytest
import websockets
from fastapi_websocket_pubsub import EventBroadcaster
from opal_common.config import opal_common_config
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.utils import get_authorization_header
from opal_server import pubsub as pubsub_module
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.pubsub import NOTIFY_CHANNEL_CLOSED_METRIC, PubSub
from opal_server.tests.pubsub_reply_timeout_test import _NeverAcknowledges, _scoped_peer
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    TIMEOUT,
    _app,
    _pubsub,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)
from opal_server.tests.shared_backbone import SharedBackbone
from starlette.websockets import WebSocketState
from websockets.asyncio.client import ClientConnection
from websockets.protocol import State

if TYPE_CHECKING:
    from fastapi import WebSocket

# A wait that only the test's move of the loop's clock (LoopClock) ends. Under the hour of the
# clients' tokens, at whose end the server closes their connections on that clock too.
_TEN_MINUTES = 600.0


@pytest.fixture(autouse=True)
def quick_broadcaster(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broadcaster that reconnects and settles within a test's time."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS", 0.01)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", 0.02)


def _worker(backbone: SharedBackbone) -> PubSub:
    pubsub = _pubsub(broadcaster_uri="memory://")
    assert pubsub.broadcaster is not None
    pubsub.broadcaster._broadcast_type = backbone.factory
    return pubsub


def _slow_to_settle(backbone: SharedBackbone, monkeypatch: pytest.MonkeyPatch) -> PubSub:
    """A worker whose broadcaster waits ten minutes after a reconnect before it recovers.

    It then sends what it held, and the worker resyncs its clients without a random wait.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", _TEN_MINUTES)
    pubsub = _worker(backbone)
    # The broadcaster has read the setting; the resync reads it when it runs.
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", 0.0)
    return pubsub


@asynccontextmanager
async def _client(host: str) -> AsyncGenerator[ClientConnection]:
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
    ) as peer:
        yield peer


async def _gap(pubsub: PubSub, backbone: SharedBackbone) -> None:
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    await _wait_for(lambda: broadcaster.is_connected)
    backbone.fault()
    await _wait_for(lambda: broadcaster.in_gap)
    backbone.recover()


async def _received_by_the_clients_of(pubsub: PubSub) -> list[object]:
    """What a subscriber on ``A_DATA`` gets from this worker, in order, as it arrives."""
    received: list[object] = []

    async def record(_subscription: object, data: object) -> None:
        received.append(data)

    await pubsub.notifier.subscribe("clients", [A_DATA], record)
    return received


_WAIT_SETTINGS = (
    "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS",
    "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS",
    "BROADCAST_RESYNC_SETTLE_SECONDS",
)
# Failed attempts after which the waits between them have reached their maximum: 0.5 seconds
# doubles to 5 by the fifth.
_ATTEMPTS_OF_A_LONG_OUTAGE = 6


def _default_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``quick_broadcaster``: the waits of a server whose operator set none of them."""
    for name in _WAIT_SETTINGS:
        monkeypatch.delenv(f"OPAL_{name}", raising=False)
    unset = OpalServerConfig(prefix="OPAL_")
    for name in _WAIT_SETTINGS:
        monkeypatch.setattr(opal_server_config, name, getattr(unset, name))


class _LaterHook:
    """A reconnect hook added after the server's resync.

    The broadcaster runs its reconnect hooks one after the other, so this one runs once the
    resync has ended.
    """

    def __init__(self, broadcaster: EventBroadcaster) -> None:
        self.ran = asyncio.Event()
        broadcaster.on_reconnect(self._run)

    async def _run(self) -> None:
        self.ran.set()


@pytest.mark.asyncio
async def test_after_a_backbone_gap_the_worker_closes_its_clients_with_1012() -> None:
    backbone = SharedBackbone()
    pubsub = _worker(backbone)
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host, _client(host) as first, _client(host) as second:
            await _gap(pubsub, backbone)
            for peer in (first, second):
                await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    for peer in (first, second):
        assert (peer.close_code, peer.close_reason) == (1012, "")
    [line] = starting_with(logs.emitted, "Broadcaster recovered after a gap")
    assert line["level"].name == "WARNING"
    [line] = starting_with(logs.emitted, "Resynced this worker's clients")
    assert line["message"].endswith("closed 2 connection(s)")


class _StopsReading:
    """A ``/ws`` connection whose peer stopped reading, so the server cannot write its close.

    As Starlette's does, its close marks the application's side closed before it waits to write
    the frame; here the wait never ends.
    """

    def __init__(self) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self.closing = asyncio.Event()

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        del code, reason
        self.application_state = WebSocketState.DISCONNECTED
        self.closing.set()
        await asyncio.Event().wait()


class _Connection:
    """A ``/ws`` connection that notes the codes the server closed it with.

    It has no peer, so a test can move the clock on more than once: a peer's keepalive pings
    run on that clock too, and one still unanswered at the next move closes the connection.
    """

    def __init__(self) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self.close_codes: list[int] = []

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        del reason
        self.application_state = WebSocketState.DISCONNECTED
        self.close_codes.append(code)


async def _connected(pubsub: PubSub) -> _Connection:
    connection = _Connection()
    await pubsub.connection_manager.connect(cast("WebSocket", connection))
    return connection


class _LongestWaits:
    """Stands in for ``random`` in the server's pub/sub: each random wait is the longest it can be.

    ``taken`` holds them. The server sleeps right after it took one, before the test runs again.
    """

    def __init__(self) -> None:
        self.taken: list[float] = []

    def uniform(self, _shortest: float, longest: float) -> float:
        self.taken.append(longest)
        return longest


@pytest.mark.asyncio
async def test_a_client_that_stopped_reading_holds_up_neither_the_resync_nor_the_later_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its close is given up after a while: the next clients are closed, and the hooks run.

    The broadcaster runs its reconnect hooks one after the other, and the server's catch-up
    hooks come after the resync.
    """
    clock = LoopClock()
    monkeypatch.setattr(pubsub_module, "CLOSE_TIMEOUT", _TEN_MINUTES)
    backbone = SharedBackbone()
    pubsub = _worker(backbone)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    later = _LaterHook(broadcaster)
    stuck = _StopsReading()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            await pubsub.connection_manager.connect(cast("WebSocket", stuck))
            async with _client(host) as first, _client(host) as second:
                await _gap(pubsub, backbone)
                await asyncio.wait_for(stuck.closing.wait(), TIMEOUT)
                clock.advance(_TEN_MINUTES)
                for peer in (first, second):
                    await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
                await asyncio.wait_for(later.ran.wait(), TIMEOUT)
    for peer in (first, second):
        assert (peer.close_code, peer.close_reason) == (1012, "")
    [line] = starting_with(logs.emitted, "Resynced this worker's clients")
    assert line["message"].endswith("closed 2 connection(s)")


@pytest.mark.asyncio
async def test_a_resync_starts_after_a_random_wait_and_closes_its_clients_one_by_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So the clients of the whole fleet do not all connect again at once.

    The first wait is up to ``OPAL_BROADCAST_RESYNC_SETTLE_SECONDS``.
    """
    clock = LoopClock()
    waits = _LongestWaits()
    between_closes = _TEN_MINUTES / 2
    monkeypatch.setattr(pubsub_module, "random", waits)
    monkeypatch.setattr(pubsub_module, "_RESYNC_CLOSE_INTERVAL_SECONDS", between_closes)
    backbone = SharedBackbone()
    pubsub = _worker(backbone)
    # The broadcaster has read the setting, and settles soon; the resync reads it when it runs.
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", _TEN_MINUTES)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    first, second = await _connected(pubsub), await _connected(pubsub)
    async with broadcaster.get_listening_context():
        await _gap(pubsub, backbone)
        await _wait_for(lambda: waits.taken)
        assert waits.taken == [_TEN_MINUTES]
        assert (first.close_codes, second.close_codes) == ([], [])
        clock.advance(_TEN_MINUTES)
        await _wait_for(lambda: first.close_codes)
        assert waits.taken == [_TEN_MINUTES, between_closes]
        assert (first.close_codes, second.close_codes) == ([1012], [])
        clock.advance(between_closes)
        await _wait_for(lambda: second.close_codes)
    assert (first.close_codes, second.close_codes) == ([1012], [1012])


@pytest.mark.asyncio
async def test_a_worker_whose_broadcaster_gives_up_closes_its_clients_with_1013(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing reads the backbone on that worker any more, so its clients go to another one."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_MAX_RETRIES", 2)
    backbone = SharedBackbone()
    pubsub = _worker(backbone)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    async with _serving(_app(pubsub)) as host, _client(host) as peer:
        await _wait_for(lambda: broadcaster.is_connected)
        backbone.fault()
        await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    assert peer.close_code == 1013


@pytest.mark.asyncio
async def test_with_the_resync_off_the_clients_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", False)
    backbone = SharedBackbone()
    pubsub = _worker(backbone)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    later = _LaterHook(broadcaster)
    async with _serving(_app(pubsub)) as host, _client(host) as peer:
        await _gap(pubsub, backbone)
        await asyncio.wait_for(later.ran.wait(), TIMEOUT)
        # A close the server sent would come before the answer to this ping.
        await asyncio.wait_for(await peer.ping(), TIMEOUT)
        assert peer.state is State.OPEN


@pytest.fixture
def channels_closed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The value of each ``opal_server.pubsub.notify_channel_closed`` count."""
    counted: list[int] = []

    def increment(metric: str, tags: dict[str, str] | None = None, value: int = 1) -> None:
        del tags
        if metric == NOTIFY_CHANNEL_CLOSED_METRIC:
            counted.append(value)

    monkeypatch.setattr(metrics, "increment", increment)
    return counted


@pytest.mark.asyncio
async def test_a_peer_that_leaves_with_messages_unacknowledged_is_counted_once(
    channels_closed: list[int],
) -> None:
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _scoped_peer(host, _NeverAcknowledges()):
                for n in range(3):
                    await pubsub.endpoint.publish([A_DATA], {"n": n})
            await _wait_for(lambda: A_DATA not in _subscribed(pubsub))
            await _wait_for(lambda: channels_closed)
    assert channels_closed == [3]
    [line] = starting_with(logs.emitted, "Pub/sub peer")
    assert line["level"].name == "INFO"
    assert "left with 3 messages unacknowledged" in line["message"]


@pytest.mark.asyncio
async def test_an_outage_that_flaps_before_it_settles_resyncs_the_clients_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backbone comes back and goes again within the settle time: one resync, after it.

    The settle time counts from the last reconnect.
    """
    clock = LoopClock()
    backbone = SharedBackbone()
    pubsub = _slow_to_settle(backbone, monkeypatch)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    client = await _connected(pubsub)
    with capture_records() as logs:
        async with broadcaster.get_listening_context():
            for _ in range(2):
                await _gap(pubsub, backbone)
                await _wait_for(lambda: broadcaster.is_connected)
                clock.advance(_TEN_MINUTES / 2)
                # A resync that did not wait for the settle time would close it within these turns.
                await loop_turns()
                assert client.close_codes == []
            clock.advance(_TEN_MINUTES / 2)
            await _wait_for(lambda: client.close_codes)
            # The recovery of the outage has ended: a second resync would have come before.
            await _wait_for(lambda: broadcaster._recovery is None)
    assert client.close_codes == [1012]
    assert len(starting_with(logs.emitted, "Resynced this worker's clients")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_bytes", [0, 1_000_000], ids=["buffer bounded by size only", "buffer bounded by bytes"]
)
async def test_a_publish_in_an_outage_reaches_the_other_worker_once_the_backbone_is_back(
    monkeypatch: pytest.MonkeyPatch, max_bytes: int
) -> None:
    """The broadcaster holds it, also with ``OPAL_BROADCAST_REPLAY_BUFFER_MAX_BYTES=0``.

    That 0 bounds the buffer by ``OPAL_BROADCAST_REPLAY_BUFFER_SIZE`` only, where the
    library's own 0 turns the buffer off. The freeze is off: it would drop the publish.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_REPLAY_BUFFER_MAX_BYTES", max_bytes)
    monkeypatch.setattr(opal_server_config, "BROADCAST_FREEZE_ON_DISCONNECT", False)
    clock = LoopClock()
    backbone = SharedBackbone()
    publisher = _slow_to_settle(backbone, monkeypatch)
    other = _slow_to_settle(backbone, monkeypatch)
    sender, receiver = publisher.broadcaster, other.broadcaster
    assert sender is not None
    assert receiver is not None
    received = await _received_by_the_clients_of(other)
    async with sender.get_listening_context(), receiver.get_listening_context():
        await _wait_for(lambda: backbone.subscriber_count() == 2)
        await publisher.endpoint.publish([A_DATA], {"update": 1})
        await _wait_for(lambda: len(received) == 1)
        backbone.fault()
        await _wait_for(lambda: sender.in_gap and receiver.in_gap)
        await publisher.endpoint.publish([A_DATA], {"update": 2})
        backbone.recover()
        # The backbone keeps nothing for a worker that is not subscribed again yet.
        await _wait_for(lambda: sender.is_connected and receiver.is_connected)
        clock.advance(_TEN_MINUTES)
        await _wait_for(lambda: len(received) == 2)
    assert received == [{"update": 1}, {"update": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alone", "since_start"),
    [(False, False), (True, False), (True, True)],
    ids=["whole fleet", "publisher alone", "publisher alone since its start"],
)
async def test_a_publish_frozen_in_an_outage_reaches_no_worker_after_it_either(
    *, alone: bool, since_start: bool
) -> None:
    """Its caller was told so and sends it again: a late copy could undo a newer update.

    That holds for every worker's clients, also when only the publisher lost the backbone, or
    could not reach it when it started, and the other worker had no gap.
    """
    backbone = SharedBackbone()
    # The publisher's way to the backbone: its own when it alone loses it.
    lost = SharedBackbone() if alone else backbone
    publisher, other = _worker(lost), _worker(backbone)
    sender, receiver = publisher.broadcaster, other.broadcaster
    assert sender is not None
    assert receiver is not None
    own_clients = await _received_by_the_clients_of(publisher)
    others_clients = await _received_by_the_clients_of(other)
    if since_start:
        lost.fault()
    async with sender.get_listening_context(), receiver.get_listening_context():
        if not since_start:
            await _wait_for(lambda: sender.is_connected and receiver.is_connected)
            lost.fault()
        await _wait_for(lambda: sender.in_gap and (alone or receiver.in_gap))
        await publisher.endpoint.publish([A_DATA], {"update": 1})
        sender._broadcast_type = backbone.factory
        backbone.recover()
        # Both are subscribed again, and have sent what they held.
        await _wait_for(
            lambda: all(
                broadcaster.is_connected and broadcaster._recovery is None
                for broadcaster in (sender, receiver)
            )
        )
        await publisher.endpoint.publish([A_DATA], {"update": 2})
        await _wait_for(lambda: {"update": 2} in own_clients and {"update": 2} in others_clients)
    assert own_clients == [{"update": 2}]
    assert others_clients == [{"update": 2}]
    assert receiver.gap_count == (0 if alone else 1)


@pytest.mark.asyncio
async def test_a_worker_that_does_not_listen_holds_a_publish_in_an_outage() -> None:
    """A worker without clients may not listen: it has no gap, so nothing freezes.

    The other worker gets the publish once the publisher reaches the backbone.
    """
    backbone, lost = SharedBackbone(), SharedBackbone()
    publisher, other = _worker(lost), _worker(backbone)
    sender, receiver = publisher.broadcaster, other.broadcaster
    assert sender is not None
    assert receiver is not None
    received = await _received_by_the_clients_of(other)
    lost.fault()
    async with receiver.get_listening_context():
        await _wait_for(lambda: receiver.is_connected)
        assert publisher.endpoint.would_freeze([A_DATA]) is False
        await publisher.endpoint.publish([A_DATA], {"update": 1})
        assert received == []
        sender._broadcast_type = backbone.factory
        await _wait_for(lambda: received)
    assert received == [{"update": 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize("resync", [True, False], ids=["resync on", "resync off"])
async def test_publishes_freeze_in_a_gap_only_with_the_resync_on(
    monkeypatch: pytest.MonkeyPatch, *, resync: bool
) -> None:
    """A frozen publish is dropped, and the resync is what recovers it.

    So with ``OPAL_BROADCAST_FREEZE_ON_DISCONNECT`` on and the resync off, publishes do not
    freeze, and a WARNING at start says so.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_FREEZE_ON_DISCONNECT", True)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", resync)
    backbone = SharedBackbone()
    with capture_records() as logs:
        pubsub = _worker(backbone)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    async with broadcaster.get_listening_context():
        await _wait_for(lambda: broadcaster.is_connected)
        backbone.fault()
        await _wait_for(lambda: broadcaster.in_gap)
        assert pubsub.endpoint.would_freeze([A_DATA]) is resync
    warnings = starting_with(logs.emitted, "BROADCAST_FREEZE_ON_DISCONNECT is enabled")
    assert [line["level"].name for line in warnings] == ([] if resync else ["WARNING"])


@pytest.mark.asyncio
async def test_the_servers_own_topics_reach_the_other_worker_after_an_outage_by_any_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The webhook trigger and the servers' coordination never freeze, renamed or not.

    The broadcaster holds them during the outage: the leader that a webhook is for may be the
    other worker, and no resync rebuilds the rest.
    """
    topics: list[str] = []
    for config, settings in (
        (
            opal_server_config,
            (
                "POLICY_REPO_WEBHOOK_TOPIC",
                "BROADCAST_KEEPALIVE_TOPIC",
                "STATISTICS_WAKEUP_CHANNEL",
                "STATISTICS_STATE_SYNC_CHANNEL",
                "STATISTICS_SERVER_KEEPALIVE_CHANNEL",
                "SCOPES_PURGE_CHANNEL",
            ),
        ),
        (
            opal_common_config,
            ("STATISTICS_ADD_CLIENT_CHANNEL", "STATISTICS_REMOVE_CLIENT_CHANNEL"),
        ),
    ):
        for setting in settings:
            topics.append(f"renamed {setting}")
            monkeypatch.setattr(config, setting, topics[-1])
    clock = LoopClock()
    backbone = SharedBackbone()
    publisher = _slow_to_settle(backbone, monkeypatch)
    other = _slow_to_settle(backbone, monkeypatch)
    sender, receiver = publisher.broadcaster, other.broadcaster
    assert sender is not None
    assert receiver is not None
    received: list[str] = []

    async def record(_subscription: object, data: str) -> None:
        received.append(data)

    await other.notifier.subscribe("other-worker", topics, record)
    async with sender.get_listening_context(), receiver.get_listening_context():
        backbone.fault()
        await _wait_for(lambda: sender.in_gap and receiver.in_gap)
        assert publisher.endpoint.would_freeze([A_DATA])
        assert [topic for topic in topics if publisher.endpoint.would_freeze([topic])] == []
        for topic in topics:
            await publisher.endpoint.publish([topic], topic)
        assert received == []
        backbone.recover()
        await _wait_for(lambda: sender.is_connected and receiver.is_connected)
        clock.advance(_TEN_MINUTES)
        await _wait_for(lambda: len(received) == len(topics))
    # Each broadcast is delivered in a task of its own, so in any order.
    assert sorted(received) == sorted(topics)


@pytest.mark.asyncio
async def test_with_the_default_settings_an_update_waits_5_seconds_at_most_after_a_long_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An update a worker takes once it is subscribed again reaches the other worker's clients.

    Within 5 seconds, the default OPAL_BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS, also after an
    outage long enough for the waits between the attempts to reach that maximum.
    """
    _default_waits(monkeypatch)
    longest = opal_server_config.BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS
    clock = LoopClock()
    backbone = SharedBackbone()
    publisher, other = _worker(backbone), _worker(backbone)
    # The broadcasters have read the settings; the resync reads its random wait when it runs.
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", 0.0)
    sender, receiver = publisher.broadcaster, other.broadcaster
    assert sender is not None
    assert receiver is not None
    received = await _received_by_the_clients_of(other)
    async with sender.get_listening_context(), receiver.get_listening_context():
        await _wait_for(lambda: backbone.subscriber_count() == 2)
        backbone.fault()
        await _wait_for(lambda: sender.in_gap and receiver.in_gap)
        # Each move of the clock ends the wait of both workers, and each then fails an attempt.
        for _ in range(_ATTEMPTS_OF_A_LONG_OUTAGE):
            attempts = backbone.opened + 2
            clock.advance(longest)
            await _wait_for(lambda attempts=attempts: backbone.opened >= attempts)
        backbone.recover()
        clock.advance(longest)
        await _wait_for(lambda: sender.is_connected and receiver.is_connected)
        # The clock runs on real time, so a longer wait would only make the lines below slow.
        assert sender._settled_at - clock.time() <= 5.0
        await publisher.endpoint.publish([A_DATA], {"update": 1})
        clock.advance(5.0)
        await _wait_for(lambda: received == [{"update": 1}])


@pytest.mark.asyncio
async def test_a_worker_holds_its_broadcasts_as_long_as_a_peer_may_take_to_come_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an outage, and not only for the settle time: the waits between attempts are random.

    A worker whose waits are ten minutes long may subscribe again ten minutes after another.
    The update that one took meanwhile is held until then, and reaches a worker that came back
    five minutes later. Sent after the settle time alone, it would reach no one.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS", _TEN_MINUTES)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", _TEN_MINUTES)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", 0.0)
    clock = LoopClock()
    backbone = SharedBackbone()
    publisher, other = _worker(backbone), _worker(backbone)
    sender, receiver = publisher.broadcaster, other.broadcaster
    assert sender is not None
    assert receiver is not None
    received = await _received_by_the_clients_of(other)
    async with sender.get_listening_context():
        await _gap(publisher, backbone)
        clock.advance(_TEN_MINUTES)
        await _wait_for(lambda: sender.is_connected)
        await publisher.endpoint.publish([A_DATA], {"update": 1})
        clock.advance(_TEN_MINUTES / 2)
        # A broadcaster that waited the settle time alone would send it within these turns.
        await loop_turns()
        async with receiver.get_listening_context():
            await _wait_for(lambda: backbone.subscriber_count() == 2)
            clock.advance(_TEN_MINUTES / 2)
            await _wait_for(lambda: received == [{"update": 1}])
