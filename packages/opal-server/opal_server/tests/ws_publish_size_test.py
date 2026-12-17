"""How much data a peer may publish over ``/ws``.

With authentication on, a peer whose token is not a ``datasource`` token
without an ``allowed_scopes`` claim may publish data of at most
``OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES`` bytes, counted as compact JSON in
UTF-8. A bigger publish is refused like a publish on a topic the token may not
use: the server logs a WARNING naming the topics and the size, never the data,
and closes the peer's connection. Datasource tokens without the claim, and
servers with authentication off, are not limited, and 0 sets no limit.

The limit counts the publish's data as compact JSON, but a subscriber gets a
whole RPC ``notify`` message: the data plus the method, the subscription (its
ids and topic) and a call id. The default, 1 MiB less 64 KiB (983040 bytes),
leaves room for that, so the biggest publish the limit lets through still
fits in one message a client with opal-client's default 1 MiB websocket limit
takes. Without the room it would not: data just under 1 MiB makes a default
client drop its connection.

The tests run the server's real ``/ws`` route on an in-process uvicorn and
connect to it with ``PubSubClient``, opal-client's transport.
"""

import contextlib
import json
from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    _app,
    _Peer,
    _peer,
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _response,
    _serving,
    _token,
    _wait_for,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from opal_common.authentication.types import JWTClaims
    from opal_server.pubsub import PubSub

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
LIMIT = 100
DATA_MARK = "data-that-is-never-logged"
DEFAULT_LIMIT = 1024 * 1024 - 64 * 1024
ONE_MIB = 1024 * 1024
# A scope topic of a realistic length: what the PDP's data topic looks like.
LONG_TOPIC = "0123456789abcdef0123456789abcdef:data:policy_data/" + "f" * 32


