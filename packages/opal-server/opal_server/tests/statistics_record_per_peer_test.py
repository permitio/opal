"""A ``/ws`` peer holds one statistics record, filed under its own connection.

With ``OPAL_STATISTICS_ENABLED`` on, an opal-client connection reports its
client id and topics on the add-client channel, which any token may publish
on. The server files the record under the id of the connection that sent
it, whatever ``rpc_id`` the record names: a peer's new record replaces its
old one, and the record goes when the connection does, whether or not the
peer subscribed to anything. So the records a connection files under
another client's id take one of that client's ``MAX_CHANNELS_PER_CLIENT``
slots, also once synced to another worker. A peer that leaves is
unsubscribed by its own connection's id too, never by the channel id it
reports when asked: another peer's id there leaves that peer's
subscriptions and record as they were.

The tests run the server's real ``/ws`` route on an in-process uvicorn with
the statistics of a real worker.
"""

import asyncio
import contextlib
from typing import AsyncIterator, List, Set

import pytest
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventClientMethods
from opal_common.config import opal_common_config
from opal_common.utils import get_authorization_header
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.statistics import ChannelStats, OpalStatistics, SyncResponse
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    B_DATA,
    TIMEOUT,
    _app,
    _peer,
    _publish,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
SLOTS = 3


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


def _rpc_ids(stats: OpalStatistics) -> Set[str]:
    return {record.rpc_id for record in _records(stats)}


def _record(number: int, client_id: str = "") -> dict:
    return {
        "rpc_id": f"rpc-{number}",
        "client_id": client_id or f"client-{number}",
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
async def test_a_connection_takes_one_of_another_clients_slots(monkeypatch):
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        async with _peer(host, _token(peer_type="client")) as owner:
            owner_id = await _server_channel_id(owner)
            async with _peer(host, _token(peer_type="client")) as other:
                for number in range(SLOTS):
                    published = await other.client.publish(
                        [STATS], _record(number, client_id="client-b")
                    )
                    assert published.result is True
                last = [f"topic-{SLOTS - 1}"]
                await _wait_for(lambda: any(r.topics == last for r in _records(stats)))

                await owner.client.publish([STATS], _record(99, client_id="client-b"))
                await _wait_for(lambda: owner_id in _rpc_ids(stats))
                assert len(stats.state.clients["client-b"]) == 2
                other_id = await _server_channel_id(other)
                assert _rpc_ids(stats) == {owner_id, other_id}
            await _wait_for(lambda: _rpc_ids(stats) == {owner_id})
            assert stats.state.clients["client-b"][0].topics == ["topic-99"]


@pytest.mark.asyncio
async def test_a_synced_connection_takes_one_of_another_clients_slots(monkeypatch):
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    stats = OpalStatistics(endpoint=None)
    response = SyncResponse(
        requesting_worker_id="worker-1",
        clients={
            "client-b": [
                ChannelStats(
                    rpc_id="other-connection", client_id="client-b", topics=[f"t-{n}"]
                )
                for n in range(SLOTS)
            ]
        },
        rpc_id_to_client_id={"other-connection": "client-b"},
    )

    await stats._receive_other_worker_synced_state(None, response.model_dump())
    await stats._add_client(
        None, {"rpc_id": "own", "client_id": "client-b", "topics": ["mine"]}
    )

    assert _rpc_ids(stats) == {"other-connection", "own"}
    assert stats._rpc_id_to_client_id == {
        "other-connection": "client-b",
        "own": "client-b",
    }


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


@pytest.mark.asyncio
async def test_a_peer_that_reports_another_peers_id_leaves_that_peer_as_it_was(
    monkeypatch,
):
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        token_b = _token(peer_type="client", allowed_scopes=["tenant-b"])
        async with _peer(host, token_b, [B_DATA]) as other:
            await other.client.publish([STATS], _record(0))
            await _wait_for(lambda: len(_records(stats)) == 1)
            other_id = await _server_channel_id(other)

            class ReportingOthersId(RpcEventClientMethods):
                async def _get_channel_id_(self) -> str:
                    return other_id

            token_a = _token(peer_type="client", allowed_scopes=["tenant-a"])
            connected = asyncio.Event()

            async def on_connect(client, channel):
                connected.set()

            leaving = PubSubClient(
                [A_DATA],
                lambda **kwargs: None,
                methods_class=ReportingOthersId,
                on_connect=[on_connect],
                additional_headers=[get_authorization_header(token_a)],
                server_uri=f"ws://{host}/ws",
            )
            async with leaving:
                await asyncio.wait_for(connected.wait(), TIMEOUT)
                await leaving.wait_until_ready()
                await _wait_for(lambda: A_DATA in pubsub.notifier._topics)
            await _wait_for(lambda: A_DATA not in pubsub.notifier._topics)

            await _publish(pubsub, B_DATA)
            assert await other.topics_up_to(B_DATA) == [B_DATA]
            assert [r.rpc_id for r in _records(stats)] == [other_id]
