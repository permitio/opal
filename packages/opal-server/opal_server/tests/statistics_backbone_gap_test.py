"""After a gap in its subscription to the backbone, a worker gets the clients it missed.

A client that connects to another worker is announced once, and a worker whose
subscription has a gap at that time misses it. When the gap is shorter than the
keepalive timeout no worker drops another (see statistics_worker_gone_test), so
nothing else would tell it. So once the gap is over, the worker asks the others
for their clients, as when it started (see statistics_worker_start_test), and
sends the records of its own clients again.

It forgets no record for that. In an outage of the whole backbone each worker's
broadcaster holds what the worker publishes and sends it afterwards, so no
worker missed anything, and no list may get short. The price is that a client
that left another worker during a gap that only this worker had stays listed
here until that worker goes, as in 0.10.0.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast, override

import pytest
from broadcaster import Broadcast
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import FIRST_ATTEMPT_SECONDS
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.config import opal_common_config
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from opal_server.statistics import ChannelStats, OpalStatistics, SyncRequest
from opal_server.tests.scope_fakes import TopicListPubSub
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import SharedBackbone, _Connection, _SharedBroadcast
from opal_server.tests.statistics_worker_gone_test import (
    ADD_CLIENT,
    ADDED,
    STATE_SYNC,
    TIMEOUT_S,
    _Backbone,
    _fleet,
    _Member,
    _member,
    _own_record,
    _records_sent_again,
    _started,
    _StatisticsOf0100,
    quick_statistics,
)
from opal_server.tests.statistics_worker_start_test import (
    JITTER_S,
    REST_S,
    WAKEUP,
    _Gap,
    long_waits,
)

# The fixtures the tests here use too, from the modules that define them.
__all__ = ["long_waits", "quick_statistics"]


class _Link(_Connection):
    """A worker's connection to the shared backbone, which fails while its ``_Links`` are cut."""

    def __init__(self, backbone: SharedBackbone, links: _Links) -> None:
        super().__init__(backbone)
        self._links = links

    @override
    async def connect(self) -> None:
        await self._links.answering.wait()
        self._links.check()
        await super().connect()

    @override
    async def publish(self, channel: str, message: str) -> None:
        self._links.check()
        await super().publish(channel, message)


class _Links:
    """A broadcaster's ``broadcast_type``: one worker's connections, which the test can cut."""

    def __init__(self, backbone: SharedBackbone) -> None:
        self._backbone = backbone
        self._links: list[_Link] = []
        self._are_cut = False
        # A connect waits while the test has it cleared.
        self.answering = asyncio.Event()
        self.answering.set()

    def __call__(self, _url: str) -> Broadcast:
        link = _Link(self._backbone, self)
        self._links.append(link)
        return _SharedBroadcast(link)

    def cut(self) -> None:
        self._are_cut = True
        for link in self._links:
            link.lose()

    def restore(self) -> None:
        self._are_cut = False

    def check(self) -> None:
        if self._are_cut:
            msg = "link down"
            raise ConnectionError(msg)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_lists_the_clients_that_connected_during_its_own_gap() -> None:
    """On the library broadcaster. Only this worker loses the backbone, for a moment.

    kit-leaves stays listed until its worker goes: a known limit, which the docs name.

    Mutation: without the others asked after the gap, it never listed kit-comes.
    """
    backbone = SharedBackbone()
    links = _Links(backbone)
    async with _fleet(backbone, _member(backbone, links), _member(backbone)) as (cut_off, other):
        cut_off.broadcaster.on_reconnect(cut_off.stats.sync_after_gap)
        await cut_off.connect("kit-own")
        for client in ("kit-stays", "kit-leaves"):
            await other.connect(client)
        await until(lambda: len(cut_off.listed()) == len(other.listed()) == 3)

        links.cut()
        await until(lambda: cut_off.broadcaster.in_gap)
        await _leaves(other, "kit-leaves")
        await other.connect("kit-comes")
        now = {"kit-own": 1, "kit-stays": 1, "kit-comes": 1}
        await until(lambda: other.listed() == now)
        assert set(cut_off.listed()) == {"kit-own", "kit-stays", "kit-leaves"}

        links.restore()
        await until(lambda: "kit-comes" in cut_off.listed())
        assert cut_off.listed() == now | {"kit-leaves": 1}
        assert other.listed() == now

        await other.stats.stop()
        silent = datetime.now(UTC) + timedelta(seconds=TIMEOUT_S)
        await cut_off.stats._expire_old_servers(as_of=silent)
        assert cut_off.listed() == {"kit-own": 1}


