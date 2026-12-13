"""A ``/ws`` peer past ``OPAL_PUBSUB_CLIENT_MAX_PENDING`` or
``OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES`` gets one WARNING and one close.

The delivery that finds the peer past its limit logs the WARNING and closes
the peer's connection. A close can take a while (a peer that does not
acknowledge may not read either); until the connection is gone, each later
delivery to the peer is dropped, with no log line and no task. The
deliveries in flight then fail on the close, and log nothing at WARNING:
the server closed the connection itself and said why. Nothing about the
peer is kept once it is gone.

The WARNING keeps its first words, and gives what the peer has pending, in
messages and in bytes, and how long it has been silent: the seconds since
its last acknowledgement, or since the first of its pending deliveries when
it has acknowledged none of them.
"""

import asyncio
from typing import Any, Dict, List, Optional

import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.pubsub import PubSub, _PeerNotifier
from opal_server.tests.pubsub_reply_timeout_test import (
    NEVER,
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

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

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
    "count": "A pub/sub peer has 3 messages it has not acknowledged; "
    "closing its connection",
    "bytes": "A pub/sub peer has 39 bytes it has not acknowledged, and a message "
    "of 13 bytes would take it past 39 bytes "
    "(OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES); closing its connection",
}
WARNING = "A pub/sub peer has "


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Channel:
    """A ``/ws`` peer's channel. Its close lasts until the test ends it, and
    the channel is closed after."""

    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context: Dict[str, Any] = {"claims": {}}
        self.closes = 0
        self.closed = asyncio.Event()
        self.close_ends = asyncio.Event()
        self.received: List[Any] = []

    def isClosed(self) -> bool:
        return self.closed.is_set()

    async def close(self) -> None:
        self.closes += 1
        await self.close_ends.wait()
        self.closed.set()

    async def send(self, subscription: Subscription, data: Any) -> None:
        """The peer acknowledges ``ACKS`` at once. Any other message waits
        for the channel to close and then fails, as the library's call
        does."""
        self.received.append(data)
        if data == ACKS:
            return
        await self.closed.wait()
        raise RpcChannelClosedException("closed before the response")


def _notifier(limit: str, clock: Optional[_Clock] = None) -> _PeerNotifier:
    return _PeerNotifier(reply_timeout=None, clock=clock or _Clock(), **LIMITS[limit])


async def _subscribed_peer(
    notifier: _PeerNotifier, channel_id: str, subscriber_id: str
) -> _Channel:
    channel = _Channel(channel_id)
    await notifier.subscribe(subscriber_id, [TOPIC], channel.send, channel)
    return channel


async def _past_its_limit(
    notifier: _PeerNotifier, channel_id: str, subscriber_id: str
) -> _Channel:
    """A peer with as many messages it has not acknowledged as its limit lets
    through: the next delivery to it is past the limit."""
    channel = await _subscribed_peer(notifier, channel_id, subscriber_id)
    for _ in range(3):
        await notifier.notify([TOPIC], WAITS)
    return channel


async def _gone(notifier: _PeerNotifier, *channels: _Channel) -> None:
    """Close each channel (ending a close under way), wait for its
    deliveries to end, and forget it, as the ``/ws`` endpoint does when a
    peer's connection is gone."""
    for channel in channels:
        channel.close_ends.set()
        if channel.closes == 0:
            await channel.close()
        await _wait_for(lambda: notifier.pending(channel) == 0, STUCK_AFTER)
        await notifier.forget_channel(channel)
    await _wait_for(lambda: not notifier._tasks, STUCK_AFTER)


def _warnings(logs) -> List[Dict[str, Any]]:
    return starting_with(logs.emitted, WARNING)


