"""On a Postgres backbone, a broadcast too big for NOTIFY is caught before it
is sent.

Postgres's NOTIFY takes a payload shorter than 8000 bytes, so on a Postgres
``OPAL_BROADCAST_URI`` a bigger broadcast never reaches the other workers
and pods: their clients miss the update. The broadcaster now measures each
broadcast before it sends it and drops one of 8000 bytes or more with an
ERROR naming its size and the limit. The data update routes check first:
``POST /data/config`` and ``POST /scopes/{scope_id}/data/update`` answer 413
naming the size and the limit, with nothing published. ``PUT /scopes``
still stores and syncs the scope, with an ERROR, and does not publish its
data update: the scope's clients get its data entries when they connect.
Other backbones, and a server without one, are not affected.

Each topic of a data update is sent, in a broadcast of its own, only the
update's entries on it, so each such part is measured: an update whose
parts each fit is published, and one with a part too big is refused whole.
"""

import json
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.data import DataUpdate, ServerDataSourceConfig
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import TopicPublisher
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import (
    DataUpdatePublisher,
    largest_broadcast_bytes,
)
from opal_server.tests.broadcast_replay_buffer_test import (
    PG_NOTIFY_MAX_PAYLOAD,
    _Backbone,
    _PgLikeChannel,
)
from opal_server.tests.scope_routes_allowed_scopes_test import (  # noqa: F401
    _isolated,
    _Server,
)
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

POSTGRES = "postgres://opal:secret@db:5432/opal"
_HEADERS = {"Authorization": "Bearer token"}
_TOO_BIG = "too big for Postgres's NOTIFY"


class _Authenticator:
    enabled = True

    def __call__(self) -> Dict[str, Any]:
        return {"peer_type": "datasource"}


class _Recorder(TopicPublisher):
    def __init__(self) -> None:
        super().__init__()
        self.published: List[Tuple[List[str], Any]] = []

    async def publish(self, topics, data=None) -> None:
        self.published.append((sorted(topics), data))


def _update(pad: int, topic: str = "policy_data") -> dict:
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


def _on_topics(pads: Dict[str, int]) -> dict:
    """A data update with an entry on each topic of ``pads``, at
    ``/<topic>``, carrying that many bytes of inline data."""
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


def _post(update: dict) -> Tuple[Any, _Recorder]:
    recorder = _Recorder()
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(recorder),
            ServerDataSourceConfig(config={"entries": []}),
            _Authenticator(),
        )
    )
    response = TestClient(app).post(
        opal_server_config.DATA_CONFIG_ROUTE, json=update, headers=_HEADERS
    )
    return response, recorder


def _put_scope_body() -> dict:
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
def backbone(monkeypatch):
    def set_backbone(uri: Optional[str]) -> None:
        monkeypatch.setattr(opal_server_config, "BROADCAST_URI", uri)

    set_backbone(POSTGRES)
    return set_backbone


# --- the data update routes ------------------------------------------------------


@pytest.mark.usefixtures("backbone")
def test_a_data_update_too_big_for_notify_is_refused_with_413():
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
def test_a_data_update_that_fits_is_published():
    response, recorder = _post(_update(5000))
    assert response.status_code == 200
    assert len(recorder.published) == 1


@pytest.mark.parametrize("uri", [None, "redis://redis:6379", "kafka://kafka:9092"])
def test_other_backbones_are_not_affected(backbone, uri):
    backbone(uri)
    response, recorder = _post(_update(9000))
    assert response.status_code == 200
    assert len(recorder.published) == 1


@pytest.mark.usefixtures("backbone")
def test_a_scope_data_update_too_big_for_notify_is_refused_with_413(tmp_path):
    server = _Server(tmp_path, {"peer_type": "datasource"})
    response = server.client.post(
        "/scopes/acme/data/update", json=_update(9000), headers=_HEADERS
    )
    assert response.status_code == 413
    assert server.pubsub.published == []


@pytest.mark.usefixtures("backbone")
def test_put_scopes_stores_and_syncs_but_does_not_publish_too_big_data(tmp_path):
    server = _Server(tmp_path, {"peer_type": "datasource"})
    body = {**_put_scope_body(), "data": _update(9000)}
    with capture_records() as logs:
        response = server.client.put("/scopes", json=body, headers=_HEADERS)
    assert response.status_code == 201
    assert "newscope" in server.store.records
    published = [topics for topics, _ in server.pubsub.published]
    assert opal_server_config.POLICY_REPO_WEBHOOK_TOPIC in published
    assert not [t for t in published if isinstance(t, list)]
    [line] = starting_with(logs.emitted, "The data update of scope newscope")
    assert line["level"].name == "ERROR"
    assert _TOO_BIG in line["message"]


