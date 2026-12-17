"""The order in which a worker's broadcasts reach the backbone when some of them are held.

Some of them are held in the replay buffer. A broadcast that failed for a
transport reason is held, to be replayed later. A broadcast made while older
ones are held goes behind them, and the replay sends them all in the order
they were made. So the other workers
never apply a newer update before an older one from the same worker: after
a first subscription no resync corrects that order, and an inline ``data``
entry or a PATCH would leave their clients on the older value.

When no listener will replay them (none runs on the worker, or its
subscription held while a publish failed), a broadcast that finds older ones
held starts the replay.

The backbone is the fake of ``broadcaster_first_connect_flush_test``; no
Postgres or Redis is contacted.
"""

import asyncio
import time
from contextlib import suppress
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, override

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import pubsub_resilience
from opal_server.tests.broadcaster_first_connect_flush_test import (
    TIMEOUT,
    _Backbone,
    _Channel,
    _count_resyncs,
    _data,
    _held,
    _listening,
    _publish,
    _recovered,
    _server,
    _subscribed,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

# A topic the publish freeze of a backbone gap lets through, as it does the
# statistics and keepalive topics.
EXEMPT_TOPIC = "__held_order_test"

# A settle wait that ends only once a test moves the clock past it.
SETTLE_SECONDS = 3600.0


def _clock(monkeypatch: pytest.MonkeyPatch) -> LoopClock:
    """The clock of the loop's sleeps and of the broadcaster's own readings."""
    clock = LoopClock()
    monkeypatch.setattr(pubsub_resilience, "time", SimpleNamespace(monotonic=clock.time))
    return clock


async def _settle(clock: LoopClock, backbone: _Backbone, seconds: float) -> None:
    """Let the last ``seconds`` of a settle wait run out.

    Check that nothing has reached the backbone until the last minute of it.
    """
    await loop_turns()
    clock.advance(seconds - 60)
    await loop_turns()
    assert backbone.published == []
    clock.advance(60)


async def _run_out_the_waits(clock: LoopClock, done: Callable[[], bool]) -> None:
    """Let the settle times and random delays of a recovery and its clients' resync run out.

    They run out one after the other, until ``done()``.
    """
    for _ in range(10):
        if done():
            return
        await loop_turns()
        clock.advance(SETTLE_SECONDS)
    msg = "still waiting after ten settle times"
    raise AssertionError(msg)


class _Gate:
    """A gate the fake backbone's publishes wait at, which counts them while they wait.

    Past it, a publish takes a turn of the event loop, as one that writes to a socket does.
    """

    def __init__(self) -> None:
        self._open = asyncio.Event()
        self._open.set()
        self.waiting = 0

    def set(self) -> None:
        self._open.set()

    def clear(self) -> None:
        self._open.clear()

    async def wait(self) -> None:
        self.waiting += 1
        try:
            await self._open.wait()
        finally:
            self.waiting -= 1
        await asyncio.sleep(0)


class _FlakyBackbone(_Backbone):
    """The fake backbone, on which the next ``fail`` publishes that pass the gate fail.

    They fail as a lost connection does.
    """

    def __init__(self) -> None:
        super().__init__()
        self.fail = 0

    @override
    def channel(self, _url: str) -> _FlakyChannel:
        return _FlakyChannel(self)


class _FlakyChannel(_Channel):
    def __init__(self, backbone: _FlakyBackbone) -> None:
        super().__init__(backbone)
        self._flaky = backbone

    @override
    async def publish(self, _channel: str, message: str) -> None:
        backbone = self._flaky
        await backbone.publishes_go.wait()
        if backbone.fail:
            backbone.fail -= 1
            msg = "connection lost during the publish"
            raise ConnectionError(msg)
        await super().publish(_channel, message)


async def _until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + TIMEOUT
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting until {what}"
        await asyncio.sleep(0.01)


async def _published(backbone: _Backbone, count: int) -> None:
    """Wait until ``count`` broadcasts have reached the backbone."""
    await _until(lambda: len(backbone.published) >= count, f"{count} published")


def _close(backbone: _Backbone) -> None:
    """Take the backbone down.

    Publishes fail, and the listener's next connect waits until it is opened
    again.
    """
    backbone.down = True
    backbone.opened.clear()


@pytest.mark.asyncio
async def test_a_publish_during_the_first_replays_settle_wait_goes_behind_the_held_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publish 1 fails while the listener first connects.

    Publish 2 comes after the first subscription, while the replay waits the settle time. The
    backbone gets 1, then 2, both once the settle time is over, and no client is made to reconnect.

    Mutations: publishing 2 at once sends it ahead of 1, the order the other
    workers apply them in; replaying at once, because 2 went behind 1, cuts
    the settle wait short.
    """
    clock = _clock(monkeypatch)
    backbone = _Backbone()
    pubsub, broadcaster = _server(
        monkeypatch, backbone, BROADCAST_RESYNC_SETTLE_SECONDS=SETTLE_SECONDS
    )
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    async with _listening(broadcaster):
        await _publish(pubsub, 1)
        backbone.open()
        await _subscribed(backbone)
        await _publish(pubsub, 2)
        await _settle(clock, backbone, SETTLE_SECONDS)
        await _recovered(broadcaster)

        assert backbone.numbers() == [1, 2]
        assert _held(broadcaster) == []
        assert resyncs == []


@pytest.mark.asyncio
async def test_a_publish_during_a_gap_recovery_s_settle_wait_goes_behind_the_held_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broadcast on a topic the freeze lets through fails in a gap.

    Once the listener is subscribed again, a publish during the settle wait goes to the backbone
    after it, once the settle time is over, and the clients are resynced once.
    """
    clock = _clock(monkeypatch)
    backbone = _Backbone()
    pubsub, broadcaster = _server(
        monkeypatch, backbone, BROADCAST_RESYNC_SETTLE_SECONDS=SETTLE_SECONDS
    )
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    async with _listening(broadcaster):
        backbone.open()
        await _subscribed(backbone)
        _close(backbone)
        await backbone.drop()
        await _until(broadcaster.is_in_backbone_gap, "in a backbone gap")
        await pubsub.endpoint.publish([EXEMPT_TOPIC], _data(1))
        assert _held(broadcaster) == [1]

        backbone.open()
        await _subscribed(backbone, 2)
        await _publish(pubsub, 2)
        await _settle(clock, backbone, SETTLE_SECONDS)
        recovery = broadcaster._recovery_task
        assert recovery is not None
        await _run_out_the_waits(clock, recovery.done)

        assert backbone.numbers() == [1, 2]
        assert resyncs == [None]


@pytest.mark.asyncio
async def test_a_publish_while_a_replay_is_sending_goes_after_the_whole_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publish 3 comes while the replay of 1 and 2 waits on the backbone to take 1.

    The same replay sends 3 after 2.

    Mutation: publishing 3 at once, beside the replay, sends it before 2.
    """
    backbone = _Backbone()
    gate = _Gate()
    backbone.publishes_go = cast("asyncio.Event", gate)
    pubsub, broadcaster = _server(monkeypatch, backbone)
    async with _listening(broadcaster):
        await _publish(pubsub, 1)
        await _publish(pubsub, 2)
        gate.clear()
        backbone.open()
        await _subscribed(backbone)
        await _until(lambda: gate.waiting == 1, "the replay waits to send 1")

        publish = asyncio.create_task(_publish(pubsub, 3))
        await _until(lambda: publish.done() or gate.waiting == 2, "publish 3 queued or waiting")
        gate.set()
        await asyncio.wait_for(publish, TIMEOUT)
        await _recovered(broadcaster)

        assert backbone.numbers() == [1, 2, 3]
        assert _held(broadcaster) == []


@pytest.mark.asyncio
async def test_a_worker_with_no_listener_sends_held_broadcasts_ahead_of_its_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No listener runs on the worker, so no subscription replays what it holds.

    Publish 1 fails while the backbone is down. Once it is back, publish 2 sends 1 and then 2, and
    starts no listener.

    Mutation: publishing 2 on its own leaves 1 held until a client connects
    to the worker, and then sends it after 2.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    await _publish(pubsub, 1)
    assert _held(broadcaster) == [1]

    backbone.open()
    await _publish(pubsub, 2)
    await _published(backbone, 2)

    assert backbone.numbers() == [1, 2]
    assert _held(broadcaster) == []
    assert broadcaster.get_reader_task() is None
    assert resyncs == []


@pytest.mark.asyncio
async def test_a_worker_with_no_listener_keeps_its_held_broadcasts_while_the_backbone_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish while the backbone is down keeps the held ones and itself, in order.

    A publish that finds the backbone still down keeps the held ones and
    itself, in order, for the next one, and logs a WARNING, as a publish that
    fails on its own does; the next publish once the backbone is back sends
    all three.

    Mutation: logging the failed replay as an ERROR, as after a gap, logs one
    for each publish while the backbone is down.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    with capture_records() as logs:
        await _publish(pubsub, 1)
        await _publish(pubsub, 2)
        await _until(lambda: _held(broadcaster) == [1, 2], "both are held")
        assert backbone.published == []
        [failed] = starting_with(logs.deployed, "Failed to replay")
        assert failed["level"].name == "WARNING"

        backbone.open()
        await _publish(pubsub, 3)
        await _published(backbone, 3)

    assert backbone.numbers() == [1, 2, 3]
    assert _held(broadcaster) == []
    replayed = [r["message"] for r in starting_with(logs.deployed, "Replayed")]
    assert replayed[-1] == (
        "Replayed 3 of 3 buffered broadcasts after a new broadcast: 0 failed "
        "(kept for the next replay), 0 dropped (0 by the full buffer, 0 failed "
        "with no room left to keep them, 0 not serializable, 0 refused by the "
        "backbone)"
    )


@pytest.mark.asyncio
async def test_a_subscribed_worker_sends_a_broadcast_that_failed_alone_ahead_of_its_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener stays subscribed while one publish fails on its own connection.

    No gap follows to replay it, so the next publish sends it first.

    Mutation: publishing on its own leaves the failed one held until the
    next gap.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    resyncs = _count_resyncs(monkeypatch, broadcaster)
    async with _listening(broadcaster):
        backbone.open()
        await _subscribed(backbone)
        backbone.down = True
        await _publish(pubsub, 1)
        assert _held(broadcaster) == [1]

        backbone.down = False
        await _publish(pubsub, 2)
        await _published(backbone, 2)

        assert backbone.numbers() == [1, 2]
        assert _held(broadcaster) == []
        assert resyncs == []


@pytest.mark.asyncio
async def test_a_broadcast_too_big_to_go_behind_the_held_ones_is_followed_by_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broadcast too big to wait behind the held ones goes alone, and they right after it.

    A broadcast bigger than the replay buffer holds cannot wait behind
    the held ones: it goes on its own, and they go right after it.

    Mutation: sending it without starting their replay leaves them held.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone, BROADCAST_REPLAY_BUFFER_MAX_BYTES=5000)
    await _publish(pubsub, 1)
    backbone.open()
    await _publish(pubsub, 2, 6000)
    await _published(backbone, 2)

    assert backbone.numbers() == [2, 1]
    assert _held(broadcaster) == []


@pytest.mark.asyncio
async def test_a_publish_while_the_clients_resync_sends_what_the_gaps_replay_could_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish during a slow resync sends what the gap's replay could not.

    After a gap, the replay fails, as the backbone is still down for
    publishes, and the clients' resync is slow. A publish once the backbone
    is back sends the held broadcast and itself, without waiting for the
    resync to end.

    Mutation: counting the recovery's replay as due until the resync ends
    leaves both held.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone)
    resyncing = asyncio.Event()
    resync_may_end = asyncio.Event()

    async def slow_resync() -> None:
        resyncing.set()
        await resync_may_end.wait()

    broadcaster.add_reconnect_listener(slow_resync)
    async with _listening(broadcaster):
        backbone.open()
        await _subscribed(backbone)
        backbone.down = True
        await _publish(pubsub, 1)
        await backbone.drop()
        await _subscribed(backbone, 2)
        await asyncio.wait_for(resyncing.wait(), TIMEOUT)
        assert _held(broadcaster) == [1]

        backbone.down = False
        await _publish(pubsub, 2)
        await _published(backbone, 2)
        assert backbone.numbers() == [1, 2]
        resync_may_end.set()
        await _recovered(broadcaster)


@pytest.mark.asyncio
async def test_a_recovery_that_ends_before_its_replay_leaves_none_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first subscription's recovery ends during its settle wait, as at shutdown.

    A publish then sends the held broadcast and itself.

    Mutation: leaving the replay due after the recovery ended leaves both
    held.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(
        monkeypatch, backbone, BROADCAST_RESYNC_SETTLE_SECONDS=SETTLE_SECONDS
    )
    async with _listening(broadcaster):
        await _publish(pubsub, 1)
        backbone.open()
        await _subscribed(backbone)
        recovery = broadcaster._recovery_task
        assert recovery is not None
        recovery.cancel()
        with suppress(asyncio.CancelledError):
            await recovery

        await _publish(pubsub, 2)
        await _published(backbone, 2)
        assert backbone.numbers() == [1, 2]


@pytest.mark.asyncio
async def test_a_replay_that_fails_as_the_listener_first_subscribes_is_run_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no listener, publish 2 starts the replay of 1 and 2.

    A client connects while it is sending, and the listener first subscribes; then the replay fails
    and keeps both. The listener's replay sends them.

    Mutation: looking only at the buffer at the first subscription, which
    the replay under way has emptied, leaves both held.
    """
    backbone = _FlakyBackbone()
    gate = _Gate()
    backbone.publishes_go = cast("asyncio.Event", gate)
    pubsub, broadcaster = _server(monkeypatch, backbone)
    await _publish(pubsub, 1)
    gate.clear()
    backbone.open()
    await _publish(pubsub, 2)
    await _until(lambda: gate.waiting == 1, "the replay waits to send 1")

    async with _listening(broadcaster):
        await _subscribed(backbone)
        backbone.fail = 1
        gate.set()
        await _published(backbone, 2)

        assert backbone.numbers() == [1, 2]
        assert _held(broadcaster) == []


@pytest.mark.asyncio
async def test_a_publish_during_a_rerun_recovery_s_settle_wait_goes_behind_the_held_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second gap comes while the first gap's recovery resyncs the clients, with a broadcast held.

    A publish then waits behind it for the settle time after the second subscription; both are
    replayed then, while the clients' resync still runs.

    Mutations: not counting the rerun as a replay due sends both at once,
    before the other workers had the settle time to subscribe again;
    counting it due until the rerun's own replay, which runs only once the
    resync has ended, holds both until then.
    """
    clock = _clock(monkeypatch)
    backbone = _Backbone()
    pubsub, broadcaster = _server(
        monkeypatch, backbone, BROADCAST_RESYNC_SETTLE_SECONDS=SETTLE_SECONDS
    )
    resyncing = asyncio.Event()
    resync_may_end = asyncio.Event()

    async def slow_resync() -> None:
        resyncing.set()
        await resync_may_end.wait()

    broadcaster.add_reconnect_listener(slow_resync)
    async with _listening(broadcaster):
        backbone.open()
        await _subscribed(backbone)
        await backbone.drop()
        await _subscribed(backbone, 2)
        await _run_out_the_waits(clock, resyncing.is_set)

        backbone.down = True
        await _publish(pubsub, 1)
        await backbone.drop()
        await _subscribed(backbone, 3)
        backbone.down = False
        await _publish(pubsub, 2)
        await _settle(clock, backbone, SETTLE_SECONDS)

        await _published(backbone, 2)
        assert backbone.numbers() == [1, 2]
        assert _held(broadcaster) == []
        resync_may_end.set()
        recovery = broadcaster._recovery_task
        assert recovery is not None
        await _run_out_the_waits(clock, recovery.done)


@pytest.mark.asyncio
async def test_a_gap_during_a_recovery_s_settle_wait_gets_its_replay_before_the_resync_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gap during a recovery's settle wait gets its replay before the resync ends.

    A second gap comes while the first gap's recovery waits the settle
    time, and that recovery's replay fails, as the backbone is still down
    for publishes. A publish once it is back sends the held broadcast and
    itself, no sooner than the settle time after the second subscription,
    while the clients' resync still runs.

    Mutation: keeping the replay due after the first replay, as a rerun was
    requested, holds both until the resync ends.
    """
    clock = _clock(monkeypatch)
    backbone = _Backbone()
    pubsub, broadcaster = _server(
        monkeypatch, backbone, BROADCAST_RESYNC_SETTLE_SECONDS=SETTLE_SECONDS
    )
    async with _listening(broadcaster):
        backbone.open()
        await _subscribed(backbone)
        await backbone.drop()
        await _subscribed(backbone, 2)
        await loop_turns()
        clock.advance(SETTLE_SECONDS / 2)

        backbone.down = True
        await _publish(pubsub, 1)
        await backbone.drop()
        await _subscribed(backbone, 3)
        await loop_turns()
        clock.advance(SETTLE_SECONDS / 2)
        await _until(lambda: not broadcaster._replay_due, "the first replay has failed")
        assert _held(broadcaster) == [1]

        backbone.down = False
        await _publish(pubsub, 2)
        await _settle(clock, backbone, SETTLE_SECONDS / 2)
        await _published(backbone, 2)
        assert backbone.numbers() == [1, 2]
        # The resync alone waits a whole settle time once it has closed the clients.
        recovery = broadcaster._recovery_task
        assert recovery is not None
        assert not recovery.done()
        await _run_out_the_waits(clock, recovery.done)


@pytest.mark.asyncio
async def test_a_broadcast_queued_behind_a_full_buffer_logs_the_drop_as_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener is still connecting, and the buffer keeps two broadcasts.

    Publish 3 goes behind 1 and 2, and the buffer drops 1: a WARNING says so, as for a broadcast
    that failed on its own. The first subscription replays 2 and 3.

    Mutation: logging the drop at DEBUG hides it at the deployed level.
    """
    backbone = _Backbone()
    pubsub, broadcaster = _server(monkeypatch, backbone, BROADCAST_REPLAY_BUFFER_SIZE=2)
    with capture_records() as logs:
        async with _listening(broadcaster):
            for number in (1, 2, 3):
                await _publish(pubsub, number)
            assert _held(broadcaster) == [2, 3]
            backbone.open()
            await _subscribed(backbone)
            await _recovered(broadcaster)
            assert backbone.numbers() == [2, 3]

    [queued] = starting_with(logs.deployed, "Queued a broadcast")
    assert queued["level"].name == "WARNING"
    assert queued["message"].endswith("(2/2 broadcasts, 198 bytes of 67108864, dropped 1 oldest)")