def _kept(notifier: _PeerNotifier, channel_id: str) -> List[str]:
    """The notifier's fields that still hold ``channel_id``, as a key, a
    member or a value.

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


def _every_warning(logs) -> List[str]:
    """The message of every WARNING logged."""
    return [r["message"] for r in logs.emitted if r["level"].name == "WARNING"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_fifty_deliveries_past_the_limit_are_one_warning_and_one_close(limit):
    """The deliveries in flight then fail on the close; the server closed the
    connection itself and said why, so they log no WARNING of their own."""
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
async def test_a_peer_that_leaves_while_its_close_is_under_way_gets_one_warning(limit):
    """The peer's connection goes before the server's close ends: the
    ``/ws`` endpoint marks the channel closed and forgets it, and only then
    do the deliveries in flight fail."""
    notifier = _notifier(limit)
    channel = await _past_its_limit(notifier, "channel-1", "subscriber-1")

    with capture_records() as logs:
        await notifier.notify([TOPIC], WAITS)
        await asyncio.sleep(0)
        channel.closed.set()
        await notifier.forget_channel(channel)
        await _gone(notifier, channel)

    (warning,) = _warnings(logs)
    assert _every_warning(logs) == [warning["message"]]
    assert channel.closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_each_peer_past_its_limit_gets_its_own_warning_and_close(limit):
    notifier = _notifier(limit)
    first = await _subscribed_peer(notifier, "channel-1", "subscriber-1")
    second = await _subscribed_peer(notifier, "channel-2", "subscriber-2")
    for _ in range(3):
        await notifier.notify([TOPIC], WAITS)

    with capture_records() as logs:
        for _ in range(50):
            await notifier.notify([TOPIC], WAITS)
            await asyncio.sleep(0)

    assert len(_warnings(logs)) == 2
    assert (first.closes, second.closes) == (1, 1)
    await _gone(notifier, first, second)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_once_the_peer_is_gone_nothing_is_kept_and_a_new_peer_gets_messages(
    limit,
):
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
            await _wait_for(lambda: notifier.pending(new) == 0, STUCK_AFTER)
    assert new.received == [ACKS] * 5
    assert not _warnings(logs)
    assert new.closes == 0
    await _gone(notifier, new)
    assert _kept(notifier, "channel-2") == []


# --- what the WARNING says ------------------------------------------------------------


async def _warning_at_the_breach(notifier: _PeerNotifier) -> Dict[str, Any]:
    with capture_records() as logs:
        await notifier.notify([TOPIC], WAITS)
    (warning,) = _warnings(logs)
    assert warning["level"].name == "WARNING"
    return warning


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_the_warning_gives_the_seconds_since_the_last_acknowledgement(limit):
    clock = _Clock()
    notifier = _notifier(limit, clock)
    channel = await _subscribed_peer(notifier, "channel-1", "subscriber-1")
    await notifier.notify([TOPIC], WAITS)
    clock.now += 5
    await notifier.notify([TOPIC], ACKS)
    await _wait_for(lambda: notifier.pending(channel) == 1, STUCK_AFTER)
    clock.now += 5
    await notifier.notify([TOPIC], WAITS)
    await notifier.notify([TOPIC], WAITS)
    clock.now += 20

    warning = await _warning_at_the_breach(notifier)

    assert warning["message"].startswith(FIRST_WORDS[limit])
    assert (
        "(3 messages and 39 bytes pending; silent for 25.0 seconds)"
        in (warning["message"])
    )
    fields = warning["extra"]
    assert (fields["pending"], fields["pending_bytes"]) == (3, 39)
    assert fields["silent_seconds"] == 25.0
    await _gone(notifier, channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", LIMITS)
async def test_a_peer_that_never_acknowledged_is_silent_from_its_first_pending_message(
    limit,
):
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
async def test_a_burst_to_a_peer_with_nothing_pending_is_not_counted_as_silence(limit):
    """A peer that acknowledged everything owes nothing while it waits for
    the next message: a burst past its limit is not a silent peer."""
    clock = _Clock()
    notifier = _notifier(limit, clock)
    channel = await _subscribed_peer(notifier, "channel-1", "subscriber-1")
    await notifier.notify([TOPIC], ACKS)
    await _wait_for(lambda: notifier.pending(channel) == 0, STUCK_AFTER)
    clock.now += 3600
    for _ in range(3):
        await notifier.notify([TOPIC], WAITS)

    warning = await _warning_at_the_breach(notifier)

    assert warning["extra"]["silent_seconds"] == 0.0
    await _gone(notifier, channel)


@pytest.mark.asyncio
async def test_with_no_byte_limit_the_warning_says_its_bytes_are_not_counted():
    clock = _Clock()
    notifier = _PeerNotifier(reply_timeout=None, max_pending=3, clock=clock)
    channel = await _past_its_limit(notifier, "channel-1", "subscriber-1")
    clock.now += 7

    warning = await _warning_at_the_breach(notifier)

    assert warning["message"] == (
        f"{FIRST_WORDS['count']} (3 messages pending, bytes not counted; "
        "silent for 7.0 seconds)"
    )
    assert warning["extra"]["pending_bytes"] is None
    await _gone(notifier, channel)


# --- end to end ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_silent_opal_peer_past_its_limit_is_one_warning_and_can_come_back():
    pubsub = PubSub(signer=_signer(), client_reply_timeout=NEVER, client_max_pending=3)
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _scoped_peer(host, _NeverAcknowledges()):
                (channel_id,) = pubsub.notifier._channel_subscribers
                for _ in range(3 + 50):
                    await pubsub.endpoint.publish([A_DATA], WAITS)
                await _wait_for(lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER)
            await _wait_for(lambda: not _kept(pubsub.notifier, channel_id), STUCK_AFTER)
            token = _token(allowed_scopes=["tenant-a"])
            async with _peer(host, token, [A_DATA]) as peer:
                await pubsub.endpoint.publish([A_DATA], ACKS)
                assert await peer.topics_up_to(A_DATA) == [A_DATA]
    lines = [line for line in logs.text if "WARNING" in line]
    assert len(lines) == 1, lines
    assert "messages it has not acknowledged" in lines[0]
