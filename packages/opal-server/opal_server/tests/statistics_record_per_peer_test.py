"""A ``/ws`` peer holds one statistics record, filed under its own connection.

With ``OPAL_STATISTICS_ENABLED`` on, an opal-client connection reports its
client id and topics on the add-client channel, which any token may publish
on. The server files the record under the id of the connection that sent
it, whatever ``rpc_id`` the record names: a peer's new record replaces its
old one, and the record goes when the connection does, whether or not the
peer subscribed to anything. The record also names the token the
connection verified with, by a hash of its ``sub`` claim, whatever it
names itself, and ``MAX_CHANNELS_PER_CLIENT`` counts a client id's records
per token, also once synced to another worker: connections of one token
that report another client's id use up only that token's records for it,
and that client's own connections are still recorded. A record past the
limit leaves nothing behind. With authentication off no token is verified,
and every connection counts as one. A peer that leaves is unsubscribed by
its own connection's id too, never by the channel id it reports when asked:
another peer's id there leaves that peer's subscriptions and record as they
were.

The tests run the server's real ``/ws`` route on an in-process uvicorn with
the statistics of a real worker.
"""

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncGenerator, Callable, Coroutine
from typing import Any, cast, override

import jwt
import pytest
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_pubsub.event_notifier import Subscription
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventClientMethods
from fastapi_websocket_rpc import RpcChannel
from fastapi_websocket_rpc.rpc_methods import RpcMethodsBase
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records
from opal_common.utils import get_authorization_header
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.statistics import ChannelStats, OpalStatistics, SyncResponse
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    B_DATA,
    TIMEOUT,
    _app,
    _Peer,
    _peer,
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _response,
    _serving,
    _token,
    _wait_for,
)

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
SLOTS = 3
# What the statistics callbacks are handed; they do not read it.
ADDED = Subscription(id="add-client", subscriber_id="this-worker", topic=STATS)
SYNCED = Subscription(
    id="state-sync",
    subscriber_id="this-worker",
    topic=opal_server_config.STATISTICS_STATE_SYNC_CHANNEL,
)


@contextlib.asynccontextmanager
async def _serving_with_statistics(
    monkeypatch: pytest.MonkeyPatch, make_pubsub: Callable[[], PubSub] = _pubsub
) -> AsyncGenerator[tuple[str, PubSub, OpalStatistics]]:
    """A server with statistics on, as a worker runs it; yields ``(host, pubsub, stats)``."""
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", True)
    monkeypatch.setattr(statistics, "SLEEP_TIME_FOR_BROADCASTER_READER_TO_START", 0)
    pubsub = make_pubsub()
    stats = OpalStatistics(pubsub.endpoint, pubsub.worker_id)
    await stats.run()
    # The library annotates the callback as a Coroutine; it takes a coroutine function.
    remove_client = cast(Coroutine[Any, Any, None], stats.remove_client)
    pubsub.endpoint.notifier.register_unsubscribe_event(remove_client)
    try:
        async with _serving(_app(pubsub)) as host:
            yield host, pubsub, stats
    finally:
        await stats.stop()


def _records(stats: OpalStatistics) -> list[ChannelStats]:
    return [r for records in stats.state.clients.values() for r in records]


async def _server_channel_id(peer: _Peer) -> str:
    """The id the server gave the peer's connection."""
    assert peer.channel is not None
    response = await peer.channel.other._get_channel_id_()
    channel_id = response.result
    assert isinstance(channel_id, str)
    return channel_id


def _rpc_ids(stats: OpalStatistics) -> set[str]:
    return {record.rpc_id for record in _records(stats)}


def _record(number: int, client_id: str = "") -> dict[str, Any]:
    return {
        "rpc_id": f"rpc-{number}",
        "client_id": client_id or f"client-{number}",
        "topics": [f"topic-{number}"],
    }


def _reported(number: int, reporter: str, client_id: str = "client-a") -> dict[str, Any]:
    """A record as a worker hands it on: reported by ``reporter``."""
    return {**_record(number, client_id=client_id), "reporter": reporter}


def _hash_of_sub(token: str) -> str:
    """The first 16 hex digits of the SHA-256 of the token's ``sub``."""
    sub = jwt.decode(token, options={"verify_signature": False})["sub"]
    return hashlib.sha256(sub.encode()).hexdigest()[:16]