async def _leaves(worker: _Member, client: str) -> None:
    [record] = worker.stats.state.clients[client]
    await worker.stats.remove_client(record.rpc_id, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_no_list_gets_short_after_an_outage_of_the_whole_backbone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the library broadcaster. On each worker a client leaves and one connects meanwhile.

    Mutation: with the others' records forgotten until they came again, every
    worker's list lacked clients that were connected all along.
    """
    backbone = SharedBackbone()
    async with _fleet(backbone, *(_member(backbone) for _ in range(3))) as workers:
        everyone = {worker.stats._worker_id for worker in workers}
        await until(lambda: all(worker.stats.state.servers == everyone for worker in workers))
        asked: list[object] = []
        for number, worker in enumerate(workers):
            worker.broadcaster.on_reconnect(worker.stats.sync_after_gap)
            await worker.endpoint.subscribe([WAKEUP], _noting(asked))
            for client in ("stays", "leaves"):
                await worker.connect(f"kit-{client}-{number}")
        await until(lambda: all(len(worker.listed()) == 6 for worker in workers))
        stay = {f"kit-stays-{number}" for number in range(3)}
        lacked: set[str] = set()
        for worker in workers:
            _note_lacking(monkeypatch, worker.stats, stay, lacked)

        backbone.fault()
        await until(lambda: all(worker.broadcaster.in_gap for worker in workers))
        for number, worker in enumerate(workers):
            await _leaves(worker, f"kit-leaves-{number}")
            await worker.connect(f"kit-comes-{number}")
        backbone.recover()

        # Each worker's request after the gap reaches all three.
        await until(lambda: len(asked) == 9)
        for number, worker in enumerate(workers):
            await until(lambda worker=worker: _sent_again(worker.stats))
            await worker.connect(f"kit-last-{number}")
        now = {f"kit-{client}-{number}" for client in ("comes", "last") for number in range(3)}
        await until(lambda: all(now <= set(worker.listed()) for worker in workers))
        for worker in workers:
            assert worker.listed() == dict.fromkeys(stay | now, 1)
        assert lacked == set()


def _noting(asked: list[object]) -> Callable[[Subscription, object], Awaitable[None]]:
    async def on_request(_subscription: Subscription, data: object) -> None:
        asked.append(data)

    return on_request


def _note_lacking(
    monkeypatch: pytest.MonkeyPatch, stats: OpalStatistics, stay: set[str], lacked: set[str]
) -> None:
    """Add to ``lacked`` the clients of ``stay`` not listed after a record goes from the list."""
    forget = stats._forget

    def forget_and_look(rpc_id: str) -> None:
        forget(rpc_id)
        lacked.update(stay - set(stats.state.clients))

    monkeypatch.setattr(stats, "_forget", forget_and_look)


def _sent_again(stats: OpalStatistics) -> bool:
    return stats._resend_task is not None and stats._resend_task.done()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_that_starts_during_another_ones_gap_lists_its_clients_after_it() -> None:
    """On the library broadcaster. The worker with the gap never gets the other's request.

    Mutation: without its own records sent after the gap, the worker that
    started never listed kit-own.
    """
    backbone = SharedBackbone()
    links = _Links(backbone)
    async with _fleet(backbone, _member(backbone, links), _member(backbone)) as (cut_off, witness):
        cut_off.broadcaster.on_reconnect(cut_off.stats.sync_after_gap)
        await cut_off.connect("kit-own")
        await until(lambda: witness.listed() == {"kit-own": 1})
        asked: list[object] = []
        await witness.endpoint.subscribe([WAKEUP], _noting(asked))

        links.cut()
        await until(lambda: cut_off.broadcaster.in_gap)
        async with _fleet(backbone, _member(backbone)) as (new,):
            await until(lambda: asked == [_request(new.stats)])
            assert new.listed() == {}

            links.restore()
            await until(lambda: new.listed() == {"kit-own": 1})


def _request(stats: OpalStatistics) -> dict[str, Any]:
    return SyncRequest(requesting_worker_id=stats._worker_id).model_dump()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_second_gap_that_begins_before_the_worker_asked_has_it_ask_once_after_both() -> (
    None
):
    """On the library broadcaster. The hook before closes the worker's clients, which takes long.

    Mutation: without the look at the gap, the worker asked in the second gap
    too: its broadcaster held that request, and sent both after it.
    """
    backbone = SharedBackbone()
    links = _Links(backbone)
    async with _fleet(backbone, _member(backbone, links), _member(backbone)) as (cut_off, other):
        asked: list[object] = []
        gaps: list[int] = []

        async def close_the_clients() -> None:
            gaps.append(cut_off.broadcaster.gap_count)
            if len(gaps) == 1:
                links.cut()
                await until(lambda: cut_off.broadcaster.in_gap)

        cut_off.broadcaster.on_reconnect(close_the_clients)
        cut_off.broadcaster.on_reconnect(cut_off.stats.sync_after_gap)
        await cut_off.connect("kit-own")
        await until(lambda: other.listed() == {"kit-own": 1})
        await other.endpoint.subscribe([WAKEUP], _noting(asked))

        links.cut()
        await until(lambda: cut_off.broadcaster.in_gap)
        await other.connect("kit-comes")
        links.restore()
        await until(lambda: gaps and cut_off.broadcaster.in_gap)
        await loop_turns()
        links.restore()

        await until(lambda: "kit-comes" in cut_off.listed())
        assert len(gaps) == 2
        assert asked == [_request(cut_off.stats)]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_beside_a_worker_of_0_10_0_every_client_is_listed_once_after_a_gap() -> None:
    """As in a rolling upgrade. That worker answers each request with its whole table.

    The worker took that worker's table when it started, and takes no other.

    Mutation: with the others' records forgotten, it no longer listed
    kit-earlier, which that worker does not send again.
    """
    backbone = _Backbone()
    other, earlier = await _started(backbone), await _started(backbone, _StatisticsOf0100)
    await other.connect("kit-stays")
    await earlier.connect("kit-earlier")
    await backbone.settled()
    deaf = await _started(backbone)
    try:
        await deaf.connect("kit-own")
        await other.records_sent_again()

        deaf.endpoint.deaf = True
        await other.connect("kit-comes")
        await backbone.settled()
        deaf.endpoint.deaf = False
        assert "kit-comes" not in deaf.listed()

        await deaf.stats.sync_after_gap()
        await backbone.settled()
        for worker in (other, deaf):
            await worker.records_sent_again()

        now = dict.fromkeys(("kit-own", "kit-stays", "kit-comes", "kit-earlier"), 1)
        assert deaf.listed() == other.listed() == earlier.listed() == now
    finally:
        for worker in (other, earlier, deaf):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_the_table_a_worker_of_0_10_0_answers_with_after_a_gap_is_not_taken() -> None:
    """It still lists kit-gone, which left another worker while it had a gap itself.

    No worker had a client when this one started, so none answered it then.

    Mutation: with a table still taken after the gap, this worker listed
    kit-gone, until the other worker went.
    """
    backbone = _Backbone()
    other, earlier = await _started(backbone), await _started(backbone, _StatisticsOf0100)
    worker = await _started(backbone)
    try:
        await backbone.settled()
        await other.connect("kit-stays")
        await backbone.settled()
        worker.endpoint.deaf = True
        gone = await other.connect("kit-gone")
        await backbone.settled()
        earlier.endpoint.deaf = True
        await other.stats.remove_client(gone, [])
        await backbone.settled()
        worker.endpoint.deaf = earlier.endpoint.deaf = False
        assert earlier.listed() == {"kit-stays": 1, "kit-gone": 1}

        await worker.stats.sync_after_gap()
        await backbone.settled()
        await other.records_sent_again()

        assert worker.listed() == {"kit-stays": 1}
    finally:
        for started in (other, earlier, worker):
            await started.stats.stop()


def _member_of_0_10_0(backbone: SharedBackbone) -> _Member:
    member = _member(backbone)
    return _Member(_StatisticsOf0100(member.endpoint), member.endpoint, member.broadcaster)


@asynccontextmanager
async def _reading(member: _Member) -> AsyncGenerator[None]:
    """``member`` reads the backbone once it can connect; its statistics do not run yet."""
    async with member.broadcaster.get_listening_context():
        try:
            yield
        finally:
            await member.stats.stop()
            await member.stats._publish_tasks.shutdown()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize("asks", ["in-the-gap", "before-the-sync", "after-the-sync"])
async def test_a_worker_whose_first_connection_fails_takes_the_table_of_a_0_10_0_worker(
    asks: str,
) -> None:
    """On the library broadcaster, which holds the worker's request until it can connect.

    The request comes while it cannot, once it is connected but before the
    broadcaster runs the worker's hook, or after that.

    Mutation: with no table taken after any gap, the worker never listed
    kit-earlier; with only the gap looked at when it asked, not when it asked
    before the hook.
    """
    backbone = SharedBackbone()
    async with _fleet(backbone, _member_of_0_10_0(backbone)) as (earlier,):
        await earlier.connect("kit-earlier")
        await until(lambda: earlier.listed() == {"kit-earlier": 1})
        links = _Links(backbone)
        links.cut()
        worker = _member(backbone, links)
        async with _reading(worker):
            assert worker.broadcaster.in_gap
            hooks = [worker.stats.sync_after_gap]
            if asks == "in-the-gap":
                await worker.stats.run()
            else:
                hooks.insert(0 if asks == "before-the-sync" else 1, worker.stats.run)
            for hook in hooks:
                worker.broadcaster.on_reconnect(hook)
            links.restore()

            await until(lambda: worker.listed() == {"kit-earlier": 1})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_whose_first_connection_takes_long_takes_the_table_of_a_0_10_0_worker() -> (
    None
):
    """On the library broadcaster, which counts a gap once the first attempt takes too long.

    The worker asks before that, when there is no gap yet.

    Mutation: with only the gaps looked at when it asked, the worker never
    listed kit-earlier.
    """
    loop_clock = LoopClock()
    backbone = SharedBackbone()
    async with _fleet(backbone, _member_of_0_10_0(backbone)) as (earlier,):
        await earlier.connect("kit-earlier")
        await until(lambda: earlier.listed() == {"kit-earlier": 1})
        links = _Links(backbone)
        links.answering.clear()
        worker = _member(backbone, links)
        worker.broadcaster.on_reconnect(worker.stats.sync_after_gap)
        reading = asyncio.create_task(worker.broadcaster.connect(share=False))
        await until(lambda: worker.broadcaster.get_reader_task() is not None)
        await loop_turns()
        await worker.stats.run()
        assert worker.broadcaster.gap_count == 0

        loop_clock.advance(FIRST_ATTEMPT_SECONDS)
        await reading
        assert worker.broadcaster.in_gap
        links.answering.set()
        try:
            await until(lambda: worker.listed() == {"kit-earlier": 1})
        finally:
            await worker.stats.stop()
            await worker.stats._publish_tasks.shutdown()
            await worker.broadcaster.close(share=False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
@pytest.mark.parametrize("connects_at_first", [True, False], ids=["at-once", "after-a-gap"])
async def test_no_table_is_taken_after_a_gap_that_follows_the_request(
    *, connects_at_first: bool
) -> None:
    """On the library broadcaster. The worker of 0.10.0 has no client when it is first asked.

    Mutation: with a request never counted as gone out, or not one held in the
    first gap, the worker took the table after the gap that followed.
    """
    backbone = SharedBackbone()
    async with _fleet(backbone, _member_of_0_10_0(backbone)) as (earlier,):
        asked: list[object] = []
        await earlier.endpoint.subscribe([WAKEUP], _noting(asked))
        links = _Links(backbone)
        if not connects_at_first:
            links.cut()
        worker = _member(backbone, links)
        worker.broadcaster.on_reconnect(worker.stats.sync_after_gap)
        async with _reading(worker):
            await worker.stats.run()
            tables: list[object] = []
            await worker.endpoint.subscribe([STATE_SYNC], _noting(tables))
            links.restore()
            requests = 1 if connects_at_first else 2  # the held one, and the hook's
            await until(lambda: asked.count(_request(worker.stats)) == requests)

            links.cut()
            await until(lambda: worker.broadcaster.in_gap)
            await earlier.connect("kit-earlier")
            await until(lambda: earlier.listed() == {"kit-earlier": 1})
            links.restore()
            await until(lambda: tables)
            await loop_turns()

            assert worker.listed() == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("long_waits")
async def test_after_two_gaps_in_a_row_a_worker_lists_the_clients_of_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second gap comes before the answer to the first request, which is lost.

    The other worker answers the second request once its rest is over.

    Mutation: asking only after the first gap, the worker listed only kit-own.
    """
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    monkeypatch.setattr(statistics, "_RESEND_INTERVAL_SECONDS", 0)
    loop_clock = LoopClock()
    backbone = _Backbone()
    deaf, other = await _started(backbone), await _started(backbone)
    try:
        await backbone.settled()
        await deaf.connect("kit-own")
        for client in ("kit-first-gap", "kit-second-gap"):
            deaf.endpoint.deaf = True
            await other.connect(client)
            await backbone.settled()
            deaf.endpoint.deaf = False
            await deaf.stats.sync_after_gap()
            await backbone.settled()
            await loop_turns()
            if client == "kit-first-gap":
                deaf.endpoint.deaf = True
                loop_clock.advance(JITTER_S)
                await until(lambda: other.stats._next_resend)
                await loop_turns()
                await backbone.settled()
        assert deaf.listed() == {"kit-own": 1}

        loop_clock.advance(REST_S)
        for worker in (other, deaf):
            await worker.records_sent_again()

        now = dict.fromkeys(("kit-own", "kit-first-gap", "kit-second-gap"), 1)
        assert deaf.listed() == other.listed() == now
    finally:
        for worker in (deaf, other):
            await worker.stats.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_after_a_gap_a_worker_asks_the_others_and_sends_its_own_records() -> None:
    """A worker that asked during the gap did not reach this one. Its list stays as it was.

    Mutation: without its own sent, it published only the request.
    """
    stats, endpoint, own, other = await _with_a_client_of_each()

    await stats.sync_after_gap()
    await _records_sent_again(stats)

    assert endpoint.published == [([WAKEUP], _request(stats)), ([ADD_CLIENT], own.model_dump())]
    assert stats.state.clients == {"kit-own-0": [own], "kit-other": [other]}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_worker_publishes_nothing_in_a_gap_and_asks_once_that_is_over() -> None:
    """The broadcaster runs the hook again after a gap that began while the hooks ran.

    Mutation: without the look at the gap, the worker published its request in it.
    """
    stats, endpoint, own, _ = await _with_a_client_of_each()
    broadcaster = _Gap()
    endpoint.broadcaster = cast(EventBroadcaster, broadcaster)

    broadcaster.in_gap = True
    await stats.sync_after_gap()
    await loop_turns()
    assert endpoint.published == []
    assert stats._resend_task is None

    broadcaster.in_gap = False
    await stats.sync_after_gap()
    await _records_sent_again(stats)
    assert endpoint.published == [([WAKEUP], _request(stats)), ([ADD_CLIENT], own.model_dump())]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_statistics")
async def test_a_stopped_worker_publishes_nothing_after_a_gap() -> None:
    """As when the gap ends while the server shuts down.

    Mutation: without the look whether it stopped, it asked all the same.
    """
    stats, endpoint, _, _ = await _with_a_client_of_each()
    await stats.stop()

    await stats.sync_after_gap()
    await _records_sent_again(stats)

    assert endpoint.published == []


async def _with_a_client_of_each() -> tuple[
    OpalStatistics, TopicListPubSub, ChannelStats, ChannelStats
]:
    """A worker, what it publishes, and the records of its client and of another worker's."""
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast(PubSubEndpoint, endpoint))
    own = _own_record(stats)
    other = ChannelStats(rpc_id="rpc-other", client_id="kit-other", topics=[], worker_id="other")
    for record in (own, other):
        await stats._add_client(ADDED, record.model_dump())
    return stats, endpoint, own, other


@pytest.mark.asyncio
@pytest.mark.usefixtures("keep_log_sinks")
@pytest.mark.parametrize("enabled", [True, False], ids=["statistics-on", "statistics-off"])
async def test_a_server_syncs_its_statistics_once_after_a_gap_if_they_are_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enabled: bool
) -> None:
    """The broadcaster runs the hooks it holds after a gap.

    Mutation: without the hook, a server with statistics on did not sync them.
    """
    synced: list[OpalStatistics] = []

    async def sync(stats: OpalStatistics) -> None:
        synced.append(stats)

    monkeypatch.setattr(OpalStatistics, "sync_after_gap", sync)
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", enabled)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", True)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(opal_server_config, "LEADER_LOCK_FILE_PATH", str(tmp_path / "leader.lock"))
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=True,
        broadcaster_uri="memory://",
        enable_jwks_endpoint=False,
        master_token="master",
    )
    broadcaster = server.pubsub.broadcaster
    assert broadcaster is not None
    async with server.app.router.lifespan_context(server.app):
        await until(lambda: server.health.started_at is not None)
        await broadcaster._run_hooks(broadcaster._reconnect_hooks)

    assert synced == ([server.opal_statistics] if enabled else [])
