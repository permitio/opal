"""The client records of a server worker that stops go from every worker's statistics.

Each record names the worker its client's channel is connected to. A worker
that is killed removes none of its records, so each worker drops them once it
has not heard that worker's keepalive within
``OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT``, as it drops the worker from its
servers. A worker that starts in its place takes the others' records from one
of them, also when a client connected to it first, and drops the killed
worker's ones in the same round as the others: it counts a worker it never
heard from as heard from when it started to listen, not when its app was made.
A record from a worker of an earlier release names no worker, and stays until
its channel goes.

A worker that was only quiet, as in a broadcaster outage or with its event loop
held up, gets its clients listed again without any of them connecting again
when it dropped the worker that dropped it, or when its own keepalives were
three quarters of the timeout or more apart. A worker that hears again a worker
it dropped sends the records of its own clients again, as the other often
dropped them too; so does a worker whose keepalives were that far apart. A
worker counts the time since it heard another only up to a quarter of the
timeout after its keepalive before, so that one held up drops no worker whose
keepalives waited for it. The records go out spread out, each as the worker
holds it then, and once however many workers it hears again at once.
"""

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, ClassVar, cast
from uuid import uuid4

import pytest
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.statistics import ChannelStats, OpalStatistics, ServerKeepalive, SyncResponse
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT, TopicListPubSub
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone

ADD_CLIENT = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
KEEPALIVE = opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL
STATE_SYNC = opal_server_config.STATISTICS_STATE_SYNC_CHANNEL
TIMEOUT_S = 20.0
BOTH = {"kit-one": 1, "kit-two": 1}
SETTLE_S = 5  # only ends a wait for messages that never arrive
# What the statistics handlers are handed with a message; they do not read it.
ADDED = Subscription(id="add-client", subscriber_id="this-worker", topic=ADD_CLIENT)
KEEPALIVES = Subscription(id="keepalives", subscriber_id="this-worker", topic=KEEPALIVE)

type _Callback = Callable[[Subscription, object], Awaitable[None]]


class _Clock:
    """What the statistics use of ``datetime``: ``seconds`` since the epoch, moved by the test."""

    seconds: ClassVar[float]

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return datetime.fromtimestamp(cls.seconds, tz)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> type[_Clock]:
    class _Still(_Clock):
        seconds = time.time()

    monkeypatch.setattr(statistics, "datetime", _Still)
    return _Still


class _Backbone:
    """The broadcaster: a publish reaches every worker listening, its own too, as JSON.

    A killed worker hears nothing, and nothing it publishes goes out. A publish
    made while the backbone is ``down`` reaches only its own worker: the others
    never get it. A worker whose event loop is ``held`` up handles what reaches
    it only once it is released.
    """

    def __init__(self) -> None:
        self._listeners: list[tuple[_Endpoint, str, _Callback]] = []
        self._pending = 0
        self._idle = asyncio.Event()
        self.down = False

    def listen(self, endpoint: _Endpoint, topics: list[str], callback: _Callback) -> None:
        self._listeners.extend((endpoint, topic, callback) for topic in topics)

    def deliver(
        self, sender: _Endpoint, topics: list[str], data: object
    ) -> Coroutine[Any, Any, None]:
        self._pending += 1
        self._idle.clear()
        data = json.loads(json.dumps(data))
        return self._delivered(sender, topics, data, to_others=not self.down)

    async def _delivered(
        self, sender: _Endpoint, topics: list[str], data: object, *, to_others: bool
    ) -> None:
        try:
            for endpoint, topic, callback in list(self._listeners):
                reached = endpoint is sender or to_others
                if topic in topics and reached and not sender.killed and not endpoint.killed:
                    heard = Subscription(id=topic, subscriber_id="worker", topic=topic)
                    if endpoint.held:
                        endpoint.waiting.append((callback, heard, data))
                    else:
                        await callback(heard, data)
        finally:
            self._pending -= 1
            if not self._pending:
                self._idle.set()

    async def settled(self) -> None:
        """Once every message published so far has reached its listeners."""
        async with asyncio.timeout(SETTLE_S):
            while self._pending:
                await self._idle.wait()


