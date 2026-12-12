"""A ``/ws`` peer's topics take no memory once it is gone, and are limited.

The notifier keeps a key for every topic anyone subscribed to. A topic's key
goes when its last subscriber unsubscribes or disconnects, so topics a peer
subscribed to do not stay behind it. One subscribe call may name at most
``OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE`` topics, and one peer may hold
at most ``OPAL_PUBSUB_CLIENT_MAX_TOPICS``; a subscribe past either is refused
and the peer's connection closed, with authentication on or off. A peer holds
a topic once however often it subscribes to it, so a publish reaches it once.
"""

import asyncio
import time
from typing import Any, List

import pytest
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS, Subscription
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub, _PeerNotifier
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

_REFUSED = "Refused a pub/sub subscribe"


def _peer_topics(pubsub: PubSub) -> List[str]:
    """The topics the notifier holds a key for, apart from the server's own."""
    return sorted(topic for topic in pubsub.notifier._topics if topic != ALL_TOPICS)


async def _nothing(subscription: Subscription, data: Any) -> None:
    return None


class _Channel:
    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context = {"claims": {}}

    def isClosed(self) -> bool:
        return False


# --- the notifier keeps no key for a topic nobody holds ---------------------------


@pytest.mark.asyncio
async def test_an_unsubscribe_drops_the_topics_nobody_else_holds():
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)
    await notifier.subscribe("peer-1", ["a", "b"], _nothing, _Channel("c1"))
    await notifier.subscribe("peer-2", ["b"], _nothing, _Channel("c2"))

    await notifier.unsubscribe("peer-1", ["a", "b"])

    assert sorted(notifier._topics) == ["b"]
    assert list(notifier._topics["b"]) == ["peer-2"]


@pytest.mark.asyncio
async def test_an_unsubscribe_from_every_topic_touches_only_the_subscribers_own():
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)
    await notifier.subscribe("peer-1", ["a", "b"], _nothing, _Channel("c1"))
    await notifier.subscribe("peer-2", ["b", "c"], _nothing, _Channel("c2"))

    await notifier.unsubscribe("peer-1")

    assert {
        topic: list(subscribers) for topic, subscribers in notifier._topics.items()
    } == {
        "b": ["peer-2"],
        "c": ["peer-2"],
    }


@pytest.mark.asyncio
async def test_an_unsubscribe_from_a_topic_never_subscribed_is_harmless():
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)
    await notifier.subscribe("peer-1", ["a"], _nothing, _Channel("c1"))

    await notifier.unsubscribe("peer-1", ["never", "a"])
    await notifier.unsubscribe("nobody")

    assert notifier._topics == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("statistics", [False, True], ids=["plain", "statistics on"])
async def test_a_peer_that_disconnects_leaves_no_topic_behind(monkeypatch, statistics):
    """The server forgets a peer's subscriptions by its connection, with
    statistics on or off."""
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", statistics)
    pubsub = _pubsub()
    topics = [f"policy_data/{number}" for number in range(50)]
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), topics):
            await _wait_for(lambda: _peer_topics(pubsub) == sorted(topics))
        await _wait_for(lambda: _peer_topics(pubsub) == [])
    assert pubsub.notifier._subscriber_topics == {}
    assert pubsub.notifier._channel_topics == {}


@pytest.mark.asyncio
async def test_a_topic_another_peer_holds_stays_after_one_peer_leaves():
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), ["shared", "mine"]):
            async with _peer(host, _token(peer_type="client"), ["shared"]):
                await _wait_for(lambda: _peer_topics(pubsub) == ["mine", "shared"])
            await _wait_for(lambda: len(pubsub.notifier._topics["shared"]) == 1)
            assert _peer_topics(pubsub) == ["mine", "shared"]


# --- the limits ---------------------------------------------------------------


@pytest.fixture
def limits(monkeypatch):
    def set_limits(per_subscribe: int, per_peer: int) -> None:
        monkeypatch.setattr(
            opal_server_config, "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE", per_subscribe
        )
        monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_TOPICS", per_peer)

    return set_limits


def _numbered(prefix: str, count: int) -> List[str]:
    return [f"{prefix}{number}" for number in range(count)]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["auth on", "auth off"])
