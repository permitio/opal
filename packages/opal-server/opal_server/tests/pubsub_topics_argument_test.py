"""The ``topics`` a ``/ws`` peer sends must be a list of strings.

The pub/sub library iterates whatever ``topics`` it is given: a JSON object
would be iterated by its keys, so a check that reads the value as sent could
let a topic through that the library then subscribes to. The server refuses a
subscribe, publish or unsubscribe whose ``topics`` is not a list of strings
(one string is taken as one topic): it logs a WARNING and closes the
connection. This holds with authentication off too.
"""

from typing import Any

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    B_DATA,
    _app,
    _Peer,
    _peer,
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

WEBHOOK = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
KEEPALIVE = opal_server_config.BROADCAST_KEEPALIVE_TOPIC
STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL

NOT_A_LIST_OF_STRINGS = [
    {WEBHOOK: 1},
    {KEEPALIVE: 1},
    {STATS: 1},
    {"policy_data": 1},
    {B_DATA: 1},
    {},
    5,
    1.5,
    True,
    [1],
    [None],
    [True],
    [[WEBHOOK]],
    [{WEBHOOK: 1}],
    ["policy_data", {WEBHOOK: 1}],
]
IDS = [
    "dict webhook",
    "dict keepalive",
    "dict statistics",
    "dict plain topic",
    "dict other scope",
    "empty dict",
    "int",
    "float",
    "bool",
    "list of int",
    "list of null",
    "list of bool",
    "nested list",
    "list of dict",
    "mixed",
]


async def _closed_on(peer: _Peer, method: str, topics: object, **kwargs: Any) -> None:
    connections = peer.connections
    assert peer.channel is not None
    with pytest.raises(RpcChannelClosedException):
        await getattr(peer.channel.other, method)(topics=topics, **kwargs)
    await _wait_for(lambda: peer.connections == connections + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("topics", NOT_A_LIST_OF_STRINGS, ids=IDS)
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "client", "allowed_scopes": ["tenant-a"]}, {"peer_type": "client"}],
    ids=["scoped client", "client"],
)
async def test_a_subscribe_whose_topics_are_not_a_list_of_strings_is_refused(
    topics: object, claims: dict[str, object]
) -> None:
    pubsub = _pubsub()
    # A token with allowed_scopes may subscribe only to its scopes' topics.
    sentinel = "tenant-a:data:sentinel" if "allowed_scopes" in claims else "sentinel"
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host, _peer(host, _token(**claims)) as peer:
            await _closed_on(peer, "subscribe", topics)
            assert _subscribed(pubsub) == set()
            await _publish(pubsub, WEBHOOK, "policy_data", sentinel)
            assert await peer.subscribe(sentinel) is True
            await _publish(pubsub, sentinel)
            assert await peer.topics_up_to(sentinel) == [sentinel]
    (line,) = [line for line in logs.text if "not a list of strings" in line]
    assert "WARNING" in line


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topics",
    [{WEBHOOK: 1}, {STATS: 1}, [1]],
    ids=[*IDS[:1], "dict statistics", "list of int"],
)
async def test_a_datasource_tokens_topics_must_be_a_list_of_strings_too(topics: object) -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="datasource")) as peer,
    ):
        await _closed_on(peer, "subscribe", topics)
        assert _subscribed(pubsub) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("topics", NOT_A_LIST_OF_STRINGS[:6], ids=IDS[:6])
async def test_a_publish_whose_topics_are_not_a_list_of_strings_is_refused(
    topics: object,
) -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="datasource"), [WEBHOOK, B_DATA]) as listener,
    ):
        async with _peer(host, _token(peer_type="datasource")) as publisher:
            await _closed_on(publisher, "publish", topics, data={})
        await _publish(pubsub, "sentinel")
        assert await listener.subscribe("sentinel") is True
        await _publish(pubsub, "sentinel")
        assert await listener.topics_up_to("sentinel") == ["sentinel"]


@pytest.mark.asyncio
async def test_an_unsubscribe_whose_topics_are_not_a_list_of_strings_is_refused() -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), ["policy_data"]) as peer,
    ):
        await _closed_on(peer, "unsubscribe", {"policy_data": 1})


@pytest.mark.asyncio
async def test_one_string_is_one_topic() -> None:
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _peer(host, _token(peer_type="client")) as peer:
        assert peer.channel is not None
        answer = await peer.channel.other.subscribe(topics="policy_data")
        assert answer.result is True
        assert _subscribed(pubsub) == {"policy_data"}
        await _closed_on(peer, "subscribe", WEBHOOK)
        assert WEBHOOK not in _subscribed(pubsub)


@pytest.mark.asyncio
@pytest.mark.parametrize("topics", [{WEBHOOK: 1}, [1]], ids=["dict", "list of int"])
async def test_with_authentication_off_the_topics_must_still_be_a_list_of_strings(
    topics: object,
) -> None:
    pubsub = _pubsub_without_auth()
    async with _serving(_app(pubsub)) as host, _peer(host, "not-a-token") as peer:
        await _closed_on(peer, "subscribe", topics)
        assert await peer.subscribe(WEBHOOK) is True
