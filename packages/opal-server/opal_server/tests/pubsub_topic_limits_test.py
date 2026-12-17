"""A ``/ws`` peer's topics take no memory once it is gone, and are limited.

The notifier keeps a key for every topic anyone subscribed to. A topic's key
goes when its last subscriber unsubscribes or disconnects, so topics a peer
subscribed to do not stay behind it. One subscribe call may name at most
``OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE`` topics, and one peer may hold
at most ``OPAL_PUBSUB_CLIENT_MAX_TOPICS``; a subscribe past either is refused
and the peer's connection closed, with authentication on or off. A peer holds
a topic once however often it subscribes to it, so a publish reaches it once.

A publish and an unsubscribe are de-duplicated and held to the topics one
call may name too, refused past it like a subscribe (one WARNING, the
connection closed). A publish naming an allowed topic many times is delivered,
to the subscribers and to the broadcaster, once. An unsubscribe skips the
topics the peer does not hold with one DEBUG line for the call, not one log
line each.

``OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH`` holds how long one topic may be. A
subscriber gets each message with its subscription's topic in it, and the
server keeps every topic a peer subscribes to, so a topic's length counts
against the message room the publish limit leaves (983040 bytes of data in a
1 MiB message) and against the server's memory. A subscribe, publish or
unsubscribe that names a topic longer than the setting (1024 characters by
default) is refused: a WARNING naming the topic cut short and its length, and
the peer's connection closed. It applies with authentication on or off and to
every token. The longest topic a PDP-shaped client subscribes to, a sharded
scope's data topic, is about 100 characters. 0 sets no limit, for each of the
three settings.
"""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Protocol, cast

import pytest
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS, Subscription
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.pubsub import PubSub, _PeerNotifier
from opal_server.tests.pubsub_reply_timeout_test import STUCK_AFTER
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _Peer,
    _peer,
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _serving,
    _token,
    _wait_for,
)
from opal_server.tests.ws_publish_size_test import _connected_peers

if TYPE_CHECKING:
    from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
    from fastapi_websocket_rpc.rpc_channel import RpcCaller, RpcChannel

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

_REFUSED = "Refused a pub/sub subscribe"
_REFUSED_CALL = "Refused a pub/sub call"
STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
LENGTH_LIMIT = 50
# The longest topic a PDP-shaped client subscribes to: a sharded scope's data topic.
PDP_SHARD_TOPIC = (
    "0123456789abcdef0123456789abcdef:data:policy_data/0123456789abcdef0123456789abcdef?shard_id=12"
)


def _peer_topics(pubsub: PubSub) -> list[str]:
    """The topics the notifier holds a key for, apart from the server's own."""
    return sorted(topic for topic in pubsub.notifier._topics if topic != ALL_TOPICS)


async def _nothing(_subscription: Subscription, _data: object) -> None:
    return None


class _Channel:
    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context = {"claims": {}}

    def isClosed(self) -> bool:  # noqa: N802  # the name of the RpcChannel method it stands in for
        return False


def _channel(channel_id: str) -> RpcChannel:
    return cast("RpcChannel", _Channel(channel_id))


# --- the notifier keeps no key for a topic nobody holds ---------------------------


@pytest.mark.asyncio
async def test_an_unsubscribe_drops_the_topics_nobody_else_holds() -> None:
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)
    await notifier.subscribe("peer-1", ["a", "b"], _nothing, _channel("c1"))
    await notifier.subscribe("peer-2", ["b"], _nothing, _channel("c2"))

    await notifier.unsubscribe("peer-1", ["a", "b"])

    assert sorted(notifier._topics) == ["b"]
    assert list(notifier._topics["b"]) == ["peer-2"]


@pytest.mark.asyncio
async def test_an_unsubscribe_from_every_topic_touches_only_the_subscribers_own() -> None:
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)
    await notifier.subscribe("peer-1", ["a", "b"], _nothing, _channel("c1"))
    await notifier.subscribe("peer-2", ["b", "c"], _nothing, _channel("c2"))

    await notifier.unsubscribe("peer-1")

    assert {topic: list(subscribers) for topic, subscribers in notifier._topics.items()} == {
        "b": ["peer-2"],
        "c": ["peer-2"],
    }


