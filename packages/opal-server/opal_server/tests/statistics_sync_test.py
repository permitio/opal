"""A worker takes the table a worker of 0.10.0 or earlier sends only when it asked for it.

A worker that starts asks the others for their clients. One of 0.10.0 or
earlier answers with its whole table, and the answer reaches every worker. A
worker that did not ask has handled each client's connect and disconnect
itself since it started, so an answer sent by a worker that is behind would
bring back clients that are gone.

The worker that asked takes from the answer only the channels it has not heard
of itself: not one whose record it holds, which came straight from that
channel's worker, and not one that left while the answer was on its way. It
remembers the channels that left until it takes the answer, or for the
keepalive timeout when no answer comes. Nor does it take a record of a channel
that the answer does not name in ``rpc_id_to_client_id``: a 0.9 worker can hold
one after the channel left.
"""

from datetime import timedelta
from typing import Any, cast

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.config import opal_common_config
from opal_server.config import opal_server_config
from opal_server.statistics import ChannelStats, OpalStatistics, SyncResponse
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT, TopicListPubSub

# What the statistics callbacks are handed; they do not read it.
STATISTICS = Subscription(
    id="statistics",
    subscriber_id="this-worker",
    topic=opal_server_config.STATISTICS_STATE_SYNC_CHANNEL,
)


def _record(number: int, worker_id: str = "other") -> ChannelStats:
    return ChannelStats(
        rpc_id=f"rpc-{number}",
        client_id=f"client-{number}",
        topics=["policy_data"],
        worker_id=worker_id,
    )


def _answer(asking: OpalStatistics, *records: ChannelStats) -> dict[str, Any]:
    """The answer of another worker, which holds ``records``, to ``asking``'s request."""
    return SyncResponse(
        requesting_worker_id=asking._worker_id,
        clients={record.client_id: [record] for record in records},
        rpc_id_to_client_id={record.rpc_id: record.client_id for record in records},
    ).model_dump()


@pytest.mark.asyncio
async def test_only_the_worker_that_asked_takes_the_statistics_sent() -> None:
    """The other worker no longer remembers client-1's channel, which left long before.

    Mutation: without the check of who asked, it listed client-1 again.
    """
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    other = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    gone = ChannelStats(rpc_id="rpc-1", client_id="client-1", topics=["policy_data"])
    await other._add_client(STATISTICS, gone.model_dump())
    await other._sync_remove_client(STATISTICS, gone.rpc_id)
    timeout = timedelta(seconds=opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT)
    await other._expire_old_servers(as_of=other._left_before_list[gone.rpc_id] + timeout)
    answer = SyncResponse(
        requesting_worker_id=asking._worker_id,
        clients={gone.client_id: [gone]},
        rpc_id_to_client_id={gone.rpc_id: gone.client_id},
    ).model_dump()

    for worker in (other, asking):
        await worker._receive_other_worker_synced_state(STATISTICS, answer)

    assert other.state.clients == {}
    assert asking.state.clients == {gone.client_id: [gone]}


@pytest.mark.asyncio
async def test_a_channel_that_left_before_the_answer_arrived_is_not_listed() -> None:
    """As when a client disconnects while the answer to a starting worker is on its way.

    Mutation: without the channels that left remembered, client-1 was listed
    until the worker restarted.
    """
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    left, stays = _record(1), _record(2)

    await asking._sync_remove_client(STATISTICS, left.rpc_id)
    await asking._receive_other_worker_synced_state(STATISTICS, _answer(asking, left, stays))

    assert asking.state.clients == {stays.client_id: [stays]}


@pytest.mark.asyncio
async def test_a_client_of_its_own_that_left_before_the_answer_arrived_is_not_listed() -> None:
    """Its record reached the worker that answers, which listed it until it heard it left.

    Mutation: remembering only the channels it did not hold, the starting worker
    listed client-1 again.
    """
    endpoint = TopicListPubSub()
    asking = OpalStatistics(cast(PubSubEndpoint, endpoint))
    own = _record(1, worker_id=asking._worker_id)
    await asking._add_client(STATISTICS, own.model_dump())

    await asking.remove_client(own.rpc_id, [])
    await asking._receive_other_worker_synced_state(STATISTICS, _answer(asking, own))
    await asking._publish_tasks.shutdown()

    assert asking.state.clients == {}
    remove_client = opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL
    assert endpoint.published == [([remove_client], own.rpc_id)]


@pytest.mark.asyncio
async def test_a_record_a_0_9_worker_kept_after_its_channel_left_is_not_listed() -> None:
    """As in a rolling upgrade from 0.9, once a 0.10.1 worker sent its records again.

    The 0.9 worker holds each of those records twice. When a channel leaves, it
    takes out one of the two, and the channel from ``rpc_id_to_client_id``. Its
    records name no worker, so none of them goes when the 0.9 worker stops.

    Mutation: without the channels of the answer checked, client-1 was listed
    until the worker restarted.
    """
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    left, stays = (
        {"rpc_id": f"rpc-{number}", "client_id": f"client-{number}", "topics": ["policy_data"]}
        for number in (1, 2)
    )
    answer = {
        "requesting_worker_id": asking._worker_id,
        "clients": {"client-1": [left], "client-2": [stays, stays]},
        "rpc_id_to_client_id": {"rpc-2": "client-2"},
    }

    await asking._receive_other_worker_synced_state(STATISTICS, answer)

    assert asking.state.clients == {"client-2": [ChannelStats.model_validate(stays)]}


@pytest.mark.asyncio
async def test_the_answer_does_not_replace_a_record_the_worker_holds() -> None:
    """The record held came straight from its channel's worker, after the one in the answer.

    Mutation: taking every record of the answer, client-1's topics went back to
    the old ones.
    """
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    held = _record(1).model_copy(update={"topics": ["policy_data", "new"]})
    await asking._add_client(STATISTICS, held.model_dump())

    await asking._receive_other_worker_synced_state(STATISTICS, _answer(asking, _record(1)))

    assert asking.state.clients == {held.client_id: [held]}


@pytest.mark.asyncio
async def test_the_channels_that_left_are_not_remembered_once_the_answer_is_taken() -> None:
    """Mutation: without letting them go, the worker kept both channels."""
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    await asking._sync_remove_client(STATISTICS, "rpc-1")
    await asking._receive_other_worker_synced_state(STATISTICS, _answer(asking))
    await asking._sync_remove_client(STATISTICS, "rpc-2")

    assert asking._left_before_list == {}


@pytest.mark.asyncio
async def test_a_worker_that_gets_no_answer_lets_go_of_the_channels_that_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a worker whose request no worker answers: none has clients.

    It remembers a channel that left for the keepalive timeout.

    Mutation: without letting them go, the worker kept every channel that left
    for as long as it ran.
    """
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", 3600.0)
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    await asking._sync_remove_client(STATISTICS, "rpc-1")
    left_at = asking._left_before_list["rpc-1"]
    await asking._expire_old_servers(as_of=left_at + timedelta(seconds=3600))

    assert asking._left_before_list == {}
