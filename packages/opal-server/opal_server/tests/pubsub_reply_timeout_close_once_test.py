"""A ``/ws`` peer that does not acknowledge within
``OPAL_PUBSUB_CLIENT_REPLY_TIMEOUT`` gets one WARNING and one close per
connection.

The deliveries to a peer that has stopped acknowledging time out together.
The first of them to time out logs the WARNING and closes the peer's
connection. A close can take a while (a peer that does not acknowledge may
not read either); until the connection is gone, the later timeouts of the
same connection log nothing and close nothing, and deliveries to it are
skipped, as for a peer past its pending limit
(``pubsub_peer_limit_close_once_test``). The deliveries still within their
reply timeout then fail on the close, and log nothing at WARNING: the
server closed the connection itself and said why. A new connection of the
client is delivered to, and is closed again if it does not acknowledge
either.
"""

import asyncio
from typing import Any, Dict, List

import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.pubsub import PubSub, _PeerNotifier
from opal_server.tests.pubsub_peer_limit_close_once_test import (
    TOPIC,
    _Channel,
    _every_warning,
    _gone,
    _kept,
)
from opal_server.tests.pubsub_reply_timeout_test import (
    REPLY_TIMEOUT,
    STUCK_AFTER,
    _NeverAcknowledges,
    _scoped_peer,
    _signer,
)
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    _app,
    _serving,
    _subscribed,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

MESSAGES = 5
WARNING = "A pub/sub peer did not acknowledge a message on topic "
LIMIT_WARNING = "A pub/sub peer has "


class _Peer(_Channel):
    """A ``/ws`` peer's channel that acknowledges every message, or none.

    It counts the deliveries to it that timed out. Its close lasts until
    the test ends it, and the channel is closed after.
    """

    def __init__(self, channel_id: str, acknowledges: bool = False) -> None:
        super().__init__(channel_id)
        self.acknowledges = acknowledges
        self.timed_out = 0

    async def send(self, subscription: Subscription, data: Any) -> None:
        if self.acknowledges:
            self.received.append(data)
            return
        try:
            await super().send(subscription, data)
        except asyncio.CancelledError:
            self.timed_out += 1
            raise


class _DeafPeer(_Peer):
    """A peer whose deliveries do not end when its channel closes: they time
    out, as a delivery does whose reply timeout runs out as the peer's
    connection goes."""

    async def send(self, subscription: Subscription, data: Any) -> None:
        self.received.append(data)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.timed_out += 1
            raise


def _notifier(max_pending=None) -> _PeerNotifier:
    return _PeerNotifier(reply_timeout=REPLY_TIMEOUT, max_pending=max_pending)


async def _on_topic(notifier: _PeerNotifier, peer: _Peer) -> _Peer:
    await notifier.subscribe(peer.id, [TOPIC], peer.send, peer)
    return peer


async def _deliveries_time_out(notifier: _PeerNotifier, *silent: _Peer) -> None:
    """Publish ``MESSAGES`` messages, and wait until each delivery to each of
    the ``silent`` peers has timed out, and each delivery that ended is off
    its peer's pending count.

    The publishes take far less than the reply timeout, so every delivery
    has started before the first one times out. A delivery that ends is
    taken off the pending count by its task's done callback, which the loop
    runs on its next turn.
    """
    for n in range(MESSAGES):
        await notifier.notify([TOPIC], {"n": n})
    await _wait_for(
        lambda: all(peer.timed_out == MESSAGES for peer in silent), STUCK_AFTER
    )
    await asyncio.sleep(0)


def _warnings(logs) -> List[Dict[str, Any]]:
    return starting_with(logs.emitted, WARNING)


# --- one WARNING and one close --------------------------------------------------------


@pytest.mark.asyncio
async def test_five_deliveries_that_time_out_are_one_warning_and_one_close():
    notifier = _notifier()
    peer = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, peer)

    assert len(peer.received) == MESSAGES
    assert (len(_warnings(logs)), peer.closes) == (1, 1)
    (warning,) = _warnings(logs)
    assert warning["level"].name == "WARNING"
    assert warning["message"] == (
        f"{WARNING}{TOPIC} within {REPLY_TIMEOUT} seconds; closing its connection"
    )
    await _gone(notifier, peer)


@pytest.mark.asyncio
async def test_deliveries_in_flight_at_a_timeout_close_log_no_warning_of_their_own():
    """Deliveries sent after the first one are still within their reply
    timeout when it closes the connection; they fail on the close, and the
    server, which closed the connection itself, has said why."""
    notifier = _notifier()
    peer = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        await notifier.notify([TOPIC], {"n": 0})
        await asyncio.sleep(REPLY_TIMEOUT / 2)
        for n in range(1, MESSAGES):
            await notifier.notify([TOPIC], {"n": n})
        await _wait_for(lambda: peer.closes == 1, STUCK_AFTER)
        await _gone(notifier, peer)

    (warning,) = _warnings(logs)
    assert _every_warning(logs) == [warning["message"]]
    assert peer.timed_out == 1


