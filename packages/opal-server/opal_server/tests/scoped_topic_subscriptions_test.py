"""A scoped client's token limits its pub/sub topics to its own scopes.

A scope's topics are ``<scope_id>:policy:<directory>`` and
``<scope_id>:data:<topic>``. When the token a peer connects to ``/ws`` with
carries ``allowed_scopes``, the server refuses a subscribe or publish that
names a topic of any other scope, as ``GET /scopes/{scope_id}/policy`` and
``/data`` refuse that token another scope. On a server with scopes
(``OPAL_SCOPES``), a token without the claim that is not a ``datasource`` token
may not subscribe to any scope's topics, as those routes refuse it every scope;
a server without scopes serves no scope, so there such a token may use a topic
shaped like a scope's, such as ``tenant:data:users``. Topics outside every
scope are not affected, and the server's own publishes and the broadcaster
never go through these checks.
Which topics a token may publish on at all is tested in
ws_publish_permissions_test.py.

The end-to-end tests run the server's real ``/ws`` route on an in-process
uvicorn and connect to it with ``PubSubClient``, opal-client's transport, or
with opal-client's own updaters.
"""

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm, JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.logging_utils.intercept import InterceptHandler
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.schemas.policy import PolicyBundle, PolicyUpdateMessage
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.topics.publisher import (
    ScopedServerSideTopicPublisher,
    ServerSideTopicPublisher,
)
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.pubsub import PubSub, _refuse_scope_topics_to_unscoped_tokens
from opal_server.tests.broadcaster_consistency_integration_test import InMemoryBackbone

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable

    from fastapi_websocket_rpc import RpcChannel
    from fastapi_websocket_rpc.schemas import RpcResponse

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
TIMEOUT = 30  # only ends a wait for something that never comes

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

A_POLICY = "tenant-a:policy:."
A_DATA = "tenant-a:data:policy_data"
B_POLICY = "tenant-b:policy:."
B_DATA = "tenant-b:data:policy_data"

# A refusal's warning names at most ten of the topics it refuses:
# (topics refused, topics named, what follows the list of those named).
REFUSED_COUNTS = [
    pytest.param(1, 1, "", id="1"),
    pytest.param(10, 10, "", id="10"),
    pytest.param(11, 10, " (the first 10 of 11)", id="11"),
    pytest.param(2000, 10, " (the first 10 of 2000)", id="2000"),
]


# A refusal's warning cuts a long topic to its first 100 characters and its
# length: (characters in each topic refused, topics refused).
LONG_TOPICS = [
    pytest.param(100, 1, id="100 chars"),
    pytest.param(101, 1, id="101 chars"),
    pytest.param(300_000, 1, id="300,000 chars"),
    pytest.param(300_000, 11, id="11 of 300,000 chars"),
    pytest.param(145, 2000, id="2,000 of 145 chars"),
]


def _long(prefix: str, length: int, count: int) -> list[str]:
    """``count`` topics of ``length`` characters that start with ``prefix``."""
    return [f"{prefix}{number}-".ljust(length, "x") for number in range(count)]


def _assert_cut(text: str, topics: list[str]) -> None:
    """Assert that ``text`` names the first ten ``topics``, each cut to 100 characters.

    ``text`` names each of the first ten ``topics`` whole when it is at most
    100 characters long, else as its first 100 characters and its length, and
    stays under 2,000 characters.
    """
    for topic in topics[:10]:
        if len(topic) <= 100:
            assert f"'{topic}'" in text
            assert "chars)" not in text
        else:
            assert f"'{topic[:100]}...({len(topic)} chars)'" in text
            assert topic[:101] not in text
    for topic in topics[10:]:
        assert topic[:100] not in text
    if len(topics) > 10:
        assert f"(the first 10 of {len(topics)})" in text
    assert len(text) < 2000


