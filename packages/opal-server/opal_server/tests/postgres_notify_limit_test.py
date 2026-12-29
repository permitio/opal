"""On a Postgres backbone, a broadcast too big for NOTIFY is caught before it is sent.

Postgres's NOTIFY takes a payload shorter than 8000 bytes, so on a Postgres
``OPAL_BROADCAST_URI`` a bigger broadcast never reaches the other workers
and pods: their clients miss the update. Postgres refuses it, and the
broadcaster drops it with a WARNING naming its topics and size, and sends the
next. The data update routes check first:
``POST /data/config`` and ``POST /scopes/{scope_id}/data/update`` answer 413
naming the size and the limit, with nothing published. ``PUT /scopes``
still stores and syncs the scope, with an ERROR, and does not publish its
data update: the scope's clients get its data entries when they connect.
A data update published over ``/ws``, by any token (a scoped one on its own
scopes' topics too) or by any peer with authentication off, is refused the
same way before any client gets it, and the server closes the peer's
connection. Other backbones, and a server without one, are not affected.

Each topic of a data update is sent, in a broadcast of its own, only the
update's entries on it, so each such part is measured: an update whose
parts each fit is published, and one with a part too big is refused whole.

``OPAL_BROADCAST_RECONNECT_ENABLED`` has no effect since 0.10.1: set to false, it
logs a WARNING at start.
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast, override

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import TopicList
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_rpc import RpcRefusedError
from fastapi_websocket_rpc.rpc_channel import RpcChannel
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataUpdate, ServerDataSourceConfig
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import TopicPublisher
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import (
    DataUpdatePublisher,
    json_size,
    largest_broadcast_bytes,
)
from opal_server.pubsub import PubSub
from opal_server.tests import scope_routes_allowed_scopes_test
from opal_server.tests.pg_like_backbone import (
    PG_NOTIFY_MAX_PAYLOAD,
    PgLikeBackbone,
    PgLikeChannel,
)
from opal_server.tests.pubsub_topic_limits_test import _FakePeerChannel
from opal_server.tests.scope_routes_allowed_scopes_test import _Server
from opal_server.tests.scoped_topic_subscriptions_test import (
    _pubsub,
    _pubsub_without_auth,
    _wait_for,
)

# The scope route tests' autouse fixture: pytest applies it to the tests here too.
_isolated = scope_routes_allowed_scopes_test._isolated

POSTGRES = "postgres://opal:secret@db:5432/opal"
_HEADERS = {"Authorization": "Bearer token"}
_TOO_BIG = "too big for Postgres's NOTIFY"


class _Authenticator:
    enabled = True

    def __call__(self) -> dict[str, Any]:
        return {"peer_type": "datasource"}


class _Recorder(TopicPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.published: list[tuple[list[str], Any]] = []

    @override
    async def publish(self, topics: TopicList, data: object = None) -> None:
        self.published.append((sorted(topics), data))


def _update(pad: int, topic: str = "policy_data") -> dict[str, Any]:
    return {
        "entries": [
            {
                "url": "",
                "topics": [topic],
                "dst_path": "/x",
                "data": {"pad": "x" * pad},
            }
        ],
        "reason": "test",
    }


def _on_topics(pads: dict[str, int]) -> dict[str, Any]:
    """A data update with an entry on each topic of ``pads``, carrying that many bytes.

    A data update with an entry on each topic of ``pads``, at
    ``/<topic>``, carrying that many bytes of inline data.
    """
    return {
        "entries": [
            {
                "url": "",
                "topics": [topic],
                "dst_path": f"/{topic}",
                "data": {"pad": "x" * pad},
            }
            for topic, pad in pads.items()
        ],
        "reason": "test",
    }


def _post(update: dict[str, Any]) -> tuple[httpx2.Response, _Recorder]:
    recorder = _Recorder()
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(recorder),
            ServerDataSourceConfig(config={"entries": []}),
            cast(JWTAuthenticator, _Authenticator()),
        )
    )
    response = TestClient(app).post(
        opal_server_config.DATA_CONFIG_ROUTE, json=update, headers=_HEADERS
    )
    return response, recorder


def _put_scope_body() -> dict[str, Any]:
    """A PUT /scopes body for scope newscope, without data."""
    return {
        "scope_id": "newscope",
        "policy": {
            "source_type": "git",
            "url": "https://git.example.test/policy.git",
            "auth": {"auth_type": "none"},
            "branch": "main",
            "directories": ["."],
            "extensions": [".rego"],
            "manifest": ".manifest",
            "poll_updates": False,
        },
    }


@pytest.fixture
def backbone(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], None]:
    def set_backbone(uri: str | None) -> None:
        monkeypatch.setattr(opal_server_config, "BROADCAST_URI", uri)

    set_backbone(POSTGRES)
    return set_backbone


# --- the data update routes ------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        POSTGRES,
        "postgresql://opal:secret@db:5432/opal",
        "POSTGRES://opal:secret@db:5432/opal",
        # The broadcaster ignores a driver named in the scheme, as SQLAlchemy writes it.
        "postgresql+asyncpg://opal:secret@db:5432/opal",
        "postgres+psycopg://opal:secret@db:5432/opal",
    ],
    ids=["postgres", "postgresql", "upper case", "postgresql+asyncpg", "postgres+psycopg"],
)
def test_a_data_update_too_big_for_notify_is_refused_with_413(
    backbone: Callable[[str | None], None], uri: str
) -> None:
    backbone(uri)
    with capture_records() as logs:
        response, recorder = _post(_update(9000))
    assert response.status_code == 413
    assert recorder.published == []
    detail = response.json()["detail"]
    assert "8000" in detail
    [line] = starting_with(logs.emitted, "A data update on topics")
    assert line["level"].name == "ERROR"
    assert _TOO_BIG in line["message"]
    assert "secret" not in line["message"]


@pytest.mark.usefixtures("backbone")
def test_a_data_update_that_fits_is_published() -> None:
    response, recorder = _post(_update(5000))
    assert response.status_code == 200
    assert len(recorder.published) == 1


@pytest.mark.parametrize("uri", [None, "redis://redis:6379", "kafka://kafka:9092"])
def test_other_backbones_are_not_affected(
    backbone: Callable[[str | None], None], uri: str | None
) -> None:
    backbone(uri)
    response, recorder = _post(_update(9000))
    assert response.status_code == 200
    assert len(recorder.published) == 1


@pytest.mark.usefixtures("backbone")
def test_a_scope_data_update_too_big_for_notify_is_refused_with_413(tmp_path: Path) -> None:
    server = _Server(tmp_path, {"peer_type": "datasource"})
    response = server.client.post("/scopes/acme/data/update", json=_update(9000), headers=_HEADERS)
    assert response.status_code == 413
    assert server.pubsub is not None
    assert server.pubsub.published == []


@pytest.mark.usefixtures("backbone")
def test_put_scopes_stores_and_syncs_but_does_not_publish_too_big_data(tmp_path: Path) -> None:
    server = _Server(tmp_path, {"peer_type": "datasource"})
    body = {**_put_scope_body(), "data": _update(9000)}
    with capture_records() as logs:
        response = server.client.put("/scopes", json=body, headers=_HEADERS)
    assert response.status_code == 201
    assert "newscope" in server.store.records
    assert server.pubsub is not None
    published = [topics for topics, _ in server.pubsub.published]
    assert opal_server_config.POLICY_REPO_WEBHOOK_TOPIC in published
    assert not [t for t in published if isinstance(t, list)]
    [line] = starting_with(logs.emitted, "The data update of scope newscope")
    assert line["level"].name == "ERROR"
    assert _TOO_BIG in line["message"]


# --- an update on several topics: each topic's broadcast -----------------------------


def _entries_by_topics(
    published: list[tuple[list[str], Any]],
) -> list[tuple[list[str], list[str]]]:
    """Each publish's topics and the destinations of the entries it holds."""
    return sorted(
        (sorted(topics), [entry["dst_path"] for entry in data["entries"]])
        for topics, data in published
    )