async def test_a_subscribe_of_up_to_the_limit_is_taken(limits, auth):
    limits(per_subscribe=5, per_peer=8)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), _numbered("t", 5)) as peer:
            assert await peer.subscribe("u0") is True
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 6)
            assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["auth on", "auth off"])
async def test_a_subscribe_of_more_topics_than_one_call_may_name_is_refused(
    limits, auth
):
    limits(per_subscribe=5, per_peer=100)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(host, _token(peer_type="client")) as peer:
                await _wait_for(lambda: peer.channel is not None)
                with pytest.raises(RpcChannelClosedException):
                    await asyncio.wait_for(
                        peer.channel.other.subscribe(topics=_numbered("t", 6)), 5
                    )
                await _wait_for(lambda: peer.connections >= 2)
        assert _peer_topics(pubsub) == []
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert line["level"].name == "WARNING"
    assert "6 topics" in line["message"]
    assert "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE" in line["message"]


@pytest.mark.asyncio
async def test_a_peer_may_not_hold_more_topics_than_its_limit(limits):
    limits(per_subscribe=5, per_peer=8)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(
                host, _token(peer_type="client"), _numbered("t", 5)
            ) as peer:
                await _wait_for(lambda: len(_peer_topics(pubsub)) == 5)
                # Topics it holds already do not count twice.
                answer = await peer.channel.other.subscribe(topics=["t0", "t1"])
                assert answer.result is True
                answer = await peer.channel.other.subscribe(topics=_numbered("u", 3))
                assert answer.result is True
                await _wait_for(lambda: len(_peer_topics(pubsub)) == 8)
                with pytest.raises(RpcChannelClosedException):
                    await asyncio.wait_for(
                        peer.channel.other.subscribe(topics=["v0"]), 5
                    )
                await _wait_for(lambda: peer.connections >= 2)
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert line["level"].name == "WARNING"
    assert "9 topics" in line["message"]
    assert "(OPAL_PUBSUB_CLIENT_MAX_TOPICS)" in line["message"]


@pytest.mark.asyncio
async def test_topics_a_peer_unsubscribes_make_room_under_its_limit(limits):
    limits(per_subscribe=5, per_peer=8)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            async with _peer(
                host, _token(peer_type="client"), _numbered("t", 5)
            ) as peer:
                await _wait_for(lambda: len(_peer_topics(pubsub)) == 5)
                answer = await peer.channel.other.subscribe(topics=_numbered("u", 3))
                assert answer.result is True
                answer = await peer.channel.other.unsubscribe(topics=["t0", "t1", "t2"])
                assert answer.result is True
                await _wait_for(lambda: len(_peer_topics(pubsub)) == 5)
                # Each topic counts once, however often a call names it.
                answer = await peer.channel.other.subscribe(
                    topics=["v0", "v1", "v1", "t3"]
                )
                assert answer.result is True
                answer = await peer.channel.other.subscribe(topics=["t0"])
                assert answer.result is True
                await _wait_for(lambda: len(_peer_topics(pubsub)) == 8)
                with pytest.raises(RpcChannelClosedException):
                    await asyncio.wait_for(
                        peer.channel.other.subscribe(topics=["w0"]), 5
                    )
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert "9 topics" in line["message"]


class _FakePeerChannel:
    """What the server's RPC methods read of a ``/ws`` peer's channel; it
    records the topic of each message the server sends the peer."""

    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context = {"claims": {}}
        self.other = self
        self.notified: List[str] = []

    async def notify(self, subscription: Subscription, data: Any) -> None:
        self.notified.append(subscription.topic)

    def isClosed(self) -> bool:
        return False


def _methods_for(pubsub: PubSub, channel_id: str):
    """The server's RPC methods as a ``/ws`` peer on a fake channel calls
    them."""
    methods = pubsub.endpoint.methods._copy_()
    methods._set_channel_(_FakePeerChannel(channel_id))
    return methods


def _subscriptions(pubsub: PubSub, subscriber_id: str, topic: str) -> int:
    """How many subscriptions the notifier keeps for ``subscriber_id`` on
    ``topic``."""
    return len(pubsub.notifier._topics.get(topic, {}).get(subscriber_id, []))


