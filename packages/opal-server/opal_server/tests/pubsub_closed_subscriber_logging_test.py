"""A subscriber that left with messages unacknowledged is one WARNING, not a line per message.

A subscriber whose connection closed with messages it never acknowledged is
one WARNING, not a log line per message.

The server delivers each message to a ``/ws`` peer and waits for the peer's
acknowledgement. When the peer's connection closes, every message still
waiting fails with ``RpcChannelClosedException``. Each counts
``opal_server.pubsub.notify_channel_closed``; the first for a subscriber
logs a WARNING naming it and the message's topic, and the rest within a
minute log at DEBUG.
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.pubsub import NOTIFY_CHANNEL_CLOSED_METRIC, _PeerNotifier
from opal_server.tests.git_clone import ManualClock as _Clock

if TYPE_CHECKING:
    from fastapi_websocket_pubsub.event_notifier import Subscription
    from fastapi_websocket_rpc.rpc_channel import RpcChannel
    from opal_common.tests.log_capture import CapturedRecords

_WARNING = "Pub/sub subscriber {subscriber} disconnected with messages still unacknowledged"
_DEBUG = "Pub/sub subscriber {subscriber} disconnected before acknowledging a message"


class _Channel:
    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context = {"claims": {}}

    def isClosed(self) -> bool:  # noqa: N802  # the name of the RpcChannel method it stands in for
        return False


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    emitted: list[str] = []

    def increment(metric: str, tags: object = None) -> None:
        del tags  # the code under test passes it by keyword; only the name is counted
        emitted.append(metric)

    monkeypatch.setattr(metrics, "increment", increment)
    return emitted


async def _closed(notifier: _PeerNotifier, subscriber: str, topics: list[str]) -> None:
    """Subscribe ``subscriber`` to ``topics``, publish on each, and wait for the deliveries to end.

    The subscriber's channel closes before it acknowledges.
    """

    async def send(_subscription: Subscription, _data: object) -> None:
        msg = "closed before the response"
        raise RpcChannelClosedException(msg)

    await notifier.subscribe(subscriber, topics, send, cast("RpcChannel", _Channel(subscriber)))
    for topic in topics:
        await notifier.notify([topic], {"topic": topic})
    while notifier._tasks:
        await asyncio.wait(set(notifier._tasks))


def _lines(logs: CapturedRecords, template: str, subscriber: str) -> list[dict[str, Any]]:
    return starting_with(logs.emitted, template.format(subscriber=subscriber))


@pytest.mark.asyncio
async def test_a_subscriber_that_left_is_one_warning_and_debug_lines(counted: list[str]) -> None:
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None, clock=_Clock())

    with capture_records() as logs:
        await _closed(notifier, "client-1", ["t1", "t2", "t3"])

    [warning] = _lines(logs, _WARNING, "client-1")
    assert warning["level"].name == "WARNING"
    assert warning["message"].endswith("(first topic t1)")
    assert warning["exception"] is None
    debug = _lines(logs, _DEBUG, "client-1")
    assert [line["level"].name for line in debug] == ["DEBUG", "DEBUG"]
    assert [line["message"].rsplit(" ", 1)[-1] for line in debug] == ["t2", "t3"]
    assert not [r for r in logs.emitted if r["level"].no >= logging.ERROR]
    assert counted == [NOTIFY_CHANNEL_CLOSED_METRIC] * 3


@pytest.mark.asyncio
async def test_each_subscriber_that_left_gets_its_own_warning(counted: list[str]) -> None:
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None, clock=_Clock())

    with capture_records() as logs:
        await _closed(notifier, "client-1", ["t1"])
        await _closed(notifier, "client-2", ["t2"])

    assert len(_lines(logs, _WARNING, "client-1")) == 1
    assert len(_lines(logs, _WARNING, "client-2")) == 1
    assert counted == [NOTIFY_CHANNEL_CLOSED_METRIC] * 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("counted")
async def test_a_subscriber_is_remembered_for_a_minute() -> None:
    clock = _Clock()
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None, clock=clock)

    with capture_records() as logs:
        await _closed(notifier, "client-1", ["t1"])
        clock.now += 59
        await _closed(notifier, "client-1", ["t2"])
        clock.now += 2
        await _closed(notifier, "client-1", ["t3"])

    warning = _WARNING.format(subscriber="client-1")
    assert [line["message"] for line in _lines(logs, _WARNING, "client-1")] == [
        f"{warning} (first topic t1)",
        f"{warning} (first topic t3)",
    ]
    assert len(_lines(logs, _DEBUG, "client-1")) == 1


@pytest.mark.asyncio
async def test_the_memory_of_subscribers_that_left_keeps_only_the_last_minute() -> None:
    clock = _Clock()
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None, clock=clock)

    for number in range(100):
        await _closed(notifier, f"client-{number}", [f"t{number}"])
    clock.now += 61
    await _closed(notifier, "client-new", ["t-new"])

    assert list(notifier._closed_subscribers) == ["client-new"]