def _numbered(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{number}" for number in range(count)]


def _assert_names(text: str, topics: list[str], shown: int, suffix: str) -> None:
    """Assert that ``text`` names the first ``shown`` of ``topics`` and none of the others.

    ``text`` names the first ``shown`` of ``topics`` as a list followed by
    ``suffix``, and none of the others.
    """
    assert f"{topics[:shown]!r}{suffix}" in text
    assert not [topic for topic in topics[shown:] if f"'{topic}'" in text]
    if not suffix:
        assert "the first" not in text


def _token(**claims: Any) -> str:
    """A token the server accepts, signed when the test runs."""
    now = int(time.time())
    payload = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    return jwt.encode(payload, PRIVATE_KEY, algorithm="RS256")


def _pubsub(broadcaster_uri: str | None = None) -> PubSub:
    signer = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    return PubSub(signer=signer, broadcaster_uri=broadcaster_uri)


def _pubsub_without_auth() -> PubSub:
    """A server with no public key: authentication is off."""
    signer = JWTSigner(
        private_key=None,
        public_key=None,
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    assert not signer.enabled
    return PubSub(signer=signer)


class _Channel:
    """The part of an RPC channel the restriction reads: its claims."""

    def __init__(self, claims: object) -> None:
        self.context = {"claims": claims}


async def _check(topics: list[str] | str, claims: object) -> None:
    channel = cast("RpcChannel", _Channel(claims))
    await PubSub._restrict_scope_topics_to_allowed_scopes(topics, channel)


def _refusal_text(refusal: pytest.ExceptionInfo[Unauthorized]) -> str:
    """The text of a refusal's ``error``."""
    detail = refusal.value.detail
    assert isinstance(detail, dict)
    return detail["error"]


# --- the restriction itself ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topics",
    [
        [A_POLICY],
        [A_DATA],
        ["tenant-a:policy:some/dir"],
        ["tenant-a:data:policy_data/users/keys"],
        ["tenant-a:data:a:b"],
        [A_POLICY, A_DATA],
        A_DATA,
        [],
    ],
)
async def test_a_token_may_use_its_own_scopes_topics(topics: list[str] | str) -> None:
    await _check(topics, {"allowed_scopes": ["tenant-a"]})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topics",
    [
        ["policy_data"],
        ["policy:."],
        ["policy:some/dir"],
        [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
    ],
)
async def test_topics_outside_every_scope_are_not_affected(topics: list[str]) -> None:
    await _check(topics, {"allowed_scopes": ["tenant-a"]})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topics",
    [
        [B_POLICY],
        [B_DATA],
        ["tenant-b:data:policy_data/users"],
        B_DATA,
        [A_DATA, B_DATA],
        [A_POLICY, "policy_data", B_POLICY],
        ["tenant-a-2:data:policy_data"],
        ["tenant:data:policy_data"],
        [":data:policy_data"],
    ],
)
async def test_another_scopes_topics_are_refused(topics: list[str] | str) -> None:
    with pytest.raises(Unauthorized):
        await _check(topics, {"allowed_scopes": ["tenant-a"]})


@pytest.mark.asyncio
async def test_a_token_with_several_scopes_may_use_each() -> None:
    await _check([A_DATA, B_POLICY], {"allowed_scopes": ["tenant-a", "tenant-b"]})
    with pytest.raises(Unauthorized):
        await _check(
            [A_DATA, "tenant-c:data:policy_data"],
            {"allowed_scopes": ["tenant-a", "tenant-b"]},
        )


@pytest.mark.asyncio
async def test_a_scope_id_with_colons_is_matched_whole() -> None:
    await _check(["org:a:data:policy_data"], {"allowed_scopes": ["org:a"]})
    with pytest.raises(Unauthorized):
        await _check(["org:a:data:policy_data"], {"allowed_scopes": ["org"]})
    with pytest.raises(Unauthorized):
        await _check(["org:data:policy_data"], {"allowed_scopes": ["org:a"]})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topic", "owners"),
    [
        # Scope "tenant-a"'s topic "x:data:y", or scope "tenant-a:data:x"'s "y".
        ("tenant-a:data:x:data:y", ["tenant-a", "tenant-a:data:x"]),
        # Scope "tenant-a"'s topic "data:y", or scope "tenant-a:data"'s "y".
        ("tenant-a:data:data:y", ["tenant-a", "tenant-a:data"]),
        ("tenant-a:policy:data:y", ["tenant-a", "tenant-a:policy"]),
    ],
)
async def test_a_topic_two_scopes_could_own_needs_both(topic: str, owners: list[str]) -> None:
    for owner in owners:
        with pytest.raises(Unauthorized):
            await _check([topic], {"allowed_scopes": [owner]})
    await _check([topic], {"allowed_scopes": owners})


@pytest.mark.asyncio
async def test_an_empty_allowed_scopes_refuses_every_scopes_topics() -> None:
    with pytest.raises(Unauthorized):
        await _check([A_POLICY], {"allowed_scopes": []})
    await _check(["policy_data"], {"allowed_scopes": []})


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["tenant-a", None, {"tenant-a": True}])
async def test_an_allowed_scopes_claim_that_is_not_a_list_is_refused(claim: object) -> None:
    with capture_logs() as logs, pytest.raises(Unauthorized):
        await _check([A_POLICY], {"allowed_scopes": claim})
    assert [line for line in logs.text if "WARNING" in line and "not a list" in line]


