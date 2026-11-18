"""``OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH``: how long one ``/ws`` topic may be.

A subscriber gets each message with its subscription's topic in it, and the
server keeps every topic a peer subscribes to, so a topic's length counts
against the message room the publish limit leaves (983040 bytes of data in a
1 MiB message) and against the server's memory. A subscribe or publish that
names a topic longer than the setting (1024 characters by default) is
refused like any refused topic: a WARNING naming the topic cut short and its
length, and the peer's connection closed. It applies with authentication on
or off and to every token; 0 sets no limit. The longest topic a PDP-shaped
client subscribes to, a sharded scope's data topic, is about 100 characters.
"""

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.tests.pubsub_topic_limits_test import _peer_topics
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _peer,
    _pubsub,
    _pubsub_without_auth,
    _serving,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

LIMIT = 50
_REFUSED = "Refused a pub/sub call"
# The longest topic a PDP-shaped client subscribes to: a sharded scope's data topic.
PDP_SHARD_TOPIC = (
    "0123456789abcdef0123456789abcdef:data:policy_data/"
    "0123456789abcdef0123456789abcdef?shard_id=12"
)


@pytest.fixture
def limit(monkeypatch):
    def set_limit(value: int) -> None:
        monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_TOPIC_LENGTH", value)

    set_limit(LIMIT)
    return set_limit


def _topic(length: int) -> str:
    return "policy_data/" + "x" * (length - len("policy_data/"))


async def _refused(peer, call: str, topic: str) -> None:
    connections = peer.connections
    with pytest.raises(RpcChannelClosedException):
        if call == "subscribe":
            await peer.channel.other.subscribe(topics=[topic])
        else:
            await peer.channel.other.publish(topics=[topic], data={"x": 1}, sync=True)
    await _wait_for(lambda: peer.connections == connections + 1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
@pytest.mark.parametrize("auth", [True, False], ids=["auth on", "auth off"])
async def test_a_topic_of_the_limit_is_taken(auth):
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="datasource"), [_topic(LIMIT)]) as peer:
            await _wait_for(lambda: _peer_topics(pubsub) == [_topic(LIMIT)])
            answer = await peer.channel.other.publish(
                topics=[_topic(LIMIT)], data={"x": 1}, sync=True
            )
            assert answer.result is True
            assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
@pytest.mark.parametrize("call", ["subscribe", "publish"])
@pytest.mark.parametrize(
    "auth,peer_type",
    [(True, "datasource"), (True, "client"), (False, "client")],
    ids=["datasource", "client", "auth off"],
)
async def test_a_longer_topic_is_refused(call, auth, peer_type):
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    long_topic = _topic(LIMIT + 1)
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(host, _token(peer_type=peer_type)) as peer:
                await _wait_for(lambda: peer.channel is not None)
                await _refused(peer, call, long_topic)
        assert long_topic not in _peer_topics(pubsub)
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert line["level"].name == "WARNING"
    assert f"{LIMIT + 1} characters" in line["message"]
    assert "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH" in line["message"]


@pytest.mark.asyncio
async def test_a_very_long_topic_is_named_cut_short(limit):
    pubsub = _pubsub()
    long_topic = "policy_data/" + "y" * 300_000
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(host, _token(peer_type="client")) as peer:
                await _wait_for(lambda: peer.channel is not None)
                await _refused(peer, "subscribe", long_topic)
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert len(line["message"]) < 2000
    assert "(300012 chars)" in line["message"]


@pytest.mark.asyncio
async def test_zero_sets_no_limit(limit):
    limit(0)
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), [_topic(5000)]):
            await _wait_for(lambda: _peer_topics(pubsub) == [_topic(5000)])


def test_the_default_is_1024_characters_and_takes_a_sharded_data_topic(monkeypatch):
    monkeypatch.delenv("OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH", raising=False)
    default = OpalServerConfig(prefix="OPAL_").PUBSUB_CLIENT_MAX_TOPIC_LENGTH
    assert default == 1024
    assert len(PDP_SHARD_TOPIC) < default