@pytest.mark.usefixtures("backbone")
def test_a_data_update_whose_parts_fit_notify_is_published() -> None:
    update = _on_topics({"x": 5000, "y": 5000})
    assert len(json.dumps(update)) > PG_NOTIFY_MAX_PAYLOAD

    response, recorder = _post(update)

    assert response.status_code == 200
    assert _entries_by_topics(recorder.published) == [(["x"], ["/x"]), (["y"], ["/y"])]


@pytest.mark.usefixtures("backbone")
@pytest.mark.parametrize(
    "pads", [{"x": 10, "y": 9000}, {"y": 9000, "x": 10}], ids=["last", "first"]
)
def test_a_data_update_with_a_part_too_big_for_notify_publishes_nothing(
    pads: dict[str, int],
) -> None:
    """413 naming the size of the part's broadcast; the ERROR names its topics, not the others'."""
    too_big = largest_broadcast_bytes(DataUpdate.model_validate(_on_topics({"y": 9000})))

    with capture_records() as logs:
        response, recorder = _post(_on_topics(pads))

    assert response.status_code == 413
    assert recorder.published == []
    assert f"is {too_big} bytes" in response.json()["detail"]
    [line] = starting_with(logs.emitted, "A data update on topics")
    assert line["message"].startswith(f"A data update on topics ['y'] is {too_big} bytes")


