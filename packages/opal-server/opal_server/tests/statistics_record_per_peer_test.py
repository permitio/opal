"""A ``/ws`` peer holds one statistics record, filed under its own connection.

With ``OPAL_STATISTICS_ENABLED`` on, an opal-client connection reports its
client id and topics on the add-client channel, which any token may publish
on. The server files the record under the id of the connection that sent
it, whatever ``rpc_id`` the record names: a peer's new record replaces its
old one, and the record goes when the connection does, whether or not the
peer subscribed to anything.

The tests run the server's real ``/ws`` route on an in-process uvicorn with
the statistics of a real worker.
"""

import asyncio
import contextlib
from typing import AsyncIterator, List

import pytest
from opal_common.config import opal_common_config
from opal_server import statistics
from opal_server.statistics import OpalStatistics
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    TIMEOUT,
    _app,
    _peer,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL


@contextlib.asynccontextmanager
async def _serving_with_statistics(monkeypatch) -> AsyncIterator[tuple]:
    """A server with statistics on, as a worker runs it; yields ``(host,
    pubsub, stats)``."""
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", True)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    pubsub = _pubsub()
    stats = OpalStatistics(pubsub.endpoint)
    await stats.run()
    pubsub.endpoint.notifier.register_unsubscribe_event(stats.remove_client)
    try:
        async with _serving(_app(pubsub)) as host:
            yield host, pubsub, stats
    finally:
        await stats.stop()


def _records(stats: OpalStatistics) -> List:
    return [r for records in stats.state.clients.values() for r in records]


async def _server_channel_id(peer) -> str:
    """The id the server gave the peer's connection."""
    response = await peer.channel.other._get_channel_id_()
    return response.result


def _record(number: int) -> dict:
    return {
        "rpc_id": f"rpc-{number}",
        "client_id": f"client-{number}",
        "topics": [f"topic-{number}"],
    }


@pytest.mark.asyncio
async def test_a_peer_holds_one_record_filed_under_its_own_connection(monkeypatch):
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        async with _peer(host, _token(peer_type="client"), ["policy_data"]) as peer:
            for number in range(5):
                published = await peer.client.publish([STATS], _record(number))
                assert published.result is True
            await _wait_for(lambda: _records(stats) and _records(stats)[0].topics)
            await _wait_for(lambda: _records(stats)[0].client_id == "client-4")
            [record] = _records(stats)
            assert record.topics == ["topic-4"]
            assert record.rpc_id not in {f"rpc-{n}" for n in range(5)}
            assert record.rpc_id == await _server_channel_id(peer)
        await _wait_for(lambda: not _records(stats))
        assert stats._rpc_id_to_client_id == {}


@pytest.mark.asyncio
async def test_the_record_of_a_peer_that_subscribed_to_nothing_goes_with_it(
    monkeypatch,
):
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        async with _peer(host, _token(peer_type="client")) as peer:
            await peer.client.publish([STATS], _record(0))
            await _wait_for(lambda: len(_records(stats)) == 1)
        await _wait_for(lambda: not _records(stats))


@pytest.mark.asyncio
async def test_each_peer_holds_its_own_record(monkeypatch):
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        async with _peer(host, _token(peer_type="client")) as first:
            async with _peer(host, _token(peer_type="client")) as second:
                # Both name the same rpc_id: each still gets a record of its own.
                await first.client.publish([STATS], _record(0))
                await second.client.publish([STATS], _record(0))
                await _wait_for(lambda: len(_records(stats)) == 2)
            await _wait_for(lambda: len(_records(stats)) == 1)
        await _wait_for(lambda: not _records(stats))


@pytest.mark.asyncio
async def test_other_topics_of_the_publish_get_the_data_as_sent(monkeypatch):
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        received = asyncio.Queue()

        async def on_data(subscription, data):
            received.put_nowait(data)

        await pubsub.endpoint.subscribe([A_DATA], on_data)
        token = _token(peer_type="client", allowed_scopes=["tenant-a"])
        async with _peer(host, token) as peer:
            published = await peer.client.publish([STATS, A_DATA], _record(0))
            assert published.result is True
            assert await asyncio.wait_for(received.get(), TIMEOUT) == _record(0)
            await _wait_for(lambda: len(_records(stats)) == 1)
            assert _records(stats)[0].rpc_id != "rpc-0"
