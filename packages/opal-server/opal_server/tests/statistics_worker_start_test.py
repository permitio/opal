"""A worker that starts lists every client of every worker.

It asks the other workers when it starts, and each of them sends the records of
its own clients again, one record a message. So its list does not depend on how
complete another worker's list is, as when several workers start together, nor
on how big a message the backbone takes: Postgres's NOTIFY takes less than 8000
bytes, the list of about 25 channels.

The records go out as they do after an outage (see
statistics_worker_gone_test): once however many workers ask before they do,
without the channels that left meanwhile. A worker rests between two times:
from the start of one to the next at least ``_RESEND_REST_SECONDS``, and
``_RESEND_REST_FACTOR`` times as long as they took to go out. None go out in a
gap of the broadcaster, which would drop the updates it holds for them. A
record that a worker holds already changes nothing there.

A worker of 0.10.0 answers with its whole table instead, takes the first table
sent to it, and never sends its clients' records again. On one backbone with
workers of this release, it gets their clients from their records, and they get
its clients from its table.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import cast, override
from uuid import uuid4

import asyncpg
import pytest
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.config import opal_common_config
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import statistics
from opal_server.backbone import POSTGRES_NOTIFY_MAX_BYTES
from opal_server.config import opal_server_config
from opal_server.statistics import (
    ChannelStats,
    OpalStatistics,
    ServerKeepalive,
    SyncRequest,
    held_bytes,
)
from opal_server.tests.scope_fakes import TopicListPubSub
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import SharedBackbone, _Connection, _SharedBroadcast
from opal_server.tests.statistics_worker_gone_test import (
    ADD_CLIENT,
    ADDED,
    KEEPALIVES,
    TIMEOUT_S,
    _Backbone,
    _Clock,
    _Endpoint,
    _FirstRoundOnly,
    _fleet,
    _keepalives,
    _member,
    _own_record,
    _records_sent_again,
    _started,
    _StatisticsOf0100,
    _table,
    _Worker,
    clock,
    quick_statistics,
)

# The fixtures the tests here use too, from the module that defines them.
__all__ = ["clock", "quick_statistics"]

REMOVE_CLIENT = opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL
WAKEUP = opal_server_config.STATISTICS_WAKEUP_CHANNEL
# What the statistics handler is handed with a request; it does not read it.
ASKED = Subscription(id="wakeup", subscriber_id="this-worker", topic=WAKEUP)
# Waits that end only when the test moves the loop's clock past them.
START_S = 3600.0
JITTER_S = 600.0
PAUSE_S = 60.0
REST_S = 7200.0


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_workers_that_start_together_each_list_every_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client connects to each worker before the next one listens, and then all of them ask.

    The first worker, the only one that holds every client, handles the requests
    last.

    Mutation: answering with the whole table, of which a worker takes the first,
    the second worker did not list kit-a: it took the third one's.
    """
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", START_S)
    loop_clock = LoopClock()
    backbone = _Backbone()
    workers: list[_Worker] = []
    starts: list[asyncio.Task[None]] = []
    for client in ("kit-a", "kit-b", "kit-c"):
        endpoint = _Endpoint(backbone)
        worker = _Worker(_FirstRoundOnly(cast(PubSubEndpoint, endpoint)), endpoint)
        starts.append(asyncio.create_task(worker.stats.run()))
        await until(lambda worker=worker: _listens(worker))
        await worker.connect(client)
        workers.append(worker)
    try:
        first, _, third = workers
        assert third.listed() == {"kit-c": 1}

        first.endpoint.held = True
        loop_clock.advance(START_S)
        await asyncio.gather(*starts)
        await backbone.settled()
        await first.endpoint.release()
        for worker in workers:
            await worker.records_sent_again()

        everyone = {"kit-a": 1, "kit-b": 1, "kit-c": 1}
        assert [worker.listed() for worker in workers] == [everyone] * 3
    finally:
        for worker in workers:
            await worker.stats.stop()


