"""The statistics table holds at most ``OPAL_STATISTICS_MAX_BYTES`` of memory
in records.

With ``OPAL_STATISTICS_ENABLED`` on, each opal-client connection publishes a
record (its client id, its channel id and its topics) on the add-client
channel, and the server keeps it until the connection goes. Any client
token may publish on that channel, so the table is bounded: a record that
would take it past the limit is dropped, with one WARNING while the table is
full; a record for a channel already in the table replaces it; and a record
the per-client limit (``OPAL_MAX_CHANNELS_PER_CLIENT``) drops leaves nothing
behind. A record counts the memory it holds, several times its size as JSON.
"""

import json
import logging
import tracemalloc
from typing import Any, Callable, Dict, List

import pytest
from loguru import logger
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.statistics import (
    ChannelStats,
    OpalStatistics,
    SyncResponse,
    held_bytes,
)

_FULL = "The statistics table is full"


def _record(client: str, rpc: str, topics: List[str] = ("policy_data",)) -> dict:
    return {"client_id": client, "rpc_id": rpc, "topics": list(topics)}


def _size(record: dict) -> int:
    return held_bytes(ChannelStats(**record))


def _records(stats: OpalStatistics) -> List[str]:
    return sorted(
        record.rpc_id for records in stats.state.clients.values() for record in records
    )


@pytest.fixture
def limit(monkeypatch):
    def set_limit(records: int) -> None:
        monkeypatch.setattr(
            opal_server_config,
            "STATISTICS_MAX_BYTES",
            records * _size(_record("client-0", "rpc-0")),
        )

    return set_limit


@pytest.mark.asyncio
async def test_records_past_the_limit_are_dropped_with_one_warning(limit):
    limit(records=3)
    stats = OpalStatistics(endpoint=None)

    with capture_records() as logs:
        for number in range(6):
            await stats._add_client(None, _record(f"client-{number}", f"rpc-{number}"))

    assert _records(stats) == ["rpc-0", "rpc-1", "rpc-2"]
    assert sorted(stats._rpc_id_to_client_id) == ["rpc-0", "rpc-1", "rpc-2"]
    [warning] = starting_with(logs.emitted, _FULL)
    assert warning["level"].name == "WARNING"
    assert "OPAL_STATISTICS_MAX_BYTES" in warning["message"]
    assert len(starting_with(logs.deployed, _FULL)) == 1


@pytest.mark.asyncio
async def test_a_removed_record_makes_room_and_the_next_overflow_warns_again(limit):
    limit(records=2)
    stats = OpalStatistics(endpoint=None)
    with capture_records() as logs:
        await stats._add_client(None, _record("client-0", "rpc-0"))
        await stats._add_client(None, _record("client-1", "rpc-1"))
        await stats._add_client(None, _record("client-2", "rpc-2"))
        await stats.remove_client("rpc-0", [], publish=False)
        await stats._add_client(None, _record("client-3", "rpc-3"))
        await stats._add_client(None, _record("client-4", "rpc-4"))

    assert _records(stats) == ["rpc-1", "rpc-3"]
    assert len(starting_with(logs.emitted, _FULL)) == 2


@pytest.mark.asyncio
async def test_a_record_for_a_channel_in_the_table_replaces_it(limit):
    limit(records=2)
    stats = OpalStatistics(endpoint=None)

    for _ in range(5):
        await stats._add_client(None, _record("client-0", "rpc-0", ["a"]))
    await stats._add_client(None, _record("client-0", "rpc-0", ["b"]))
    await stats._add_client(None, _record("client-1", "rpc-1"))

    assert [r.topics for r in stats.state.clients["client-0"]] == [["b"]]
    assert _records(stats) == ["rpc-0", "rpc-1"]


@pytest.mark.asyncio
async def test_a_record_the_per_client_limit_drops_leaves_nothing_behind(monkeypatch):
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", 2)
    stats = OpalStatistics(endpoint=None)

    for number in range(5):
        await stats._add_client(None, _record("client-0", f"rpc-{number}"))

    assert _records(stats) == ["rpc-0", "rpc-1"]
    assert sorted(stats._rpc_id_to_client_id) == ["rpc-0", "rpc-1"]


@pytest.mark.asyncio
async def test_a_record_bigger_than_the_whole_table_is_dropped(limit):
    limit(records=2)
    stats = OpalStatistics(endpoint=None)

    big = _record("client-0", "rpc-0", [f"topic-{n}" for n in range(1000)])
    await stats._add_client(None, big)

    assert stats.state.clients == {}
    assert stats._rpc_id_to_client_id == {}


@pytest.mark.asyncio
async def test_another_workers_state_is_taken_up_to_the_limit(limit):
    limit(records=2)
    stats = OpalStatistics(endpoint=None)
    clients: Dict[str, Any] = {
        f"client-{n}": [ChannelStats(**_record(f"client-{n}", f"rpc-{n}"))]
        for n in range(5)
    }
    response = SyncResponse(
        requesting_worker_id="worker-1",
        clients=clients,
        rpc_id_to_client_id={f"rpc-{n}": f"client-{n}" for n in range(5)},
    )

    with capture_records() as logs:
        await stats._receive_other_worker_synced_state(None, response.model_dump())

    assert len(_records(stats)) == 2
    assert sorted(stats._rpc_id_to_client_id) == _records(stats)
    assert len(starting_with(logs.emitted, _FULL)) == 1


@pytest.mark.asyncio
async def test_zero_sets_no_limit(monkeypatch):
    monkeypatch.setattr(opal_server_config, "STATISTICS_MAX_BYTES", 0)
    stats = OpalStatistics(endpoint=None)
    for number in range(200):
        await stats._add_client(None, _record(f"client-{number}", f"rpc-{number}"))
    assert len(_records(stats)) == 200


def test_the_limit_is_64_mib_by_default():
    assert opal_server_config.STATISTICS_MAX_BYTES == 64 * 1024 * 1024


def _typical(number: int) -> dict:
    """An opal-client's record: a channel id, a client id and three topics."""
    return {
        "rpc_id": f"{number:032x}",
        "client_id": f"CLIENT_{number:032x}",
        "topics": [f"tenant-{number}:data:policy_data/{k}" for k in range(3)],
    }


def _many_topics(number: int) -> dict:
    """A record of many short topics, near what one publish may carry."""
    return {
        "rpc_id": f"rpc-{number}",
        "client_id": f"client-{number}",
        "topics": [f"{number:x}.{k:x}" for k in range(20_000)],
    }


@pytest.mark.parametrize(
    "make, offered",
    [(_typical, 30_000), (_many_topics, 30)],
    ids=["typical", "many topics"],
)
@pytest.mark.asyncio
async def test_the_limit_bounds_the_memory_the_records_hold(
    monkeypatch, make: Callable[[int], dict], offered: int
):
    """Records as the server gets them, parsed from JSON, take no more memory
    than the limit, and fill most of it."""
    max_bytes = 4 * 1024 * 1024
    monkeypatch.setattr(opal_server_config, "STATISTICS_MAX_BYTES", max_bytes)
    stats = OpalStatistics(endpoint=None)
    texts = [json.dumps(make(n), separators=(",", ":")) for n in range(offered)]
    logger.disable("opal_server.statistics")
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for text in texts:
            await stats._add_client(None, json.loads(text))
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
        logger.enable("opal_server.statistics")

    assert len(_records(stats)) < offered
    assert 0.75 * max_bytes <= held <= 1.1 * max_bytes