@contextlib.asynccontextmanager
async def _peers(host: str, tokens: list[str]) -> AsyncGenerator[list[_Peer]]:
    """One connected peer for each of ``tokens``."""
    async with contextlib.AsyncExitStack() as stack:
        yield [await stack.enter_async_context(_peer(host, t)) for t in tokens]


async def _report(peers: list[_Peer], client_id: str) -> None:
    """Each peer reports a record with ``client_id``."""
    for number, peer in enumerate(peers):
        published = await peer.client.publish([STATS], _record(number, client_id=client_id))
        assert _response(published).result is True


@pytest.mark.asyncio
async def test_a_peer_holds_one_record_filed_under_its_own_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving_with_statistics(monkeypatch) as (host, _, stats):
        async with _peer(host, _token(peer_type="client"), ["policy_data"]) as peer:
            for number in range(5):
                published = await peer.client.publish([STATS], _record(number))
                assert _response(published).result is True
            await _wait_for(lambda: _records(stats) and _records(stats)[0].topics)
            await _wait_for(lambda: _records(stats)[0].client_id == "client-4")
            [record] = _records(stats)
            assert record.topics == ["topic-4"]
            assert record.rpc_id not in {f"rpc-{n}" for n in range(5)}
            assert record.rpc_id == await _server_channel_id(peer)
        await _wait_for(lambda: not _records(stats))
        assert stats._rpc_id_to_client_id == {}