def _listens(worker: _Worker) -> bool:
    """Whether ``worker`` made its last subscription (``OpalStatistics.run``)."""
    return any(
        endpoint is worker.endpoint and topic == REMOVE_CLIENT
        for endpoint, topic, _ in worker.endpoint.backbone._listeners
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_that_starts_beside_one_still_starting_lists_every_client() -> None:
    """As in a rolling restart: the second worker has a client before it hears of kit-a.

    Mutation: answering with the whole table, of which a worker takes the first,
    the third worker did not list kit-a: it took the second one's.
    """
    backbone = _Backbone()
    first = await _started(backbone)
    await first.connect("kit-a")
    first.endpoint.held = True
    second = await _started(backbone)
    await second.connect("kit-b")
    third = await _started(backbone)
    try:
        await second.records_sent_again()
        assert "kit-a" not in second.listed()

        await first.endpoint.release()
        await first.records_sent_again()

        everyone = {"kit-a": 1, "kit-b": 1}
        assert first.listed() == second.listed() == third.listed() == everyone
    finally:
        for worker in (first, second, third):
            await worker.stats.stop()


class _NotifyConnection(_Connection):
    """A connection to the shared backbone that refuses the payloads Postgres's NOTIFY does."""

    @override
    async def publish(self, channel: str, message: str) -> None:
        if len(message.encode()) >= POSTGRES_NOTIFY_MAX_BYTES:
            msg = "payload string too long"
            raise asyncpg.exceptions.InvalidParameterValueError(msg)
        await super().publish(channel, message)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_on_a_postgres_backbone_a_worker_that_starts_lists_forty_clients() -> None:
    """Their list as one message is more than NOTIFY takes.

    Mutation: answering with the whole table, the backbone refused the answer,
    and the new worker listed no client.
    """
    backbone = SharedBackbone()

    def notify(_url: str) -> _SharedBroadcast:
        return _SharedBroadcast(_NotifyConnection(backbone))

    async with _fleet(backbone, _member(backbone, notify)) as (running,):
        for number in range(40):
            await running.connect(f"kit-{number}")
        await until(lambda: len(running.channels()) == 40)
        assert len(_table(running.stats).model_dump_json()) > POSTGRES_NOTIFY_MAX_BYTES

        async with _fleet(backbone, _member(backbone, notify)) as (new,):
            await until(lambda: len(new.channels()) == 40)

            assert new.stats.state.clients == running.stats.state.clients


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize(
    "starting",
    [
        pytest.param(_FirstRoundOnly, id="this-release-starts"),
        pytest.param(_StatisticsOf0100, id="0.10.0-starts"),
    ],
)
async def test_beside_a_worker_of_0_10_0_a_worker_that_starts_lists_every_client_once(
    starting: type[OpalStatistics],
) -> None:
    """As in a rolling upgrade, or a rollback, with workers of both releases on one backbone.

    The worker of 0.10.0 started when the backbone was down and does not list
    kit-new, so its table lacks it. It answers first.

    Mutation: answering with the whole table, of which a worker takes the first,
    the worker that started did not list kit-new; without the table of a worker
    of 0.10.0 taken, one of this release did not list kit-old.
    """
    backbone = _Backbone()
    current = await _started(backbone)
    await current.connect("kit-new")
    await backbone.settled()
    backbone.down = True
    earlier = await _started(backbone, _StatisticsOf0100)
    await backbone.settled()
    backbone.down = False
    await earlier.connect("kit-old")
    await backbone.settled()
    assert earlier.listed() == {"kit-old": 1}

    current.endpoint.held = True
    started = await _started(backbone, starting)
    try:
        await backbone.settled()
        await current.endpoint.release()
        await current.records_sent_again()

        for worker in (current, earlier, started):
            assert worker.listed() == {"kit-new": 1, "kit-old": 1}
    finally:
        for worker in (current, earlier, started):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize("has_client", [True, False], ids=["with-a-client", "without-one"])
async def test_a_worker_answers_with_the_records_of_its_own_clients_only(
    *, has_client: bool
) -> None:
    """Not with another worker's records, nor with those of a worker of an earlier release.

    Mutation: sending every record the worker held, it sent the other two;
    without the check that it has clients, a worker without any started to send.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    own = [_own_record(stats)] if has_client else []
    others = [
        ChannelStats(rpc_id=f"rpc-{name}", client_id=name, topics=["policy_data"], worker_id=name)
        for name in ("other", "")
    ]
    for record in [*own, *others]:
        await stats._add_client(ADDED, record.model_dump())

    await _asked_by(stats, "new")
    assert (stats._resend_task is not None) == has_client
    await _records_sent_again(stats)

    assert endpoint.published == [([ADD_CLIENT], record.model_dump()) for record in own]


async def _asked_by(stats: OpalStatistics, *workers: str) -> None:
    for worker in workers:
        request = SyncRequest(requesting_worker_id=worker)
        await stats._receive_other_worker_wakeup_message(ASKED, request.model_dump())


@pytest.fixture
def long_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each wait for sending the records again is the longest it can be, and hours long."""
    monkeypatch.setattr(statistics, "uniform", lambda _low, high: high)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", JITTER_S)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", PAUSE_S)
    monkeypatch.setattr(statistics, "_RESEND_REST_SECONDS", REST_S)


