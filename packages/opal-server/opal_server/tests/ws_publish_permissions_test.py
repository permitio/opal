"""Which topics a peer may publish on over ``/ws``.

A ``datasource`` token without ``allowed_scopes`` may publish on any topic,
as it may call ``POST /data/config``. Any other token, a ``datasource`` token
with ``allowed_scopes`` included (see scoped_datasource_publish_test), may
publish only on the channel an opal-client reports its connection on
(``OPAL_STATISTICS_ADD_CLIENT_CHANNEL``) and, when it carries
``allowed_scopes``, on its own scopes' topics. There, a token that is not a
``datasource`` token also needs ``OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE``, off
by default. A refused publish is refused whole: the server logs a WARNING
naming the topics and closes the peer's connection, with a reason that names
the setting where turning it on would allow the publish. Subscriptions are not
affected, and with authentication off nothing is checked.

The end-to-end tests run the server's real ``/ws`` route on an in-process
uvicorn and connect to it with ``PubSubClient``, opal-client's transport, or
with opal-client's own updaters.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Iterable
from typing import Any
from uuid import uuid4

import pytest
import websockets
from fastapi_websocket_pubsub import ALL_TOPICS
from fastapi_websocket_pubsub.event_notifier import Subscription
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.authentication.types import JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.topics.publisher import ScopedServerSideTopicPublisher
from opal_common.utils import get_authorization_header
from opal_server import pubsub as pubsub_module
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.pubsub import PubSub, _refuse_publishes_outside_peer_topics
from opal_server.tests.broadcaster_consistency_integration_test import InMemoryBackbone
from opal_server.tests.git_clone import ManualClock, TimeWith
from opal_server.tests.pubsub_topic_limits_test import _fake_channel, _methods_for
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    A_POLICY,
    B_DATA,
    TIMEOUT,
    _app,
    _assert_cut,
    _long,
    _Peer,
    _peer,
    _publish,
    _pubsub,
    _pubsub_without_auth,
    _refusal_text,
    _response,
    _serving,
    _subscribed,
    _token,
    _wait_for,
    refusals_are_answered,
)

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
SETTING = "OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE"

NOT_DATASOURCE_CLAIMS = [
    {"peer_type": "client"},
    {"peer_type": "listener"},
    {},
    {"client_id": "client-1"},
    {"peer_type": "Datasource"},
    {"peer_type": ["datasource"]},
    {"peer_type": None},
    {"peer_type": "client", "allowed_scopes": []},
    {"peer_type": "client", "allowed_scopes": "tenant-a"},
    {"peer_type": "client", "allowed_scopes": None},
]


def _check(topics: object, claims: JWTClaims) -> None:
    _refuse_publishes_outside_peer_topics(topics, claims)


# --- the check itself -----------------------------------------------------------


@pytest.mark.parametrize("claims", NOT_DATASOURCE_CLAIMS)
@pytest.mark.parametrize("topics", [[STATS], STATS, []])
def test_a_token_that_is_not_a_datasource_may_publish_statistics(
    topics: list[str] | str, claims: JWTClaims
) -> None:
    _check(topics, claims)


@pytest.mark.parametrize("claims", NOT_DATASOURCE_CLAIMS)
@pytest.mark.parametrize(
    "topics",
    [
        ["policy_data"],
        "policy_data",
        ["policy:."],
        [A_DATA],
        [ALL_TOPICS],
        [opal_server_config.SCOPES_PURGE_CHANNEL],
        [opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL],
        [STATS, "policy_data"],
    ],
)
def test_a_token_that_is_not_a_datasource_and_has_no_scopes_may_publish_nothing_else(
    topics: list[str] | str, claims: JWTClaims
) -> None:
    with pytest.raises(Unauthorized):
        _check(topics, claims)


@pytest.mark.parametrize(
    "topics",
    [
        [A_DATA],
        A_DATA,
        [A_POLICY],
        ["tenant-a:data:policy_data/users/keys"],
        [A_DATA, A_POLICY, STATS],
    ],
)
def test_a_scoped_token_may_publish_on_its_own_scopes_topics(topics: list[str] | str) -> None:
    _check(topics, {"peer_type": "client", "allowed_scopes": ["tenant-a"]})


@pytest.mark.parametrize(
    "topics",
    [
        ["policy_data"],
        [B_DATA],
        [A_DATA, "policy_data"],
        [A_DATA, B_DATA],
        ["tenant-a-2:data:policy_data"],
        [":data:policy_data"],
        ["policy:."],
    ],
)
def test_a_scoped_token_may_not_publish_outside_its_scopes(topics: list[str]) -> None:
    with pytest.raises(Unauthorized):
        _check(topics, {"peer_type": "client", "allowed_scopes": ["tenant-a"]})


def test_a_scope_id_with_colons_is_matched_whole() -> None:
    _check(["org:a:data:policy_data"], {"allowed_scopes": ["org:a"]})
    with pytest.raises(Unauthorized):
        _check(["org:a:data:policy_data"], {"allowed_scopes": ["org"]})


def test_a_topic_two_scopes_could_own_needs_both() -> None:
    # Scope "tenant-a"'s topic "x:data:y", or scope "tenant-a:data:x"'s "y".
    topic = "tenant-a:data:x:data:y"
    for owner in ["tenant-a", "tenant-a:data:x"]:
        with pytest.raises(Unauthorized):
            _check([topic], {"allowed_scopes": [owner]})
    _check([topic], {"allowed_scopes": ["tenant-a", "tenant-a:data:x"]})


@pytest.mark.parametrize("topics", [["policy_data"], [A_DATA, B_DATA], ["any-topic"], [STATS]])
def test_a_datasource_token_may_publish_on_any_topic(topics: list[str]) -> None:
    _check(topics, {"peer_type": "datasource"})


@pytest.mark.parametrize("topics", [[1], [None], [["policy_data"]], 5, {"a": STATS}])
def test_topics_that_are_not_strings_are_refused(topics: object) -> None:
    with pytest.raises(Unauthorized):
        _check(topics, {"peer_type": "client", "allowed_scopes": ["tenant-a"]})


def test_the_statistics_channel_is_the_configured_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_common_config, "STATISTICS_ADD_CLIENT_CHANNEL", "custom_stats")
    _check(["custom_stats"], {"peer_type": "client"})
    with pytest.raises(Unauthorized):
        _check([STATS], {"peer_type": "client"})


def test_a_refusal_is_logged_with_the_topics_refused() -> None:
    with capture_logs() as logs, pytest.raises(Unauthorized):
        _check([STATS, A_DATA, "policy_data"], {"allowed_scopes": ["tenant-a"]})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert "'policy_data'" in line
    assert A_DATA not in line
    assert f"'{STATS}'" not in line


def test_a_refusal_cuts_each_long_topic_refused() -> None:
    """A refusal cuts each long topic it names.

    Each case of the cut is in scoped_topic_subscriptions_test.py's
    test_a_refusal_cuts_each_long_topic_outside_the_tokens_scopes.
    """
    topics = _long("policy_data/t", 300_000, 11)
    with capture_logs() as logs, pytest.raises(Unauthorized) as refusal:
        _check(topics, {"peer_type": "client"})
    (line,) = [line for line in logs.text if "Refused" in line]
    _assert_cut(line, topics)
    _assert_cut(_refusal_text(refusal), topics)


def test_a_refusal_cuts_a_long_topic_that_is_not_a_string() -> None:
    topic = ["x" * 300_000]
    with capture_logs() as logs, pytest.raises(Unauthorized):
        _check([topic], {"peer_type": "client"})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert f"{repr(topic)[:100]}...(300004 chars)" in line
    assert len(line) < 2000


# --- end to end, on the server's /ws route --------------------------------------


@contextlib.asynccontextmanager
async def _connected_peers(
    pubsub: PubSub, publisher_token: str, listened_topics: Iterable[str]
) -> AsyncGenerator[tuple[_Peer, _Peer]]:
    """A listening peer and a publishing peer, both on ``pubsub``'s ``/ws``.

    A listener with a datasource token, subscribed to ``listened_topics``,
    and a publishing peer with ``publisher_token``, both on ``pubsub``'s
    ``/ws``.
    """
    async with _serving(_app(pubsub)) as host:
        listener_token = _token(peer_type="datasource")
        async with (
            _peer(host, listener_token, listened_topics) as listener,
            _peer(host, publisher_token) as publisher,
        ):
            yield listener, publisher


async def _refused(publisher: _Peer, topics: list[str], *, sync: bool = True) -> None:
    """Publish ``topics`` and expect the server to close the connection.

    Then wait until the peer has connected again.
    """
    connections = publisher.connections
    assert publisher.channel is not None
    with pytest.raises(RpcChannelClosedException):
        await publisher.channel.other.publish(topics=topics, data={}, sync=sync)
    await _wait_for(lambda: publisher.connections == connections + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "client"}, {}],
    ids=["client", "no peer_type"],
)
async def test_a_token_without_scopes_may_not_publish_policy_data(claims: JWTClaims) -> None:
    """A listener token cannot connect to /ws at all (ws_listener_token_test.py)."""
    pubsub = _pubsub()
    with capture_logs() as logs:
        async with _connected_peers(pubsub, _token(**claims), ["policy_data", "sentinel"]) as (
            listener,
            publisher,
        ):
            await _refused(publisher, ["policy_data"])
            await _publish(pubsub, "sentinel")
            assert await listener.topics_up_to("sentinel") == ["sentinel"]
    (line,) = [line for line in logs.text if "Refused a pub/sub publish" in line]
    assert "WARNING" in line
    assert "'policy_data'" in line


@pytest.mark.asyncio
async def test_a_client_token_may_publish_statistics_and_subscribe_to_policy_data() -> None:
    pubsub = _pubsub()
    token = _token(peer_type="client")
    async with _connected_peers(pubsub, token, [STATS]) as (listener, publisher):
        assert await publisher.subscribe("policy_data") is True
        accepted = _response(await publisher.client.publish([STATS], {"client_id": "client-1"}))
        assert accepted.result is True
        assert await listener.topics_up_to(STATS) == [STATS]
        await _publish(pubsub, "policy_data")
        assert await publisher.topics_up_to("policy_data") == ["policy_data"]
        assert publisher.connections == 1


@pytest.mark.asyncio
async def test_a_publish_with_one_refused_topic_is_refused_whole() -> None:
    pubsub = _pubsub()
    token = _token(peer_type="client")
    sentinel = "sentinel"
    async with _connected_peers(pubsub, token, [STATS, "policy_data", sentinel]) as (
        listener,
        publisher,
    ):
        await _refused(publisher, [STATS, "policy_data"])
        await _publish(pubsub, sentinel)
        assert await listener.topics_up_to(sentinel) == [sentinel]


@pytest.mark.asyncio
async def test_a_refused_publish_that_does_not_wait_is_refused_too() -> None:
    """A publish with ``sync=False`` is refused all the same.

    ``sync=False`` makes the server notify in a task of its own; the check
    runs before it, so the peer is refused all the same.
    """
    pubsub = _pubsub()
    token = _token(peer_type="client")
    async with _connected_peers(pubsub, token, ["policy_data", "sentinel"]) as (
        listener,
        publisher,
    ):
        await _refused(publisher, ["policy_data"], sync=False)
        await _publish(pubsub, "sentinel")
        assert await listener.topics_up_to("sentinel") == ["sentinel"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_on")
async def test_a_scoped_token_may_not_publish_on_a_topic_outside_every_scope() -> None:
    pubsub = _pubsub()
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with _connected_peers(pubsub, token, ["policy_data", A_DATA]) as (
        listener,
        publisher,
    ):
        await _refused(publisher, ["policy_data"])
        accepted = _response(await publisher.client.publish([A_DATA], {}))
        assert accepted.result is True
        assert await listener.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
async def test_a_datasource_token_may_publish_on_any_topic_over_ws() -> None:
    pubsub = _pubsub()
    token = _token(peer_type="datasource")
    async with _connected_peers(pubsub, token, ["policy_data", B_DATA]) as (
        listener,
        publisher,
    ):
        accepted = _response(await publisher.client.publish(["policy_data", B_DATA], {}))
        assert accepted.result is True
        assert set(await listener.topics_up_to("policy_data", B_DATA)) == {
            "policy_data",
            B_DATA,
        }


@pytest.mark.asyncio
@pytest.mark.usefixtures(refusals_are_answered.__name__)
async def test_the_purge_channel_stays_refused_to_a_datasource_token() -> None:
    """The notifier's own restrictions still apply to a datasource token.

    The check above lets a datasource token through; the notifier's own
    restrictions still apply to it.
    """
    pubsub = _pubsub()
    token = _token(peer_type="datasource")
    purge_channel = opal_server_config.SCOPES_PURGE_CHANNEL
    purges: list[object] = []

    async def record_purge(_subscription: Subscription, data: object) -> None:
        purges.append(data)

    await pubsub.endpoint.subscribe([purge_channel], record_purge)
    async with _connected_peers(pubsub, token, ["sentinel"]) as (listener, publisher):
        refused = await publisher.client.publish([purge_channel], {})
        assert _response(refused).result is False
        await _publish(pubsub, "sentinel")
        assert await listener.topics_up_to("sentinel") == ["sentinel"]
    assert purges == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token", [_token(peer_type="client"), "not-a-token"], ids=["client", "garbage"]
)
@pytest.mark.usefixtures("client_publishes_off")
async def test_with_authentication_off_any_peer_may_publish_on_any_topic(token: str) -> None:
    pubsub = _pubsub_without_auth()
    async with _connected_peers(pubsub, token, ["policy_data", A_DATA]) as (
        listener,
        publisher,
    ):
        accepted = _response(await publisher.client.publish(["policy_data", A_DATA], {}))
        assert accepted.result is True
        assert set(await listener.topics_up_to("policy_data", A_DATA)) == {
            "policy_data",
            A_DATA,
        }


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_on")
async def test_a_scoped_client_publishes_a_data_update_on_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scoped client publishes a data update on its scope, as a PDP-shaped client does.

    The way a PDP-shaped client forwards a local data update: its own opal-client
    connection, with its client token, publishes the update on its scope's data
    topic with a notifier id of its own and without waiting, so its own channel
    gets the update back and loads it.
    """
    pubsub = _pubsub()
    app = _app(pubsub)

    @app.get("/fetchable/{scope_id}", response_model=None)
    async def fetchable(scope_id: str) -> dict[str, str]:
        return {"scope": scope_id}

    async with _serving(app) as host:
        token = _token(peer_type="client", allowed_scopes=["tenant-a"])
        monkeypatch.setattr(opal_client_config, "SCOPE_ID", "tenant-a")
        monkeypatch.setattr(opal_client_config, "SERVER_URL", f"http://{host}")
        monkeypatch.setattr(opal_client_config, "CLIENT_TOKEN", token)
        # the data entry is on this test's server, on the loopback address
        monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
        store = MockPolicyStoreClient()
        data_updater = DataUpdater(
            token=token,
            pubsub_url=f"ws://{host}/ws",
            fetch_on_connect=False,
            data_topics=["policy_data"],
            policy_store=store,
        )
        await data_updater.start()
        try:
            await _wait_for(lambda: A_DATA in _subscribed(pubsub))
            # The server records the subscription before the client has its
            # answer and is ready to publish.
            client = data_updater._client
            assert client is not None
            await asyncio.wait_for(client.wait_until_ready(), TIMEOUT)
            update = DataUpdate(
                entries=[
                    DataSourceEntry(
                        url=f"http://{host}/fetchable/tenant-a",
                        topics=[A_DATA],
                        dst_path="/facts",
                        save_method="PUT",
                    )
                ]
            )
            published = await client.publish(
                topics=[A_DATA],
                data=update.model_dump(),
                notifier_id=uuid4().hex,
                sync=False,
            )
            assert _response(published).result is True
            await asyncio.wait_for(store.wait_for_data(), TIMEOUT)
            assert await store.get_data("/facts") == {"scope": "tenant-a"}
        finally:
            await data_updater.stop()


