"""The statistics table holds at most ``OPAL_STATISTICS_MAX_BYTES`` of memory in records.

With ``OPAL_STATISTICS_ENABLED`` on, each opal-client connection publishes a
record (its client id, its channel id and its topics) on the add-client
channel, and the server keeps it until the connection goes. Any client
token may publish on that channel, so the table is bounded: a record that
would take it past the limit is dropped, with one WARNING while the table is
full; and a record for a channel already in the table replaces it. A record
counts the memory it holds, several times its size as JSON. The per-client
limit (``OPAL_MAX_CHANNELS_PER_CLIENT``) is in statistics_record_per_peer_test.py.
"""

import json
import tracemalloc
from collections.abc import Callable, Iterable
from typing import Any, Protocol, cast

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import Subscription
from loguru import logger
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import loop_turns
from opal_server.config import opal_server_config
from opal_server.statistics import (
    ChannelStats,
    OpalStatistics,
    SyncResponse,
    held_bytes,
)
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT, TopicListPubSub

_FULL = "The statistics table is full"
# What the broadcaster hands each statistics callback with its message.
STATISTICS = Subscription(
    id="statistics",
    subscriber_id="this-worker",
    topic=opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL,
)


def _record(client: str, rpc: str, topics: Iterable[str] = ("policy_data",)) -> dict[str, Any]:
    return {"client_id": client, "rpc_id": rpc, "topics": list(topics)}


def _size(record: dict[str, Any]) -> int:
    return held_bytes(ChannelStats(**record))


def _records(stats: OpalStatistics) -> list[str]:
    return sorted(record.rpc_id for records in stats.state.clients.values() for record in records)


class _Limit(Protocol):
    """Set ``OPAL_STATISTICS_MAX_BYTES`` to what ``records`` typical records take."""

    def __call__(self, records: int) -> None: ...


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> _Limit:
    def set_limit(records: int) -> None:
        monkeypatch.setattr(
            opal_server_config,
            "STATISTICS_MAX_BYTES",
            records * _size(_record("client-0", "rpc-0")),
        )

    return set_limit


@pytest.mark.asyncio
async def test_records_past_the_limit_are_dropped_with_one_warning(
    limit: _Limit,
) -> None:
    limit(records=3)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        for number in range(6):
            await stats._add_client(STATISTICS, _record(f"client-{number}", f"rpc-{number}"))

    assert _records(stats) == ["rpc-0", "rpc-1", "rpc-2"]
    assert sorted(stats._rpc_id_to_client_id) == ["rpc-0", "rpc-1", "rpc-2"]
    [warning] = starting_with(logs.emitted, _FULL)
    assert warning["level"].name == "WARNING"
    assert "OPAL_STATISTICS_MAX_BYTES" in warning["message"]
    assert len(starting_with(logs.deployed, _FULL)) == 1


@pytest.mark.asyncio
async def test_a_removed_record_makes_room_and_the_next_overflow_warns_again(
    limit: _Limit,
) -> None:
    limit(records=2)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    with capture_records() as logs:
        await stats._add_client(STATISTICS, _record("client-0", "rpc-0"))
        await stats._add_client(STATISTICS, _record("client-1", "rpc-1"))
        await stats._add_client(STATISTICS, _record("client-2", "rpc-2"))
        await stats.remove_client("rpc-0", [], publish=False)
        await stats._add_client(STATISTICS, _record("client-3", "rpc-3"))
        await stats._add_client(STATISTICS, _record("client-4", "rpc-4"))

    assert _records(stats) == ["rpc-1", "rpc-3"]
    assert len(starting_with(logs.emitted, _FULL)) == 2


@pytest.mark.asyncio
async def test_a_record_for_a_channel_in_the_table_replaces_it(
    limit: _Limit,
) -> None:
    limit(records=2)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    for _ in range(5):
        await stats._add_client(STATISTICS, _record("client-0", "rpc-0", ["a"]))
    await stats._add_client(STATISTICS, _record("client-0", "rpc-0", ["b"]))
    await stats._add_client(STATISTICS, _record("client-1", "rpc-1"))

    assert [r.topics for r in stats.state.clients["client-0"]] == [["b"]]
    assert _records(stats) == ["rpc-0", "rpc-1"]


@pytest.mark.asyncio
async def test_a_record_bigger_than_the_whole_table_is_dropped(
    limit: _Limit,
) -> None:
    limit(records=2)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    big = _record("client-0", "rpc-0", [f"topic-{n}" for n in range(1000)])
    await stats._add_client(STATISTICS, big)

    assert stats.state.clients == {}
    assert stats._rpc_id_to_client_id == {}