async def _with_clients(count: int) -> tuple[OpalStatistics, TopicListPubSub, list[ChannelStats]]:
    """A worker with ``count`` clients, what it publishes, and its clients' records."""
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    records = [_own_record(stats, number) for number in range(count)]
    for record in records:
        await stats._add_client(ADDED, record.model_dump())
    return stats, endpoint, records


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_workers_that_ask_together_get_the_records_once_and_a_later_one_after_the_rest() -> (
    None
):
    """As when a worker crashes and starts again in a loop: it asks at each start.

    The third request comes while the records go out, so they all go out once
    more, but not before the rest since they started to is over.

    Mutation: without the rest, the records went out again after the usual wait;
    with it counted from when they were out, they did not go out again in time.
    """
    loop_clock = LoopClock()
    stats, endpoint, records = await _with_clients(2)
    once = [([ADD_CLIENT], record.model_dump()) for record in records]

    await _asked_by(stats, "new-1", "new-2")
    await loop_turns()
    loop_clock.advance(JITTER_S)
    await until(lambda: len(endpoint.published) == 1)
    await _asked_by(stats, "new-3")
    loop_clock.advance(PAUSE_S)
    await until(lambda: endpoint.published == once)
    await loop_turns()

    loop_clock.advance(REST_S / 2)
    await loop_turns()
    assert endpoint.published == once

    loop_clock.advance(REST_S / 2 - PAUSE_S)
    await until(lambda: len(endpoint.published) == 3)
    loop_clock.advance(PAUSE_S)
    await _records_sent_again(stats)
    assert endpoint.published == once + once


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_a_worker_sends_its_records_at_most_a_quarter_of_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As with thousands of clients: here two records take as long as the least rest.

    The backbone carries the policy and data updates too.

    Mutation: with the least rest alone, the records went out again after the
    usual wait; with the rest counted from when they were out, not in time.
    """
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", REST_S)
    loop_clock = LoopClock()
    stats, endpoint, records = await _with_clients(2)
    once = [([ADD_CLIENT], record.model_dump()) for record in records]

    await _asked_by(stats, "new-1")
    await loop_turns()
    loop_clock.advance(JITTER_S)
    await until(lambda: len(endpoint.published) == 1)
    await _asked_by(stats, "new-2")
    loop_clock.advance(REST_S)
    await until(lambda: endpoint.published == once)
    await loop_turns()

    loop_clock.advance(3 * REST_S - JITTER_S)
    await loop_turns()
    assert endpoint.published == once

    loop_clock.advance(JITTER_S)
    await until(lambda: len(endpoint.published) == 3)
    loop_clock.advance(REST_S)
    await _records_sent_again(stats)
    assert endpoint.published == once + once


async def _sending_ended(stats: OpalStatistics) -> None:
    """Once ``stats`` neither sends its records nor waits to, and what it sent is published."""
    await until(lambda: stats._resend_task is not None and stats._resend_task.done())
    await loop_turns()


class _Gap:
    """What the statistics read of a broadcaster; the test sets whether it is in a gap."""

    in_gap = False


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_a_gap_ends_the_sending_and_the_time_it_took_counts_for_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gap begins in the pause after the first record, which is as long as the least rest.

    Asked again after the gap, the worker sends all its records, from the first.

    Mutation: without the look before each record, the second one went out in
    the gap; with the sending resumed by itself, its task did not end; with the
    least rest alone after it, the records went out again too early.
    """
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", REST_S)
    loop_clock = LoopClock()
    stats, endpoint, records = await _with_clients(2)
    broadcaster = _Gap()
    endpoint.broadcaster = cast(EventBroadcaster, broadcaster)
    once = [([ADD_CLIENT], record.model_dump()) for record in records]

    await _asked_by(stats, "new")
    await loop_turns()
    loop_clock.advance(JITTER_S)
    await until(lambda: len(endpoint.published) == 1)
    broadcaster.in_gap = True
    loop_clock.advance(REST_S)
    await _sending_ended(stats)
    assert endpoint.published == once[:1]

    broadcaster.in_gap = False
    await _asked_by(stats, "new")
    await loop_turns()
    loop_clock.advance(3 * REST_S - JITTER_S)
    await loop_turns()
    assert endpoint.published == once[:1]

    loop_clock.advance(JITTER_S)
    await until(lambda: len(endpoint.published) == 2)
    loop_clock.advance(REST_S)
    await _records_sent_again(stats)
    assert endpoint.published == once[:1] + once


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_no_sending_starts_in_a_gap() -> None:
    """It sent nothing, so the worker does not rest when it is asked after the gap.

    Mutation: without the look before the sending, it counted as one, and the
    record did not go out after the usual wait.
    """
    loop_clock = LoopClock()
    stats, endpoint, [record] = await _with_clients(1)
    broadcaster = _Gap()
    endpoint.broadcaster = cast(EventBroadcaster, broadcaster)

    for in_gap in (True, False):
        await _asked_by(stats, "new")
        await loop_turns()
        broadcaster.in_gap = in_gap
        loop_clock.advance(JITTER_S)
        await _sending_ended(stats)
        assert endpoint.published == ([] if in_gap else [([ADD_CLIENT], record.model_dump())])