class _Endpoint:
    """A worker's pub/sub endpoint on the backbone."""

    def __init__(self, backbone: _Backbone) -> None:
        self.backbone = backbone
        self.killed = False
        self.held = False
        self.waiting: list[tuple[_Callback, Subscription, object]] = []

    async def subscribe(self, topics: list[str], callback: _Callback) -> None:
        self.backbone.listen(self, topics, callback)

    def publish(self, topics: list[str], data: object) -> Coroutine[Any, Any, None]:
        return self.backbone.deliver(self, topics, data)

    async def release(self) -> None:
        """The worker's event loop runs again: it handles what waited for it, in order."""
        self.held = False
        waiting, self.waiting = self.waiting, []
        for callback, heard, data in waiting:
            await callback(heard, data)


@dataclass(frozen=True)
class _Worker:
    stats: OpalStatistics
    endpoint: _Endpoint

    async def connect(self, client_id: str) -> str:
        """A client connects to this worker, which publishes its record as PubSub files it.

        Returns:
            The id of the client's channel.
        """
        record = ChannelStats(
            rpc_id=uuid4().hex,
            client_id=client_id,
            topics=["policy_data"],
            worker_id=self.stats._worker_id,
        )
        await self.endpoint.publish([ADD_CLIENT], record.model_dump())
        return record.rpc_id

    async def keepalive_round(self) -> None:
        """Drop the workers not heard from by now, and send this worker's keepalive.

        That is the keepalive round of a worker of 0.10.0. The keepalive task's round
        (``OpalStatistics._keepalive_round``) counts the time only up to a quarter of
        the timeout after the round before, and sends the records again after
        keepalives far apart.
        """
        await self.stats._expire_old_servers()
        keepalive = ServerKeepalive(worker_id=self.stats._worker_id)
        await self.endpoint.publish([KEEPALIVE], keepalive.model_dump())

    async def records_sent_again(self) -> None:
        """Once the records this worker sends again are out, and have reached the others."""
        task = self.stats._resend_task
        if task is not None:
            await asyncio.wait({task})
        await self.endpoint.backbone.settled()

    def listed(self) -> dict[str, int]:
        return _listed(self.stats)

    def channels(self) -> set[str]:
        return _channels(self.stats)


def _listed(stats: OpalStatistics) -> dict[str, int]:
    """How many records ``GET /statistics`` lists for each client."""
    return {client: len(records) for client, records in stats.state.clients.items()}


def _channels(stats: OpalStatistics) -> set[str]:
    """The ids of the channels ``GET /statistics`` lists."""
    return {record.rpc_id for records in stats.state.clients.values() for record in records}


async def _started(backbone: _Backbone) -> _Worker:
    endpoint = _Endpoint(backbone)
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats.run()
    return _Worker(stats, endpoint)


async def _outage(backbone: _Backbone, clock: type[_Clock], workers: tuple[_Worker, ...]) -> None:
    """The backbone down for longer than the timeout, with each worker's keepalive rounds."""
    backbone.down = True
    for _ in range(3):
        clock.seconds += TIMEOUT_S / 2
        for worker in workers:
            await worker.keepalive_round()
    await backbone.settled()
    backbone.down = False