@pytest.mark.asyncio
async def test_another_workers_state_is_taken_up_to_the_limit(
    limit: _Limit,
) -> None:
    limit(records=2)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    clients: dict[str, Any] = {
        f"client-{n}": [ChannelStats(**_record(f"client-{n}", f"rpc-{n}"))] for n in range(5)
    }
    response = SyncResponse(
        requesting_worker_id=stats._worker_id,
        clients=clients,
        rpc_id_to_client_id={f"rpc-{n}": f"client-{n}" for n in range(5)},
    )

    with capture_records() as logs:
        await stats._receive_other_worker_synced_state(STATISTICS, response.model_dump())

    assert len(_records(stats)) == 2
    assert sorted(stats._rpc_id_to_client_id) == _records(stats)
    assert len(starting_with(logs.emitted, _FULL)) == 1


@pytest.mark.asyncio
async def test_zero_sets_no_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "STATISTICS_MAX_BYTES", 0)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    for number in range(200):
        await stats._add_client(STATISTICS, _record(f"client-{number}", f"rpc-{number}"))
    assert len(_records(stats)) == 200


def test_the_limit_is_64_mib_by_default() -> None:
    assert opal_server_config.STATISTICS_MAX_BYTES == 64 * 1024 * 1024


def _typical(number: int) -> dict[str, Any]:
    """An opal-client's record: a channel id, a client id and three topics."""
    return {
        "rpc_id": f"{number:032x}",
        "client_id": f"CLIENT_{number:032x}",
        "topics": [f"tenant-{number}:data:policy_data/{k}" for k in range(3)],
    }


@pytest.mark.parametrize("limited", ["table", "client"])
@pytest.mark.asyncio
async def test_the_removal_of_a_client_the_table_had_no_place_for_is_published(
    monkeypatch: pytest.MonkeyPatch, limited: str
) -> None:
    """Another worker's table may have had a place, and listed the client until this one went.

    A channel that left without a record is nobody's to remove, and one that another worker
    reported is that worker's.

    Mutation: with the own table as the only word on it, nothing was published.
    """
    records = [
        {**_record("client-0", rpc), "worker_id": worker}
        for rpc, worker in [("rpc-0", "this-worker"), ("rpc-1", "this-worker"), ("rpc-2", "other")]
    ]
    if limited == "table":
        monkeypatch.setattr(opal_server_config, "STATISTICS_MAX_BYTES", _size(records[0]))
    else:
        monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", 1)
    endpoint = TopicListPubSub()
    stats = OpalStatistics(cast("PubSubEndpoint", endpoint), "this-worker")
    for record in records:
        await stats._add_client(STATISTICS, record)
    assert _records(stats) == ["rpc-0"]

    for rpc in ("rpc-1", "rpc-1", "rpc-2", "rpc-3"):
        await stats.remove_client(rpc, [])
    await loop_turns()

    assert endpoint.published == [([opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL], "rpc-1")]


def _many_topics(number: int) -> dict[str, Any]:
    """A record of many short topics, near what one publish may carry."""
    return {
        "rpc_id": f"rpc-{number}",
        "client_id": f"client-{number}",
        "topics": [f"{number:x}.{k:x}" for k in range(20_000)],
    }


@pytest.mark.parametrize(
    ("make", "offered"),
    [(_typical, 30_000), (_many_topics, 30)],
    ids=["typical", "many topics"],
)
@pytest.mark.asyncio
async def test_the_limit_bounds_the_memory_the_records_hold(
    monkeypatch: pytest.MonkeyPatch, make: Callable[[int], dict[str, Any]], offered: int
) -> None:
    """Records as the server gets them take no more memory than the limit, and fill most of it.

    The records are parsed from JSON, as the server gets them.
    """
    max_bytes = 4 * 1024 * 1024
    monkeypatch.setattr(opal_server_config, "STATISTICS_MAX_BYTES", max_bytes)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    texts = [json.dumps(make(n), separators=(",", ":")) for n in range(offered)]
    logger.disable("opal_server.statistics")
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for text in texts:
            await stats._add_client(STATISTICS, json.loads(text))
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
        logger.enable("opal_server.statistics")

    assert len(_records(stats)) < offered
    assert 0.75 * max_bytes <= held <= 1.1 * max_bytes