@pytest.mark.asyncio
async def test_opal_clients_with_statistics_on_keep_their_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unscoped opal-client's updaters publish their statistics without being refused.

    An unscoped opal-client's policy and data updaters, with a client token
    and statistics on, publish their statistics without being refused.
    """
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", True)
    pubsub = _pubsub()
    app = _app(pubsub)

    @app.get("/policy", response_model=None)
    async def policy() -> dict[str, Any]:
        return PolicyBundle(
            manifest=[], hash="hash-1", data_modules=[], policy_modules=[]
        ).model_dump()

    with capture_logs() as logs:
        async with (
            _serving(app) as host,
            _peer(host, _token(peer_type="datasource"), [STATS]) as stats,
        ):
            token = _token(peer_type="client")
            monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
            monkeypatch.setattr(opal_client_config, "SERVER_URL", f"http://{host}")
            monkeypatch.setattr(opal_client_config, "CLIENT_TOKEN", token)
            store = MockPolicyStoreClient()
            policy_updater = PolicyUpdater(
                token=token, pubsub_url=f"ws://{host}/ws", policy_store=store
            )
            data_updater = DataUpdater(
                token=token,
                pubsub_url=f"ws://{host}/ws",
                fetch_on_connect=False,
                data_topics=["policy_data"],
                policy_store=store,
            )
            await policy_updater.start()
            await data_updater.start()
            try:
                # One statistics message from each updater.
                assert await stats.topics_up_to(STATS) == [STATS]
                assert await stats.topics_up_to(STATS) == [STATS]
                await _wait_for(lambda: {"policy:.", "policy_data"} <= _subscribed(pubsub))
            finally:
                await data_updater.stop()
                await policy_updater.stop()
    assert not [line for line in logs.text if "Refused" in line]


# --- updates on a client token's own scopes, by the setting ----------------------


SCOPED_CLIENTS = pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
        {"allowed_scopes": ["tenant-a"]},
    ],
    ids=["client", "no peer_type"],
)
EITHER_VALUE = pytest.mark.parametrize("allowed", [True, False], ids=["setting on", "setting off"])


def _publisher(pubsub: PubSub, **claims: Any) -> RpcEventServerMethods:
    """The server's RPC methods, as a new ``/ws`` connection with ``claims`` calls them."""
    methods = _methods_for(pubsub, uuid4().hex)
    _fake_channel(methods).context["claims"] = claims
    return methods


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
@SCOPED_CLIENTS
@pytest.mark.parametrize("topics", [[A_DATA], [A_POLICY], [STATS, A_DATA]])
@pytest.mark.parametrize("sync", [True, False], ids=["waits", "does not wait"])
async def test_a_scoped_client_token_may_not_publish_on_its_own_scope(
    claims: JWTClaims, topics: list[str], *, sync: bool
) -> None:
    """With the setting off the publish is refused whole, and no subscriber gets any of it."""
    pubsub = _pubsub()
    listened = [STATS, A_DATA, A_POLICY, "sentinel"]
    async with _connected_peers(pubsub, _token(**claims), listened) as (listener, publisher):
        await _refused(publisher, topics, sync=sync)
        await _publish(pubsub, "sentinel")
        assert await listener.topics_up_to("sentinel") == ["sentinel"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_on")
@SCOPED_CLIENTS
async def test_with_the_setting_on_a_scoped_client_token_publishes_on_its_own_scope(
    claims: JWTClaims,
) -> None:
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(**claims), [A_DATA, A_POLICY]) as (
        listener,
        publisher,
    ):
        accepted = _response(await publisher.client.publish([A_DATA, A_POLICY], {}))
        assert accepted.result is True
        assert set(await listener.topics_up_to(A_DATA, A_POLICY)) == {A_DATA, A_POLICY}
        assert publisher.connections == 1