@pytest.mark.asyncio
async def test_an_unsubscribe_from_a_topic_never_subscribed_is_harmless() -> None:
    notifier = _PeerNotifier(reply_timeout=None, max_pending=None)
    await notifier.subscribe("peer-1", ["a"], _nothing, _channel("c1"))

    await notifier.unsubscribe("peer-1", ["never", "a"])
    await notifier.unsubscribe("nobody")

    assert notifier._topics == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("statistics", [False, True], ids=["plain", "statistics on"])
async def test_a_peer_that_disconnects_leaves_no_topic_behind(
    monkeypatch: pytest.MonkeyPatch, *, statistics: bool
) -> None:
    """The server forgets a peer's subscriptions by its connection, with statistics on or off."""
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
async def test_a_topic_another_peer_holds_stays_after_one_peer_leaves() -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), ["shared", "mine"]),
    ):
        async with _peer(host, _token(peer_type="client"), ["shared"]):
            await _wait_for(lambda: _peer_topics(pubsub) == ["mine", "shared"])
        await _wait_for(lambda: len(pubsub.notifier._topics["shared"]) == 1)
        assert _peer_topics(pubsub) == ["mine", "shared"]


# --- the limits ---------------------------------------------------------------


class _Limits(Protocol):
    def __call__(
        self,
        per_subscribe: int | None = None,
        per_peer: int | None = None,
        length: int | None = None,
    ) -> None: ...


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> _Limits:
    """Set the topic limits a test names; the others keep their values."""

    def set_limits(
        per_subscribe: int | None = None,
        per_peer: int | None = None,
        length: int | None = None,
    ) -> None:
        settings = {
            "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE": per_subscribe,
            "PUBSUB_CLIENT_MAX_TOPICS": per_peer,
            "PUBSUB_CLIENT_MAX_TOPIC_LENGTH": length,
        }
        for setting, value in settings.items():
            if value is not None:
                monkeypatch.setattr(opal_server_config, setting, value)

    return set_limits


def _numbered(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{number}" for number in range(count)]


def _remote(peer: _Peer) -> RpcCaller:
    """The server's RPC methods, as ``peer`` calls them over its connection."""
    channel = peer.channel
    assert channel is not None, "the peer is not connected"
    return channel.other


async def _refused(peer: _Peer, call: str, topics: list[str]) -> None:
    """Make a ``/ws`` ``call`` naming ``topics`` that the server refuses.

    Make a ``/ws`` ``call`` naming ``topics`` that the server refuses: the
    call fails as the server closes the connection; wait until the peer has
    connected again.
    """
    connections = peer.connections
    arguments = {"data": {"x": 1}, "sync": True} if call == "publish" else {}
    with pytest.raises(RpcChannelClosedException):
        await asyncio.wait_for(
            getattr(_remote(peer), call)(topics=topics, **arguments), STUCK_AFTER
        )
    await _wait_for(lambda: peer.connections == connections + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["auth on", "auth off"])
async def test_a_subscribe_of_up_to_the_limit_is_taken(limits: _Limits, *, auth: bool) -> None:
    limits(per_subscribe=5, per_peer=8)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), _numbered("t", 5)) as peer,
    ):
        assert await peer.subscribe("u0") is True
        await _wait_for(lambda: len(_peer_topics(pubsub)) == 6)
        assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["auth on", "auth off"])
async def test_a_subscribe_of_more_topics_than_one_call_may_name_is_refused(
    limits: _Limits, *, auth: bool
) -> None:
    limits(per_subscribe=5, per_peer=100)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host, _peer(host, _token(peer_type="client")) as peer:
            await _wait_for(lambda: peer.channel is not None)
            with pytest.raises(RpcChannelClosedException):
                await asyncio.wait_for(
                    _remote(peer).subscribe(topics=_numbered("t", 6)),
                    STUCK_AFTER,
                )
            await _wait_for(lambda: peer.connections >= 2)
        assert _peer_topics(pubsub) == []
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert line["level"].name == "WARNING"
    assert "6 topics" in line["message"]
    assert "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE" in line["message"]