@pytest.mark.usefixtures("backbone")
def test_put_scopes_publishes_data_whose_parts_fit_notify(tmp_path: Path) -> None:
    server = _Server(tmp_path, {"peer_type": "datasource"})
    body = {**_put_scope_body(), "data": _on_topics({"x": 5000, "y": 5000})}

    with capture_records() as logs:
        response = server.client.put("/scopes", json=body, headers=_HEADERS)

    assert response.status_code == 201
    assert server.pubsub is not None
    data_published = [(t, d) for t, d in server.pubsub.published if isinstance(t, list)]
    assert _entries_by_topics(data_published) == [
        (["newscope:data:x"], ["/x"]),
        (["newscope:data:y"], ["/y"]),
    ]
    assert not starting_with(logs.emitted, "The data update of scope newscope")


# --- the broadcaster ---------------------------------------------------------------


class _MemoryChannel(PgLikeChannel):
    """A Postgres-like backbone on the in-memory broadcaster, whatever the URL says."""

    def __init__(self, _url: str, backbone: PgLikeBackbone) -> None:
        super().__init__("memory://", backbone)


@pytest.mark.asyncio
async def test_the_broadcaster_drops_a_broadcast_the_backbone_refuses_and_sends_the_next(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pub/sub library drops a broadcast that Postgres refuses, with a warning.

    It is not held for a replay, which would be refused again, and the next one goes out.
    """
    pubsub = _pubsub(broadcaster_uri=POSTGRES)
    backbone = PgLikeBackbone()
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    broadcaster._broadcast_type = lambda url: _MemoryChannel(url, backbone)
    caplog.set_level(logging.WARNING, logger="fastapi_ws_rpc")
    await pubsub.endpoint.publish(["t"], {"pad": "x" * 9000})
    await pubsub.endpoint.publish(["t"], {"pad": "x" * 100})
    await _wait_for(lambda: len(backbone.published) == 1)
    [note] = backbone.published
    assert note["data"] == {"pad": "x" * 100}
    [line] = [r.getMessage() for r in caplog.records if "refused a broadcast" in r.getMessage()]
    assert "InvalidParameterValueError" in line
    assert "x" * 100 not in line


# --- /ws: a peer's publish ----------------------------------------------------------

_DATASOURCE = {"peer_type": "datasource"}
_BIG = {"pad": "x" * 9000}
_SMALL = {"pad": "x" * 10}


class _Listener(_FakePeerChannel):
    """A ``/ws`` peer's channel that records the data of each message the server sends it."""

    def __init__(self, channel_id: str) -> None:
        super().__init__(channel_id)
        self.received: list[object] = []

    @override
    async def notify(self, topic: str, data: object) -> None:
        del topic  # what it records is the data
        self.received.append(data)


def _ws_peer(
    pubsub: PubSub, channel: _FakePeerChannel, claims: dict[str, Any]
) -> RpcEventServerMethods:
    """The server's RPC methods as a ``/ws`` peer on ``channel`` calls them.

    The server's RPC methods as a ``/ws`` peer on ``channel``, whose token
    has ``claims``, calls them.
    """
    channel.context["claims"] = claims
    methods = pubsub.endpoint.methods._copy_()
    methods._set_channel_(cast(RpcChannel, channel))
    return methods


async def _listener_on(pubsub: PubSub, topic: str) -> RpcEventServerMethods:
    """A ``/ws`` peer of this worker subscribed to ``topic``."""
    listener = _ws_peer(pubsub, _Listener("listener"), _DATASOURCE)
    assert await listener.subscribe([topic]) is True
    return listener


async def _delivered(pubsub: PubSub, listener: RpcEventServerMethods) -> list[object]:
    """What ``listener`` was sent, once every message is acknowledged."""
    channel = cast(_Listener, listener.channel)
    await _wait_for(lambda: pubsub.notifier.pending(cast(RpcChannel, channel)).messages == 0)
    return channel.received


@pytest.mark.asyncio
@pytest.mark.usefixtures("backbone", "client_publishes_on")
@pytest.mark.parametrize(
    ("auth", "claims", "topic"),
    [
        (True, _DATASOURCE, "t"),
        (False, {}, "t"),
        (True, {"peer_type": "datasource", "allowed_scopes": ["s1"]}, "s1:data:t"),
        (True, {"peer_type": "client", "allowed_scopes": ["s1"]}, "s1:data:t"),
    ],
    ids=["datasource", "auth off", "scoped datasource", "scoped client"],
)
async def test_a_ws_publish_too_big_for_notify_is_refused_before_local_delivery(
    *, auth: bool, claims: dict[str, Any], topic: str
) -> None:
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    listener = await _listener_on(pubsub, topic)
    publisher = _ws_peer(pubsub, _FakePeerChannel("publisher"), claims)

    with capture_records() as logs:
        with pytest.raises(RpcRefusedError) as refusal:
            await publisher.publish([topic], _BIG)
        assert await publisher.publish([topic], _SMALL) is True

    assert await _delivered(pubsub, listener) == [_SMALL]
    # What the peer's connection closes with.
    assert refusal.value.code == 1008
    assert "8000" in refusal.value.reason
    [line] = starting_with(logs.emitted, f"A data update on topics ['{topic}']")
    assert line["level"].name == "ERROR"
    assert _TOO_BIG in line["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", [None, "redis://redis:6379", "kafka://kafka:9092"])
async def test_a_big_ws_datasource_publish_on_other_backbones_is_delivered(
    backbone: Callable[[str | None], None], uri: str | None
) -> None:
    backbone(uri)
    pubsub = _pubsub()
    listener = await _listener_on(pubsub, "t")
    publisher = _ws_peer(pubsub, _FakePeerChannel("publisher"), _DATASOURCE)

    assert await publisher.publish(["t"], _BIG) is True

    assert await _delivered(pubsub, listener) == [_BIG]


@pytest.mark.asyncio
@pytest.mark.usefixtures("backbone")
@pytest.mark.parametrize(
    ("auth", "claims"),
    [(False, {}), (True, {"peer_type": "client"})],
    ids=["auth off", "client token"],
)
async def test_a_big_statistics_record_over_ws_is_not_refused(
    *, auth: bool, claims: dict[str, Any]
) -> None:
    """A big statistics record over ``/ws`` is not refused: it is no data update.

    A client's statistics record names each of its topics; it is no data
    update, and refusing it would close the client's connection each time it
    connects.
    """
    pubsub = _pubsub() if auth else _pubsub_without_auth()
    client = _ws_peer(pubsub, _FakePeerChannel("client"), claims)
    record = {
        "topics": [f"policy_data/tenant-{number:04}" for number in range(400)],
        "client_id": "client",
        "rpc_id": "client",
    }
    assert json_size(record) > PG_NOTIFY_MAX_PAYLOAD

    published = await client.publish([opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL], record)

    assert published is True


# --- OPAL_BROADCAST_RECONNECT_ENABLED=false: accepted, with a WARNING ---------------

_RECONNECT_OFF = "OPAL_BROADCAST_RECONNECT_ENABLED=false has no effect"


def _start_logs(monkeypatch: pytest.MonkeyPatch, *, reconnect: bool) -> list[dict[str, Any]]:
    """What a worker logs as it builds its pub/sub, with the setting on or off."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", reconnect)
    with capture_records() as logs:
        pubsub = _pubsub()
    assert pubsub.broadcaster is not None, "the setting still builds the broadcaster"
    return logs.emitted


@pytest.mark.usefixtures("backbone")
def test_with_reconnect_off_the_server_warns_that_the_setting_has_no_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [line] = starting_with(_start_logs(monkeypatch, reconnect=False), _RECONNECT_OFF)
    assert line["level"].name == "WARNING"
    assert "Remove the setting" in line["message"]


@pytest.mark.usefixtures("backbone")
def test_with_reconnect_on_nothing_is_said_about_it(monkeypatch: pytest.MonkeyPatch) -> None:
    logs = _start_logs(monkeypatch, reconnect=True)
    assert not starting_with(logs, _RECONNECT_OFF)
    assert not [record for record in logs if "NOTIFY" in record["message"]]


# --- what a backend that registers scopes publishes ---------------------------------


def _backend_update() -> DataUpdate:
    """A bulk delta update as a backend that registers scopes publishes it.

    A bulk delta update as a backend that registers scopes publishes it:
    three entries with an API key header, on a sharded scope's data topic, and
    a relay's callback.
    """
    scope = "0123456789abcdef0123456789abcdef"
    url = f"https://api.backend.example/v2/internal/opal_data/{scope}/{scope}/{scope}/relationships"
    entries = [
        {
            "url": url,
            "dst_path": f"/{name}",
            "topics": [f"{scope}:data:policy_data/{scope}?shard_id=12"],
            "config": {"headers": {"Authorization": "Bearer api_key_" + "k" * 80}},
        }
        for name in ("relationships", "role_assignments", "users")
    ]
    callback_jwt = "e" * 40 + "." + "p" * 300 + "." + "s" * 342
    return DataUpdate(
        entries=entries,
        reason="bulk update of relationships",
        callback={
            "callbacks": [
                [
                    "https://relay.backend.example/v2/opal_data_callback",
                    {"headers": {"Authorization": f"Bearer {callback_jwt}"}},
                ]
            ]
        },
    )


def test_a_backends_biggest_updates_stay_far_under_the_notify_limit() -> None:
    update = _backend_update()
    size = largest_broadcast_bytes(update)
    assert size < PG_NOTIFY_MAX_PAYLOAD / 2, size
