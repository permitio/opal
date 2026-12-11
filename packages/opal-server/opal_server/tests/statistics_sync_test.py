import pytest
from opal_server.statistics import ChannelStats, OpalStatistics, SyncResponse


@pytest.mark.asyncio
async def test_only_requesting_worker_applies_statistics_snapshot():
    requester = OpalStatistics(endpoint=None)
    observer = OpalStatistics(endpoint=None)
    channel = ChannelStats(rpc_id="rpc-id", client_id="client-id", topics=["policy"])
    response = SyncResponse(
        requesting_worker_id=requester._worker_id,
        clients={channel.client_id: [channel]},
        rpc_id_to_client_id={channel.rpc_id: channel.client_id},
    ).model_dump()

    await observer._add_client(None, channel.model_dump())
    await observer._sync_remove_client(None, channel.rpc_id)

    await observer._receive_other_worker_synced_state(None, response)
    await requester._receive_other_worker_synced_state(None, response)

    assert observer.state.clients == {}
    assert requester._worker_id in observer._received_sync_messages
    assert requester.state.clients == {channel.client_id: [channel]}
