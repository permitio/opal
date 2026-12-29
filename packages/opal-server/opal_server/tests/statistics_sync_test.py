"""A worker takes the statistics another worker sends only when it asked for them.

A worker that starts asks the others for their statistics, and the answer
reaches every worker. One that did not ask has handled each client's connect
and disconnect itself since it started, so an answer sent by a worker that is
behind would bring back clients that are gone.
"""

import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_server.config import opal_server_config
from opal_server.statistics import ChannelStats, OpalStatistics, SyncResponse
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT

# What the statistics callbacks are handed; they do not read it.
STATISTICS = Subscription(
    id="statistics",
    subscriber_id="this-worker",
    topic=opal_server_config.STATISTICS_STATE_SYNC_CHANNEL,
)


@pytest.mark.asyncio
async def test_only_the_worker_that_asked_takes_the_statistics_sent() -> None:
    """Every worker notes that the request was answered, so none answers it again."""
    asking = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    other = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    gone = ChannelStats(rpc_id="rpc-1", client_id="client-1", topics=["policy_data"])
    await other._add_client(STATISTICS, gone.model_dump())
    await other._sync_remove_client(STATISTICS, gone.rpc_id)
    answer = SyncResponse(
        requesting_worker_id=asking._worker_id,
        clients={gone.client_id: [gone]},
        rpc_id_to_client_id={gone.rpc_id: gone.client_id},
    ).model_dump()

    for worker in (other, asking):
        await worker._receive_other_worker_synced_state(STATISTICS, answer)

    assert other.state.clients == {}
    assert asking.state.clients == {gone.client_id: [gone]}
    assert other._received_sync_messages == {asking._worker_id}
