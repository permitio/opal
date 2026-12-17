"""A ``/ws`` peer past a limit or its reply timeout gets one WARNING and one close.

A ``/ws`` peer past ``OPAL_PUBSUB_CLIENT_MAX_PENDING`` or
``OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES``, or that does not acknowledge within
``OPAL_PUBSUB_CLIENT_REPLY_TIMEOUT``, gets one WARNING and one close per
connection.

The delivery that finds the peer past its limit logs the WARNING and closes
the peer's connection. The deliveries to a peer that has stopped
acknowledging time out together, and the first of them to time out does
the same. A close can take a while (a peer that does not acknowledge may
not read either); until the connection is gone, each later delivery to the
peer is dropped, with no log line and no task, and the later timeouts of
the same connection log nothing and close nothing. The deliveries in flight
then fail on the close, and log nothing at WARNING: the server closed the
connection itself and said why. Nothing about the peer is kept once it is
gone. A new connection of the client is delivered to, and is closed again
if it does not acknowledge either.

The WARNING for a limit keeps its first words, and gives what the peer has
pending, in messages and in bytes, and how long it has been silent: the
seconds since its last acknowledgement, or since the first of its pending
deliveries when it has acknowledged none of them.
"""

import asyncio
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.pubsub import PubSub, _PeerNotifier
from opal_server.tests.git_clone import ManualClock as _Clock
from opal_server.tests.pubsub_reply_timeout_test import (
    NEVER,
    REPLY_TIMEOUT,
    STUCK_AFTER,
    _NeverAcknowledges,
    _scoped_peer,
    _signer,
)
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    _app,
    _peer,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)

if TYPE_CHECKING:
    from fastapi_websocket_pubsub.event_notifier import Subscription
    from fastapi_websocket_rpc.rpc_channel import RpcChannel
    from opal_common.tests.log_capture import CapturedRecords

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

TOPIC = "tenant-a:data:policy_data"
# A message the peer does not acknowledge, 13 bytes as compact JSON.
WAITS = {"ack": False}
# A message the peer acknowledges at once.
ACKS = {"ack": True}
# Either limit lets 3 messages the peer has not acknowledged through, and no more.
LIMITS = {
    "count": {"max_pending": 3, "max_pending_bytes": 1_000_000},
    "bytes": {"max_pending": None, "max_pending_bytes": 3 * 13},
}
FIRST_WORDS = {
    "count": "A pub/sub peer has 3 messages it has not acknowledged; closing its connection",
    "bytes": "A pub/sub peer has 39 bytes it has not acknowledged, and a message "
    "of 13 bytes would take it past 39 bytes "
    "(OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES); closing its connection",
}
# The first words of the WARNING for a peer past a limit.
WARNING = "A pub/sub peer has "
# The first words of the WARNING for a peer whose delivery timed out.
TIMEOUT_WARNING = "A pub/sub peer did not acknowledge a message on topic "
# Beside the limits, what closes a peer.
TIMED_OUT = "reply-timeout"
# What closes a peer, and the first words of its WARNING.
TRIGGERS = {"count": WARNING, "bytes": WARNING, TIMED_OUT: TIMEOUT_WARNING}
# How many messages a test publishes to peers whose deliveries time out.
MESSAGES = 5


class _Channel:
    """A ``/ws`` peer's channel.

    Its close lasts until the test ends it, and the channel is closed after.
    """

    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context: dict[str, Any] = {"claims": {}}
        self.closes = 0
        self.closed = asyncio.Event()
        self.close_ends = asyncio.Event()
        self.received: list[object] = []

    def isClosed(self) -> bool:  # noqa: N802  # the name of the RpcChannel method it stands in for
        return self.closed.is_set()

    async def close(self) -> None:
        self.closes += 1
        await self.close_ends.wait()
        self.closed.set()

    async def send(self, subscription: Subscription, data: object) -> None:
        """The peer acknowledges ``ACKS`` at once.

        Any other message waits for the channel to close and then fails, as the library's call does.
        """
        del subscription  # the peer answers by the message alone
        self.received.append(data)
        if data == ACKS:
            return
        await self.closed.wait()
        msg = "closed before the response"
        raise RpcChannelClosedException(msg)


