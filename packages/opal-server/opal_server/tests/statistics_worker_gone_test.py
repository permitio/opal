"""The client records of a server worker that stops go from every worker's statistics.

Each record names the worker its client's channel is connected to. A worker
that is killed removes none of its records, so each worker drops them once it
has not heard that worker's keepalive within
``OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT``, as it drops the worker from its
servers. A worker that starts in its place gets the others' records from each
of them (see statistics_worker_start_test). One whose list comes from a worker
of 0.10.0 can get the killed worker's records with it, and drops them in the
same round as the others: it counts a worker it never heard from as heard from
when it started to listen, not when its app was made.
A record from a worker of an earlier release names no worker, and stays until
its channel goes.

A worker that was only quiet, as in a broadcaster outage or with its event loop
held up, gets its clients listed again without any of them connecting again. A
worker that hears again a worker it dropped sends the records of its own
clients again, as the other often dropped them too; so does a worker whose
keepalives were three quarters of the timeout or more apart. Its next keepalive
names the worker it heard again, which sends the records of its own clients
again too: so a worker dropped by one side only, as when only its own
broadcasts could not be sent, or in an outage that ended between the two
workers' checks, gets its clients listed there again. A keepalive names those
workers once each, at most the latest ``_DROPPED_SERVERS_KEPT``, and only as
many as fit well under what Postgres's NOTIFY takes: the others go in the
keepalives after. A worker of 0.10.0 reads such a keepalive as one without
them, and a worker of this release reads one of 0.10.0 as naming none. A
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
from typing import Any, ClassVar, cast, override
from uuid import uuid4

import pytest
from broadcaster import Broadcast
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import statistics
from opal_server.backbone import POSTGRES_NOTIFY_MAX_BYTES
from opal_server.config import opal_server_config
from opal_server.statistics import (
    ChannelStats,
    OpalStatistics,
    ServerKeepalive,
    SyncRequest,
    SyncResponse,
)
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT, TopicListPubSub
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import (
    CHANNEL,
    SharedBackbone,
    _Connection,
    _SharedBroadcast,
)
from pydantic import BaseModel

ADD_CLIENT = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
KEEPALIVE = opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL
STATE_SYNC = opal_server_config.STATISTICS_STATE_SYNC_CHANNEL
TIMEOUT_S = 20.0
BOTH = {"kit-one": 1, "kit-two": 1}
SETTLE_S = 30  # only ends a wait for messages that never arrive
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
    made while the backbone is ``down``, or by a ``muted`` worker, reaches only
    its own worker: the others never get it. A muted worker still hears the
    others. A ``deaf`` worker never gets what the others publish meanwhile, as
    during a gap in its subscription. A worker whose event loop is ``held`` up
    handles what reaches it only once it is released.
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
        return self._delivered(sender, topics, data, to_others=not self.down and not sender.muted)

    async def _delivered(
        self, sender: _Endpoint, topics: list[str], data: object, *, to_others: bool
    ) -> None:
        try:
            for endpoint, topic, callback in list(self._listeners):
                reached = endpoint is sender or (to_others and not endpoint.deaf)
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

    broadcaster = None

    def __init__(self, backbone: _Backbone) -> None:
        self.backbone = backbone
        self.killed = False
        self.muted = False
        self.deaf = False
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
            await until(task.done)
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


class _FirstRoundOnly(OpalStatistics):
    """The statistics of a worker whose keepalive task runs its first round, and no other.

    The test runs the rounds after it: the task's next round would come half the
    timeout later on the machine's clock, wherever the test had got to by then.
    """

    @override
    async def _periodic_server_keepalive(self) -> None:
        await self._keepalive_round()


def _table(stats: OpalStatistics, requesting_worker_id: str = "new") -> SyncResponse:
    """The answer of a worker of 0.10.0 that holds what ``stats`` does."""
    return SyncResponse(
        requesting_worker_id=requesting_worker_id,
        clients=stats._state.clients,
        rpc_id_to_client_id=stats._rpc_id_to_client_id,
    )


class _StatisticsOf0100(_FirstRoundOnly):
    """The statistics of a worker of opal-server 0.10.0, as far as other workers can tell.

    It answers a request with its whole table, unless it saw another answer to
    it, takes every record of the first table sent to it, puts a record it gets
    in place of the one it holds, and never sends its clients' records again.
    """

    def __init__(self, endpoint: PubSubEndpoint) -> None:
        super().__init__(endpoint)
        self._answered: set[str] = set()

    @override
    def _send_records_again_soon(self) -> None:
        return None

    @override
    async def _keepalive_round(self) -> None:
        await self._expire_old_servers()
        self._publish(KEEPALIVE, {"worker_id": self._worker_id})

    @override
    async def _receive_other_worker_wakeup_message(
        self, _subscription: Subscription, sync_request: object
    ) -> None:
        asking = SyncRequest.model_validate(sync_request).requesting_worker_id
        if asking != self._worker_id and self._state.clients and asking not in self._answered:
            self._publish(STATE_SYNC, _table(self, asking).model_dump())

    @override
    async def _receive_other_worker_synced_state(
        self, _subscription: Subscription, sync_response: object
    ) -> None:
        response = SyncResponse.model_validate(sync_response)
        self._answered.add(response.requesting_worker_id)
        if response.requesting_worker_id != self._worker_id or self._synced_after_wakeup.is_set():
            return
        for records in response.clients.values():
            for record in records:
                self._heard_of(record.worker_id, self._listening_since)
                self._keep(record)
        self._synced_after_wakeup.set()


async def _started(
    backbone: _Backbone, statistics_type: type[OpalStatistics] = _FirstRoundOnly
) -> _Worker:
    endpoint = _Endpoint(backbone)
    stats = statistics_type(cast(PubSubEndpoint, endpoint))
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


async def _rounds(clock: type[_Clock], *workers: _Worker) -> None:
    """Each of ``workers`` in turn runs its round a quarter of the timeout after the one before.

    That is the keepalive task's round (``OpalStatistics._keepalive_round``). Its
    keepalive reaches the workers it can reach before the next round runs.
    """
    for worker in workers:
        clock.seconds += TIMEOUT_S / 4
        await worker.stats._keepalive_round()
        await worker.endpoint.backbone.settled()


@pytest.fixture
def quick_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", TIMEOUT_S)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(statistics, "_RESEND_REST_SECONDS", 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize(
    "surviving",
    [
        pytest.param(_FirstRoundOnly, id="this-release-survives"),
        pytest.param(_StatisticsOf0100, id="0.10.0-survives"),
    ],
)
async def test_each_worker_lists_a_killed_workers_client_once_after_the_timeout(
    clock: type[_Clock], surviving: type[OpalStatistics]
) -> None:
    """As in ``opal-server run`` when one of its two workers is killed and started again.

    A survivor of 0.10.0 answers the new worker with its whole table, which
    still holds the killed worker's record.

    Mutation: without the records dropped with their worker, the survivor listed
    kit-two twice; without that table taken when a client came first, the new
    worker did not list kit-one; counting the killed worker from that table, the
    new worker listed kit-two twice a round longer; without a record counted as
    word from its worker, the survivor dropped kit-two's new record before the
    new worker's first keepalive.
    """
    backbone = _Backbone()
    survivor, killed = await _started(backbone, surviving), await _started(backbone)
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
        await survivor.records_sent_again()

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
    worker = _Worker(_FirstRoundOnly(cast(PubSubEndpoint, endpoint)), endpoint)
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
    pause = 3600.0  # ends only when the test moves the loop's clock past it
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", pause)
    loop_clock = LoopClock()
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
        loop_clock.advance(pause)
        await one.records_sent_again()

        assert two.listed() == {"kit-stays": 1}
    finally:
        for worker in (one, two):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_dropped_by_the_other_side_only_gets_its_clients_listed_there_again(
    clock: type[_Clock],
) -> None:
    """As when only the quiet worker's broadcasts cannot be sent, for longer than the timeout.

    The quiet worker hears the other all along, so it drops no one, and its
    keepalives are never far apart: only the keepalive of the other, which
    names it as heard again, tells it that its client was dropped there. No
    client connects again.

    Mutation: without the records sent again by a worker that a keepalive
    names, the other worker did not list kit-one.
    """
    backbone = _Backbone()
    quiet, other = await _started(backbone), await _started(backbone)
    try:
        await backbone.settled()
        await quiet.connect("kit-one")
        await other.connect("kit-two")
        await backbone.settled()
        channels = other.channels()
        assert quiet.channels() == channels

        quiet.endpoint.muted = True
        await _rounds(clock, quiet, other, quiet, other, quiet, other)
        assert other.listed() == {"kit-two": 1}
        assert quiet.listed() == BOTH

        quiet.endpoint.muted = False
        await _rounds(clock, quiet)
        await other.records_sent_again()
        await _rounds(clock, other)
        await quiet.records_sent_again()

        assert other.listed() == quiet.listed() == BOTH
        assert other.channels() == channels
    finally:
        for worker in (quiet, other):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_after_an_outage_that_ends_between_two_checks_each_worker_lists_every_client(
    clock: type[_Clock],
) -> None:
    """The backbone is down for the rounds at 15, 20 and 25 seconds, 5 seconds out of phase.

    one's round at 30 seconds counts the time to 25 seconds, 20 seconds after
    it last heard two, and drops two's client. two last heard one at 10
    seconds, and hears it again at 30, before its own check could drop one: it
    still lists kit-one, and has no reason to send its records again until
    one's keepalive names it. No client connects again.

    Mutation: without the records sent again by a worker that a keepalive
    names, one did not list kit-two.
    """
    backbone = _Backbone()
    one, two = await _started(backbone), await _started(backbone)
    try:
        await backbone.settled()
        await one.connect("kit-one")
        await two.connect("kit-two")
        await backbone.settled()
        channels = one.channels()

        await _rounds(clock, two, one)
        backbone.down = True
        await _rounds(clock, two, one, two)
        backbone.down = False
        await _rounds(clock, one)
        assert one.listed() == {"kit-one": 1}
        assert two.listed() == BOTH

        await _rounds(clock, two)
        await one.records_sent_again()
        await _rounds(clock, one)
        await two.records_sent_again()

        assert one.listed() == two.listed() == BOTH
        assert one.channels() == two.channels() == channels
    finally:
        for worker in (one, two):
            await worker.stats.stop()


async def _keepalives(stats: OpalStatistics, *workers: str) -> None:
    for worker in workers:
        await stats._receive_other_worker_keepalive_message(KEEPALIVES, {"worker_id": worker})


async def _records_sent_again(stats: OpalStatistics) -> None:
    task = stats._resend_task
    if task is not None:
        await until(task.done)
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
    pause = 3600.0  # ends only when the test moves the loop's clock past it
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", pause)
    loop_clock = LoopClock()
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
    await _keepalives(stats, "late")  # in the pause after the first record
    loop_clock.advance(pause)
    await until(lambda: len(endpoint.published) == len(records))
    await loop_turns()
    loop_clock.advance(pause * statistics._RESEND_REST_FACTOR)  # the rest after the first time
    await until(lambda: len(endpoint.published) == len(records) + 1)
    loop_clock.advance(pause)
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


async def _dropped_and_heard_again(
    stats: OpalStatistics, clock: type[_Clock], *workers: str
) -> None:
    """``stats`` hears ``workers``, drops them after the timeout, and hears them again."""
    await _keepalives(stats, *workers)
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()
    await _keepalives(stats, *workers)


def _keepalives_sent(endpoint: TopicListPubSub) -> list[dict[str, Any]]:
    """The keepalives published on ``endpoint``, as JSON brings them to the other workers."""
    return [
        json.loads(json.dumps(data)) for topics, data in endpoint.published if topics == [KEEPALIVE]
    ]


def _heard_again_named(endpoint: TopicListPubSub) -> list[list[str]]:
    """The workers each keepalive published on ``endpoint`` names as heard again."""
    return [keepalive["heard_again"] for keepalive in _keepalives_sent(endpoint)]


def _broadcast_bytes(keepalive: dict[str, Any]) -> int:
    """The size of ``keepalive`` as the broadcaster sends it to the backbone."""
    notification = BroadcastNotification(notifier_id="0" * 32, topics=[KEEPALIVE], data=keepalive)
    return len(notification.model_dump_json().encode())


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_keepalive_names_each_worker_heard_again_once(clock: type[_Clock]) -> None:
    """Mutation: without the workers named taken out, the keepalive after named quiet again."""
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await _dropped_and_heard_again(stats, clock, "quiet")

    for _ in range(2):
        await stats._keepalive_round()
    await _records_sent_again(stats)

    assert _heard_again_named(endpoint) == [["quiet"], []]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_keepalives_name_a_thousand_workers_heard_again_within_postgres_notify(
    clock: type[_Clock],
) -> None:
    """As after an outage in a fleet of a thousand workers, each with a 32-character id.

    Postgres's NOTIFY takes a payload shorter than 8000 bytes: a keepalive it
    refused would reach no other worker, and they would drop its sender. Each
    keepalive names as many as fit well under that, the oldest first, and the
    next ones the rest.

    Mutation: without the limit, one keepalive named them all, in about 35 kB.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    workers = [f"{number:032x}" for number in range(statistics._DROPPED_SERVERS_KEPT)]
    await _dropped_and_heard_again(stats, clock, *workers)

    for _ in range(10):
        await stats._keepalive_round()
    await _records_sent_again(stats)

    named = _heard_again_named(endpoint)
    assert [worker for heard_again in named for worker in heard_again] == workers
    assert named[-1] == []
    assert max(map(_broadcast_bytes, _keepalives_sent(endpoint))) < POSTGRES_NOTIFY_MAX_BYTES


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize(
    "unfit",
    [pytest.param("w" * 4000, id="too-long"), pytest.param("w\ud800", id="no-json-form")],
)
async def test_a_worker_id_no_keepalive_can_carry_is_never_named_and_holds_up_no_other(
    clock: type[_Clock], unfit: str
) -> None:
    """Any peer may publish a keepalive, under any worker id.

    Mutation: without such an id left out, no keepalive named quiet (too long),
    or the keepalive named an id the broadcaster cannot send as JSON (a lone
    surrogate).
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await _dropped_and_heard_again(stats, clock, unfit, "quiet")

    for _ in range(2):
        await stats._keepalive_round()
    await _records_sent_again(stats)

    assert _heard_again_named(endpoint) == [["quiet"], []]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_keepalive_names_only_the_latest_workers_heard_again(
    clock: type[_Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when more workers are heard again than keepalives named since.

    Mutation: without the limit, the keepalive named quiet-1 and quiet-2 too.
    """
    monkeypatch.setattr(statistics, "_DROPPED_SERVERS_KEPT", 2)
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await _dropped_and_heard_again(stats, clock, "quiet-1", "quiet-2")
    await _dropped_and_heard_again(stats, clock, "quiet-3", "quiet-4")

    await stats._keepalive_round()
    await _records_sent_again(stats)

    assert _heard_again_named(endpoint) == [["quiet-3", "quiet-4"]]


