"""A publish within ``OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES`` reaches a client
that keeps opal-client's default 1 MiB websocket limit.

The limit counts the publish's data as compact JSON, but a subscriber gets a
whole RPC ``notify`` message: the data plus the method, the subscription (its
ids and topic) and a call id. The default, 1 MiB less 64 KiB (983040 bytes),
leaves room for that, so the biggest publish the limit lets through still
fits in one message a default client takes. Without the room it would not:
data just under 1 MiB makes a default client drop its connection.

The subscriber here is ``PubSubClient``, opal-client's transport, with its
default message size limit (1 MiB).
"""

import json

import pytest
from opal_server.config import OpalServerConfig
from opal_server.tests.scoped_topic_subscriptions_test import (
    _publish,
    _pubsub,
    _token,
    _wait_for,
)
from opal_server.tests.ws_publish_size_test import (
    STATS,
    _accepted,
    _connected_peers,
    _refused,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)

DEFAULT_LIMIT = 1024 * 1024 - 64 * 1024
ONE_MIB = 1024 * 1024
# A scope topic of a realistic length: what the PDP's data topic looks like.
LONG_TOPIC = "0123456789abcdef0123456789abcdef:data:policy_data/" + "f" * 32


def _data_of(size: int) -> dict:
    """Data that takes exactly ``size`` bytes as compact JSON."""
    data = {"pad": ""}
    data["pad"] = "x" * (size - len(json.dumps(data, separators=(",", ":"))))
    assert len(json.dumps(data, separators=(",", ":")).encode()) == size
    return data


def test_the_default_leaves_64_kib_under_1_mib(monkeypatch):
    monkeypatch.delenv("OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES", raising=False)
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.PUBSUB_CLIENT_MAX_PUBLISH_BYTES == DEFAULT_LIMIT == 983040


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", [STATS, LONG_TOPIC], ids=["statistics", "long"])
async def test_the_biggest_publish_the_default_allows_reaches_a_default_client(topic):
    pubsub = _pubsub()
    assert pubsub.client_max_publish_bytes == DEFAULT_LIMIT
    claims = {"peer_type": "client"}
    if topic == LONG_TOPIC:
        claims["allowed_scopes"] = [topic.split(":")[0]]
    async with _connected_peers(pubsub, _token(**claims), [topic]) as (
        listener,
        publisher,
    ):
        await _accepted(listener, publisher, topic, _data_of(DEFAULT_LIMIT))
        assert listener.connections == 1
        await _refused(publisher, topic, _data_of(DEFAULT_LIMIT + 1))


@pytest.mark.asyncio
async def test_data_just_under_1_mib_does_not_fit_a_default_client():
    """Why the default leaves room: the message around the data is what
    takes it over the client's limit, and the client drops its connection."""
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(peer_type="client"), [STATS]) as (
        listener,
        _,
    ):
        await pubsub.endpoint.publish([STATS], _data_of(ONE_MIB - 100))
        await _wait_for(lambda: listener.connections == 2)
        await _publish(pubsub, "sentinel")
        assert await listener.topics_up_to("sentinel") == ["sentinel"]