class _Peer(_Channel):
    """A ``/ws`` peer's channel that acknowledges every message, or none.

    It counts the deliveries to it that timed out. Its close lasts until
    the test ends it, and the channel is closed after.
    """

    def __init__(self, channel_id: str, *, acknowledges: bool = False) -> None:
        super().__init__(channel_id)
        self.acknowledges = acknowledges
        self.timed_out = 0

    @override
    async def send(self, subscription: Subscription, data: object) -> None:
        if self.acknowledges:
            self.received.append(data)
            return
        try:
            await super().send(subscription, data)
        except asyncio.CancelledError:
            self.timed_out += 1
            raise


class _DeafPeer(_Peer):
    """A peer whose deliveries do not end when its channel closes: they time out.

    A peer whose deliveries do not end when its channel closes: they time
    out, as a delivery does whose reply timeout runs out as the peer's
    connection goes.
    """

    @override
    async def send(self, subscription: Subscription, data: object) -> None:
        del subscription  # the peer answers no message
        self.received.append(data)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.timed_out += 1
            raise


def _rpc(channel: _Channel) -> RpcChannel:
    """``channel`` as the notifier takes it."""
    return cast("RpcChannel", channel)


def _notifier(trigger: str, clock: _Clock | None = None) -> _PeerNotifier:
    """A notifier that closes a peer past ``trigger``.

    A notifier that closes a peer past ``trigger``: a limit of ``LIMITS``,
    with no reply timeout, or the reply timeout, with no limit.
    """
    if trigger == TIMED_OUT:
        return _PeerNotifier(reply_timeout=REPLY_TIMEOUT, max_pending=None)
    return _PeerNotifier(reply_timeout=None, clock=clock or _Clock(), **LIMITS[trigger])


async def _subscribed_peer(
    notifier: _PeerNotifier, channel_id: str, subscriber_id: str
) -> _Channel:
    channel = _Channel(channel_id)
    await notifier.subscribe(subscriber_id, [TOPIC], channel.send, _rpc(channel))
    return channel


async def _on_topic(notifier: _PeerNotifier, peer: _Peer) -> _Peer:
    await notifier.subscribe(peer.id, [TOPIC], peer.send, _rpc(peer))
    return peer


async def _past_its_limit(notifier: _PeerNotifier, channel_id: str, subscriber_id: str) -> _Channel:
    """A peer with as many messages it has not acknowledged as its limit lets through.

    A peer with as many messages it has not acknowledged as its limit lets
    through: the next delivery to it is past the limit.
    """
    channel = await _subscribed_peer(notifier, channel_id, subscriber_id)
    for _ in range(3):
        await notifier.notify([TOPIC], WAITS)
    return channel


async def _deliveries_time_out(
    notifier: _PeerNotifier, loop_clock: LoopClock, *silent: _Peer
) -> None:
    """Publish ``MESSAGES`` messages and let the reply timeout run out for the ``silent`` peers.

    Publish ``MESSAGES`` messages, and once each has reached each of the
    ``silent`` peers, let the reply timeout run out. Return when each of those
    deliveries has timed out and is off its peer's pending count.

    A delivery that ends is taken off the pending count by its task's done
    callback, which the loop runs on its next turn.
    """
    for n in range(MESSAGES):
        await notifier.notify([TOPIC], {"n": n})
    await _received(MESSAGES, *silent)
    loop_clock.advance(REPLY_TIMEOUT)
    await _wait_for(lambda: all(peer.timed_out == MESSAGES for peer in silent), STUCK_AFTER)
    await asyncio.sleep(0)


async def _received(messages: int, *peers: _Channel) -> None:
    """Wait until each of ``peers`` has been sent ``messages`` messages."""
    await _wait_for(lambda: all(len(peer.received) == messages for peer in peers), STUCK_AFTER)


async def _past(
    trigger: str, notifier: _PeerNotifier, loop_clock: LoopClock, *silent: _Peer
) -> None:
    """Deliver to the ``silent`` peers until each is past ``trigger``.

    Deliver to the ``silent`` peers until each is past ``trigger``: 50
    deliveries past the 3 a limit lets through, or ``MESSAGES`` deliveries
    that time out.
    """
    if trigger == TIMED_OUT:
        await _deliveries_time_out(notifier, loop_clock, *silent)
        return
    for _ in range(3 + 50):
        await notifier.notify([TOPIC], WAITS)
        await asyncio.sleep(0)