@pytest.mark.asyncio
async def test_deliveries_to_a_peer_closing_after_a_timeout_are_skipped():
    notifier = _notifier()
    peer = await _on_topic(notifier, _Peer("channel-1"))
    await _deliveries_time_out(notifier, peer)
    pending = notifier.pending(peer)

    with capture_records() as logs:
        tasks = len(asyncio.all_tasks())
        for n in range(MESSAGES):
            await notifier.notify([TOPIC], {"n": n})
            await asyncio.sleep(0)
        tasks_added = len(asyncio.all_tasks()) - tasks

    assert len(peer.received) == MESSAGES
    assert notifier.pending(peer) == pending
    assert tasks_added == 0
    assert not _warnings(logs)
    assert peer.closes == 1
    await _gone(notifier, peer)


@pytest.mark.asyncio
async def test_a_peer_that_acknowledges_gets_all_five_beside_one_that_does_not():
    notifier = _notifier()
    silent = await _on_topic(notifier, _Peer("channel-1"))
    acknowledging = await _on_topic(notifier, _Peer("channel-2", acknowledges=True))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, silent)

    assert acknowledging.received == [{"n": n} for n in range(MESSAGES)]
    assert acknowledging.closes == 0
    assert notifier.pending(acknowledging) == 0
    assert (len(_warnings(logs)), silent.closes) == (1, 1)
    await _gone(notifier, silent, acknowledging)


@pytest.mark.asyncio
async def test_each_peer_whose_deliveries_time_out_gets_its_own_warning_and_close():
    notifier = _notifier()
    first = await _on_topic(notifier, _Peer("channel-1"))
    second = await _on_topic(notifier, _Peer("channel-2"))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, first, second)

    assert len(_warnings(logs)) == 2
    assert (first.closes, second.closes) == (1, 1)
    await _gone(notifier, first, second)


@pytest.mark.asyncio
async def test_a_new_connection_after_the_close_is_delivered_to_and_closed_again():
    """Each connection of a client has a channel of its own, and the server
    forgets the closed one when it is gone."""
    notifier = _notifier()
    first = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        await _deliveries_time_out(notifier, first)
        await _gone(notifier, first)
        assert _kept(notifier, "channel-1") == []

        again = await _on_topic(notifier, _Peer("channel-2"))
        await _deliveries_time_out(notifier, again)

    assert again.received == [{"n": n} for n in range(MESSAGES)]
    assert (first.closes, again.closes) == (1, 1)
    assert len(_warnings(logs)) == 2
    await _gone(notifier, again)
    assert _kept(notifier, "channel-2") == []


@pytest.mark.asyncio
async def test_a_peer_closed_past_its_limit_logs_no_timeout_for_deliveries_in_flight():
    """The limit and the reply timeout share the mark: one WARNING and one
    close for the connection, whichever comes first."""
    notifier = _notifier(max_pending=3)
    peer = await _on_topic(notifier, _Peer("channel-1"))

    with capture_records() as logs:
        for n in range(3 + 1):
            await notifier.notify([TOPIC], {"n": n})
        await _wait_for(lambda: peer.timed_out == 3, STUCK_AFTER)

    assert len(starting_with(logs.emitted, LIMIT_WARNING)) == 1
    assert not _warnings(logs)
    assert peer.closes == 1
    await _gone(notifier, peer)


@pytest.mark.asyncio
async def test_a_timeout_after_the_connection_is_gone_logs_nothing_and_keeps_nothing():
    """The server marks a channel closed before it forgets it; a delivery
    that times out after that finds the channel closed."""
    notifier = _notifier()
    peer = await _on_topic(notifier, _DeafPeer("channel-1"))
    await notifier.notify([TOPIC], {"n": 0})
    await _wait_for(lambda: len(peer.received) == 1, STUCK_AFTER)
    peer.closed.set()
    await notifier.forget_channel(peer)

    with capture_records() as logs:
        await _wait_for(lambda: peer.timed_out == 1, STUCK_AFTER)
        await _wait_for(lambda: not notifier._tasks, STUCK_AFTER)

    assert not _warnings(logs)
    assert peer.closes == 0
    assert _kept(notifier, "channel-1") == []


# --- end to end ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_silent_opal_peer_is_one_warning_per_connection_and_can_come_back():
    pubsub = PubSub(signer=_signer(), client_reply_timeout=REPLY_TIMEOUT)
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            for _ in range(2):
                async with _scoped_peer(host, _NeverAcknowledges()):
                    (channel_id,) = pubsub.notifier._channel_subscribers
                    for n in range(MESSAGES):
                        await pubsub.endpoint.publish([A_DATA], {"n": n})
                    await _wait_for(
                        lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER
                    )
                await _wait_for(
                    lambda: not _kept(pubsub.notifier, channel_id), STUCK_AFTER
                )
    lines = [line for line in logs.text if "WARNING" in line]
    assert len(lines) == 2, lines
    assert all("did not acknowledge" in line for line in lines)