def _over_the_limit() -> dict[str, str]:
    return {"mark": DATA_MARK, "pad": "x" * LIMIT}


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Set the limit for the servers a test builds; LIMIT bytes at first."""

    def set_limit(max_bytes: int) -> None:
        monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_PUBLISH_BYTES", max_bytes)

    set_limit(LIMIT)
    return set_limit


@contextlib.asynccontextmanager
async def _connected_peers(
    pubsub: PubSub, publisher_token: str, topics: list[str]
) -> AsyncGenerator[tuple[_Peer, _Peer]]:
    """A listening peer and a publishing peer, both on ``pubsub``'s ``/ws``.

    A listener with a datasource token, subscribed to ``topics`` and to
    ``sentinel``, and a publishing peer with ``publisher_token``, both on
    ``pubsub``'s ``/ws``.
    """
    async with _serving(_app(pubsub)) as host:
        listener_token = _token(peer_type="datasource")
        async with (
            _peer(host, listener_token, [*topics, "sentinel"]) as listener,
            _peer(host, publisher_token) as publisher,
        ):
            yield listener, publisher


async def _accepted(listener: _Peer, publisher: _Peer, topic: str, data: object) -> None:
    """Publish ``data`` on ``topic`` and expect the listener to get it."""
    accepted = _response(await publisher.client.publish([topic], data))
    assert accepted.result is True
    assert await listener.topics_up_to(topic) == [topic]
    assert publisher.connections == 1


async def _refused(publisher: _Peer, topic: str, data: object) -> None:
    """Publish ``data`` on ``topic`` and expect the server to close the connection.

    The connection is closed without delivering it; then wait until the peer
    has connected again.
    """
    connections = publisher.connections
    assert publisher.channel is not None
    with pytest.raises(RpcChannelClosedException):
        await publisher.channel.other.publish(topics=[topic], data=data, sync=True)
    await _wait_for(lambda: publisher.connections == connections + 1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
@pytest.mark.parametrize(
    ("claims", "topic"),
    [
        ({"peer_type": "client"}, STATS),
        ({}, STATS),
        ({"peer_type": "client", "allowed_scopes": ["tenant-a"]}, A_DATA),
    ],
    ids=["client", "no peer_type", "scoped client"],
)
async def test_a_token_that_is_not_a_datasource_may_not_publish_more_than_the_limit(
    claims: JWTClaims, topic: str
) -> None:
    """A listener token cannot connect to /ws at all (ws_listener_token_test.py)."""
    pubsub = _pubsub()
    with capture_logs() as logs:
        async with _connected_peers(pubsub, _token(**claims), [topic]) as (
            listener,
            publisher,
        ):
            await _refused(publisher, topic, _over_the_limit())
            await _publish(pubsub, "sentinel")
            assert await listener.topics_up_to("sentinel") == ["sentinel"]
    (line,) = [line for line in logs.text if "Refused a pub/sub publish" in line]
    assert "WARNING" in line
    assert f"'{topic}'" in line
    assert f"at most {LIMIT} bytes" in line
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
@pytest.mark.parametrize(
    ("data", "accepted"),
    [
        # As JSON, a string of n characters is n + 2 bytes (its quotes).
        pytest.param("x" * (LIMIT - 2), True, id="ascii at the limit"),
        pytest.param("x" * (LIMIT - 1), False, id="ascii one byte over"),
        # "é" is 2 bytes in UTF-8.
        pytest.param("é" * ((LIMIT - 2) // 2), True, id="utf-8 at the limit"),
        pytest.param("é" * ((LIMIT - 2) // 2) + "x", False, id="utf-8 one byte over"),
        pytest.param({"a": [1, 2]}, True, id="small object"),
        pytest.param(None, True, id="no data"),
    ],
)
async def test_the_limit_counts_the_data_as_json_in_utf8(*, data: object, accepted: bool) -> None:
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(peer_type="client"), [STATS]) as (
        listener,
        publisher,
    ):
        if accepted:
            await _accepted(listener, publisher, STATS, data)
        else:
            await _refused(publisher, STATS, data)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
@pytest.mark.parametrize(
    ("allowed_scopes", "topic"),
    [(["tenant-a"], A_DATA), (["tenant-a"], STATS), ([], STATS)],
    ids=["own scope's topic", "statistics", "no scopes"],
)
async def test_a_datasource_token_with_allowed_scopes_is_held_to_the_limit(
    allowed_scopes: list[str], topic: str
) -> None:
    """Its publishes are limited as any token's but an unscoped datasource token's are.

    One within the limit goes out, a bigger one is refused.
    """
    pubsub = _pubsub()
    token = _token(peer_type="datasource", allowed_scopes=allowed_scopes)
    with capture_logs() as logs:
        async with _connected_peers(pubsub, token, [topic]) as (listener, publisher):
            await _accepted(listener, publisher, topic, {"small": 1})
            await _refused(publisher, topic, _over_the_limit())
            await _publish(pubsub, "sentinel")
            assert await listener.topics_up_to("sentinel") == ["sentinel"]
    (line,) = [line for line in logs.text if "Refused a pub/sub publish" in line]
    assert "WARNING" in line
    assert f"at most {LIMIT} bytes" in line
    assert f"allowed_scopes {allowed_scopes!r}" in line
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_a_datasource_token_may_publish_more_than_the_limit() -> None:
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(peer_type="datasource"), [A_DATA]) as (
        listener,
        publisher,
    ):
        await _accepted(listener, publisher, A_DATA, _over_the_limit())


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_with_authentication_off_a_publish_is_not_limited() -> None:
    pubsub = _pubsub_without_auth()
    async with _connected_peers(pubsub, _token(peer_type="client"), [A_DATA]) as (
        listener,
        publisher,
    ):
        await _accepted(listener, publisher, A_DATA, _over_the_limit())


@pytest.mark.asyncio
async def test_a_limit_of_0_sets_no_limit(limit: Callable[[int], None]) -> None:
    limit(0)
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(peer_type="client"), [STATS]) as (
        listener,
        publisher,
    ):
        await _accepted(listener, publisher, STATS, {"pad": "x" * 100_000})


def test_the_limit_is_1_mib_less_64_kib_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES", raising=False)
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.PUBSUB_CLIENT_MAX_PUBLISH_BYTES == 1024 * 1024 - 64 * 1024


def test_the_limit_is_read_from_its_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES", "4096")
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.PUBSUB_CLIENT_MAX_PUBLISH_BYTES == 4096


def _data_of(size: int) -> dict[str, str]:
    """Data that takes exactly ``size`` bytes as compact JSON."""
    data = {"pad": ""}
    data["pad"] = "x" * (size - len(json.dumps(data, separators=(",", ":"))))
    assert len(json.dumps(data, separators=(",", ":")).encode()) == size
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", [STATS, LONG_TOPIC], ids=["statistics", "long"])
async def test_the_biggest_publish_the_default_allows_reaches_a_default_client(
    topic: str,
) -> None:
    pubsub = _pubsub()
    assert pubsub.client_max_publish_bytes == DEFAULT_LIMIT
    claims: JWTClaims = {"peer_type": "client"}
    if topic == LONG_TOPIC:
        claims["allowed_scopes"] = [topic.split(":", maxsplit=1)[0]]
    async with _connected_peers(pubsub, _token(**claims), [topic]) as (
        listener,
        publisher,
    ):
        await _accepted(listener, publisher, topic, _data_of(DEFAULT_LIMIT))
        assert listener.connections == 1
        await _refused(publisher, topic, _data_of(DEFAULT_LIMIT + 1))


@pytest.mark.asyncio
async def test_data_just_under_1_mib_does_not_fit_a_default_client() -> None:
    """Why the default leaves room: the message around the data takes it over the limit.

    The message around the data is what takes it over the client's limit,
    and the client drops its connection.
    """
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(peer_type="client"), [STATS]) as (
        listener,
        _,
    ):
        await pubsub.endpoint.publish([STATS], _data_of(ONE_MIB - 100))
        await _wait_for(lambda: listener.connections == 2)
        await _publish(pubsub, "sentinel")
        assert await listener.topics_up_to("sentinel") == ["sentinel"]