class _KeepaliveOf0100(BaseModel):
    """The keepalive as a worker of opal-server 0.10.0 reads it: a plain model, as there.

    pydantic ignores the keys of a message that such a model does not name.
    """

    worker_id: str


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_of_0_10_0_reads_a_keepalive_that_names_workers_heard_again(
    clock: type[_Clock],
) -> None:
    """As in a rolling upgrade, with workers of both releases on one backbone.

    A worker of 0.9 reads only the keepalive's ``worker_id`` key.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await _dropped_and_heard_again(stats, clock, "quiet")

    await stats._keepalive_round()
    await _records_sent_again(stats)

    [keepalive] = _keepalives_sent(endpoint)
    assert keepalive["heard_again"] == ["quiet"]
    assert _KeepaliveOf0100.model_validate(keepalive).worker_id == stats._worker_id
    assert keepalive["worker_id"] == stats._worker_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize(
    "keepalive",
    [
        pytest.param({"worker_id": "sender"}, id="of-0.10.0"),
        pytest.param({"worker_id": "sender", "heard_again": ["other"]}, id="naming-another"),
    ],
)
async def test_a_keepalive_that_does_not_name_this_worker_is_counted_and_sends_no_records(
    keepalive: dict[str, Any],
) -> None:
    """As in a rolling upgrade: a worker of 0.10.0 sends keepalives without ``heard_again``.

    Mutation: sending the records again for a keepalive that names any worker,
    this worker sent its record for the one naming another.
    """
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats._add_client(ADDED, _own_record(stats).model_dump())

    with capture_records() as logs:
        await stats._receive_other_worker_keepalive_message(KEEPALIVES, keepalive)
    await _records_sent_again(stats)

    assert stats.state.servers == {stats._worker_id, "sender"}
    assert endpoint.published == []
    assert starting_with(logs.emitted, "Got invalid statistics keepalive") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_stopped_while_it_waits_to_send_its_records_again_sends_none(
    clock: type[_Clock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: without the sending cancelled, the record went out after the worker stopped."""
    monkeypatch.setattr(statistics, "uniform", lambda _low, high: high)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", 0.2)
    loop_clock = LoopClock()
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats._add_client(ADDED, _own_record(stats).model_dump())
    await _keepalives(stats, "quiet")
    clock.seconds += TIMEOUT_S
    await stats._expire_old_servers()
    await _keepalives(stats, "quiet")
    await asyncio.sleep(0)

    await stats.stop()
    # Past the wait the records would have gone out after, had the sending gone on.
    loop_clock.advance(statistics.MAX_TIME_TO_WAIT)
    await loop_turns()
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


