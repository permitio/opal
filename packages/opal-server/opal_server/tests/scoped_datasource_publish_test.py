"""A datasource token with an allowed_scopes claim publishes only on its own scopes' topics.

A datasource token with an allowed_scopes claim publishes only on its own
scopes' topics, on every route that publishes.

POST /data/config publishes such a token's update only when every topic of
every entry is one of its scopes' topics (``<scope_id>:data:...`` or
``<scope_id>:policy:...``), and answers 403 otherwise, before it publishes
anything. Over /ws it may publish on its scopes' topics and on the channel
an opal-client reports its connection on, as any other token with the claim
may, and not on the server's own topics (``webhook``) or a topic that
belongs to no scope.

A datasource token without the claim, the way a backend that registers
scopes and regular-mode deployments mint them, publishes as before, and with authentication off
nothing is checked.
"""

import json
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.schemas.data import ServerDataSourceConfig
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from opal_common.topics.publisher import TopicPublisher
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.pubsub import _refuse_publishes_outside_peer_topics
from opal_server.tests.scope_fakes import FixedClaimsAuthenticator as _Authenticator
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    A_POLICY,
    B_DATA,
    B_POLICY,
    _app,
    _peer,
    _publish,
    _pubsub,
    _response,
    _serving,
    _token,
    _wait_for,
)

if TYPE_CHECKING:
    import httpx2
    from fastapi_websocket_pubsub.event_notifier import Subscription
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_common.authentication.types import JWTClaims

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

STATS = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
WEBHOOK = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
_TOKEN = "sentinel-token-value"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}


def _datasource(**claims: Any) -> dict[str, Any]:
    return {"peer_type": "datasource", **claims}


SCOPED = _datasource(allowed_scopes=["tenant-a"])


# --- POST /data/config ----------------------------------------------------------


class _Recorder(TopicPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.published: list[tuple[list[str], Any]] = []

    @override
    async def publish(self, topics: list[str], data: object = None) -> None:
        self.published.append((sorted(topics), data))


def _post(
    claims: dict[str, Any] | None, *entry_topics: list[str] | None
) -> tuple[httpx2.Response, _Recorder]:
    """POST /data/config with one entry per item of ``entry_topics``.

    One entry per item of ``entry_topics`` (a list of topics, or None to
    leave the entry's topics out).
    """
    recorder = _Recorder()
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(recorder),
            ServerDataSourceConfig(config={"entries": []}),
            cast("JWTAuthenticator", _Authenticator(claims)),
        )
    )
    entries = []
    for topics in entry_topics:
        entry: dict[str, Any] = {"url": "https://data.example.test/x", "dst_path": "/x"}
        if topics is not None:
            entry["topics"] = topics
        entries.append(entry)
    response = TestClient(app).post(
        opal_server_config.DATA_CONFIG_ROUTE,
        json={"entries": entries, "reason": "test"},
        headers=_HEADERS,
    )
    return response, recorder


def _warnings(logs: CapturedLogs) -> list[str]:
    records = [json.loads(line)["record"] for line in logs.serialized]
    return [r["message"] for r in records if r["level"]["name"] == "WARNING"]


