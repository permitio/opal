"""Who may subscribe over ``/ws`` to the topics opal-server uses itself.

The server publishes on some topics for its own workers only: the git webhook
trigger and scope refreshes (``webhook``), the broadcaster keepalive
(``OPAL_BROADCAST_KEEPALIVE_TOPIC``) and the statistics channels. With
authentication on, only a ``datasource`` token without an ``allowed_scopes``
claim may subscribe to them. Any other token's subscribe that names one, a
``datasource`` token's with the claim included, is refused whole: the server logs a WARNING
naming the topics and closes the peer's connection. An opal-client still
publishes its statistics on ``OPAL_STATISTICS_ADD_CLIENT_CHANNEL``; it never
subscribes to it. With authentication off nothing is checked.

A server publish waits for every subscriber to answer, so a subscriber that
never answers would hold it, and with it the request that published it.
"""

import asyncio
import contextlib
from typing import AsyncIterator, List

import pytest
from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.pubsub import _refuse_server_topic_subscribes
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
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

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

# How long a server publish may take before a test calls it held.
PUBLISH_TIMEOUT = 3

SERVER_TOPIC_KEYS = [
    (opal_server_config, "POLICY_REPO_WEBHOOK_TOPIC"),
    (opal_server_config, "BROADCAST_KEEPALIVE_TOPIC"),
    (opal_server_config, "STATISTICS_WAKEUP_CHANNEL"),
    (opal_server_config, "STATISTICS_STATE_SYNC_CHANNEL"),
    (opal_server_config, "STATISTICS_SERVER_KEEPALIVE_CHANNEL"),
    (opal_common_config, "STATISTICS_ADD_CLIENT_CHANNEL"),
    (opal_common_config, "STATISTICS_REMOVE_CLIENT_CHANNEL"),
]
SERVER_TOPICS = [getattr(config, key) for config, key in SERVER_TOPIC_KEYS]
SERVER_TOPIC_IDS = [key for _, key in SERVER_TOPIC_KEYS]

NOT_DATASOURCE_CLAIMS = [
    {"peer_type": "client"},
    {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
    {"peer_type": "listener"},
    {},
    {"client_id": "client-1"},
    {"peer_type": "Datasource"},
    {"peer_type": ["datasource"]},
    {"peer_type": None},
]
# A datasource token held to some scopes: it may use only its own scopes'
# topics, and none of the server's.
SCOPED_DATASOURCE_CLAIMS = [
    {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]},
    {"peer_type": "datasource", "allowed_scopes": []},
    {"peer_type": "datasource", "allowed_scopes": "tenant-a"},
]
SCOPED_DATASOURCE_IDS = ["scoped datasource", "no scopes", "scopes not a list"]
NOT_DATASOURCE_IDS = [
    "client",
    "scoped client",
    "listener",
    "no claims",
    "no peer_type",
    "Datasource",
    "list",
    "None",
]


# --- the check itself -----------------------------------------------------------


@pytest.mark.parametrize("claims", NOT_DATASOURCE_CLAIMS, ids=NOT_DATASOURCE_IDS)
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
def test_a_token_that_is_not_a_datasource_may_not_subscribe_to_a_server_topic(
    topic, claims
):
    for topics in ([topic], topic, ["policy_data", topic]):
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes(topics, claims)


@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
def test_a_datasource_token_may_subscribe_to_a_server_topic(topic):
    _refuse_server_topic_subscribes([topic, "policy_data"], {"peer_type": "datasource"})


@pytest.mark.parametrize("claims", SCOPED_DATASOURCE_CLAIMS, ids=SCOPED_DATASOURCE_IDS)
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
def test_a_datasource_token_with_allowed_scopes_may_not_subscribe_to_a_server_topic(
    topic, claims
):
    for topics in ([topic], topic, ["policy_data", topic]):
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes(topics, claims)


@pytest.mark.parametrize("claims", SCOPED_DATASOURCE_CLAIMS, ids=SCOPED_DATASOURCE_IDS)
def test_a_datasource_token_with_allowed_scopes_is_left_its_other_topics(claims):
    _refuse_server_topic_subscribes(["policy_data", "policy:.", A_DATA], claims)


def test_a_scoped_datasource_tokens_refusal_names_its_claim():
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    claims = {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]}
    with capture_logs() as logs:
        with pytest.raises(Unauthorized) as refused:
            _refuse_server_topic_subscribes([webhook], claims)
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert "'datasource'" in line and "['tenant-a']" in line
    assert "without an 'allowed_scopes' claim" in refused.value.detail["error"]


@pytest.mark.parametrize("claims", NOT_DATASOURCE_CLAIMS, ids=NOT_DATASOURCE_IDS)
@pytest.mark.parametrize(
    "topics",
    [
        [],
        ["policy_data"],
        "policy_data",
        ["policy:."],
        [A_DATA],
        ["webhooks", "Webhook", " webhook", "webhook:data:x"],
        [f"{opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL}x"],
        [1, None, ["webhook"]],
    ],
)
def test_other_topics_are_left_to_the_other_checks(topics, claims):
    _refuse_server_topic_subscribes(topics, claims)