def _member(
    backbone: SharedBackbone,
    broadcast_type: Callable[[str], Broadcast] | None = None,
    *,
    buffer_size: int = 10_000,
) -> _Member:
    """A worker whose broadcaster connects with ``broadcast_type``, the backbone's own if None.

    In a gap the broadcaster holds the latest ``buffer_size`` broadcasts.
    """
    notifier = EventNotifier()
    broadcaster = EventBroadcaster(
        "memory://",
        notifier,
        channel=CHANNEL,
        broadcast_type=broadcast_type or backbone.factory,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
        settle_seconds=0.05,
        buffer_size=buffer_size,
    )
    endpoint = PubSubEndpoint(broadcaster=broadcaster, notifier=notifier)
    return _Member(OpalStatistics(endpoint), endpoint, broadcaster)


@asynccontextmanager
async def _fleet(
    backbone: SharedBackbone, *members: _Member
) -> AsyncGenerator[tuple[_Member, ...]]:
    """``members``, each listening to the backbone, with their statistics running."""
    listening = backbone.subscriber_count() + len(members)
    async with AsyncExitStack() as stack:
        for member in members:
            await stack.enter_async_context(member.broadcaster.get_listening_context())
            stack.push_async_callback(member.stats._publish_tasks.shutdown)
            stack.push_async_callback(member.stats.stop)
        await until(lambda: backbone.subscriber_count() == listening)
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
    # Real time: the library broadcaster's timers and the statistics' wall clock move together.
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", 0.5)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(statistics, "_RESEND_REST_SECONDS", 0)
    backbone = SharedBackbone()
    async with _fleet(backbone, _member(backbone), _member(backbone)) as (one, two):
        await one.connect("kit-one")
        await two.connect("kit-two")
        await until(lambda: one.listed() == two.listed() == BOTH)
        channels = one.channels()

        backbone.fault()
        await until(lambda: one.listed() == {"kit-one": 1} and two.listed() == {"kit-two": 1})
        backbone.recover()
        await until(lambda: one.listed() == two.listed() == BOTH)

        assert one.channels() == two.channels() == channels