@pytest.mark.asyncio
async def test_a_refusal_is_logged_with_the_topics_refused() -> None:
    with capture_logs() as logs, pytest.raises(Unauthorized):
        await _check([A_DATA, B_DATA], {"allowed_scopes": ["tenant-a"]})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert B_DATA in line
    assert A_DATA not in line


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "shown", "suffix"), REFUSED_COUNTS)
async def test_a_refusal_names_at_most_ten_topics_outside_the_tokens_scopes(
    count: int, shown: int, suffix: str
) -> None:
    topics = _numbered("tenant-b:data:t", count)
    with capture_logs() as logs, pytest.raises(Unauthorized) as refusal:
        await _check(topics, {"allowed_scopes": ["tenant-a"]})
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "outside the token's scopes ['tenant-a']: [" in line
    _assert_names(line, topics, shown, suffix)
    _assert_names(_refusal_text(refusal), topics, shown, suffix)
    assert len(line) < 1000


@pytest.mark.asyncio
@pytest.mark.parametrize(("length", "count"), LONG_TOPICS)
async def test_a_refusal_cuts_each_long_topic_outside_the_tokens_scopes(
    length: int, count: int
) -> None:
    topics = _long("tenant-b:data:t", length, count)
    with capture_logs() as logs, pytest.raises(Unauthorized) as refusal:
        await _check(topics, {"allowed_scopes": ["tenant-a"]})
    (line,) = [line for line in logs.text if "Refused" in line]
    _assert_cut(line, topics)
    _assert_cut(_refusal_text(refusal), topics)


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [{}, {"client_id": "client-1"}, {"peer_type": "datasource"}])
async def test_a_token_without_allowed_scopes_is_not_affected(claims: JWTClaims) -> None:
    await _check([A_POLICY, B_DATA, "policy_data"], claims)


# --- a token without allowed_scopes and scope topics -----------------------------

UNSCOPED_CLAIMS = [
    {"peer_type": "client"},
    {"peer_type": "listener"},
    {},
    {"client_id": "client-1"},
    {"peer_type": "Datasource"},
    {"peer_type": ["datasource"]},
    {"peer_type": None},
    {"peer_type": "client", "permitted_topics": [A_DATA]},
]


@pytest.mark.parametrize("claims", UNSCOPED_CLAIMS)
@pytest.mark.parametrize(
    "topics",
    [
        [A_POLICY],
        [A_DATA],
        A_DATA,
        ["tenant-a:policy:some/dir"],
        ["policy_data", B_DATA],
        ["org:a:data:policy_data"],
        [":data:policy_data"],
    ],
)
def test_an_unscoped_token_may_not_use_a_scopes_topics(
    topics: list[str] | str, claims: JWTClaims
) -> None:
    with pytest.raises(Unauthorized):
        _refuse_scope_topics_to_unscoped_tokens(topics, claims)


@pytest.mark.parametrize("claims", UNSCOPED_CLAIMS)
@pytest.mark.parametrize(
    "topics",
    [
        ["policy_data"],
        "policy_data",
        ["policy:."],
        ["policy:some/dir"],
        ["policy_data/users"],
        [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
        [],
        [1, None],
    ],
)
def test_an_unscoped_token_may_use_topics_outside_every_scope(
    topics: str | Iterable[object], claims: JWTClaims
) -> None:
    _refuse_scope_topics_to_unscoped_tokens(topics, claims)


@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "datasource"},
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
        {"peer_type": "client", "allowed_scopes": []},
        {"allowed_scopes": "not-a-list"},
    ],
    ids=["datasource", "scoped", "no scopes", "claim not a list"],
)
def test_a_datasource_token_or_one_with_allowed_scopes_is_left_to_the_other_checks(
    claims: JWTClaims,
) -> None:
    _refuse_scope_topics_to_unscoped_tokens([A_POLICY, B_DATA], claims)


def test_an_unscoped_tokens_refusal_cuts_each_long_scope_topic() -> None:
    """Each case of the cut is in test_a_refusal_cuts_each_long_topic_outside_the_tokens_scopes."""
    topics = _long("tenant-b:data:t", 300_000, 11)
    with capture_logs() as logs, pytest.raises(Unauthorized) as refusal:
        _refuse_scope_topics_to_unscoped_tokens(topics, {"peer_type": "client"})
    (line,) = [line for line in logs.text if "Refused" in line]
    _assert_cut(line, topics)
    _assert_cut(_refusal_text(refusal), topics)


