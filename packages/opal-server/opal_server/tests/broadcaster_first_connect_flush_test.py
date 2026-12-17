"""Broadcasts that failed to reach the backbone before the listener first subscribed to it.

These are the broadcasts that failed before the broadcaster's listener first
subscribed to the backbone. A server shares each publish with the other
workers and servers through the backbone. A publish made while the backbone
cannot be reached yet, such as a data update published right after start
while the listener is still connecting, is kept in the replay buffer. Once
the listener first subscribes, the buffer is replayed as after a gap: after
the same settle wait, oldest first, within the buffer's bounds. The resync that follows a gap (every
client of the worker reconnects) does not run: run on a first subscription,
it would loop.

The backbone is a fake the tests open and drop; no Postgres or Redis is
contacted.
"""

import asyncio
import json
import time
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any, NoReturn, Self, cast

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.pubsub_resilience import ReconnectingBroadcaster
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from opal_common.tests.log_capture import CapturedRecords
    from opal_server.pubsub import PubSub

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

# Longer than any wait a test expects to end.
TIMEOUT = 30.0
# A broadcast of _data(n, PAD) takes about 1,100 bytes: four fit in 5,000.
PAD = 1000


class _Backbone:
    """A broadcast backbone, down until opened.

    While it is down, a publish fails with ``ConnectionError`` and the
    listener's connect waits. Once it is open, the listener's subscription
    holds until ``drop``. Clearing ``publishes_go`` holds every publish
    until it is set again.
    """

    def __init__(self) -> None:
        self.down = True
        self.opened = asyncio.Event()
        self.publishes_go = asyncio.Event()
        self.publishes_go.set()
        self.drops: asyncio.Queue[None] = asyncio.Queue()
        self.published: list[dict[str, Any]] = []
        self.subscriptions = 0

    def open(self) -> None:
        self.down = False
        self.opened.set()

    async def drop(self) -> None:
        """End the listener's subscription, as a lost connection does."""
        await self.drops.put(None)

    def channel(self, _url: str) -> _Channel:
        return _Channel(self)

    def numbers(self) -> list[int]:
        """The numbers of the broadcasts that reached the backbone, in order."""
        return [note["data"]["n"] for note in self.published]


class _Channel:
    """A connection to the backbone: the listener's, or the one a publish or a replay opens."""

    def __init__(self, backbone: _Backbone) -> None:
        self._backbone = backbone

    async def connect(self) -> None:
        await self._backbone.opened.wait()

    async def disconnect(self) -> None:
        return None

    @asynccontextmanager
    async def subscribe(
        self,
        channel: str,
    ) -> AsyncGenerator[_Subscriber]:
        del channel  # the broadcaster passes channel= by keyword; the backbone has one channel
        self._backbone.subscriptions += 1
        yield _Subscriber(self._backbone)

    async def __aenter__(self) -> Self:
        if self._backbone.down:
            msg = "backbone is down"
            raise ConnectionError(msg)
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def publish(self, _channel: str, message: str) -> None:
        await self._backbone.publishes_go.wait()
        self._backbone.published.append(json.loads(message))


class _Subscriber:
    """The listener's subscription: it reads no broadcast, and ends at the backbone's next drop."""

    def __init__(self, backbone: _Backbone) -> None:
        self._backbone = backbone

    def __aiter__(self) -> _Subscriber:
        return self

    async def __anext__(self) -> NoReturn:
        await self._backbone.drops.get()
        raise StopAsyncIteration


def _server(
    monkeypatch: pytest.MonkeyPatch, backbone: _Backbone, **settings: Any
) -> tuple[PubSub, ReconnectingBroadcaster]:
    """A server and its broadcaster, which uses ``backbone``.

    With no backoff between the listener's attempts and no settle wait,
    unless ``settings`` (server settings by name) say otherwise.
    """
    config = {
        "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS": 0.0,
        "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS": 0.0,
        "BROADCAST_RESYNC_SETTLE_SECONDS": 0.0,
        "BROADCAST_REPLAY_BUFFER_SIZE": 10_000,
        "BROADCAST_REPLAY_BUFFER_MAX_BYTES": 64 * 1024 * 1024,
        **settings,
    }
    for name, value in config.items():
        monkeypatch.setattr(opal_server_config, name, value)
    pubsub = _pubsub(broadcaster_uri="memory://")
    broadcaster = pubsub.broadcaster
    assert isinstance(broadcaster, ReconnectingBroadcaster)
    broadcaster._broadcast_type = backbone.channel
    return pubsub, broadcaster