class _Muting:
    """A broadcaster's ``broadcast_type`` whose connections cannot publish while ``muted``.

    They still read: the worker hears the others.
    """

    def __init__(self, backbone: SharedBackbone) -> None:
        self.muted = False
        self._backbone = backbone

    def __call__(self, _url: str) -> Broadcast:
        return _SharedBroadcast(_MutedConnection(self._backbone, self))


class _MutedConnection(_Connection):
    def __init__(self, backbone: SharedBackbone, muting: _Muting) -> None:
        super().__init__(backbone)
        self._muting = muting

    @override
    async def publish(self, channel: str, message: str) -> None:
        if self._muting.muted:
            msg = "publish refused"
            raise ConnectionError(msg)
        await super().publish(channel, message)


@pytest.mark.asyncio
async def test_on_the_library_broadcaster_a_worker_whose_broadcasts_failed_is_listed_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the quiet worker's publishes fail, for longer than the timeout; it reads all along.

    The broadcaster holds its broadcasts meanwhile, and sends them once it can
    publish again. No client connects again. The clients connect once each
    worker has heard the other's keepalive, which comes after its wakeup: no
    worker has a client when it handles a wakeup, so none answers one, and no
    answer held by the quiet worker's broadcaster lists kit-one again.

    Mutation: without the records sent again by a worker that a keepalive
    names, the other worker did not list kit-one.
    """
    # Real time: the library broadcaster's timers and the statistics' wall clock move together.
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", 0.5)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(statistics, "_RESEND_REST_SECONDS", 0)
    backbone = SharedBackbone()
    muting = _Muting(backbone)
    async with _fleet(backbone, _member(backbone, muting), _member(backbone)) as (quiet, other):
        workers = {quiet.stats._worker_id, other.stats._worker_id}
        await until(lambda: quiet.stats.state.servers == other.stats.state.servers == workers)
        await quiet.connect("kit-one")
        await other.connect("kit-two")
        await until(lambda: quiet.listed() == other.listed() == BOTH)
        channels = other.channels()

        muting.muted = True
        await until(lambda: other.listed() == {"kit-two": 1})
        assert quiet.listed() == BOTH
        muting.muted = False
        await until(lambda: other.listed() == BOTH)

        assert other.channels() == channels