def test_the_server_topics_are_the_configured_ones(monkeypatch):
    for config, key in SERVER_TOPIC_KEYS:
        monkeypatch.setattr(config, key, f"custom-{key}")
    claims = {"peer_type": "client"}
    for _, key in SERVER_TOPIC_KEYS:
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes([f"custom-{key}"], claims)
    _refuse_server_topic_subscribes(SERVER_TOPICS, claims)


def test_a_refusal_is_logged_with_the_server_topics_refused():
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    with capture_logs() as logs:
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes(
                ["policy_data", webhook], {"peer_type": "client"}
            )
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert f"[{webhook!r}]" in line
    assert "'client'" in line
    assert "policy_data" not in line


def test_a_refusal_names_at_most_ten_of_the_topics_refused():
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    with capture_logs() as logs:
        with pytest.raises(Unauthorized) as refused:
            _refuse_server_topic_subscribes([webhook] * 12, {"peer_type": "client"})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "(the first 10 of 12)" in line
    assert "(the first 10 of 12)" in refused.value.detail["error"]


# --- end to end, on the server's /ws route --------------------------------------


async def _refused_subscribe(peer: _Peer, topics: List[str]):
    """Subscribe to ``topics`` and expect the server to close the connection;
    wait until the peer has connected again."""
    connections = peer.connections
    with pytest.raises(RpcChannelClosedException):
        await peer.channel.other.subscribe(topics=topics)
    await _wait_for(lambda: peer.connections == connections + 1)


class _NeverAnswers(RpcMethodsBase):
    """The RPC methods of a peer that never answers the server's ``notify``."""

    async def notify(self, subscription=None, data=None):
        await asyncio.Event().wait()


@contextlib.asynccontextmanager
async def _silent_peer(host: str, token: str) -> AsyncIterator[WebSocketRpcClient]:
    """A peer on ``/ws`` that never answers the server's ``notify``."""
    async with WebSocketRpcClient(
        f"ws://{host}/ws",
        _NeverAnswers(),
        retry_config=False,
        additional_headers=[get_authorization_header(token)],
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client"},
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
        {"client_id": "client-1"},
    ],
    ids=["client", "scoped client", "no peer_type"],
)
async def test_a_token_that_is_not_a_datasource_may_not_subscribe_over_ws(
    topic, claims
):
    """A listener token cannot connect to /ws at all
    (ws_listener_token_test.py)."""
    pubsub = _pubsub()
    # A token with allowed_scopes may subscribe only to its scopes' topics.
    usable = A_DATA if "allowed_scopes" in claims else "policy_data"
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(**claims)) as peer:
            await _refused_subscribe(peer, [topic])
            assert topic not in _subscribed(pubsub)
            assert await peer.subscribe(usable) is True
            await _publish(pubsub, topic, usable)
            assert await peer.topics_up_to(usable) == [usable]


@pytest.mark.asyncio
async def test_a_subscribe_naming_one_server_topic_is_refused_whole():
    pubsub = _pubsub()
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    with capture_logs() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(host, _token(peer_type="client")) as peer:
                await _refused_subscribe(peer, ["policy_data", webhook])
                assert not {"policy_data", webhook} & _subscribed(pubsub)
    (line,) = [line for line in logs.text if "Refused a pub/sub subscribe" in line]
    assert "WARNING" in line
    assert f"[{webhook!r}]" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
async def test_a_peer_that_never_answers_may_not_hold_a_server_publish(topic):
    """The hold this check closes: a client token's peer subscribes to a
    server topic and never answers; the server's next publish on it would
    wait for that answer for good."""
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _silent_peer(host, _token(peer_type="client")) as peer:
            with contextlib.suppress(RpcChannelClosedException):
                await peer.other.subscribe(topics=[topic])
            await asyncio.wait_for(_publish(pubsub, topic), PUBLISH_TIMEOUT)


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
async def test_a_scoped_datasource_token_may_not_subscribe_over_ws(topic):
    pubsub = _pubsub()
    token = _token(peer_type="datasource", allowed_scopes=["tenant-a"])
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, token) as peer:
            await _refused_subscribe(peer, [topic])
            assert topic not in _subscribed(pubsub)
            assert await peer.subscribe(A_DATA) is True
            await _publish(pubsub, topic, A_DATA)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
async def test_a_datasource_token_may_subscribe_to_a_server_topic_over_ws(topic):
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="datasource")) as peer:
            assert await peer.subscribe(topic) is True
            await _publish(pubsub, topic)
            assert await peer.topics_up_to(topic) == [topic]
            assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token", [_token(peer_type="client"), "not-a-token"], ids=["client", "garbage"]
)
async def test_with_authentication_off_any_peer_may_subscribe_to_a_server_topic(
    token,
):
    pubsub = _pubsub_without_auth()
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, token) as peer:
            assert await peer.subscribe(webhook) is True
            await _publish(pubsub, webhook)
            assert await peer.topics_up_to(webhook) == [webhook]


@pytest.mark.asyncio
async def test_a_client_token_still_publishes_its_statistics():
    pubsub = _pubsub()
    stats = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="datasource"), [stats]) as listener:
            async with _peer(host, _token(peer_type="client")) as publisher:
                accepted = await publisher.client.publish([stats], {"client_id": "c"})
                assert accepted.result is True
            assert await listener.topics_up_to(stats) == [stats]