async def _starts(stats: OpalStatistics, _clock: type[_Clock]) -> None:
    await _asked_by(stats, "new")


async def _is_heard_again(stats: OpalStatistics, clock: type[_Clock]) -> None:
    await _keepalives(stats, "quiet")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()
    await _keepalives(stats, "quiet")


async def _heard_this_one_again(stats: OpalStatistics, _clock: type[_Clock]) -> None:
    keepalive = ServerKeepalive(worker_id="other", heard_again=[stats._worker_id])
    await stats._receive_other_worker_keepalive_message(KEEPALIVES, keepalive.model_dump())


async def _had_a_late_keepalive(stats: OpalStatistics, clock: type[_Clock]) -> None:
    await stats._keepalive_round()
    clock.seconds += TIMEOUT_S
    await stats._keepalive_round()


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
@pytest.mark.parametrize(
    "asks",
    [
        pytest.param(_starts, id="a-worker-starts"),
        pytest.param(_is_heard_again, id="a-worker-is-heard-again"),
        pytest.param(_heard_this_one_again, id="a-worker-heard-this-one-again"),
        pytest.param(_had_a_late_keepalive, id="this-worker-s-keepalive-is-late"),
    ],
)
async def test_every_record_goes_out_after_the_rest_for_what_asked_during_it(
    monkeypatch: pytest.MonkeyPatch,
    clock: type[_Clock],
    asks: Callable[[OpalStatistics, type[_Clock]], Awaitable[None]],
) -> None:
    """Each way to have the records sent again, once the last sending is over.

    A client that connected since is among them.

    Mutation: with what asks during the rest ignored, no record went out after it.
    """
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", TIMEOUT_S)
    loop_clock = LoopClock()
    stats, endpoint, [record] = await _with_clients(1)
    await _asked_by(stats, "earlier")
    await loop_turns()
    loop_clock.advance(JITTER_S)
    await _sending_ended(stats)
    assert _records_sent(endpoint) == [record.model_dump()]
    connected_since = _own_record(stats, 1)
    await stats._add_client(ADDED, connected_since.model_dump())

    await asks(stats, clock)
    await loop_turns()
    loop_clock.advance(REST_S - JITTER_S)
    await loop_turns()
    assert _records_sent(endpoint) == [record.model_dump()]

    loop_clock.advance(JITTER_S)
    await until(lambda: len(_records_sent(endpoint)) == 2)
    loop_clock.advance(PAUSE_S)
    await _records_sent_again(stats)
    assert _records_sent(endpoint)[1:] == [record.model_dump(), connected_since.model_dump()]