def test_an_unscoped_tokens_refusal_is_logged_with_the_scope_topics() -> None:
    with capture_logs() as logs, pytest.raises(Unauthorized):
        _refuse_scope_topics_to_unscoped_tokens(
            ["policy_data", A_DATA, "policy:."], {"peer_type": "client"}
        )
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert f"['{A_DATA}']" in line
    assert "'client'" in line


# --- end to end, on the server's /ws route --------------------------------------


# The logger fastapi_websocket_pubsub's server-side RPC methods log with.
PUBSUB_SERVER_LOGGER = "fastapi_ws_rpc.pubsub.PubSubServer"


@pytest.fixture
def refusals_are_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the server answer a refused call False instead of dropping the peer.

    Then a test can go on with the same connection.

    fastapi_websocket_pubsub logs a refused subscribe or publish with a
    message that fails to format. Where that error raises (pytest's log
    capture, the log intercept of a running server), the server closes
    the peer's connection instead of answering; see
    test_a_running_server_drops_a_peer_whose_call_is_refused. With that
    logger off, nothing formats the message.
    """
    monkeypatch.setattr(logging.getLogger(PUBSUB_SERVER_LOGGER), "disabled", True)


@pytest.fixture
def scopes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server with scopes (``OPAL_SCOPES``)."""
    monkeypatch.setattr(opal_server_config, "SCOPES", True)


@contextlib.asynccontextmanager
async def _serving(app: FastAPI) -> AsyncGenerator[str]:
    """Serve ``app`` on a free local port; yields ``host:port``.

    ``log_config=None``: uvicorn's default logging config would be applied
    to the whole test process, re-enabling every logger.
    """
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_config=None,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                await task
                msg = "uvicorn stopped before it started serving"
                raise RuntimeError(msg)
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def _app(pubsub: PubSub) -> FastAPI:
    app = FastAPI()
    app.include_router(pubsub.pubsub_router)
    return app


class _Peer:
    """A ``PubSubClient`` on the server's ``/ws``, recording what it gets."""

    def __init__(self, host: str, token: str, topics: Iterable[str] = ()) -> None:
        self._received: asyncio.Queue[str] = asyncio.Queue()
        self.channel: RpcChannel | None = None
        self.connections = 0
        self.client = PubSubClient(
            list(topics),
            self.record,
            on_connect=[self._on_connect],
            additional_headers=[get_authorization_header(token)],
            server_uri=f"ws://{host}/ws",
        )

    async def _on_connect(self, _client: PubSubClient, channel: RpcChannel) -> None:
        self.channel = channel
        self.connections += 1

    async def record(self, data: object = None, topic: str = "") -> None:
        del data  # the library passes each delivery's data by name; only the topic is kept
        self._received.put_nowait(topic)

    async def subscribe(self, topic: str) -> bool:
        """Subscribe to one more topic; True when the server accepted it."""
        # The library annotates a callback as a Coroutine; it takes a coroutine function.
        callback = cast("Coroutine[Any, Any, None]", self.record)
        response = await self.client.subscribe(topic, callback)
        accepted = response.result
        assert isinstance(accepted, bool)
        return accepted

    async def topics_up_to(self, *last_topics: str) -> list[str]:
        """The topics delivered to this peer, in order, until each of ``last_topics`` came."""
        topics: list[str] = []
        while not set(last_topics).issubset(topics):
            topics.append(await asyncio.wait_for(self._received.get(), TIMEOUT))
        return topics


@contextlib.asynccontextmanager
async def _peer(host: str, token: str, topics: Iterable[str] = ()) -> AsyncGenerator[_Peer]:
    """A peer with ``token``, subscribed to ``topics`` in one call."""
    peer = _Peer(host, token, topics)
    async with peer.client:
        await _wait_for(lambda: peer.connections > 0)
        yield peer


async def _publish(pubsub: PubSub, *topics: str) -> None:
    """Publish each topic, in order, the way the server's own code does."""
    for topic in topics:
        await pubsub.endpoint.publish([topic], {"topic": topic})


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered")
async def test_a_subscribe_to_another_scopes_topics_is_refused() -> None:
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        token = _token(allowed_scopes=["tenant-a"])
        async with _peer(host, token) as peer:
            assert await peer.subscribe(B_POLICY) is False
            assert await peer.subscribe(B_DATA) is False
            assert await peer.subscribe(A_DATA) is True
            await _publish(pubsub, B_POLICY, B_DATA, A_DATA)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered")
