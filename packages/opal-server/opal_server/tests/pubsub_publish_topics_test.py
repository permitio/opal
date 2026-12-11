"""A ``/ws`` publish is de-duplicated and held to the topics one call may name.

The server delivers a publish once per topic it names: to the subscribers
of each, and to the broadcaster, which shares each with the other workers.
A publish that named an allowed topic hundreds of thousands of times made
as many deliveries and backbone publishes. Now a publish's topics are
de-duplicated, and one naming more than
``OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE`` topics is refused like a
subscribe (one WARNING, the connection closed).
"""

from typing import List

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub, _token, _wait_for
from opal_server.tests.ws_publish_size_test import _connected_peers

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL


@pytest.fixture
def limit(monkeypatch):
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE", 5)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_a_publish_of_more_topics_than_one_call_may_name_is_refused():
    pubsub = _pubsub()
    topics = [f"tenant-a:data:t{n}" for n in range(6)]
    with capture_records() as logs:
        async with _connected_peers(
            pubsub,
            _token(peer_type="client", allowed_scopes=["tenant-a"]),
            topics[:1],
        ) as (_, publisher):
            answer = await publisher.channel.other.publish(
                topics=topics[:5], data={}, sync=True
            )
            assert answer.result is True
            connections = publisher.connections
            with pytest.raises(RpcChannelClosedException):
                await publisher.channel.other.publish(topics=topics, data={}, sync=True)
            await _wait_for(lambda: publisher.connections == connections + 1)
    [line] = starting_with(logs.emitted, "Refused a pub/sub publish: it comes to")
    assert "6 topics" in line["message"]
    assert "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE" in line["message"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_a_topic_named_many_times_is_delivered_once():
    pubsub = _pubsub()
    shared: List[str] = []
    original = pubsub.notifier.notify

    async def counting_notify(topics, *args, **kwargs):
        shared.extend(topics)
        return await original(topics, *args, **kwargs)

    pubsub.notifier.notify = counting_notify
    async with _connected_peers(
        pubsub,
        _token(peer_type="client", allowed_scopes=["tenant-a"]),
        ["tenant-a:data:x"],
    ) as (listener, publisher):
        answer = await publisher.channel.other.publish(
            topics=["tenant-a:data:x"] * 1000 + [STATS] * 1000, data={}, sync=True
        )
        assert answer.result is True
        assert await listener.topics_up_to("tenant-a:data:x") == ["tenant-a:data:x"]
        await _wait_for(lambda: len(shared) >= 2)
    assert sorted(shared) == sorted(["tenant-a:data:x", STATS])
