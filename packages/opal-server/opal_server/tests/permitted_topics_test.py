"""A token's ``permitted_topics`` claim limits the topics its data update may
name, not who gets the update.

POST /data/config refuses (401) an update that names a topic the claim does
not list, and publishes nothing. An update on a topic the claim lists is
published as any update is, on that topic and its parent topics, so a client
subscribed to ``policy_data``, as opal-client is by default, gets an update a
token permitted ``policy_data/users`` sends on ``policy_data/users``.
"""

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.data import ServerDataSourceConfig
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.tests.scoped_datasource_publish_test import (
    _HEADERS,
    _Authenticator,
    _datasource,
)
from opal_server.tests.scoped_topic_subscriptions_test import TIMEOUT, _pubsub

PERMITTED = _datasource(permitted_topics=["policy_data/users"])

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")


@pytest.fixture(autouse=True)
def publish_within_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route publishes in a task of its own; publish within the request
    instead, so that an update that went out (or did not) is seen.
    """

    async def publish_now(self, topics, data=None) -> None:
        await self._publish_impl(topics, data)

    monkeypatch.setattr(ServerSideTopicPublisher, "publish", publish_now)


async def _post_to_a_subscriber(topics: list[str], subscribed: str) -> tuple[int, list[Any]]:
    """POST /data/config an update with one entry on ``topics``, with a token
    permitted only ``policy_data/users``, to a server where one subscriber
    listens on ``subscribed``.

    Returns the status and what it got.
    """
    pubsub = _pubsub()
    received: list[Any] = []

    async def on_update(subscription, data) -> None:
        received.append(data)

    await pubsub.endpoint.subscribe([subscribed], on_update)
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(ServerSideTopicPublisher(pubsub.endpoint)),
            ServerDataSourceConfig(config={"entries": []}),
            _Authenticator(PERMITTED),
        )
    )
    entry = {"url": "https://data.example.test/users", "dst_path": "/users"}
    response = await asyncio.to_thread(
        TestClient(app).post,
        opal_server_config.DATA_CONFIG_ROUTE,
        json={"entries": [{**entry, "topics": topics}], "reason": "test"},
        headers=_HEADERS,
    )
    await asyncio.sleep(0.1)
    return response.status_code, received


@pytest.mark.asyncio
async def test_a_permitted_subtopics_update_reaches_the_parent_topics_subscribers() -> None:
    status, received = await asyncio.wait_for(
        _post_to_a_subscriber(["policy_data/users"], "policy_data"), TIMEOUT
    )

    assert status == 200
    [update] = received
    [entry] = update["entries"]
    assert entry["dst_path"] == "/users"
    assert sorted(entry["topics"]) == ["policy_data", "policy_data/users"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topics",
    [["policy_data"], ["other"], ["policy_data/users", "policy_data"]],
    ids=["the parent", "another topic", "the subtopic and the parent"],
)
async def test_a_topic_the_claim_does_not_list_is_refused(topics) -> None:
    status, received = await asyncio.wait_for(_post_to_a_subscriber(topics, "policy_data"), TIMEOUT)

    assert status == 401
    assert received == []