async def test_one_foreign_topic_refuses_the_whole_subscription() -> None:
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        token = _token(allowed_scopes=["tenant-a"])
        # A client sends its topics in one subscribe call when it connects.
        async with _peer(host, token, [A_POLICY, A_DATA, B_DATA]) as peer:
            sentinel = "tenant-a:data:sentinel"
            assert await peer.subscribe(sentinel) is True
            await _publish(pubsub, A_POLICY, A_DATA, B_DATA, sentinel)
            assert await peer.topics_up_to(sentinel) == [sentinel]


@pytest.mark.asyncio
async def test_a_publish_on_another_scopes_topics_is_refused() -> None:
    """The server closes the publishing peer's connection; the peer connects again by itself."""
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="datasource"), [A_DATA, B_DATA]) as listener,
    ):
        token = _token(allowed_scopes=["tenant-a"])
        async with _peer(host, token) as publisher:
            assert publisher.channel is not None
            with pytest.raises(RpcChannelClosedException):
                await publisher.channel.other.publish(topics=[B_DATA], data={})
            await _wait_for(lambda: publisher.connections == 2)
            accepted = _response(await publisher.client.publish([A_DATA], {}))
        assert accepted.result is True
        assert await listener.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
async def test_a_datasource_tokens_scopes_limit_its_publishes() -> None:
    """An ``allowed_scopes`` claim on a datasource token keeps its publishes to its scopes' topics.

    The server closes the connection of a peer that publishes on another
    scope's.
    """
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(peer_type="datasource"), [A_DATA, B_DATA]) as listener,
    ):
        token = _token(peer_type="datasource", allowed_scopes=["tenant-a"])
        async with _peer(host, token) as publisher:
            assert publisher.channel is not None
            with pytest.raises(RpcChannelClosedException):
                await publisher.channel.other.publish(topics=[B_DATA], data={})
            await _wait_for(lambda: publisher.connections == 2)
            accepted = _response(await publisher.client.publish([A_DATA], {}))
        assert accepted.result is True
        assert await listener.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered", "scopes_on")
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "client"}, {"client_id": "client-1"}],
    ids=["client", "no peer_type"],
)
async def test_an_unscoped_token_may_not_subscribe_to_a_scopes_topics(claims: JWTClaims) -> None:
    """A listener token cannot connect to /ws at all (ws_listener_token_test.py)."""
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _peer(host, _token(**claims)) as peer:
        assert await peer.subscribe(A_POLICY) is False
        assert await peer.subscribe(B_DATA) is False
        assert await peer.subscribe("policy_data") is True
        assert await peer.subscribe("policy:.") is True
        await _publish(pubsub, A_POLICY, B_DATA, "policy:.", "policy_data")
        assert await peer.topics_up_to("policy_data") == [
            "policy:.",
            "policy_data",
        ]
    assert not {A_POLICY, B_DATA} & _subscribed(pubsub)


def _log_as_a_running_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Log the pub/sub library's lines as a running server does.

    See test_a_running_server_drops_a_peer_whose_call_is_refused.
    """
    monkeypatch.setattr(logging, "raiseExceptions", False)
    server_logger = logging.getLogger(PUBSUB_SERVER_LOGGER)
    monkeypatch.setattr(server_logger, "handlers", [InterceptHandler()])


@pytest.mark.asyncio
@pytest.mark.usefixtures("scopes_on")
async def test_a_running_server_drops_an_unscoped_peer_subscribing_to_a_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same close-and-warn as any other refused subscribe.

    See test_a_running_server_drops_a_peer_whose_call_is_refused.
    """
    _log_as_a_running_server(monkeypatch)
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _peer(host, _token(peer_type="client")) as peer:
        assert peer.channel is not None
        with capture_logs() as logs, pytest.raises(RpcChannelClosedException):
            await peer.channel.other.subscribe(topics=["policy_data", A_DATA])
        await _wait_for(lambda: peer.connections == 2)
        assert not {"policy_data", A_DATA} & _subscribed(pubsub)
    (line,) = [line for line in logs.text if "Refused" in line]
    assert "WARNING" in line
    assert f"['{A_DATA}']" in line


# Topics an unscoped opal-client may hold in OPAL_DATA_TOPICS, shaped like scope
# "tenant"'s and scope "team"'s.
SCOPE_SHAPED_TOPICS = ["tenant:data:users", "team:policy:app"]

SERVED = "served"
REFUSED = "refused"