@pytest.fixture
def quick_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", TIMEOUT_S)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_each_worker_lists_a_killed_workers_client_once_after_the_timeout(
    clock: type[_Clock],
) -> None:
    """As in ``opal-server run`` when one of its two workers is killed and started again.

    Mutation: without the records dropped with their worker, the survivor listed
    kit-two twice; without the answer taken when a client came first, the new
    worker did not list kit-one; counting the killed worker from the answer, the
    new worker listed kit-two twice a round longer; without a record counted as
    word from its worker, the survivor dropped kit-two's new record before the
    new worker's first keepalive.
    """
    backbone = _Backbone()
    survivor, killed = await _started(backbone), await _started(backbone)
    await survivor.connect("kit-one")
    await killed.connect("kit-two")
    await backbone.settled()
    assert survivor.listed() == killed.listed() == BOTH

    clock.seconds += 5
    for worker in (survivor, killed):
        await worker.keepalive_round()
    killed.endpoint.killed = True
    await killed.stats.stop()

    clock.seconds += 1
    new = await _started(backbone)
    try:
        # kit-two connects again, to the new worker, before the survivor answers its request,
        # and the survivor's keepalive round comes before the new worker's first keepalive.
        await new.connect("kit-two")
        await survivor.keepalive_round()
        clock.seconds += 3
        await backbone.settled()

        clock.seconds += 7
        for worker in (survivor, new):
            await worker.keepalive_round()
        clock.seconds += 11
        for worker in (survivor, new):
            await worker.keepalive_round()
        await backbone.settled()

        assert survivor.listed() == new.listed() == BOTH
    finally:
        for worker in (survivor, new):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_that_listens_long_after_its_app_was_made_keeps_the_records_it_is_sent(
    clock: type[_Clock],
) -> None:
    """As when the backbone is slow to connect at the start.

    Mutation: counting the workers of the records sent from when the app was made,
    it dropped the answering worker's records before it could hear that worker.
    """
    backbone = _Backbone()
    endpoint = _Endpoint(backbone)
    worker = _Worker(OpalStatistics(cast(PubSubEndpoint, endpoint)), endpoint)
    clock.seconds += TIMEOUT_S + 5
    await worker.stats.run()
    await backbone.settled()
    try:
        record = ChannelStats(
            rpc_id="rpc-0", client_id="kit-one", topics=["policy_data"], worker_id="survivor"
        )
        answer = SyncResponse(
            requesting_worker_id=worker.stats._worker_id,
            clients={"kit-one": [record]},
            rpc_id_to_client_id={"rpc-0": "kit-one"},
        )
        synced = Subscription(id="state-sync", subscriber_id="this-worker", topic=STATE_SYNC)
        await worker.stats._receive_other_worker_synced_state(synced, answer.model_dump())
        await worker.stats._expire_old_servers()

        assert worker.listed() == {"kit-one": 1}
    finally:
        await worker.stats.stop()