@pytest.mark.asyncio
async def test_each_peer_holds_its_own_record(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _serving_with_statistics(monkeypatch) as (host, _, stats):
        async with _peer(host, _token(peer_type="client")) as first:
            async with _peer(host, _token(peer_type="client")) as second:
                # Both name the same rpc_id: each still gets a record of its own.
                await first.client.publish([STATS], _record(0))
                await second.client.publish([STATS], _record(0))
                await _wait_for(lambda: len(_records(stats)) == 2)
            await _wait_for(lambda: len(_records(stats)) == 1)
        await _wait_for(lambda: not _records(stats))


@pytest.mark.asyncio
async def test_a_record_names_its_token_by_a_hash_of_its_sub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record names its token by a hash of its sub, whatever reporter it names.

    Whatever reporter the record names itself; the hash, not the sub, is
    what ``GET /statistics`` shows.
    """
    async with _serving_with_statistics(monkeypatch) as (host, _, stats):
        token = _token(peer_type="client")
        async with _peer(host, token) as peer:
            await peer.client.publish([STATS], _reported(0, reporter="forged"))
            await _wait_for(lambda: _records(stats))
            [record] = _records(stats)
            assert record.reporter == _hash_of_sub(token)


@pytest.mark.asyncio
async def test_a_record_names_the_worker_its_connection_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever worker it names itself: the others drop it once that worker's keepalives stop."""
    async with (
        _serving_with_statistics(monkeypatch) as (host, pubsub, stats),
        _peer(host, _token(peer_type="client")) as peer,
    ):
        await peer.client.publish([STATS], {**_record(0), "worker_id": "forged"})
        await _wait_for(lambda: _records(stats))
        [record] = _records(stats)
        assert record.worker_id == pubsub.worker_id


@pytest.mark.asyncio
async def test_another_tokens_connections_leave_a_clients_own_connection_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another token's connections use up that token's records for a client, not its own.

    Connections of token B that report client A's id up to the limit use
    up token B's records for it, not token A's.
    """
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    async with _serving_with_statistics(monkeypatch) as (host, _, stats):
        token_b = _token(peer_type="client")
        async with _peers(host, [token_b] * SLOTS) as others:
            await _report(others, client_id="client-a")
            await _wait_for(lambda: len(_records(stats)) == SLOTS)

            async with _peer(host, _token(peer_type="client")) as owner:
                owner_id = await _server_channel_id(owner)
                await owner.client.publish([STATS], _record(99, client_id="client-a"))
                await _wait_for(lambda: owner_id in _rpc_ids(stats))
                assert len(stats.state.clients["client-a"]) == SLOTS + 1
            await _wait_for(lambda: owner_id not in _rpc_ids(stats))
        await _wait_for(lambda: not _records(stats))


@pytest.mark.asyncio
async def test_another_tokens_synced_records_leave_a_clients_own_record_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    response = SyncResponse(
        requesting_worker_id=stats._worker_id,
        clients={
            "client-a": [ChannelStats(**_reported(n, reporter="token-b")) for n in range(SLOTS)]
        },
        rpc_id_to_client_id={f"rpc-{n}": "client-a" for n in range(SLOTS)},
    )

    await stats._receive_other_worker_synced_state(SYNCED, response.model_dump())
    await stats._add_client(ADDED, _reported(99, reporter="token-a"))

    assert _rpc_ids(stats) == {*(f"rpc-{n}" for n in range(SLOTS)), "rpc-99"}
    assert stats._rpc_id_to_client_id["rpc-99"] == "client-a"


@pytest.mark.asyncio
async def test_one_tokens_records_for_a_client_past_the_limit_are_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    for number in range(SLOTS + 1):
        await stats._add_client(ADDED, _reported(number, reporter="token-b"))
    await stats._add_client(ADDED, _reported(99, reporter="token-b", client_id="z"))

    assert _rpc_ids(stats) == {*(f"rpc-{n}" for n in range(SLOTS)), "rpc-99"}


@pytest.mark.asyncio
async def test_records_without_a_reporter_are_kept_and_count_as_one_reporter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a worker of the release before hands them on.

    The one past the limit leaves nothing behind.
    """
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    for number in range(SLOTS + 1):
        await stats._add_client(ADDED, _record(number, client_id="client-a"))
    await stats._add_client(ADDED, _reported(99, reporter="token-a"))

    kept = {*(f"rpc-{n}" for n in range(SLOTS)), "rpc-99"}
    assert _rpc_ids(stats) == kept
    assert set(stats._rpc_id_to_client_id) == kept
    reporters = [r.reporter for r in stats.state.clients["client-a"]]
    assert reporters == [""] * SLOTS + ["token-a"]


@pytest.mark.asyncio
async def test_with_authentication_off_the_limit_counts_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No token is verified, so connections that send different tokens count as one.

    No token is verified, so connections that send different tokens
    count as one reporter, as every connection did before.
    """
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", SLOTS)
    async with _serving_with_statistics(monkeypatch, _pubsub_without_auth) as (
        host,
        _,
        stats,
    ):
        tokens = [_token(peer_type="client") for _ in range(SLOTS + 1)]
        async with _peers(host, tokens) as peers:
            await _report(peers[:SLOTS], client_id="client-a")
            await _wait_for(lambda: len(_records(stats)) == SLOTS)
            last_id = await _server_channel_id(peers[SLOTS])

            with capture_records() as logs:
                await _report(peers[SLOTS:], client_id="client-a")
                await _wait_for(
                    lambda: [
                        w
                        for w in logs.emitted
                        if w["level"].name == "WARNING" and "client-a" in w["message"]
                    ]
                )

            assert len(stats.state.clients["client-a"]) == SLOTS
            assert last_id not in _rpc_ids(stats)
            assert {r.reporter for r in _records(stats)} == {""}


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_on")
async def test_other_topics_of_the_publish_get_the_data_as_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        received: asyncio.Queue[object] = asyncio.Queue()

        async def on_data(_subscription: Subscription, data: object) -> None:
            received.put_nowait(data)

        await pubsub.endpoint.subscribe([A_DATA], on_data)
        token = _token(peer_type="client", allowed_scopes=["tenant-a"])
        async with _peer(host, token) as peer:
            published = await peer.client.publish([STATS, A_DATA], _record(0))
            assert _response(published).result is True
            assert await asyncio.wait_for(received.get(), TIMEOUT) == _record(0)
            await _wait_for(lambda: len(_records(stats)) == 1)
            assert _records(stats)[0].rpc_id != "rpc-0"


@pytest.mark.asyncio
async def test_a_peer_that_reports_another_peers_id_leaves_that_peer_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving_with_statistics(monkeypatch) as (host, pubsub, stats):
        token_b = _token(peer_type="client", allowed_scopes=["tenant-b"])
        async with _peer(host, token_b, [B_DATA]) as other:
            await other.client.publish([STATS], _record(0))
            await _wait_for(lambda: len(_records(stats)) == 1)
            other_id = await _server_channel_id(other)

            class ReportingOthersId(RpcEventClientMethods):
                @override
                async def _get_channel_id_(self) -> str:
                    return other_id

            token_a = _token(peer_type="client", allowed_scopes=["tenant-a"])
            connected = asyncio.Event()

            async def on_connect(_client: PubSubClient, _channel: RpcChannel) -> None:
                connected.set()

            leaving = PubSubClient(
                [A_DATA],
                lambda **_kwargs: None,
                # The library annotates methods_class as an instance; it takes the class.
                methods_class=cast(RpcMethodsBase, cast(object, ReportingOthersId)),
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
