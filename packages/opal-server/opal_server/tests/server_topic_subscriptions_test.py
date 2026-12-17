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
"""

from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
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
    _refusal_text,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)

if TYPE_CHECKING:
    from opal_common.authentication.types import JWTClaims

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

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
    topic: str, claims: JWTClaims
) -> None:
    for topics in ([topic], topic, ["policy_data", topic]):
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes(topics, claims)


@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
def test_a_datasource_token_may_subscribe_to_a_server_topic(topic: str) -> None:
    _refuse_server_topic_subscribes([topic, "policy_data"], {"peer_type": "datasource"})


@pytest.mark.parametrize("claims", SCOPED_DATASOURCE_CLAIMS, ids=SCOPED_DATASOURCE_IDS)
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
def test_a_datasource_token_with_allowed_scopes_may_not_subscribe_to_a_server_topic(
    topic: str, claims: JWTClaims
) -> None:
    for topics in ([topic], topic, ["policy_data", topic]):
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes(topics, claims)


@pytest.mark.parametrize("claims", SCOPED_DATASOURCE_CLAIMS, ids=SCOPED_DATASOURCE_IDS)
def test_a_datasource_token_with_allowed_scopes_is_left_its_other_topics(
    claims: JWTClaims,
) -> None:
    _refuse_server_topic_subscribes(["policy_data", "policy:.", A_DATA], claims)


def test_a_scoped_datasource_tokens_refusal_names_its_claim() -> None:
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    claims = {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]}
    with capture_logs() as logs, pytest.raises(Unauthorized) as refused:
        _refuse_server_topic_subscribes([webhook], claims)
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert "'datasource'" in line
    assert "['tenant-a']" in line
    assert "without an 'allowed_scopes' claim" in _refusal_text(refused)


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
def test_other_topics_are_left_to_the_other_checks(topics: object, claims: JWTClaims) -> None:
    _refuse_server_topic_subscribes(topics, claims)


def test_the_server_topics_are_the_configured_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    for config, key in SERVER_TOPIC_KEYS:
        monkeypatch.setattr(config, key, f"custom-{key}")
    claims = {"peer_type": "client"}
    for _, key in SERVER_TOPIC_KEYS:
        with pytest.raises(Unauthorized):
            _refuse_server_topic_subscribes([f"custom-{key}"], claims)
    _refuse_server_topic_subscribes(SERVER_TOPICS, claims)


def test_a_refusal_is_logged_with_the_server_topics_refused() -> None:
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    with capture_logs() as logs, pytest.raises(Unauthorized):
        _refuse_server_topic_subscribes(["policy_data", webhook], {"peer_type": "client"})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert f"[{webhook!r}]" in line
    assert "'client'" in line
    assert "policy_data" not in line


def test_a_refusal_names_at_most_ten_of_the_topics_refused() -> None:
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    with capture_logs() as logs, pytest.raises(Unauthorized) as refused:
        _refuse_server_topic_subscribes([webhook] * 12, {"peer_type": "client"})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "(the first 10 of 12)" in line
    assert "(the first 10 of 12)" in _refusal_text(refused)


# --- end to end, on the server's /ws route --------------------------------------


async def _refused_subscribe(peer: _Peer, topics: list[str]) -> None:
    """Subscribe to ``topics`` and expect the server to close the connection.

    Then wait until the peer has connected again.
    """
    connections = peer.connections
    assert peer.channel is not None
    with pytest.raises(RpcChannelClosedException):
        await peer.channel.other.subscribe(topics=topics)
    await _wait_for(lambda: peer.connections == connections + 1)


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
    topic: str, claims: JWTClaims
) -> None:
    """A listener token cannot connect to /ws at all (ws_listener_token_test.py)."""
    pubsub = _pubsub()
    # A token with allowed_scopes may subscribe only to its scopes' topics.
    usable = A_DATA if "allowed_scopes" in claims else "policy_data"
    async with _serving(_app(pubsub)) as host, _peer(host, _token(**claims)) as peer:
        await _refused_subscribe(peer, [topic])
        assert topic not in _subscribed(pubsub)
        assert await peer.subscribe(usable) is True
        await _publish(pubsub, topic, usable)
        assert await peer.topics_up_to(usable) == [usable]


@pytest.mark.asyncio
async def test_a_subscribe_naming_one_server_topic_is_refused_whole() -> None:
    pubsub = _pubsub()
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    with capture_logs() as logs:
        async with (
            _serving(_app(pubsub)) as host,
            _peer(host, _token(peer_type="client")) as peer,
        ):
            await _refused_subscribe(peer, ["policy_data", webhook])
            assert not {"policy_data", webhook} & _subscribed(pubsub)
    (line,) = [line for line in logs.text if "Refused a pub/sub subscribe" in line]
    assert "WARNING" in line
    assert f"[{webhook!r}]" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
async def test_a_scoped_datasource_token_may_not_subscribe_over_ws(topic: str) -> None:
    pubsub = _pubsub()
    token = _token(peer_type="datasource", allowed_scopes=["tenant-a"])
    async with _serving(_app(pubsub)) as host, _peer(host, token) as peer:
        await _refused_subscribe(peer, [topic])
        assert topic not in _subscribed(pubsub)
        assert await peer.subscribe(A_DATA) is True
        await _publish(pubsub, topic, A_DATA)
        assert await peer.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", SERVER_TOPICS, ids=SERVER_TOPIC_IDS)
async def test_a_datasource_token_may_subscribe_to_a_server_topic_over_ws(topic: str) -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="datasource")) as peer,
    ):
        assert await peer.subscribe(topic) is True
        await _publish(pubsub, topic)
        assert await peer.topics_up_to(topic) == [topic]
        assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token", [_token(peer_type="client"), "not-a-token"], ids=["client", "garbage"]
)
async def test_with_authentication_off_any_peer_may_subscribe_to_a_server_topic(
    token: str,
) -> None:
    pubsub = _pubsub_without_auth()
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    async with _serving(_app(pubsub)) as host, _peer(host, token) as peer:
        assert await peer.subscribe(webhook) is True
        await _publish(pubsub, webhook)
        assert await peer.topics_up_to(webhook) == [webhook]