# Whether a subscribe to SCOPE_SHAPED_TOPICS is served, by the token the peer
# connects with, on a server without scopes and on one with scopes. A listener
# token cannot connect to /ws in either mode (ws_listener_token_test.py).
TOKEN_MATRIX = [
    # (token, its claims, without scopes, with scopes)
    ("client", {"peer_type": "client"}, SERVED, REFUSED),
    ("no peer_type", {"client_id": "client-1"}, SERVED, REFUSED),
    ("peer_type null", {"peer_type": None}, SERVED, REFUSED),
    ("peer_type Datasource", {"peer_type": "Datasource"}, SERVED, REFUSED),
    ("peer_type a list", {"peer_type": ["datasource"]}, SERVED, REFUSED),
    ("peer_type a number", {"peer_type": 7}, SERVED, REFUSED),
    ("datasource", {"peer_type": "datasource"}, SERVED, SERVED),
    (
        "datasource with both scopes",
        {"peer_type": "datasource", "allowed_scopes": ["tenant", "team"]},
        SERVED,
        SERVED,
    ),
    (
        "datasource with one scope",
        {"peer_type": "datasource", "allowed_scopes": ["tenant"]},
        REFUSED,
        REFUSED,
    ),
    (
        "client with both scopes",
        {"peer_type": "client", "allowed_scopes": ["tenant", "team"]},
        SERVED,
        SERVED,
    ),
    (
        "client with one scope",
        {"peer_type": "client", "allowed_scopes": ["tenant"]},
        REFUSED,
        REFUSED,
    ),
    (
        "client with no scopes",
        {"peer_type": "client", "allowed_scopes": []},
        REFUSED,
        REFUSED,
    ),
    (
        "allowed_scopes not a list",
        {"peer_type": "client", "allowed_scopes": "tenant"},
        REFUSED,
        REFUSED,
    ),
]


def _token_matrix_cases(outcome: str) -> list[object]:
    """The (scopes, claims) cases of TOKEN_MATRIX whose subscribe is ``outcome``, one per mode."""
    cases: list[object] = []
    for name, claims, without_scopes, with_scopes in TOKEN_MATRIX:
        for scopes, mode, expected in [
            (False, "without scopes", without_scopes),
            (True, "with scopes", with_scopes),
        ]:
            if expected == outcome:
                cases.append(pytest.param(scopes, claims, id=f"{mode}, {name}"))
    return cases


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
@pytest.mark.parametrize(("scopes", "claims"), _token_matrix_cases(SERVED))
async def test_a_token_is_served_scope_shaped_topics(
    monkeypatch: pytest.MonkeyPatch, *, scopes: bool, claims: JWTClaims
) -> None:
    """A token is served topics shaped like a scope's where its scopes allow them.

    A server without scopes publishes on no scope's topics, so a topic
    shaped like one is an ordinary topic there, as in 0.9. In both modes a
    ``datasource`` token without an ``allowed_scopes`` claim may subscribe to
    any scope's topics, and a token with the claim to its own scopes'.
    """
    _log_as_a_running_server(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _peer(host, _token(**claims)) as peer:
        for topic in SCOPE_SHAPED_TOPICS:
            assert await peer.subscribe(topic) is True
        await _publish(pubsub, *SCOPE_SHAPED_TOPICS)
        assert await peer.topics_up_to(*SCOPE_SHAPED_TOPICS) == SCOPE_SHAPED_TOPICS
        assert peer.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("scopes", "claims"), _token_matrix_cases(REFUSED))
