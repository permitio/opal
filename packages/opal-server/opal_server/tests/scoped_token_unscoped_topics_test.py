"""A token with an ``allowed_scopes`` claim may subscribe over ``/ws`` only to
its scopes' topics.

``GET /data/config`` refuses such a token: it serves the server-wide data
config, fetcher headers included, and the token is held to its scopes. The
same updates go out over ``/ws`` on topics that belong to no scope
(``policy_data``, ``policy:.``), so a subscribe naming a topic outside every
scope is refused to the token too, whole: one WARNING, and the peer's
connection closed. A scoped opal-client (``OPAL_SCOPE_ID``) prefixes every
topic it subscribes to with its scope id, so it never names one. Publishing
its statistics on ``OPAL_STATISTICS_ADD_CLIENT_CHANNEL`` stays allowed, and
tokens without the claim, and authentication off, are not affected.
"""

import pytest
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    A_POLICY,
    _app,
    _peer,
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _serving,
    _subscribed,
    _token,
)
from opal_server.tests.server_topic_subscriptions_test import _refused_subscribe

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

SCOPED_CLAIMS = [
    {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
    {"allowed_scopes": ["tenant-a"]},
    {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]},
]
SCOPED_IDS = ["client", "no peer_type", "datasource"]
UNSCOPED_TOPICS = ["policy_data", "policy:.", "policy:some/dir", "policy_data/users"]


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", SCOPED_CLAIMS, ids=SCOPED_IDS)
@pytest.mark.parametrize("topic", UNSCOPED_TOPICS)
async def test_a_scoped_token_may_not_subscribe_to_a_topic_outside_every_scope(
    claims, topic
):
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(**claims)) as peer:
            await _refused_subscribe(peer, [topic])
            assert topic not in _subscribed(pubsub)
            assert await peer.subscribe(A_DATA) is True
            await _publish(pubsub, topic, A_DATA)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
async def test_one_topic_outside_every_scope_refuses_the_subscribe_whole():
    pubsub = _pubsub()
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            token = _token(peer_type="client", allowed_scopes=["tenant-a"])
            async with _peer(host, token) as peer:
                await _refused_subscribe(peer, [A_POLICY, A_DATA, "policy_data"])
                assert not {A_POLICY, A_DATA, "policy_data"} & _subscribed(pubsub)
    (line,) = [line for line in logs.text if "Refused a pub/sub subscribe" in line]
    assert "WARNING" in line
    assert "['policy_data']" in line
    assert "tenant-a" in line


@pytest.mark.asyncio
async def test_a_scoped_client_subscribes_to_its_scopes_topics_as_before():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        token = _token(peer_type="client", allowed_scopes=["tenant-a"])
        async with _peer(host, token, [A_POLICY, A_DATA]) as peer:
            await _publish(pubsub, A_POLICY, A_DATA)
            assert await peer.topics_up_to(A_DATA) == [A_POLICY, A_DATA]
            assert peer.connections == 1


@pytest.mark.asyncio
async def test_a_scoped_client_still_publishes_its_statistics():
    pubsub = _pubsub()
    stats = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="datasource"), [stats]) as listener:
            token = _token(peer_type="client", allowed_scopes=["tenant-a"])
            async with _peer(host, token) as publisher:
                accepted = await publisher.client.publish([stats], {"client_id": "c"})
                assert accepted.result is True
            assert await listener.topics_up_to(stats) == [stats]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "client"}, {"peer_type": "datasource"}],
    ids=["client", "datasource"],
)
async def test_a_token_without_allowed_scopes_subscribes_to_them_as_before(claims):
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(**claims), ["policy_data", "policy:."]) as peer:
            await _publish(pubsub, "policy_data", "policy:.")
            assert await peer.topics_up_to("policy:.") == ["policy_data", "policy:."]
            assert peer.connections == 1


@pytest.mark.asyncio
async def test_with_authentication_off_any_peer_may_subscribe_to_them():
    pubsub = _pubsub_without_auth()
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, token, ["policy_data"]) as peer:
            await _publish(pubsub, "policy_data")
            assert await peer.topics_up_to("policy_data") == ["policy_data"]