def _count_resyncs(
    monkeypatch: pytest.MonkeyPatch, broadcaster: ReconnectingBroadcaster
) -> list[None]:
    """Record each run of the broadcaster's resync hooks (``_fire_reconnect``), which still run."""
    runs: list[None] = []
    fire_reconnect = broadcaster._fire_reconnect

    async def counted() -> None:
        runs.append(None)
        await fire_reconnect()

    monkeypatch.setattr(broadcaster, "_fire_reconnect", counted)
    return runs


@asynccontextmanager
async def _listening(broadcaster: ReconnectingBroadcaster) -> AsyncGenerator[None]:
    """The broadcaster's listener running, as on a server worker, until the block ends."""
    async with broadcaster.get_listening_context():
        listener = broadcaster.get_reader_task()
        yield
    with suppress(asyncio.CancelledError):
        await listener


def _data(number: int, pad: int = 0) -> dict[str, int | str]:
    return {"n": number, "pad": "x" * pad}


async def _publish(pubsub: PubSub, number: int, pad: int = 0) -> None:
    """Publish the way the server's own code does."""
    await pubsub.endpoint.publish(["policy_data"], _data(number, pad))


def _held(broadcaster: ReconnectingBroadcaster) -> list[int]:
    """The numbers of the broadcasts the replay buffer holds, oldest first."""
    return [cast("dict[str, int]", data)["n"] for _, data in broadcaster._outbound_buffer]


async def _subscribed(backbone: _Backbone, times: int = 1) -> None:
    """Wait until the listener has subscribed ``times`` times in all."""
    deadline = time.monotonic() + TIMEOUT
    while backbone.subscriptions < times:
        assert time.monotonic() < deadline, f"not subscribed {times} times"
        await asyncio.sleep(0.01)


async def _recovered(broadcaster: ReconnectingBroadcaster) -> None:
    """Wait for the replay or recovery the last subscription started, if it started one."""
    recovery = broadcaster._recovery_task
    if recovery is not None:
        await asyncio.wait_for(recovery, TIMEOUT)


def _replayed_lines(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in starting_with(logs.deployed, "Replay")]


@pytest.mark.asyncio
async def test_publishes_held_before_the_first_subscription_reach_the_backbone_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three publishes fail while the listener is still connecting at start.

    Once it subscribes, each reaches the backbone once, oldest first, and no client is made to
    reconnect.

    Mutation: replaying only after a gap leaves the three in the buffer, and
    the backbone gets none of them.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    with capture_records() as logs:
        async with _listening(broadcaster):
            for number in (1, 2, 3):
                await _publish(pubsub, number)
            assert _held(broadcaster) == [1, 2, 3]
            backbone.open()
            await _subscribed(backbone)
            await _recovered(broadcaster)

            assert backbone.numbers() == [1, 2, 3]
            assert _held(broadcaster) == []
            assert resyncs == []
    assert _replayed_lines(logs) == [
        "Replaying 3 buffered broadcast(s) after the listener's first subscription",
        (
            "Replayed 3 of 3 buffered broadcasts after the listener's first "
            "subscription: 0 failed (kept for the next replay), 0 dropped (0 by "
            "the full buffer, 0 failed with no room left to keep them, 0 not "
            "serializable, 0 refused by the backbone)"
        ),
    ]