async def _gone(notifier: _PeerNotifier, *channels: _Channel) -> None:
    """Close each channel, wait for its deliveries to end, and forget it.

    Close each channel (ending a close under way), wait for its
    deliveries to end, and forget it, as the ``/ws`` endpoint does when a
    peer's connection is gone.
    """
    for channel in channels:
        channel.close_ends.set()
        if channel.closes == 0:
            await channel.close()
        rpc = _rpc(channel)
        await _wait_for(lambda rpc=rpc: notifier.pending(rpc) == 0, STUCK_AFTER)
        await notifier.forget_channel(rpc)
    await _wait_for(lambda: not notifier._tasks, STUCK_AFTER)


def _warnings(logs: CapturedRecords, first_words: str = WARNING) -> list[dict[str, Any]]:
    return starting_with(logs.emitted, first_words)


def _every_warning(logs: CapturedRecords) -> list[str]:
    """The message of every WARNING logged."""
    return [r["message"] for r in logs.emitted if r["level"].name == "WARNING"]


def _kept(notifier: _PeerNotifier, channel_id: str) -> list[str]:
    """The notifier's fields that still hold ``channel_id``, as a key, a member or a value.

    Left out: the memory of subscribers that left with messages pending,
    which keeps each for a minute to log it once
    (``pubsub_closed_subscriber_logging_test``). A ``/ws`` peer's
    subscriber id is its channel's id.
    """
    kept = []
    for name, value in vars(notifier).items():
        if name == "_closed_subscribers":
            continue
        if isinstance(value, dict):
            held = channel_id in value or channel_id in value.values()
        elif isinstance(value, set):
            held = channel_id in value
        else:
            continue
        if held:
            kept.append(name)
    return kept


# --- one WARNING and one close --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_fifty_deliveries_past_the_limit_are_one_warning_and_one_close(limit: str) -> None:
    """Fifty deliveries past the limit are one WARNING and one close.

    The deliveries in flight then fail on the close; the server closed the
    connection itself and said why, so they log no WARNING of their own.
    """
    notifier = _notifier(limit)
    channel = await _past_its_limit(notifier, "channel-1", "subscriber-1")

    with capture_records() as logs:
        await notifier.notify([TOPIC], WAITS)
        # The close starts, and is under way during the later deliveries.
        await asyncio.sleep(0)
        tasks = len(asyncio.all_tasks())
        for _ in range(49):
            await notifier.notify([TOPIC], WAITS)
            await asyncio.sleep(0)
        tasks_added = len(asyncio.all_tasks()) - tasks
        await _gone(notifier, channel)

    (warning,) = _warnings(logs)
    assert _every_warning(logs) == [warning["message"]]
    assert channel.closes == 1
    assert tasks_added == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_a_peer_that_leaves_while_its_close_is_under_way_gets_one_warning(limit: str) -> None:
    """A peer that leaves while its close is under way gets one WARNING.

    The peer's connection goes before the server's close ends: the
    ``/ws`` endpoint marks the channel closed and forgets it, and only then
    do the deliveries in flight fail.
    """
    notifier = _notifier(limit)
    channel = await _past_its_limit(notifier, "channel-1", "subscriber-1")

    with capture_records() as logs:
        await notifier.notify([TOPIC], WAITS)
        await asyncio.sleep(0)
        channel.closed.set()
        await notifier.forget_channel(_rpc(channel))
        await _gone(notifier, channel)

    (warning,) = _warnings(logs)
    assert _every_warning(logs) == [warning["message"]]
    assert channel.closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", TRIGGERS)