@pytest.mark.asyncio
async def test_a_peer_may_not_hold_more_topics_than_its_limit(limits: _Limits) -> None:
    limits(per_subscribe=5, per_peer=8)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with (
            _serving(_app(pubsub)) as host,
            _peer(host, _token(peer_type="client"), _numbered("t", 5)) as peer,
        ):
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 5)
            # Topics it holds already do not count twice.
            answer = await _remote(peer).subscribe(topics=["t0", "t1"])
            assert answer.result is True
            answer = await _remote(peer).subscribe(topics=_numbered("u", 3))
            assert answer.result is True
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 8)
            with pytest.raises(RpcChannelClosedException):
                await asyncio.wait_for(_remote(peer).subscribe(topics=["v0"]), STUCK_AFTER)
            await _wait_for(lambda: peer.connections >= 2)
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert line["level"].name == "WARNING"
    assert "9 topics" in line["message"]
    assert "(OPAL_PUBSUB_CLIENT_MAX_TOPICS)" in line["message"]


@pytest.mark.asyncio
async def test_topics_a_peer_unsubscribes_make_room_under_its_limit(limits: _Limits) -> None:
    limits(per_subscribe=5, per_peer=8)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with (
            _serving(_app(pubsub)) as host,
            _peer(host, _token(peer_type="client"), _numbered("t", 5)) as peer,
        ):
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 5)
            answer = await _remote(peer).subscribe(topics=_numbered("u", 3))
            assert answer.result is True
            answer = await _remote(peer).unsubscribe(topics=["t0", "t1", "t2"])
            assert answer.result is True
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 5)
            # Each topic counts once, however often a call names it.
            answer = await _remote(peer).subscribe(topics=["v0", "v1", "v1", "t3"])
            assert answer.result is True
            answer = await _remote(peer).subscribe(topics=["t0"])
            assert answer.result is True
            await _wait_for(lambda: len(_peer_topics(pubsub)) == 8)
            with pytest.raises(RpcChannelClosedException):
                await asyncio.wait_for(_remote(peer).subscribe(topics=["w0"]), STUCK_AFTER)
    [line] = starting_with(logs.emitted, _REFUSED)[:1]
    assert "9 topics" in line["message"]


class _FakePeerChannel:
    """What the server's RPC methods read of a ``/ws`` peer's channel.

    What the server's RPC methods read of a ``/ws`` peer's channel; it
    records the topic of each message the server sends the peer.
    """

    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        self.context = {"claims": {}}
        self.other = self
        self.notified: list[str] = []

    async def notify(self, subscription: Subscription, data: object) -> None:
        del data  # what it records is the topic
        self.notified.append(subscription.topic)

    def isClosed(self) -> bool:  # noqa: N802  # the name of the RpcChannel method it stands in for
        return False


def _methods_for(pubsub: PubSub, channel_id: str) -> RpcEventServerMethods:
    """The server's RPC methods as a ``/ws`` peer on a fake channel calls them."""
    # The library's endpoint does not type its methods.
    methods = cast("RpcEventServerMethods", pubsub.endpoint.methods._copy_())
    methods._set_channel_(_FakePeerChannel(channel_id))
    return methods


def _fake_channel(methods: RpcEventServerMethods) -> _FakePeerChannel:
    """The fake channel ``methods`` were given (see _methods_for)."""
    return cast("_FakePeerChannel", methods.channel)


def _subscriptions(pubsub: PubSub, subscriber_id: str, topic: str) -> int:
    """How many subscriptions the notifier keeps for ``subscriber_id`` on ``topic``."""
    return len(pubsub.notifier._topics.get(topic, {}).get(subscriber_id, []))