async def test_a_token_is_refused_scope_shaped_topics(
    monkeypatch: pytest.MonkeyPatch, *, scopes: bool, claims: JWTClaims
) -> None:
    """The subscribe is refused whole and the server closes the connection.

    The peer connects again by itself.
    """
    _log_as_a_running_server(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host, _peer(host, _token(**claims)) as peer:
        await _refused_subscribe(peer, SCOPE_SHAPED_TOPICS)
        assert not set(SCOPE_SHAPED_TOPICS) & _subscribed(pubsub)


BOTH_MODES = pytest.mark.parametrize("scopes", [False, True], ids=["without scopes", "with scopes"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered")
@BOTH_MODES
async def test_a_scoped_token_is_held_to_its_scopes_in_both_modes(
    monkeypatch: pytest.MonkeyPatch, *, scopes: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(allowed_scopes=["tenant-a"])) as peer,
    ):
        await _refused_subscribe(peer, ["policy_data"])
        assert await peer.subscribe(B_DATA) is False
        assert await peer.subscribe("tenant:data:users") is False
        assert await peer.subscribe(A_DATA) is True
        await _publish(pubsub, B_DATA, "tenant:data:users", "policy_data", A_DATA)
        assert await peer.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
@BOTH_MODES
@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client"},
        {"peer_type": "client", "allowed_scopes": ["tenant"]},
        {"peer_type": "datasource", "allowed_scopes": ["tenant"]},
        {"peer_type": "Datasource"},
    ],
    ids=["unscoped", "scoped", "scoped datasource", "peer_type Datasource"],
)
async def test_the_webhook_topic_is_refused_in_both_modes(
    monkeypatch: pytest.MonkeyPatch, *, scopes: bool, claims: JWTClaims
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    pubsub = _pubsub()
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    async with _serving(_app(pubsub)) as host, _peer(host, _token(**claims)) as peer:
        await _refused_subscribe(peer, [webhook])
        assert webhook not in _subscribed(pubsub)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client"},
        {"client_id": "client-1"},
        {"peer_type": "Datasource"},
        {"peer_type": ["datasource"]},
    ],
    ids=["client", "no peer_type", "peer_type Datasource", "peer_type a list"],
)
async def test_without_scopes_an_unscoped_token_still_may_not_publish(
    monkeypatch: pytest.MonkeyPatch, claims: JWTClaims
) -> None:
    """Publishing on a topic shaped like a scope's needs a datasource token there too.

    The server closes the publishing peer's connection.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    topic, sentinel = SCOPE_SHAPED_TOPICS
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        listener_token = _token(peer_type="datasource")
        async with _peer(host, listener_token, [topic, sentinel]) as listener:
            async with _peer(host, _token(**claims)) as publisher:
                assert publisher.channel is not None
                with pytest.raises(RpcChannelClosedException):
                    await publisher.channel.other.publish(topics=[topic], data={})
                await _wait_for(lambda: publisher.connections == 2)
            await _publish(pubsub, sentinel)
            assert await listener.topics_up_to(sentinel) == [sentinel]


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered", "scopes_on")
@pytest.mark.parametrize(
    "token", [_token(peer_type="client"), "not-a-token"], ids=["client", "garbage"]
)
async def test_with_authentication_off_any_peer_may_subscribe_to_a_scopes_topics(
    token: str,
) -> None:
    """On a server with scopes and authentication off, any peer may use a scope's topics.

    On a server with scopes: without them no token is held to a scope's
    topics (test_a_token_is_served_scope_shaped_topics).
    """
    pubsub = _pubsub_without_auth()
    async with _serving(_app(pubsub)) as host, _peer(host, token) as peer:
        assert await peer.subscribe(A_POLICY) is True
        assert await peer.subscribe(B_DATA) is True
        await _publish(pubsub, A_POLICY, B_DATA)
        assert await peer.topics_up_to(B_DATA) == [A_POLICY, B_DATA]


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered")
async def test_permitted_topics_still_applies_to_a_scoped_token() -> None:
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        token = _token(allowed_scopes=["tenant-a"], permitted_topics=[A_DATA])
        async with _peer(host, token) as peer:
            assert await peer.subscribe(A_POLICY) is False
            assert await peer.subscribe(A_DATA) is True
            await _publish(pubsub, A_POLICY, A_DATA)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered")
async def test_a_subscribe_to_the_purge_channel_stays_refused_to_a_datasource_token() -> None:
    """The notifier's own restriction refuses a datasource token the purge channel.

    A ``datasource`` token without ``allowed_scopes`` passes every other
    subscribe check; the notifier's own restriction refuses it the purge
    channel.
    """
    pubsub = _pubsub()
    async with _serving(_app(pubsub)) as host:
        purge_channel = opal_server_config.SCOPES_PURGE_CHANNEL
        async with _peer(host, _token(peer_type="datasource")) as peer:
            assert await peer.subscribe(purge_channel) is False
            assert purge_channel not in _subscribed(pubsub)


@pytest.mark.asyncio
async def test_a_running_server_drops_a_peer_whose_call_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running server closes the connection of a peer whose call it refuses.

    Under the log intercept a running server installs, the library's log
    line for the refusal raises. The peer gets no subscription, and the
    server's warning names the topic.
    """
    # Errors in the other handlers print, as in a running server.
    monkeypatch.setattr(logging, "raiseExceptions", False)
    server_logger = logging.getLogger(PUBSUB_SERVER_LOGGER)
    monkeypatch.setattr(server_logger, "handlers", [InterceptHandler()])
    pubsub = _pubsub()
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(allowed_scopes=["tenant-a"])) as peer,
    ):
        assert peer.channel is not None
        with capture_logs() as logs, pytest.raises(RpcChannelClosedException):
            await peer.channel.other.subscribe(topics=[B_DATA])
        await _wait_for(lambda: peer.connections == 2)
        assert B_DATA not in _subscribed(pubsub)
    assert [line for line in logs.text if "Refused" in line and B_DATA in line]


