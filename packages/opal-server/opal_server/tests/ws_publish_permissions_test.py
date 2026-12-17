"""Which topics a peer may publish on over ``/ws``.

A ``datasource`` token without ``allowed_scopes`` may publish on any topic,
as it may call ``POST /data/config``. Any other token, a ``datasource`` token
with ``allowed_scopes`` included (see scoped_datasource_publish_test), may
publish only on the channel an opal-client reports its connection on
(``OPAL_STATISTICS_ADD_CLIENT_CHANNEL``) and, when it carries
``allowed_scopes``, on its own scopes' topics. A refused
publish is refused whole: the server logs a WARNING naming the topics and
closes the peer's connection. Subscriptions are not affected, and with
authentication off nothing is checked.

The end-to-end tests run the server's real ``/ws`` route on an in-process
uvicorn and connect to it with ``PubSubClient``, opal-client's transport, or
with opal-client's own updaters.
"""

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from fastapi_websocket_pubsub import ALL_TOPICS
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub, _refuse_publishes_outside_peer_topics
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

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from fastapi_websocket_pubsub.event_notifier import Subscription
    from opal_common.authentication.types import JWTClaims

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL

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