async def _delivered(pubsub: PubSub, methods, topic: str) -> List[str]:
    """Publish once on ``topic``; the topics the peer was sent, once every
    message is acknowledged."""
    await pubsub.endpoint.publish([topic], {"topic": topic})
    await _wait_for(lambda: pubsub.notifier.pending(methods.channel) == 0)
    return methods.channel.notified


async def _seconds_per_subscribe(methods, prefix: str, calls: int) -> float:
    """The fastest of three runs' time per one-topic subscribe."""
    best = float("inf")
    for run in range(3):
        started = time.perf_counter()
        for number in range(calls):
            assert await methods.subscribe([f"{prefix}{run}-{number}"]) is True
        best = min(best, (time.perf_counter() - started) / calls)
    return best


@pytest.mark.asyncio
async def test_a_subscribe_costs_no_more_however_many_topics_the_peer_holds(limits):
    """The limit on the topics a peer holds is checked against a count kept as
    the peer subscribes and unsubscribes, not by going over its topics."""
    limits(per_subscribe=1000, per_peer=100_000)
    pubsub = _pubsub_without_auth()
    few = _methods_for(pubsub, "holds-few")
    many = _methods_for(pubsub, "holds-many")
    for batch in range(30):
        assert await many.subscribe(_numbered(f"held-{batch}-", 1000)) is True

    with capture_records():
        holding_few = await _seconds_per_subscribe(few, "few-", 300)
        holding_many = await _seconds_per_subscribe(many, "many-", 300)

    assert holding_many < 2 * holding_few


# --- a topic named again is held once -------------------------------------------


@pytest.mark.asyncio
async def test_a_topic_subscribed_again_is_held_once():
    pubsub = _pubsub_without_auth()
    peer = _methods_for(pubsub, "peer")
    assert await peer.subscribe(["t0"]) is True
    for _ in range(3):
        assert await peer.subscribe(["t0"] * 1000) is True

    assert _subscriptions(pubsub, "peer", "t0") == 1
    assert await _delivered(pubsub, peer, "t0") == ["t0"]


@pytest.mark.asyncio
async def test_duplicates_in_a_subscribe_count_once(limits):
    limits(per_subscribe=5, per_peer=100)
    pubsub = _pubsub_without_auth()
    peer = _methods_for(pubsub, "peer")

    assert await peer.subscribe(["a"] * 6) is True

    assert _subscriptions(pubsub, "peer", "a") == 1


@pytest.mark.asyncio
async def test_a_topic_subscribed_again_after_an_unsubscribe_is_held_again():
    pubsub = _pubsub_without_auth()
    peer = _methods_for(pubsub, "peer")
    assert await peer.subscribe(["t0", "t1"]) is True
    assert await peer.unsubscribe(["t0"]) is True
    assert await _delivered(pubsub, peer, "t0") == []

    assert await peer.subscribe(["t0"]) is True
    assert await peer.subscribe(["t0", "t1"]) is True

    assert _subscriptions(pubsub, "peer", "t0") == 1
    assert _subscriptions(pubsub, "peer", "t1") == 1
    assert await _delivered(pubsub, peer, "t0") == ["t0"]


@pytest.mark.asyncio
async def test_a_topic_the_peer_holds_is_still_checked_against_its_token():
    """The checks of the peer's token run on every topic a subscribe names,
    before the topics it holds already are left out."""
    pubsub = _pubsub()
    peer = _methods_for(pubsub, "peer")
    peer.channel.context["claims"] = {"peer_type": "client"}
    assert await peer.subscribe(["policy_data"]) is True
    peer.channel.context["claims"] = {
        "peer_type": "client",
        "allowed_scopes": ["tenant-a"],
    }

    with capture_records() as logs, pytest.raises(Unauthorized):
        await peer.subscribe(["policy_data"])

    [line] = starting_with(logs.emitted, "Refused a pub/sub subscribe")
    assert "policy_data" in line["message"]
    assert _subscriptions(pubsub, "peer", "policy_data") == 1


@pytest.mark.asyncio
async def test_zero_sets_no_limit(limits):
    limits(per_subscribe=0, per_peer=0)
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        async with _peer(host, _token(peer_type="client"), _numbered("t", 300)):
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 300)


def test_the_limits_are_generous_by_default():
    assert opal_server_config.PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE == 1000
    assert opal_server_config.PUBSUB_CLIENT_MAX_TOPICS == 10000
