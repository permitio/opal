from typing import override

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint, Topic, TopicList
from loguru import logger
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import ScopedServerSideTopicPublisher


class _RecordingEndpoint(PubSubEndpoint):
    def __init__(self) -> None:
        super().__init__()
        self.published: list[tuple[TopicList | Topic, object]] = []

    @override
    async def publish(self, topics: TopicList | Topic, data: object = None) -> None:
        self.published.append((topics, data))


@pytest.mark.asyncio
async def test_scoped_publish_line_is_debug_and_still_publishes() -> None:
    """'Publishing to topics' is DEBUG.

    For a policy push it repeated the push's one INFO line ("Triggering
    policy update for scope").
    """
    endpoint = _RecordingEndpoint()

    with capture_records() as logs:
        logger.info("deployed-level control")
        scoped = ScopedServerSideTopicPublisher(endpoint, "s1")
        async with scoped as publisher:
            await publisher.publish(["a", "b"], {"x": 1})

    assert endpoint.published == [(["s1:a", "s1:b"], {"x": 1})]
    [line] = starting_with(logs.emitted, "Publishing to topics:")
    assert line["message"] == "Publishing to topics: ['s1:a', 's1:b']"
    assert line["level"].name == "DEBUG"
    assert starting_with(logs.deployed, "deployed-level control")
    assert not starting_with(logs.deployed, "Publishing to topics:")