@pytest.mark.parametrize(
    ("claims", "entry_topics", "published"),
    [
        pytest.param(SCOPED, [[A_DATA]], [[A_DATA]], id="own-data-topic"),
        pytest.param(SCOPED, [[A_POLICY]], [[A_POLICY]], id="own-policy-topic"),
        pytest.param(
            SCOPED,
            [["tenant-a:data:policy_data/users"]],
            [[A_DATA, "tenant-a:data:policy_data/users"]],
            id="own-topic-with-subtopics",
        ),
        pytest.param(
            SCOPED,
            [[A_DATA], ["tenant-a:data:other"]],
            [[A_DATA], ["tenant-a:data:other"]],
            id="several-entries",
        ),
        pytest.param(
            _datasource(allowed_scopes=["tenant-a", "tenant-b"]),
            [[A_DATA, B_DATA]],
            [[A_DATA, B_DATA]],
            id="several-scopes",
        ),
        pytest.param(
            _datasource(allowed_scopes=["org:a"]),
            [["org:a:data:x"]],
            [["org:a:data:x"]],
            id="colon-in-scope-id",
        ),
        pytest.param(SCOPED, [[]], [], id="entry-without-topics"),
        pytest.param(SCOPED, [[A_DATA], []], [[A_DATA]], id="entry-without-topics-beside-one"),
    ],
)
def test_a_scoped_datasource_token_publishes_on_its_own_scopes_topics(
    claims: dict[str, Any], entry_topics: list[list[str] | None], published: list[list[str]]
) -> None:
    """Each publish goes to topics of the token's scopes, with only the entries on all of them.

    Each publish goes to topics of the token's scopes, with only the
    entries on all of them; an entry without topics goes to no topic, as no
    client applies it.
    """
    response, recorder = _post(claims, *entry_topics)

    assert response.status_code == 200, response.text
    assert sorted(topics for topics, _ in recorder.published) == sorted(
        sorted(group) for group in published
    )
    for topics, payload in recorder.published:
        assert payload["entries"]
        for entry in payload["entries"]:
            assert set(topics) <= set(entry["topics"])


@pytest.mark.parametrize(
    ("claims", "entry_topics", "refused"),
    [
        pytest.param(SCOPED, [[B_DATA]], [B_DATA], id="other-scope-data"),
        pytest.param(SCOPED, [[B_POLICY]], [B_POLICY], id="other-scope-policy"),
        pytest.param(SCOPED, [["policy_data"]], ["policy_data"], id="no-scope"),
        pytest.param(SCOPED, [None], ["policy_data"], id="default-topic"),
        pytest.param(SCOPED, [[WEBHOOK]], [WEBHOOK], id="webhook"),
        pytest.param(SCOPED, [[STATS]], [STATS], id="statistics-channel"),
        pytest.param(SCOPED, [[A_DATA, B_DATA]], [B_DATA], id="one-topic-outside"),
        pytest.param(SCOPED, [[A_DATA], [B_DATA]], [B_DATA], id="one-entry-outside"),
        pytest.param(
            SCOPED,
            [["tenant-a-2:data:policy_data"]],
            ["tenant-a-2:data:policy_data"],
            id="scope-id-prefix",
        ),
        pytest.param(
            SCOPED,
            [["tenant-a:data:x:data:y"]],
            ["tenant-a:data:x:data:y"],
            id="topic-two-scopes-could-own",
        ),
        pytest.param(
            _datasource(allowed_scopes=["org"]),
            [["org:a:data:x"]],
            ["org:a:data:x"],
            id="colon-prefix-listed",
        ),
        pytest.param(_datasource(allowed_scopes=[]), [[A_DATA]], [A_DATA], id="empty-list"),
    ],
)
def test_a_scoped_datasource_token_may_not_publish_outside_its_scopes(
    claims: dict[str, Any], entry_topics: list[list[str] | None], refused: list[str]
) -> None:
    with capture_logs() as logs:
        response, recorder = _post(claims, *entry_topics)

    assert response.status_code == 403, response.text
    assert recorder.published == []
    detail = response.json()["detail"]
    assert "POST /scopes/{scope_id}/data/update" in detail
    (warning,) = [w for w in _warnings(logs) if "Refused a data update" in w]
    for topic in refused:
        assert repr(topic) in warning
        assert repr(topic) in detail
    assert _TOKEN not in logs.combined


@pytest.mark.parametrize("claim", ["tenant-a", {"tenant-a": True}, None], ids=repr)
def test_a_claim_that_is_not_a_list_is_refused(claim: object) -> None:
    with capture_logs() as logs:
        response, recorder = _post(_datasource(allowed_scopes=claim), [A_DATA])

    assert response.status_code == 403, response.text
    assert recorder.published == []
    assert any("allowed_scopes claim is not a list" in w for w in _warnings(logs))


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_datasource(), id="datasource-without-claim"),
        pytest.param(None, id="auth-disabled"),
    ],
)
@pytest.mark.parametrize(
    "topics", [["policy_data"], [B_DATA], [A_DATA, B_POLICY], [WEBHOOK]], ids=repr
)
def test_a_token_without_the_claim_publishes_as_before(
    claims: dict[str, Any] | None, topics: list[str]
) -> None:
    response, recorder = _post(claims, topics)

    assert response.status_code == 200, response.text
    assert [published for published, _ in recorder.published] == [sorted(topics)]