def _records_sent(endpoint: TopicListPubSub) -> list[object]:
    return [message for topics, message in endpoint.published if topics == [ADD_CLIENT]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_an_update_held_in_a_gap_is_not_dropped_for_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the library broadcaster, which holds one broadcast here, and drops the oldest first.

    Mutation: with the records going on in the gap, the other worker did not get
    the update.
    """
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    # No keepalive either while the test moves the clock.
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", START_S * 24)
    loop_clock = LoopClock()
    backbone = SharedBackbone()
    members = _member(backbone, buffer_size=1), _member(backbone)
    async with _fleet(backbone, *members) as (sender, other):
        updates: list[object] = []

        async def on_update(_subscription: Subscription, data: object) -> None:
            updates.append(data)

        await other.endpoint.subscribe(["policy_data"], on_update)
        for client in ("kit-one", "kit-two"):
            await sender.connect(client)
        await until(lambda: len(other.channels()) == 2)

        await _asked_by(sender.stats, "new")
        await loop_turns()
        loop_clock.advance(JITTER_S)
        await until(lambda: not sender.stats._resend_due)
        backbone.fault()
        await until(lambda: sender.broadcaster.in_gap)
        await sender.endpoint.publish(["policy_data"], "update")
        loop_clock.advance(PAUSE_S)
        await until(lambda: sender.stats._next_resend)
        await loop_turns()
        backbone.recover()

        await until(lambda: updates == ["update"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_client_that_leaves_while_its_record_goes_out_again_is_listed_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the library broadcaster. It leaves before the record reached any worker.

    Its removal follows the record on the same way, so every worker gets it last.

    Mutation: with a record filed only a few turns of the loop after it came,
    both workers listed kit-leaves again, for good.
    """
    backbone = SharedBackbone()
    async with _fleet(backbone, _member(backbone), _member(backbone)) as (owner, other):
        for client in ("kit-leaves", "kit-stays"):
            await owner.connect(client)
        await until(lambda: len(owner.channels()) == len(other.channels()) == 2)
        [leaving] = owner.stats.state.clients["kit-leaves"]
        publish = owner.stats._publish
        removals: list[asyncio.Task[None]] = []

        def publish_and_leave(channel: str, message: object) -> None:
            publish(channel, message)
            if message == leaving.model_dump():
                removal = owner.stats.remove_client(leaving.rpc_id, [])
                removals.append(asyncio.create_task(removal))

        monkeypatch.setattr(owner.stats, "_publish", publish_and_leave)
        await _asked_by(owner.stats, "new")
        await until(lambda: removals)
        await asyncio.wait(removals)
        await owner.connect("kit-last")
        await until(lambda: "kit-last" in other.listed())

        assert owner.listed() == other.listed() == {"kit-stays": 1, "kit-last": 1}


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_after_a_quiet_time_the_records_go_out_after_the_usual_wait() -> None:
    """Mutation: resting each time, the records did not go out the second time."""
    loop_clock = LoopClock()
    stats, endpoint, [record] = await _with_clients(1)

    for times in (1, 2):
        await _asked_by(stats, "new")
        await loop_turns()
        loop_clock.advance(JITTER_S)
        await until(lambda times=times: len(endpoint.published) == times)
        await loop_turns()
        loop_clock.advance(REST_S)

    assert endpoint.published == [([ADD_CLIENT], record.model_dump())] * 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_a_channel_that_left_before_the_records_go_out_is_not_sent() -> None:
    """Its removal goes out again, before the records.

    Mutation: sending the records the worker held when it was asked, it sent the
    first one.
    """
    loop_clock = LoopClock()
    stats, endpoint, [left, stays] = await _with_clients(2)

    await _asked_by(stats, "new")
    await loop_turns()
    await stats.remove_client(left.rpc_id, [])
    loop_clock.advance(JITTER_S)
    await until(lambda: len(endpoint.published) == 2)
    loop_clock.advance(PAUSE_S)
    await _records_sent_again(stats)

    assert endpoint.published == [
        ([REMOVE_CLIENT], left.rpc_id),
        ([REMOVE_CLIENT], left.rpc_id),
        ([ADD_CLIENT], stays.model_dump()),
    ]


# What a record of _Worker.connect("kit") holds in a table.
RECORD_BYTES = held_bytes(
    ChannelStats(rpc_id=uuid4().hex, client_id="kit", topics=["policy_data"], worker_id=uuid4().hex)
)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize(
    ("setting", "limit"),
    [("MAX_CHANNELS_PER_CLIENT", 1), ("STATISTICS_MAX_BYTES", RECORD_BYTES)],
    ids=["channels-per-client", "bytes"],
)
@pytest.mark.parametrize("room_for", [2, 3])
async def test_records_sent_again_count_once_toward_the_limits(
    monkeypatch: pytest.MonkeyPatch, setting: str, limit: int, room_for: int
) -> None:
    """The client has three channels, and each worker room for two or three of them.

    Two workers start one after the other, so the first two get records twice.

    Mutation: keeping each record a worker gets as one more, the workers with
    room for three listed one of the first channels twice.
    """
    monkeypatch.setattr(opal_server_config, setting, limit * room_for)
    backbone = _Backbone()
    workers = [await _started(backbone)]
    try:
        for _ in range(3):
            await workers[0].connect("kit")
        for _ in range(2):
            workers.append(await _started(backbone))
            await backbone.settled()
            await workers[0].records_sent_again()

        for worker in workers:
            assert worker.listed() == {"kit": room_for}
            assert worker.channels() == workers[0].channels()
            assert worker.stats._state_bytes == room_for * RECORD_BYTES
    finally:
        for worker in workers:
            await worker.stats.stop()