@pytest.mark.asyncio
async def test_a_record_from_a_worker_of_an_earlier_release_stays_until_its_channel_goes(
    clock: type[_Clock],
) -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    record = {"rpc_id": "rpc-0", "client_id": "client-0", "topics": ["policy_data"]}

    await stats._add_client(ADDED, record)
    clock.seconds += opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT + 1
    await stats._expire_old_servers()

    assert list(stats.state.clients) == ["client-0"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_after_an_outage_past_the_timeout_each_worker_lists_every_client_again(
    clock: type[_Clock],
) -> None:
    """As in ``opal-server run`` with two workers and the broadcaster down for 30 seconds.

    No client connects again: the channels listed after are the ones listed before.

    Mutation: without the records sent again when a dropped worker is heard
    again, each worker listed only its own client.
    """
    backbone = _Backbone()
    one, two = await _started(backbone), await _started(backbone)
    try:
        await one.connect("kit-one")
        await two.connect("kit-two")
        await backbone.settled()
        channels = one.channels()
        assert two.channels() == channels

        await _outage(backbone, clock, (one, two))
        assert one.listed() == {"kit-one": 1}
        assert two.listed() == {"kit-two": 1}

        clock.seconds += TIMEOUT_S / 2
        for worker in (one, two):
            await worker.keepalive_round()
        for worker in (one, two):
            await worker.records_sent_again()

        assert one.listed() == two.listed() == BOTH
        assert one.channels() == two.channels() == channels
    finally:
        for worker in (one, two):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_whose_keepalives_were_far_apart_sends_its_records_again(
    clock: type[_Clock],
) -> None:
    """As when one worker's keepalive is lost, and its event loop is then held up for 6 seconds.

    Its keepalives went out 16 seconds apart, more than three quarters of the
    timeout. The other worker counts the time to when its round runs, as a
    worker of 0.10.0 does: it had not heard the held-up one for the timeout,
    and dropped kit-one. Its keepalive waited for the held-up worker until the
    late round had run, which dropped no one.

    Mutation: without the records sent again after keepalives that far apart,
    or sending them only after keepalives the timeout apart, the other worker
    did not list kit-one.
    """
    backbone = _Backbone()
    held_up, other = await _started(backbone), await _started(backbone)
    try:
        await held_up.connect("kit-one")
        await held_up.stats._keepalive_round()
        await other.keepalive_round()
        await backbone.settled()
        clock.seconds += 4
        backbone.down = True
        await held_up.stats._keepalive_round()
        await backbone.settled()
        backbone.down = False

        held_up.endpoint.held = True
        clock.seconds += 16
        await other.keepalive_round()
        await backbone.settled()
        assert other.listed() == {}

        await held_up.stats._keepalive_round()
        await held_up.endpoint.release()
        await held_up.records_sent_again()

        assert other.listed() == {"kit-one": 1}
    finally:
        for worker in (held_up, other):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_held_up_worker_drops_no_worker_whose_keepalives_waited_for_it(
    clock: type[_Clock],
) -> None:
    """As when a worker's event loop is held up for 12 seconds, 10 ms after a keepalive round.

    The other worker's keepalive before that round reached the held-up worker
    10 seconds before it; the next ones, 10 ms and 10 seconds after it, wait
    until the late round has run. The other worker heard the held-up one within
    the timeout each time: it dropped no one, so it sends no records again.

    Mutation: counting the time since the other worker was heard up to when the
    late round ran, or up to half the timeout after the round before, the
    held-up worker dropped kit-two and did not list it again.
    """
    backbone = _Backbone()
    held_up, other = await _started(backbone), await _started(backbone)
    try:
        await backbone.settled()
        await held_up.connect("kit-one")
        await other.connect("kit-two")
        await other.keepalive_round()
        clock.seconds += 10
        await held_up.stats._keepalive_round()
        await backbone.settled()

        held_up.endpoint.held = True
        for seconds in (0.01, 10):
            clock.seconds += seconds
            await other.keepalive_round()
        await backbone.settled()
        clock.seconds += 2
        await held_up.stats._keepalive_round()
        await held_up.endpoint.release()
        await held_up.records_sent_again()

        assert held_up.listed() == other.listed() == BOTH
    finally:
        for worker in (held_up, other):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_client_that_leaves_while_the_records_go_out_again_is_not_listed_again(
    clock: type[_Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """kit-gone leaves during the pause after kit-stays's record went out again.

    Mutation: sending the records the worker held when it began, the other
    worker listed kit-gone, which had left, until it restarted.
    """
    monkeypatch.setattr(statistics, "uniform", lambda _low, high: high)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0.3)
    backbone = _Backbone()
    one, two = await _started(backbone), await _started(backbone)
    try:
        await one.connect("kit-stays")
        gone = await one.connect("kit-gone")
        for worker in (one, two):
            await worker.keepalive_round()
        await _outage(backbone, clock, (one, two))

        await two.keepalive_round()
        await until(lambda: "kit-stays" in two.listed())
        await one.stats.remove_client(gone, [])
        await one.records_sent_again()

        assert two.listed() == {"kit-stays": 1}
    finally:
        for worker in (one, two):
            await worker.stats.stop()


async def _keepalives(stats: OpalStatistics, *workers: str) -> None:
    for worker in workers:
        await stats._receive_other_worker_keepalive_message(KEEPALIVES, {"worker_id": worker})


async def _records_sent_again(stats: OpalStatistics) -> None:
    task = stats._resend_task
    if task is not None:
        await asyncio.wait({task})
    await stats._publish_tasks.shutdown()


def _own_record(stats: OpalStatistics, number: int = 0) -> ChannelStats:
    return ChannelStats(
        rpc_id=f"rpc-own-{number}",
        client_id=f"kit-own-{number}",
        topics=["policy_data"],
        reporter="0123456789abcdef",
        worker_id=stats._worker_id,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_sends_again_only_its_own_clients_records_as_they_were_published(
    clock: type[_Clock],
) -> None:
    """Not another worker's records, nor those of a worker of an earlier release.

    Each goes on the add-client channel as the record its client's connection
    published, which workers of every release take.

    Mutation: sending every record the worker held, it sent the other two.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    own = _own_record(stats)
    other = ChannelStats(
        rpc_id="rpc-other", client_id="kit-other", topics=["policy_data"], worker_id="other"
    )
    earlier = ChannelStats(rpc_id="rpc-earlier", client_id="kit-earlier", topics=["policy_data"])
    for record in (own, other, earlier):
        await stats._add_client(ADDED, record.model_dump())
    await _keepalives(stats, "quiet")
    clock.seconds += TIMEOUT_S
    await _keepalives(stats, "other")
    await stats._expire_old_servers()

    await _keepalives(stats, "quiet")
    await _records_sent_again(stats)

    assert endpoint.published == [([ADD_CLIENT], own.model_dump())]
    assert set(stats.state.clients) == {"kit-own-0", "kit-other", "kit-earlier"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_workers_heard_again_together_get_the_records_sent_once(
    clock: type[_Clock],
) -> None:
    """Mutation: sending the records for each worker heard again, they went twice."""
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    own = _own_record(stats)
    await stats._add_client(ADDED, own.model_dump())
    await _keepalives(stats, "quiet-1", "quiet-2")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()

    await _keepalives(stats, "quiet-1", "quiet-2")
    await _records_sent_again(stats)

    assert endpoint.published == [([ADD_CLIENT], own.model_dump())]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_heard_again_while_the_records_go_out_gets_them_all_once_more(
    clock: type[_Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may have missed those that went out before it listened again.

    Mutation: not sending them once more, the records went out only once.
    """
    monkeypatch.setattr(statistics, "uniform", lambda _low, high: high)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0.2)
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    records = [_own_record(stats, number) for number in range(2)]
    for record in records:
        await stats._add_client(ADDED, record.model_dump())
    await _keepalives(stats, "early", "late")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()

    await _keepalives(stats, "early")
    await until(lambda: endpoint.published)
    await _keepalives(stats, "late")
    await _records_sent_again(stats)

    sent = [([ADD_CLIENT], record.model_dump()) for record in records]
    assert endpoint.published == sent + sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_remembers_only_the_latest_workers_it_dropped(
    clock: type[_Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: without the limit, hearing quiet-1 again sent the records."""
    monkeypatch.setattr(statistics, "_DROPPED_SERVERS_KEPT", 2)
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    own = _own_record(stats)
    await stats._add_client(ADDED, own.model_dump())
    await _keepalives(stats, "quiet-1", "quiet-2", "quiet-3")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()

    await _keepalives(stats, "quiet-1")
    assert stats._resend_task is None
    await _keepalives(stats, "quiet-3")
    await _records_sent_again(stats)

    assert endpoint.published == [([ADD_CLIENT], own.model_dump())]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_stopped_while_it_waits_to_send_its_records_again_sends_none(
    clock: type[_Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: without the sending cancelled, the record went out after the worker stopped."""
    monkeypatch.setattr(statistics, "uniform", lambda _low, high: high)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", 0.2)
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats._add_client(ADDED, _own_record(stats).model_dump())
    await _keepalives(stats, "quiet")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()
    await _keepalives(stats, "quiet")
    await asyncio.sleep(0)

    await stats.stop()
    await asyncio.sleep(0.3)
    await stats._publish_tasks.shutdown()

    assert stats._resend_task is None
    assert endpoint.published == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_stopped_before_its_records_start_to_go_out_again_stops(
    clock: type[_Clock],
) -> None:
    """The task that sends them is cancelled before its first step.

    Mutation: awaiting the cancelled task itself, stop raised CancelledError.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats._add_client(ADDED, _own_record(stats).model_dump())
    await _keepalives(stats, "quiet")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()
    await _keepalives(stats, "quiet")

    await stats.stop()
    await stats._publish_tasks.shutdown()

    assert stats._resend_task is None
    assert endpoint.published == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_stopped_worker_that_hears_a_worker_it_dropped_sends_no_records(
    clock: type[_Clock],
) -> None:
    """As while the server shuts down: the broadcaster still delivers after the worker stopped.

    Mutation: without the worker kept stopped, it sent its record after it stopped.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats._add_client(ADDED, _own_record(stats).model_dump())
    await _keepalives(stats, "quiet")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()
    await stats.stop()

    await _keepalives(stats, "quiet")
    await _records_sent_again(stats)

    assert endpoint.published == []


class _Subscribing(TopicListPubSub):
    """Records each publish, and takes each subscription without delivering anything."""

    async def subscribe(self, _topics: list[str], _callback: _Callback) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_stopped_while_it_waits_to_start_sends_nothing() -> None:
    """As when the server shuts down while run() waits for the broadcaster reader to start.

    Mutation: without the worker kept stopped, it sent its wakeup and started
    its keepalives after it stopped.
    """
    endpoint = _Subscribing()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    running = asyncio.create_task(stats.run())
    await stats.stop()

    await running
    await stats._publish_tasks.shutdown()

    assert endpoint.published == []
    assert stats._periodic_keepalive_task is None


@pytest.mark.asyncio
async def test_a_record_kept_already_as_it_is_changes_nothing() -> None:
    """As each worker gets the records a worker sends again, the sender too.

    Mutation: without the check, the record was set, and logged, twice.
    """
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    record = ChannelStats(rpc_id="rpc-0", client_id="kit-one", topics=["policy_data"])

    with capture_records() as logs:
        for _ in range(2):
            await stats._add_client(ADDED, record.model_dump())

    assert len(starting_with(logs.deployed, "Set client statistics")) == 1
    assert stats.state.clients == {"kit-one": [record]}


@dataclass(frozen=True)
class _Member:
    """A worker on the pub/sub library's broadcaster, over the shared backbone."""

    stats: OpalStatistics
    endpoint: PubSubEndpoint
    broadcaster: EventBroadcaster

    async def connect(self, client_id: str) -> None:
        """A client connects to this worker, which publishes its record as PubSub files it."""
        record = ChannelStats(
            rpc_id=uuid4().hex,
            client_id=client_id,
            topics=["policy_data"],
            worker_id=self.stats._worker_id,
        )
        await self.endpoint.publish([ADD_CLIENT], record.model_dump())

    def listed(self) -> dict[str, int]:
        return _listed(self.stats)

    def channels(self) -> set[str]:
        return _channels(self.stats)


def _member(backbone: SharedBackbone) -> _Member:
    notifier = EventNotifier()
    broadcaster = EventBroadcaster(
        "memory://",
        notifier,
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
        settle_seconds=0.05,
    )
    endpoint = PubSubEndpoint(broadcaster=broadcaster, notifier=notifier)
    return _Member(OpalStatistics(endpoint), endpoint, broadcaster)


@asynccontextmanager
async def _fleet(backbone: SharedBackbone, count: int) -> AsyncGenerator[list[_Member]]:
    """``count`` workers, each listening to the backbone, with their statistics running."""
    members = [_member(backbone) for _ in range(count)]
    async with AsyncExitStack() as stack:
        for member in members:
            await stack.enter_async_context(member.broadcaster.get_listening_context())
            stack.push_async_callback(member.stats._publish_tasks.shutdown)
            stack.push_async_callback(member.stats.stop)
        await until(lambda: backbone.subscriber_count() == count)
        for member in members:
            await member.stats.run()
        yield members


@pytest.mark.asyncio
async def test_on_the_library_broadcaster_each_worker_lists_every_client_after_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backbone goes down for longer than the timeout, and comes back.

    The broadcaster holds each worker's keepalives during the outage, and sends
    them once the backbone is back. No client connects again.

    Mutation: without the records sent again when a dropped worker is heard
    again, each worker listed only its own client.
    """
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", 0.5)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0)
    backbone = SharedBackbone()
    async with _fleet(backbone, 2) as (one, two):
        await one.connect("kit-one")
        await two.connect("kit-two")
        await until(lambda: one.listed() == two.listed() == BOTH)
        channels = one.channels()

        backbone.fault()
        await until(lambda: one.listed() == {"kit-one": 1} and two.listed() == {"kit-two": 1})
        backbone.recover()
        await until(lambda: one.listed() == two.listed() == BOTH)

        assert one.channels() == two.channels() == channels