# --- an update on several topics: each topic's broadcast -----------------------------


def _entries_by_topics(published: List[Tuple[List[str], Any]]) -> list:
    """Each publish's topics and the destinations of the entries it holds."""
    return sorted(
        (sorted(topics), [entry["dst_path"] for entry in data["entries"]])
        for topics, data in published
    )


@pytest.mark.usefixtures("backbone")
def test_a_data_update_whose_parts_fit_notify_is_published():
    update = _on_topics({"x": 5000, "y": 5000})
    assert len(json.dumps(update)) > PG_NOTIFY_MAX_PAYLOAD

    response, recorder = _post(update)

    assert response.status_code == 200
    assert _entries_by_topics(recorder.published) == [(["x"], ["/x"]), (["y"], ["/y"])]


@pytest.mark.usefixtures("backbone")
@pytest.mark.parametrize(
    "pads", [{"x": 10, "y": 9000}, {"y": 9000, "x": 10}], ids=["last", "first"]
)
def test_a_data_update_with_a_part_too_big_for_notify_publishes_nothing(pads):
    """413 naming the size of the part's broadcast; the ERROR names its
    topics, not the others'."""
    too_big = largest_broadcast_bytes(
        DataUpdate.model_validate(_on_topics({"y": 9000}))
    )

    with capture_records() as logs:
        response, recorder = _post(_on_topics(pads))

    assert response.status_code == 413
    assert recorder.published == []
    assert f"is {too_big} bytes" in response.json()["detail"]
    [line] = starting_with(logs.emitted, "A data update on topics")
    assert line["message"].startswith(
        f"A data update on topics ['y'] is {too_big} bytes"
    )


@pytest.mark.usefixtures("backbone")
def test_put_scopes_publishes_data_whose_parts_fit_notify(tmp_path):
    server = _Server(tmp_path, {"peer_type": "datasource"})
    body = {**_put_scope_body(), "data": _on_topics({"x": 5000, "y": 5000})}

    with capture_records() as logs:
        response = server.client.put("/scopes", json=body, headers=_HEADERS)

    assert response.status_code == 201
    data_published = [(t, d) for t, d in server.pubsub.published if isinstance(t, list)]
    assert _entries_by_topics(data_published) == [
        (["newscope:data:x"], ["/x"]),
        (["newscope:data:y"], ["/y"]),
    ]
    assert not starting_with(logs.emitted, "The data update of scope newscope")


# --- the broadcaster ---------------------------------------------------------------


class _MemoryChannel(_PgLikeChannel):
    """A Postgres-like backbone on the in-memory broadcaster, whatever the URL
    says."""

    def __init__(self, url: str, backbone: _Backbone):
        super().__init__("memory://", backbone)


@pytest.mark.asyncio
async def test_the_broadcaster_drops_a_broadcast_too_big_for_notify_unsent():
    pubsub = _pubsub(broadcaster_uri=POSTGRES)
    backbone = _Backbone()
    sent: List[int] = []

    def channel(url: str):
        sent.append(1)
        return _MemoryChannel(url, backbone)

    pubsub.broadcaster._broadcast_type = channel
    with capture_records() as logs:
        await pubsub.endpoint.publish(["t"], {"pad": "x" * 9000})
        await pubsub.endpoint.publish(["t"], {"pad": "x" * 100})
    assert sent == [1]
    assert len(backbone.published) == 1
    [line] = starting_with(logs.emitted, "Dropped a broadcast")
    assert line["level"].name == "ERROR"
    assert "8000" in line["message"]
    assert list(pubsub.broadcaster._outbound_buffer) == []


# --- what a backend that registers scopes publishes ---------------------------------


def _backend_update() -> DataUpdate:
    """A bulk delta update as a backend that registers scopes publishes it:
    three entries with an API key header, on a sharded scope's data topic, and
    a relay's callback."""
    scope = "0123456789abcdef0123456789abcdef"
    url = (
        "https://api.backend.example/v2/internal/opal_data/"
        f"{scope}/{scope}/{scope}/relationships"
    )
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


def test_a_backends_biggest_updates_stay_far_under_the_notify_limit():
    update = _backend_update()
    size = largest_broadcast_bytes(update)
    assert size < PG_NOTIFY_MAX_PAYLOAD / 2, size
