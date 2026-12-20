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
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, ClassVar, cast
from uuid import uuid4

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.config import opal_common_config
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.statistics import ChannelStats, OpalStatistics, ServerKeepalive, SyncResponse
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT

ADD_CLIENT = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
KEEPALIVE = opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL
STATE_SYNC = opal_server_config.STATISTICS_STATE_SYNC_CHANNEL
TIMEOUT_S = 20.0
BOTH = {"kit-one": 1, "kit-two": 1}
SETTLE_S = 5  # only ends a wait for messages that never arrive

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

    A killed worker hears nothing, and nothing it publishes goes out.
    """

    def __init__(self) -> None:
        self._listeners: list[tuple[_Endpoint, str, _Callback]] = []
        self._pending = 0
        self._idle = asyncio.Event()

    def listen(self, endpoint: _Endpoint, topics: list[str], callback: _Callback) -> None:
        self._listeners.extend((endpoint, topic, callback) for topic in topics)

    def deliver(
        self, sender: _Endpoint, topics: list[str], data: object
    ) -> Coroutine[Any, Any, None]:
        self._pending += 1
        self._idle.clear()
        return self._delivered(sender, topics, json.loads(json.dumps(data)))

    async def _delivered(self, sender: _Endpoint, topics: list[str], data: object) -> None:
        try:
            for endpoint, topic, callback in list(self._listeners):
                if topic in topics and not sender.killed and not endpoint.killed:
                    heard = Subscription(id=topic, subscriber_id="worker", topic=topic)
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
        self._backbone = backbone
        self.killed = False

    async def subscribe(self, topics: list[str], callback: _Callback) -> None:
        self._backbone.listen(self, topics, callback)

    def publish(self, topics: list[str], data: object) -> Coroutine[Any, Any, None]:
        return self._backbone.deliver(self, topics, data)


@dataclass(frozen=True)
class _Worker:
    stats: OpalStatistics
    endpoint: _Endpoint

    async def connect(self, client_id: str) -> None:
        """A client connects to this worker, which publishes its record as PubSub files it."""
        record = ChannelStats(
            rpc_id=uuid4().hex,
            client_id=client_id,
            topics=["policy_data"],
            worker_id=self.stats._worker_id,
        )
        await self.endpoint.publish([ADD_CLIENT], record.model_dump())

    async def keepalive_round(self) -> None:
        """What the worker's keepalive task does every half of the timeout."""
        await self.stats._expire_old_servers()
        keepalive = ServerKeepalive(worker_id=self.stats._worker_id)
        await self.endpoint.publish([KEEPALIVE], keepalive.model_dump())

    def listed(self) -> dict[str, int]:
        """How many records ``GET /statistics`` lists for each client."""
        return {client: len(records) for client, records in self.stats.state.clients.items()}


async def _started(backbone: _Backbone) -> _Worker:
    endpoint = _Endpoint(backbone)
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    await stats.run()
    return _Worker(stats, endpoint)


@pytest.fixture
def quick_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", TIMEOUT_S)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)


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
    added = Subscription(id="add-client", subscriber_id="this-worker", topic=ADD_CLIENT)
    record = {"rpc_id": "rpc-0", "client_id": "client-0", "topics": ["policy_data"]}

    await stats._add_client(added, record)
    clock.seconds += opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT + 1
    await stats._expire_old_servers()

    assert list(stats.state.clients) == ["client-0"]