async def test_each_peer_past_its_limit_gets_its_own_warning_and_close(trigger: str) -> None:
    loop_clock = LoopClock()
    notifier = _notifier(trigger)
    first = await _on_topic(notifier, _Peer("channel-1"))
    second = await _on_topic(notifier, _Peer("channel-2"))

    with capture_records() as logs:
        await _past(trigger, notifier, loop_clock, first, second)

    assert len(_warnings(logs, TRIGGERS[trigger])) == 2
    assert (first.closes, second.closes) == (1, 1)
    await _gone(notifier, first, second)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_once_the_peer_is_gone_nothing_is_kept_and_a_new_peer_gets_messages(
    limit: str,
) -> None:
    notifier = _notifier(limit)
    channel = await _past_its_limit(notifier, "channel-1", "subscriber-1")
    await notifier.notify([TOPIC], WAITS)
    await asyncio.sleep(0)
    assert channel.closes == 1

    await _gone(notifier, channel)
    assert _kept(notifier, "channel-1") == []

    new = await _subscribed_peer(notifier, "channel-2", "subscriber-2")
    with capture_records() as logs:
        for _ in range(5):
            await notifier.notify([TOPIC], ACKS)
            await _wait_for(lambda: notifier.pending(_rpc(new)) == 0, STUCK_AFTER)
    assert new.received == [ACKS] * 5
    assert not _warnings(logs)
    assert new.closes == 0
    await _gone(notifier, new)
    assert _kept(notifier, "channel-2") == []


# --- one WARNING and one close, past the reply timeout --------------------------------


@pytest.mark.asyncio
async def test_five_deliveries_that_time_out_are_one_warning_and_one_close() -> None:
    loop_clock = LoopClock()
    notifier = _notifier(TIMED_OUT)
    peer = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, loop_clock, peer)

    assert len(peer.received) == MESSAGES
    assert (len(_warnings(logs, TIMEOUT_WARNING)), peer.closes) == (1, 1)
    (warning,) = _warnings(logs, TIMEOUT_WARNING)
    assert warning["level"].name == "WARNING"
    assert warning["message"] == (
        f"{TIMEOUT_WARNING}{TOPIC} within {REPLY_TIMEOUT} seconds; closing its connection"
    )
    await _gone(notifier, peer)


@pytest.mark.asyncio
async def test_deliveries_in_flight_at_a_timeout_close_log_no_warning_of_their_own() -> None:
    """Deliveries in flight at a timeout close log no WARNING of their own.

    Deliveries sent after the first one are still within their reply
    timeout when it closes the connection; they fail on the close, and the
    server, which closed the connection itself, has said why.
    """
    loop_clock = LoopClock()
    notifier = _notifier(TIMED_OUT)
    peer = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        await notifier.notify([TOPIC], {"n": 0})
        await _received(1, peer)
        loop_clock.advance(REPLY_TIMEOUT / 2)
        for n in range(1, MESSAGES):
            await notifier.notify([TOPIC], {"n": n})
        await _received(MESSAGES, peer)
        loop_clock.advance(REPLY_TIMEOUT / 2)
        await _wait_for(lambda: peer.closes == 1, STUCK_AFTER)
        await _gone(notifier, peer)

    (warning,) = _warnings(logs, TIMEOUT_WARNING)
    assert _every_warning(logs) == [warning["message"]]
    assert peer.timed_out == 1


@pytest.mark.asyncio
async def test_deliveries_to_a_peer_closing_after_a_timeout_are_skipped() -> None:
    loop_clock = LoopClock()
    notifier = _notifier(TIMED_OUT)
    peer = await _on_topic(notifier, _Peer("channel-1"))
    await _deliveries_time_out(notifier, loop_clock, peer)
    pending = notifier.pending(_rpc(peer))

    with capture_records() as logs:
        tasks = len(asyncio.all_tasks())
        for n in range(MESSAGES):
            await notifier.notify([TOPIC], {"n": n})
            await asyncio.sleep(0)
        tasks_added = len(asyncio.all_tasks()) - tasks

    assert len(peer.received) == MESSAGES
    assert notifier.pending(_rpc(peer)) == pending
    assert tasks_added == 0
    assert not _warnings(logs, TIMEOUT_WARNING)
    assert peer.closes == 1
    await _gone(notifier, peer)


@pytest.mark.asyncio
async def test_a_peer_that_acknowledges_gets_all_five_beside_one_that_does_not() -> None:
    loop_clock = LoopClock()
    notifier = _notifier(TIMED_OUT)
    silent = await _on_topic(notifier, _Peer("channel-1"))
    acknowledging = await _on_topic(notifier, _Peer("channel-2", acknowledges=True))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, loop_clock, silent)

    assert acknowledging.received == [{"n": n} for n in range(MESSAGES)]
    assert acknowledging.closes == 0
    assert notifier.pending(_rpc(acknowledging)) == 0
    assert (len(_warnings(logs, TIMEOUT_WARNING)), silent.closes) == (1, 1)
    await _gone(notifier, silent, acknowledging)