def test_a_client_token_with_scopes_is_still_refused_as_before() -> None:
    response, recorder = _post({"peer_type": "client", "allowed_scopes": ["tenant-a"]})

    assert response.status_code == 401
    assert recorder.published == []


def test_permitted_topics_still_applies_to_a_scoped_datasource_token() -> None:
    claims = _datasource(allowed_scopes=["tenant-a"], permitted_topics=[A_POLICY])

    response, recorder = _post(claims, [A_DATA])

    assert response.status_code == 401
    assert recorder.published == []


# --- /ws ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "topics", [[A_DATA], [A_POLICY], [STATS], [A_DATA, A_POLICY, STATS], []], ids=repr
)
def test_over_ws_a_scoped_datasource_token_may_publish_on_its_scopes_topics(
    topics: list[str],
) -> None:
    _refuse_publishes_outside_peer_topics(topics, SCOPED)


@pytest.mark.parametrize(
    "topics",
    [
        [WEBHOOK],
        ["policy_data"],
        ["policy:."],
        [B_DATA],
        [A_DATA, WEBHOOK],
        [opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL],
        [opal_server_config.STATISTICS_STATE_SYNC_CHANNEL],
        [opal_server_config.BROADCAST_KEEPALIVE_TOPIC],
    ],
    ids=repr,
)
@pytest.mark.parametrize(
    "claims",
    [
        SCOPED,
        _datasource(allowed_scopes=[]),
        _datasource(allowed_scopes="tenant-a"),
        _datasource(allowed_scopes=None),
    ],
    ids=repr,
)
def test_over_ws_a_scoped_datasource_token_may_not_publish_elsewhere(
    topics: list[str], claims: JWTClaims
) -> None:
    with capture_logs() as logs, pytest.raises(Unauthorized):
        _refuse_publishes_outside_peer_topics(topics, claims)
    (line,) = [line for line in logs.text if "Refused a pub/sub publish" in line]
    assert "WARNING" in line


@pytest.mark.asyncio
async def test_a_scoped_datasource_token_may_not_request_a_sync_over_ws() -> None:
    """A publish on ``webhook`` asks the server to sync scopes; the server refuses it.

    A publish on ``webhook`` asks the server to sync scopes; the server
    refuses it and closes the peer's connection.

    A publish on its own scope's topic is still delivered, and a
    datasource token without the claim still requests a sync.
    """
    pubsub = _pubsub()
    syncs: list[object] = []

    async def record_sync(_subscription: Subscription, data: object) -> None:
        syncs.append(data)

    await pubsub.endpoint.subscribe([WEBHOOK], record_sync)
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(**_datasource()), [A_DATA]) as listener,
    ):
        async with _peer(host, _token(**SCOPED)) as publisher:
            assert publisher.channel is not None
            with pytest.raises(RpcChannelClosedException):
                await publisher.channel.other.publish(
                    topics=[WEBHOOK], data={"scope_id": "tenant-b"}
                )
            await _wait_for(lambda: publisher.connections == 2)
            accepted = await publisher.client.publish([A_DATA], {})
            assert _response(accepted).result is True
            assert await listener.topics_up_to(A_DATA) == [A_DATA]
        assert syncs == []

        async with _peer(host, _token(**_datasource())) as unscoped:
            accepted = await unscoped.client.publish([WEBHOOK], {"scope_id": "tenant-b"})
            assert _response(accepted).result is True
            await _wait_for(lambda: syncs == [{"scope_id": "tenant-b"}])
        await _publish(pubsub, A_DATA)
        assert await listener.topics_up_to(A_DATA) == [A_DATA]