async def _delivered(pubsub: PubSub, methods: RpcEventServerMethods, topic: str) -> list[str]:
    """Publish once on ``topic``; the topics the peer was sent, once every message is acked.

    Publish once on ``topic``; the topics the peer was sent, once every message is acknowledged.
    """
    await pubsub.endpoint.publish([topic], {"topic": topic})
    channel = _fake_channel(methods)
    await _wait_for(lambda: pubsub.notifier.pending(cast("RpcChannel", channel)) == 0)
    return channel.notified


async def _cpu_seconds_of_subscribes(
    methods: RpcEventServerMethods, prefix: str, calls: int
) -> float:
    """The least CPU time this thread took for ``calls`` one-topic subscribes, of three runs.

    The least CPU time this thread took for ``calls`` one-topic subscribes,
    of three runs: time the process is stopped or waits for a CPU is not in
    it.
    """
    runs = []
    for run in range(3):
        started = time.thread_time()
        for number in range(calls):
            assert await methods.subscribe([f"{prefix}{run}-{number}"]) is True
        runs.append(time.thread_time() - started)
    return min(runs)


@pytest.mark.asyncio
async def test_a_subscribe_costs_no_more_however_many_topics_the_peer_holds(
    limits: _Limits,
) -> None:
    """A subscribe costs no more however many topics the peer holds.

    The limit on the topics a peer holds is checked against a count kept as
    the peer subscribes and unsubscribes, not by going over its topics.

    Mutation: counting the topics in a set of those the peer holds and those
    of the call takes the peer that holds 60,000 about 50 times the CPU time
    of the one that holds a few hundred.
    """
    limits(per_subscribe=1000, per_peer=100_000)
    pubsub = _pubsub_without_auth()
    few = _methods_for(pubsub, "holds-few")
    many = _methods_for(pubsub, "holds-many")
    for batch in range(60):
        assert await many.subscribe(_numbered(f"held-{batch}-", 1000)) is True

    with capture_records():
        holding_few = await _cpu_seconds_of_subscribes(few, "few-", 300)
        holding_many = await _cpu_seconds_of_subscribes(many, "many-", 300)

    assert holding_many < 7 * holding_few


# --- a topic named again is held once -------------------------------------------


@pytest.mark.asyncio
async def test_a_topic_subscribed_again_is_held_once() -> None:
    pubsub = _pubsub_without_auth()
    peer = _methods_for(pubsub, "peer")
    assert await peer.subscribe(["t0"]) is True
    for _ in range(3):
        assert await peer.subscribe(["t0"] * 1000) is True

    assert _subscriptions(pubsub, "peer", "t0") == 1
    assert await _delivered(pubsub, peer, "t0") == ["t0"]


@pytest.mark.asyncio
async def test_duplicates_in_a_subscribe_count_once(limits: _Limits) -> None:
    limits(per_subscribe=5, per_peer=100)
    pubsub = _pubsub_without_auth()
    peer = _methods_for(pubsub, "peer")

    assert await peer.subscribe(["a"] * 6) is True

    assert _subscriptions(pubsub, "peer", "a") == 1


@pytest.mark.asyncio
async def test_a_topic_subscribed_again_after_an_unsubscribe_is_held_again() -> None:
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
async def test_a_topic_the_peer_holds_is_still_checked_against_its_token() -> None:
    """A topic the peer holds is still checked against its token.

    The checks of the peer's token run on every topic a subscribe names,
    before the topics it holds already are left out.
    """
    pubsub = _pubsub()
    peer = _methods_for(pubsub, "peer")
    _fake_channel(peer).context["claims"] = {"peer_type": "client"}
    assert await peer.subscribe(["policy_data"]) is True
    _fake_channel(peer).context["claims"] = {
        "peer_type": "client",
        "allowed_scopes": ["tenant-a"],
    }

    with capture_records() as logs, pytest.raises(Unauthorized):
        await peer.subscribe(["policy_data"])

    [line] = starting_with(logs.emitted, "Refused a pub/sub subscribe")
    assert "policy_data" in line["message"]
    assert _subscriptions(pubsub, "peer", "policy_data") == 1