@pytest.mark.asyncio
async def test_a_new_connection_after_the_close_is_delivered_to_and_closed_again() -> None:
    """A new connection after the close is delivered to, and closed again.

    Each connection of a client has a channel of its own, and the server
    forgets the closed one when it is gone.
    """
    loop_clock = LoopClock()
    notifier = _notifier(TIMED_OUT)
    first = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, loop_clock, first)
        await _gone(notifier, first)
        assert _kept(notifier, "channel-1") == []

        again = await _on_topic(notifier, _Peer("channel-2"))
        await _deliveries_time_out(notifier, loop_clock, again)

    assert again.received == [{"n": n} for n in range(MESSAGES)]
    assert (first.closes, again.closes) == (1, 1)
    assert len(_warnings(logs, TIMEOUT_WARNING)) == 2
    await _gone(notifier, again)
    assert _kept(notifier, "channel-2") == []


@pytest.mark.asyncio
async def test_a_peer_closed_past_its_limit_logs_no_timeout_for_deliveries_in_flight() -> None:
    """A peer closed past its limit logs no timeout for its deliveries in flight.

    The limit and the reply timeout share the mark: one WARNING and one
    close for the connection, whichever comes first.
    """
    loop_clock = LoopClock()
    notifier = _PeerNotifier(reply_timeout=REPLY_TIMEOUT, max_pending=3)
    peer = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        for n in range(3 + 1):
            await notifier.notify([TOPIC], {"n": n})
        await _received(3, peer)
        loop_clock.advance(REPLY_TIMEOUT)
        await _wait_for(lambda: peer.timed_out == 3, STUCK_AFTER)

    assert len(_warnings(logs)) == 1
    assert not _warnings(logs, TIMEOUT_WARNING)
    assert peer.closes == 1
    await _gone(notifier, peer)


@pytest.mark.asyncio
async def test_a_timeout_after_the_connection_is_gone_logs_nothing_and_keeps_nothing() -> None:
    """A timeout after the connection is gone logs nothing and keeps nothing.

    The server marks a channel closed before it forgets it; a delivery
    that times out after that finds the channel closed.
    """
    loop_clock = LoopClock()
    notifier = _notifier(TIMED_OUT)
    peer = await _on_topic(notifier, _DeafPeer("channel-1"))
    await notifier.notify([TOPIC], {"n": 0})
    await _received(1, peer)
    peer.closed.set()
    await notifier.forget_channel(_rpc(peer))

    with capture_records() as logs:
        loop_clock.advance(REPLY_TIMEOUT)
        await _wait_for(lambda: peer.timed_out == 1, STUCK_AFTER)
        await _wait_for(lambda: not notifier._tasks, STUCK_AFTER)

    assert not _warnings(logs, TIMEOUT_WARNING)
    assert peer.closes == 0
    assert _kept(notifier, "channel-1") == []


# --- what the WARNING says ------------------------------------------------------------


