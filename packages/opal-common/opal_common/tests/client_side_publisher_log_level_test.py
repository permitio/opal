import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import ClientSideTopicPublisher


class _PubSubClient:
    """The pub/sub client's connection to the server."""

    def __init__(self):
        self.published = []

    async def wait_until_ready(self):
        return None

    async def publish(self, topics, data=None):
        self.published.append((topics, data))
        return True


@pytest.mark.asyncio
async def test_client_side_publish_line_is_debug_and_still_publishes():
    """'Publishing to topics' is DEBUG, as for the server-side scoped
    publisher."""
    client = _PubSubClient()
    publisher = ClientSideTopicPublisher(client, "ws://opal-server:7002/ws")

    with capture_records() as logs:
        await publisher.publish(["a", "b"], {"x": 1})
        await publisher.wait()

    assert client.published == [(["a", "b"], {"x": 1})]
    [line] = starting_with(logs.emitted, "Publishing to topics:")
    assert line["message"] == "Publishing to topics: ['a', 'b']"
    assert line["level"].name == "DEBUG"
    assert not starting_with(logs.deployed, "Publishing to topics:")