@pytest.mark.asyncio
async def test_zero_sets_no_limit(limits: _Limits) -> None:
    limits(per_subscribe=0, per_peer=0)
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), _numbered("t", 300)),
    ):
        await _wait_for(lambda: len(_peer_topics(pubsub)) == 300)


def test_the_limits_are_generous_by_default() -> None:
    assert opal_server_config.PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE == 1000
    assert opal_server_config.PUBSUB_CLIENT_MAX_TOPICS == 10000


# --- a publish -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_publish_of_more_topics_than_one_call_may_name_is_refused(limits: _Limits) -> None:
    limits(per_subscribe=5)
    pubsub = _pubsub()
    topics = [f"tenant-a:data:t{n}" for n in range(6)]
    with capture_records() as logs:
        async with _connected_peers(
            pubsub,
            _token(peer_type="client", allowed_scopes=["tenant-a"]),
            topics[:1],
        ) as (_, publisher):
            answer = await _remote(publisher).publish(topics=topics[:5], data={}, sync=True)
            assert answer.result is True
            await _refused(publisher, "publish", topics)
    [line] = starting_with(logs.emitted, "Refused a pub/sub publish: it comes to")
    assert "6 topics" in line["message"]
    assert "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE" in line["message"]


@pytest.mark.asyncio
async def test_a_topic_named_many_times_is_delivered_once(limits: _Limits) -> None:
    limits(per_subscribe=5)
    pubsub = _pubsub()
    topic = "tenant-a:data:x"
    async with _connected_peers(
        pubsub,
        _token(peer_type="client", allowed_scopes=["tenant-a"]),
        [topic, STATS],
    ) as (listener, publisher):
        answer = await _remote(publisher).publish(
            topics=[topic] * 1000 + [STATS] * 1000, data={}, sync=True
        )
        assert answer.result is True
        await _publish(pubsub, "sentinel")
        delivered = await listener.topics_up_to("sentinel")
    assert sorted(delivered) == sorted([topic, STATS, "sentinel"])


# --- an unsubscribe -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topics", "setting"),
    [
        ([f"t{n}" for n in range(51)], "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE"),
        (["policy_data/" + "x" * 40], "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH"),
    ],
    ids=["too many topics", "too long a topic"],
)
async def test_an_unsubscribe_past_a_limit_is_refused_with_one_warning(
    limits: _Limits, topics: list[str], setting: str
) -> None:
    limits(per_subscribe=50, length=40)
    pubsub = _pubsub()
    with capture_records() as logs:
        async with (
            _serving(_app(pubsub)) as host,
            _peer(host, _token(peer_type="client"), ["kept"]) as peer,
        ):
            await _wait_for(lambda: _peer_topics(pubsub) == ["kept"])
            await _refused(peer, "unsubscribe", topics)
    refused = [r for r in logs.emitted if r["level"].name == "WARNING"]
    assert len(starting_with(refused, "Refused a pub/sub")) == 1
    assert setting in starting_with(refused, "Refused a pub/sub")[0]["message"]


@pytest.mark.asyncio
async def test_duplicates_count_once(limits: _Limits) -> None:
    limits(per_subscribe=50, length=40)
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), ["a", "b"]) as peer,
    ):
        await _wait_for(lambda: _peer_topics(pubsub) == ["a", "b"])
        answer = await _remote(peer).unsubscribe(topics=["a"] * 200)
        assert answer.result is True
        await _wait_for(lambda: _peer_topics(pubsub) == ["b"])
        assert peer.connections == 1


