"""A ``/ws`` unsubscribe is held to the same topic limits as a subscribe.

An unsubscribe names topics to drop. The library logged a WARNING for each
topic the server held for nobody and removed it from the list it was
walking, so one call naming hundreds of thousands of topics held the
worker's event loop for seconds to minutes. Now an unsubscribe is
de-duplicated and held to ``OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE``
(topics per call) and ``OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH`` (characters per
topic), refused past either like a subscribe (one WARNING, the connection
closed); topics the peer does not hold are skipped with one DEBUG line for
the call, not one log line each.
"""

import asyncio
import logging
import time

import pytest
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.tests.pubsub_topic_limits_test import _peer_topics
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _peer,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:The `copy` method is deprecated:DeprecationWarning"
)


@pytest.fixture
def limits(monkeypatch):
    monkeypatch.setattr(
        opal_server_config, "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE", 50
    )
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_TOPIC_LENGTH", 40)


async def _refused(peer, topics) -> None:
    connections = peer.connections
    with pytest.raises(RpcChannelClosedException):
        await asyncio.wait_for(peer.channel.other.unsubscribe(topics=topics), 5)
    await _wait_for(lambda: peer.connections == connections + 1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("limits")
@pytest.mark.parametrize(
    "topics,setting",
    [
        ([f"t{n}" for n in range(51)], "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE"),
        (["policy_data/" + "x" * 40], "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH"),
    ],
    ids=["too many topics", "too long a topic"],
)
async def test_an_unsubscribe_past_a_limit_is_refused_with_one_warning(topics, setting):
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(host, _token(peer_type="client"), ["kept"]) as peer:
                await _wait_for(lambda: _peer_topics(pubsub) == ["kept"])
                await _refused(peer, topics)
    refused = [r for r in logs.emitted if r["level"].name == "WARNING"]
    assert len(starting_with(refused, "Refused a pub/sub")) == 1
    assert setting in starting_with(refused, "Refused a pub/sub")[0]["message"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("limits")
async def test_duplicates_count_once():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), ["a", "b"]) as peer:
            await _wait_for(lambda: _peer_topics(pubsub) == ["a", "b"])
            answer = await peer.channel.other.unsubscribe(topics=["a"] * 200)
            assert answer.result is True
            await _wait_for(lambda: _peer_topics(pubsub) == ["b"])
            assert peer.connections == 1


@pytest.mark.asyncio
async def test_topics_nobody_holds_are_skipped_quickly_with_one_line(
    monkeypatch, caplog
):
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE", 0)
    pubsub = _pubsub()
    topics = [f"never/{n}" for n in range(200_000)]
    caplog.set_level(logging.DEBUG, logger="fastapi_ws_rpc")
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(host, _token(peer_type="client"), ["kept"]) as peer:
                await _wait_for(lambda: _peer_topics(pubsub) == ["kept"])
                started = time.monotonic()
                answer = await peer.channel.other.unsubscribe(topics=topics)
                took = time.monotonic() - started
                assert answer.result is True
                assert _peer_topics(pubsub) == ["kept"]
    assert took < 3.0
    (line,) = starting_with(logs.emitted, "A pub/sub peer unsubscribed from")
    assert "200000 topics" in line["message"]
    assert not [
        r
        for r in logs.emitted
        if r["level"].no >= 30 and "subscri" in r["message"].lower()
    ]
    # The library logged a WARNING for each such topic.
    assert not [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and "never/" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_an_unsubscribe_drops_only_the_peers_own_topics():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), ["shared", "mine"]) as one:
            async with _peer(host, _token(peer_type="client"), ["shared"]):
                await _wait_for(
                    lambda: len(pubsub.notifier._topics.get("shared", {})) == 2
                )
                answer = await one.channel.other.unsubscribe(topics=["shared", "mine"])
                assert answer.result is True
                await _wait_for(lambda: _peer_topics(pubsub) == ["shared"])
                assert len(pubsub.notifier._topics["shared"]) == 1