async def _warning_at_the_breach(notifier: _PeerNotifier) -> dict[str, Any]:
    with capture_records() as logs:
        await notifier.notify([TOPIC], WAITS)
    (warning,) = _warnings(logs)
    assert warning["level"].name == "WARNING"
    return warning


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_the_warning_gives_the_seconds_since_the_last_acknowledgement(limit: str) -> None:
    clock = _Clock()
    notifier = _notifier(limit, clock)
    channel = await _subscribed_peer(notifier, "channel-1", "subscriber-1")
    await notifier.notify([TOPIC], WAITS)
    clock.now += 5
    await notifier.notify([TOPIC], ACKS)
    await _wait_for(lambda: notifier.pending(_rpc(channel)) == 1, STUCK_AFTER)
    clock.now += 5
    await notifier.notify([TOPIC], WAITS)
    await notifier.notify([TOPIC], WAITS)
    clock.now += 20

    warning = await _warning_at_the_breach(notifier)

    assert warning["message"].startswith(FIRST_WORDS[limit])
    assert "(3 messages and 39 bytes pending; silent for 25.0 seconds)" in (warning["message"])
    fields = warning["extra"]
    assert (fields["pending"], fields["pending_bytes"]) == (3, 39)
    assert fields["silent_seconds"] == 25.0
    await _gone(notifier, channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_a_peer_that_never_acknowledged_is_silent_from_its_first_pending_message(
    limit: str,
) -> None:
    clock = _Clock()
    notifier = _notifier(limit, clock)
    channel = await _subscribed_peer(notifier, "channel-1", "subscriber-1")
    for _ in range(3):
        await notifier.notify([TOPIC], WAITS)
        clock.now += 10
    clock.now += 12

    warning = await _warning_at_the_breach(notifier)

    assert warning["extra"]["silent_seconds"] == 42.0
    await _gone(notifier, channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_a_burst_to_a_peer_with_nothing_pending_is_not_counted_as_silence(limit: str) -> None:
    """A burst to a peer with nothing pending is not counted as silence.

    A peer that acknowledged everything owes nothing while it waits for
    the next message: a burst past its limit is not a silent peer.
    """
    clock = _Clock()
    notifier = _notifier(limit, clock)
    channel = await _subscribed_peer(notifier, "channel-1", "subscriber-1")
    await notifier.notify([TOPIC], ACKS)
    await _wait_for(lambda: notifier.pending(_rpc(channel)) == 0, STUCK_AFTER)
    clock.now += 3600
    for _ in range(3):
        await notifier.notify([TOPIC], WAITS)

    warning = await _warning_at_the_breach(notifier)

    assert warning["extra"]["silent_seconds"] == 0.0
    await _gone(notifier, channel)


@pytest.mark.asyncio
async def test_with_no_byte_limit_the_warning_says_its_bytes_are_not_counted() -> None:
    clock = _Clock()
    notifier = _PeerNotifier(reply_timeout=None, max_pending=3, clock=clock)
    channel = await _past_its_limit(notifier, "channel-1", "subscriber-1")
    clock.now += 7

    warning = await _warning_at_the_breach(notifier)

    assert warning["message"] == (
        f"{FIRST_WORDS['count']} (3 messages pending, bytes not counted; silent for 7.0 seconds)"
    )
    assert warning["extra"]["pending_bytes"] is None
    await _gone(notifier, channel)


# --- end to end -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "messages", "says"),
    [
        pytest.param(
            {"client_reply_timeout": NEVER, "client_max_pending": 3},
            3 + 50,
            "A pub/sub peer has 3 messages it has not acknowledged",
            id="count",
        ),
        pytest.param(
            {"client_reply_timeout": REPLY_TIMEOUT},
            MESSAGES,
            f"{TIMEOUT_WARNING}{A_DATA}",
            id=TIMED_OUT,
        ),
    ],
)
async def test_a_silent_opal_peer_is_one_warning_per_connection_and_can_come_back(
    limits: dict[str, Any], messages: int, says: str
) -> None:
    """A silent OPAL peer is one WARNING per connection, and can come back.

    Two connections in turn that acknowledge nothing, each sent
    ``messages`` and then left for ``REPLY_TIMEOUT``, then one that
    acknowledges. The bytes limit end to end is in
    ``pubsub_pending_bytes_test``.
    """
    loop_clock = LoopClock()
    pubsub = PubSub(signer=_signer(), **limits)
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            for _ in range(2):
                async with _scoped_peer(host, _NeverAcknowledges()):
                    (channel_id,) = pubsub.notifier._channel_subscribers
                    for n in range(messages):
                        await pubsub.endpoint.publish([A_DATA], {"n": n})
                    # Each delivery's task has started, and its time is running.
                    await asyncio.sleep(0)
                    loop_clock.advance(REPLY_TIMEOUT)
                    await _wait_for(lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER)
                await _wait_for(
                    lambda channel_id=channel_id: not _kept(pubsub.notifier, channel_id),
                    STUCK_AFTER,
                )
            token = _token(allowed_scopes=["tenant-a"])
            async with _peer(host, token, [A_DATA]) as peer:
                await pubsub.endpoint.publish([A_DATA], ACKS)
                assert await peer.topics_up_to(A_DATA) == [A_DATA]
    lines = [line for line in logs.text if "WARNING" in line]
    assert len(lines) == 2, lines
    assert all(says in line for line in lines)