@pytest.mark.asyncio
async def test_topics_nobody_holds_are_skipped_with_one_line(
    limits: _Limits, caplog: pytest.LogCaptureFixture
) -> None:
    """One line for the call, not one for each topic, which held the event loop while it wrote them.

    Mutation: the library's own unsubscribe logs a WARNING for each.
    """
    limits(per_subscribe=0)
    pubsub = _pubsub()
    topics = [f"never/{n}" for n in range(20_000)]
    caplog.set_level(logging.DEBUG, logger="fastapi_ws_rpc")
    with capture_records() as logs:
        async with (
            _serving(_app(pubsub)) as host,
            _peer(host, _token(peer_type="client"), ["kept"]) as peer,
        ):
            await _wait_for(lambda: _peer_topics(pubsub) == ["kept"])
            answer = await _remote(peer).unsubscribe(topics=topics)
            assert answer.result is True
            assert _peer_topics(pubsub) == ["kept"]
    (line,) = starting_with(logs.emitted, "A pub/sub peer unsubscribed from")
    assert "20000 topics" in line["message"]
    assert not [
        r for r in logs.emitted if r["level"].no >= 30 and "subscri" in r["message"].lower()
    ]
    # The library logged a WARNING for each such topic.
    assert not [
        r for r in caplog.records if r.levelno >= logging.WARNING and "never/" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_an_unsubscribe_drops_only_the_peers_own_topics() -> None:
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), ["shared", "mine"]) as one,
        _peer(host, _token(peer_type="client"), ["shared"]),
    ):
        await _wait_for(lambda: len(pubsub.notifier._topics.get("shared", {})) == 2)
        answer = await _remote(one).unsubscribe(topics=["shared", "mine"])
        assert answer.result is True
        await _wait_for(lambda: _peer_topics(pubsub) == ["shared"])
        assert len(pubsub.notifier._topics["shared"]) == 1


# --- how long a topic may be ------------------------------------------------------


def _topic(length: int) -> str:
    return "policy_data/" + "x" * (length - len("policy_data/"))


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False], ids=["auth on", "auth off"])
async def test_a_topic_of_the_limit_is_taken(limits: _Limits, *, auth: bool) -> None:
    limits(length=LENGTH_LIMIT)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    topic = _topic(LENGTH_LIMIT)
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="datasource"), [topic]) as peer,
    ):
        await _wait_for(lambda: _peer_topics(pubsub) == [topic])
        answer = await _remote(peer).publish(topics=[topic], data={"x": 1}, sync=True)
        assert answer.result is True
        assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["subscribe", "publish"])
@pytest.mark.parametrize(
    ("auth", "peer_type"),
    [(True, "datasource"), (True, "client"), (False, "client")],
    ids=["datasource", "client", "auth off"],
)
async def test_a_longer_topic_is_refused(
    limits: _Limits, *, call: str, auth: bool, peer_type: str
) -> None:
    limits(length=LENGTH_LIMIT)
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    long_topic = _topic(LENGTH_LIMIT + 1)
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host, _peer(host, _token(peer_type=peer_type)) as peer:
            await _wait_for(lambda: peer.channel is not None)
            await _refused(peer, call, [long_topic])
        assert long_topic not in _peer_topics(pubsub)
    [line] = starting_with(logs.emitted, _REFUSED_CALL)[:1]
    assert line["level"].name == "WARNING"
    assert f"{LENGTH_LIMIT + 1} characters" in line["message"]
    assert "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH" in line["message"]


@pytest.mark.asyncio
async def test_a_very_long_topic_is_named_cut_short(limits: _Limits) -> None:
    limits(length=LENGTH_LIMIT)
    pubsub = _pubsub()
    long_topic = "policy_data/" + "y" * 300_000
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host, _peer(host, _token(peer_type="client")) as peer:
            await _wait_for(lambda: peer.channel is not None)
            await _refused(peer, "subscribe", [long_topic])
    [line] = starting_with(logs.emitted, _REFUSED_CALL)[:1]
    assert len(line["message"]) < 2000
    assert "(300012 chars)" in line["message"]


@pytest.mark.asyncio
async def test_zero_sets_no_length_limit(limits: _Limits) -> None:
    limits(length=0)
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="client"), [_topic(5000)]),
    ):
        await _wait_for(lambda: _peer_topics(pubsub) == [_topic(5000)])


def test_the_default_is_1024_characters_and_takes_a_sharded_data_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH", raising=False)
    default = OpalServerConfig(prefix="OPAL_").PUBSUB_CLIENT_MAX_TOPIC_LENGTH
    assert default == 1024
    assert len(PDP_SHARD_TOPIC) < default