@pytest.mark.asyncio
@EITHER_VALUE
async def test_a_scoped_client_token_publishes_statistics_with_either_value(
    monkeypatch: pytest.MonkeyPatch, *, allowed: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "WS_CLIENT_PUBLISH_IN_OWN_SCOPE", allowed)
    pubsub = _pubsub()
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with _connected_peers(pubsub, token, [STATS]) as (listener, publisher):
        accepted = _response(await publisher.client.publish([STATS], {"client_id": "client-1"}))
        assert accepted.result is True
        assert await listener.topics_up_to(STATS) == [STATS]
        assert publisher.connections == 1


@pytest.mark.asyncio
@EITHER_VALUE
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "datasource"}, {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]}],
    ids=["unscoped", "scoped"],
)
async def test_a_datasource_token_publishes_updates_with_either_value(
    monkeypatch: pytest.MonkeyPatch, claims: JWTClaims, *, allowed: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "WS_CLIENT_PUBLISH_IN_OWN_SCOPE", allowed)
    pubsub = _pubsub()
    async with _connected_peers(pubsub, _token(**claims), [A_DATA, A_POLICY]) as (
        listener,
        publisher,
    ):
        accepted = _response(await publisher.client.publish([A_DATA, A_POLICY], {}))
        assert accepted.result is True
        assert set(await listener.topics_up_to(A_DATA, A_POLICY)) == {A_DATA, A_POLICY}
        assert publisher.connections == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