@pytest.mark.asyncio
async def test_a_first_subscription_with_nothing_held_starts_no_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first subscription with nothing held starts no replay.

    Mutation: starting a replay whatever the buffer holds starts a
    recovery task that pins the listener.
    """
    backbone = _Backbone()
    _, broadcaster = _server(monkeypatch, backbone)
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    with capture_records() as logs:
        async with _listening(broadcaster):
            backbone.open()
            await _subscribed(backbone)

            assert broadcaster._recovery_task is None
    assert backbone.published == []
    assert resyncs == []
    assert _replayed_lines(logs) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bound",
    [
        pytest.param({"BROADCAST_REPLAY_BUFFER_SIZE": 4}, id="count bound"),
        pytest.param({"BROADCAST_REPLAY_BUFFER_MAX_BYTES": 5000}, id="byte bound"),
    ],
)
async def test_the_first_replay_sends_what_the_buffer_bounds_kept(
    monkeypatch: pytest.MonkeyPatch, bound: dict[str, int]
) -> None:
    """The first replay sends what the buffer's bounds kept, and counts what they dropped.

    Six publishes fail before the first subscription into a buffer that
    keeps four of them: the two oldest are dropped, the newest four are
    replayed, and the replay's line counts the two dropped.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone, **bound)
    with capture_records() as logs:
        async with _listening(broadcaster):
            for number in range(1, 7):
                await _publish(pubsub, number, PAD)
            backbone.open()
            await _subscribed(backbone)
            await _recovered(broadcaster)

    assert backbone.numbers() == [3, 4, 5, 6]
    assert _held(broadcaster) == []
    assert _replayed_lines(logs)[-1] == (
        "Replayed 4 of 4 buffered broadcasts after the listener's first "
        "subscription: 0 failed (kept for the next replay), 2 dropped (2 by "
        "the full buffer, 0 failed with no room left to keep them, 0 not "
        "serializable, 0 refused by the backbone)"
    )


@pytest.mark.asyncio
async def test_a_gap_during_the_first_replay_is_recovered_with_a_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The subscription is lost and made again while the first replay is still sending.

    The replay finishes, then runs once more as a gap's recovery: the clients are made to reconnect
    once.

    Mutation: letting the first replay end without looking for a gap that
    came meanwhile loses that gap's resync.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    async with _listening(broadcaster):
        await _publish(pubsub, 1)
        backbone.publishes_go.clear()
        backbone.open()
        await _subscribed(backbone)
        replay = broadcaster._recovery_task
        assert replay is not None

        await backbone.drop()
        await _subscribed(backbone, 2)
        assert broadcaster._recovery_task is replay
        backbone.publishes_go.set()
        await asyncio.wait_for(replay, TIMEOUT)

        assert backbone.numbers() == [1]
        assert resyncs == [None]


@pytest.mark.asyncio
async def test_a_later_gap_is_recovered_with_one_resync(monkeypatch: pytest.MonkeyPatch) -> None:
    """A first replay runs no resync; a gap after it still does, once."""
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    async with _listening(broadcaster):
        await _publish(pubsub, 1)
        backbone.open()
        await _subscribed(backbone)
        await _recovered(broadcaster)
        assert resyncs == []

        await backbone.drop()
        await _subscribed(backbone, 2)
        await _recovered(broadcaster)

        assert resyncs == [None]
        assert backbone.numbers() == [1]


@pytest.mark.asyncio
async def test_a_first_subscription_during_a_recovery_asks_for_no_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first subscription during a recovery starts no second one and asks for no rerun.

    A recovery is still running when the listener first subscribes with
    broadcasts held: no second recovery starts beside it, and none is asked
    to rerun, as a rerun resyncs. The held broadcasts wait for the next
    replay.

    Mutation: treating the first subscription as a gap asks for a rerun.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    running = asyncio.Event()

    async def _until_running() -> None:
        await running.wait()

    in_flight = asyncio.create_task(_until_running())
    broadcaster._recovery_task = in_flight
    async with _listening(broadcaster):
        await _publish(pubsub, 1)
        backbone.open()
        await _subscribed(backbone)

        assert broadcaster._recovery_task is in_flight
        assert broadcaster._recovery_rerun_requested is False
        running.set()
        await in_flight
        assert _held(broadcaster) == [1]