@pytest.mark.asyncio
@pytest.mark.usefixtures("refusals_are_answered")
async def test_the_broadcaster_relays_scope_updates_between_workers() -> None:
    """Worker 2's publish reaches a scoped client on worker 1 through the broadcaster.

    The broadcaster's subscribe and relay carry no channel.
    """
    bus = InMemoryBackbone()
    worker_1 = _pubsub(broadcaster_uri="memory://")
    worker_2 = _pubsub(broadcaster_uri="memory://")
    for worker in (worker_1, worker_2):
        assert worker.broadcaster is not None
        worker.broadcaster._broadcast_type = bus.factory
    async with _serving(_app(worker_1)) as host:
        token = _token(allowed_scopes=["tenant-a"])
        async with _peer(host, token, [A_POLICY, A_DATA]) as peer:
            assert await peer.subscribe(B_DATA) is False
            await _wait_for(lambda: bus.subscriber_count() >= 1)
            async with ScopedServerSideTopicPublisher(worker_2.endpoint, "tenant-b") as publisher:
                await publisher.publish(["data:policy_data"], {})
            async with ScopedServerSideTopicPublisher(worker_2.endpoint, "tenant-a") as publisher:
                await publisher.publish(["policy:.", "data:policy_data"], {})
            # The receiving worker relays each broadcast in a task of its own,
            # so the two may arrive in either order.
            assert sorted(await peer.topics_up_to(A_POLICY, A_DATA)) == [
                A_DATA,
                A_POLICY,
            ]


def _response(published: object) -> RpcResponse[bool]:
    """What ``PubSubClient.publish`` returns: the server's response, which it annotates as bool."""
    return cast("RpcResponse[bool]", published)


def _subscribed(pubsub: PubSub) -> set[str]:
    """Every topic the server accepted a subscription to."""
    topics: set[str] = set()
    for client in pubsub.client_tracker.clients().values():
        topics.update(client.subscribed_topics)
    return topics


async def _wait_for(predicate: Callable[[], object], within: float = TIMEOUT) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not predicate():
        if loop.time() > deadline:
            msg = "condition not met within timeout"
            raise AssertionError(msg)
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_scoped_opal_client_gets_its_scopes_policy_and_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pubsub = _pubsub()
    app = _app(pubsub)
    bundles_served: list[str] = []
    second_bundle_served = asyncio.Event()

    @app.get("/scopes/{scope_id}/policy", response_model=None)
    async def scope_policy(scope_id: str) -> dict[str, Any]:
        bundles_served.append(scope_id)
        if len(bundles_served) == 2:
            second_bundle_served.set()
        return PolicyBundle(
            manifest=[],
            hash=f"hash-{len(bundles_served)}",
            data_modules=[],
            policy_modules=[],
        ).model_dump()

    @app.get("/fetchable/{scope_id}", response_model=None)
    async def fetchable(scope_id: str) -> dict[str, str]:
        return {"scope": scope_id}

    async with _serving(app) as host:
        token = _token(allowed_scopes=["tenant-a"])
        monkeypatch.setattr(opal_client_config, "SCOPE_ID", "tenant-a")
        monkeypatch.setattr(opal_client_config, "SERVER_URL", f"http://{host}")
        monkeypatch.setattr(opal_client_config, "CLIENT_TOKEN", token)
        # the data entry is on this test's server, on the loopback address
        monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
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
            await _wait_for(lambda: {A_POLICY, A_DATA} <= _subscribed(pubsub))
            await _wait_for(lambda: bundles_served == ["tenant-a"])
            async with ScopedServerSideTopicPublisher(pubsub.endpoint, "tenant-a") as publisher:
                await publisher.publish(
                    ["policy:."],
                    PolicyUpdateMessage(
                        old_policy_hash="hash-1",
                        new_policy_hash="hash-2",
                        changed_directories=["."],
                    ).model_dump(),
                )
            await asyncio.wait_for(second_bundle_served.wait(), TIMEOUT)

            update = DataUpdate(
                entries=[
                    DataSourceEntry(
                        url=f"http://{host}/fetchable/tenant-a",
                        topics=[A_DATA],
                        dst_path="/scoped",
                    )
                ]
            )
            async with ServerSideTopicPublisher(pubsub.endpoint) as publisher:
                await DataUpdatePublisher(publisher).publish_data_updates(update)
            await asyncio.wait_for(store.wait_for_data(), TIMEOUT)
            assert await store.get_data("/scoped") == {"scope": "tenant-a"}
        finally:
            await data_updater.stop()
            await policy_updater.stop()