async def test_a_refused_publish_reaches_no_worker_and_the_servers_own_reach_each() -> None:
    """The setting holds a client's publishes only.

    What the server publishes itself on one worker reaches the scoped clients
    of another through the broadcaster.
    """
    bus = InMemoryBackbone()
    worker_1 = _pubsub(broadcaster_uri="memory://")
    worker_2 = _pubsub(broadcaster_uri="memory://")
    for worker in (worker_1, worker_2):
        assert worker.broadcaster is not None
        worker.broadcaster._broadcast_type = bus.factory
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    sentinel = "tenant-a:data:sentinel"
    async with (
        _serving(_app(worker_1)) as host_1,
        _serving(_app(worker_2)) as host_2,
        _peer(host_1, token, [A_DATA, sentinel]) as subscriber,
    ):
        await _wait_for(lambda: bus.subscriber_count() >= 1)
        async with _peer(host_2, token) as publisher:
            await _refused(publisher, [A_DATA])
        async with ScopedServerSideTopicPublisher(worker_2.endpoint, "tenant-a") as server:
            await server.publish(["data:sentinel"], {})
        assert await subscriber.topics_up_to(sentinel) == [sentinel]


async def _close_of(host: str, token: str, topics: list[str]) -> tuple[int | None, str | None]:
    """The code and the reason the server closes a connection with that publishes on ``topics``."""
    publish = RpcRequest(method="publish", arguments={"topics": topics, "data": {}}, call_id="1")
    async with websockets.connect(
        f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
    ) as peer:
        await peer.send(RpcMessage(request=publish).model_dump_json())
        await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
        return peer.close_code, peer.close_reason


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
async def test_the_refused_connection_closes_with_a_reason_that_names_the_setting() -> None:
    """Only where the setting would allow the publish: on another scope's topic it would not."""
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with _serving(_app(_pubsub())) as host:
        code, reason = await _close_of(host, token, [A_DATA])
        assert code == 1008
        assert reason is not None
        assert f"{SETTING}=true" in reason
        code, reason = await _close_of(host, token, [B_DATA])
        assert code == 1008
        assert reason is not None
        assert SETTING not in reason


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
async def test_a_refused_opal_client_logs_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The log of the client whose connection published the update says what to change."""
    pubsub = _pubsub()
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "tenant-a")
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            data_updater = DataUpdater(
                token=token,
                pubsub_url=f"ws://{host}/ws",
                fetch_on_connect=False,
                data_topics=["policy_data"],
                policy_store=MockPolicyStoreClient(),
            )
            await data_updater.start()
            try:
                await _wait_for(lambda: A_DATA in _subscribed(pubsub))
                client = data_updater._client
                assert client is not None
                await asyncio.wait_for(client.wait_until_ready(), TIMEOUT)
                with pytest.raises(RpcChannelClosedException):
                    await client.publish(topics=[A_DATA], data={}, notifier_id=uuid4().hex)
            finally:
                await data_updater.stop()
    [line] = starting_with(logs.deployed, "The server closed the pub/sub connection")
    assert line["level"].name == "WARNING"
    assert SETTING in line["message"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
async def test_the_error_and_the_log_line_name_the_topics_and_the_setting() -> None:
    publisher = _publisher(_pubsub(), peer_type="client", allowed_scopes=["tenant-a"])
    with capture_records() as logs, pytest.raises(Unauthorized) as refusal:
        await publisher.publish([STATS, A_DATA], {})
    [line] = starting_with(logs.emitted, "Refused a pub/sub publish")
    assert line["level"].name == "WARNING"
    for text in (line["message"], _refusal_text(refusal)):
        assert SETTING in text
        assert f"['{A_DATA}']" in text


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
async def test_a_refusal_on_the_tokens_own_scope_cuts_each_long_topic() -> None:
    topics = _long("tenant-a:data:t", 1000, 11)
    publisher = _publisher(_pubsub(), peer_type="client", allowed_scopes=["tenant-a"])
    with capture_records() as logs, pytest.raises(Unauthorized) as refusal:
        await publisher.publish(topics, {})
    [line] = starting_with(logs.emitted, "Refused a pub/sub publish")
    _assert_cut(line["message"], topics)
    _assert_cut(_refusal_text(refusal), topics)


@pytest.mark.asyncio
@pytest.mark.usefixtures("client_publishes_off")
async def test_a_client_that_retries_logs_one_warning_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each retry is refused, on a connection of its own; another token has its own WARNING."""
    clock = ManualClock()
    monkeypatch.setattr(pubsub_module, "time", TimeWith(clock))
    pubsub = _pubsub()
    start = clock.now
    levels: list[tuple[str, float, str]] = []
    for sub, seconds in [
        ("client-1", 0),
        ("client-1", 1),
        ("client-2", 30),
        ("client-1", 59),
        ("client-1", 60),
        ("client-1", 61),
    ]:
        clock.now = start + seconds
        publisher = _publisher(pubsub, sub=sub, peer_type="client", allowed_scopes=["tenant-a"])
        with capture_records() as logs, pytest.raises(Unauthorized):
            await publisher.publish([A_DATA], {})
        [line] = starting_with(logs.emitted, "Refused a pub/sub publish")
        levels.append((sub, seconds, line["level"].name))
    assert levels == [
        ("client-1", 0, "WARNING"),
        ("client-1", 1, "DEBUG"),
        ("client-2", 30, "WARNING"),
        ("client-1", 59, "DEBUG"),
        ("client-1", 60, "WARNING"),
        ("client-1", 61, "DEBUG"),
    ]


def test_client_tokens_may_not_publish_updates_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SETTING, raising=False)
    assert OpalServerConfig(prefix="OPAL_").WS_CLIENT_PUBLISH_IN_OWN_SCOPE is False


def test_the_setting_is_read_from_its_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SETTING, "true")
    assert OpalServerConfig(prefix="OPAL_").WS_CLIENT_PUBLISH_IN_OWN_SCOPE is True
