"""A data update a broadcaster backbone gap freezes is answered as not delivered.

While the broadcaster's backbone is disconnected and
OPAL_BROADCAST_FREEZE_ON_DISCONNECT is on (the default), the server
publishes no data update: no client gets it. That holds too for a worker
whose first attempt to reach the backbone failed. Clients fetch their
configured data sources again after the reconnect, so an inline payload,
or a URL those sources do not cover, is lost. POST /data/config and POST
/scopes/{scope_id}/data/update still answer 200, and say so in the body:
``"delivered": false``. Outside a gap, with the freeze off, and for an
update whose topics are all exempt, both answer as before, and the update
is published. Each
frozen publish counts ``opal_server.broadcast.frozen_publishes``, tagged
``kind:data``; so does one a gap froze after the route asked. An update is
one publish for each group of its topics that are sent the same entries,
as each topic is sent only its own entries.
"""

from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.monitoring import metrics
from opal_common.schemas.data import DataUpdate, ServerDataSourceConfig
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.backbone import FreezingPubSubEndpoint
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.scope_data_topics_test import (
    _Authenticator as _ScopeAuthenticator,
)
from opal_server.tests.scope_data_topics_test import (
    _scope,
    _Scopes,
)
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.scoped_datasource_publish_test import (
    _HEADERS,
    _Authenticator,
    _datasource,
)
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone

FROZEN_PUBLISHES = "opal_server.broadcast.frozen_publishes"
SCOPE = "documents"
_ENTRY = {
    "url": "https://data.example.test/users",
    "dst_path": "/users",
    "topics": ["policy_data/users"],
}
_UPDATE: dict[str, Any] = {"entries": [_ENTRY], "reason": "test"}

ROUTES = ["data-config", "scope"]
# The topics each route publishes _UPDATE's entry on: its topic and the
# topic's parents, under the scope's prefix on the scope route.
_PUBLISHED_ON = {
    "data-config": ["policy_data", "policy_data/users"],
    "scope": [f"{SCOPE}:data:policy_data", f"{SCOPE}:data:policy_data/users"],
}
_ANSWERED_AS_BEFORE = {"data-config": {"status": "ok"}, "scope": None}
_ANSWERED_FROZEN = {
    "data-config": {"status": "ok", "delivered": False},
    "scope": {"delivered": False},
}
# The states of the backbone subscription: held, lost (a gap), or never held (the first
# attempt failed, which is a gap too).
_BACKBONE = ["held", "lost", "never held"]


@pytest.fixture(autouse=True)
def publish_within_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Publish within the request, not in a task of the route's own.

    The routes publish in a task of their own; publishing within the request
    instead lets a test see an update that went out (or did not).
    """

    async def publish_now(
        self: ServerSideTopicPublisher, topics: list[str], data: object = None
    ) -> None:
        await self._publish_impl(topics, data)

    monkeypatch.setattr(ServerSideTopicPublisher, "publish", publish_now)


@pytest.fixture
def frozen_counts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str] | None]:
    """The tags of each ``opal_server.broadcast.frozen_publishes`` count."""
    counted: list[dict[str, str] | None] = []

    def increment(metric: str, tags: dict[str, str] | None = None, value: int = 1) -> None:
        del value
        if metric == FROZEN_PUBLISHES:
            counted.append(tags)

    monkeypatch.setattr(metrics, "increment", increment)
    return counted


def _broadcaster(backbone: SharedBackbone, notifier: EventNotifier) -> EventBroadcaster:
    return EventBroadcaster(
        "memory://",
        notifier,
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
    )


class _Server:
    """A worker's pub/sub endpoint over a broadcaster, and a subscriber on it.

    The subscriber records what it gets. The notifier runs a publish's
    callbacks before the publish returns, and the routes publish within the
    request here, so ``received`` is complete when the response is.
    """

    def __init__(self, *, freeze: bool, exempt: Sequence[str]) -> None:
        notifier = EventNotifier()
        self.backbone = SharedBackbone()
        self.broadcaster = _broadcaster(self.backbone, notifier)
        self.endpoint = FreezingPubSubEndpoint(
            broadcaster=self.broadcaster,
            notifier=notifier,
            freeze_on_disconnect=freeze,
            freeze_exempt_topics=exempt,
        )
        self.received: list[Any] = []

    async def lose_the_backbone(self) -> None:
        self.backbone.fault()
        await until(lambda: self.broadcaster.in_gap)

    async def subscribe(self, topic: str) -> None:
        async def on_update(_subscription: Subscription, data: object) -> None:
            self.received.append(data)

        await self.endpoint.subscribe([topic], on_update)


@asynccontextmanager
async def _serving(
    *, freeze: bool, backbone: str, exempt: Sequence[str] = ()
) -> AsyncGenerator[_Server]:
    """A server with its broadcaster's reader running, freezing no publish on ``exempt``.

    Its backbone subscription is ``held``, ``lost`` (a gap) or ``never held``
    (the backbone was down when the reader started).
    """
    if backbone not in _BACKBONE:
        msg = f"unknown backbone state {backbone!r}: one of {_BACKBONE}"
        raise ValueError(msg)
    server = _Server(freeze=freeze, exempt=exempt)
    if backbone == "never held":
        server.backbone.fault()
    async with server.broadcaster.get_listening_context():
        if backbone == "never held":
            await until(lambda: server.broadcaster.in_gap)
        else:
            await until(lambda: server.broadcaster.is_connected)
        if backbone == "lost":
            await server.lose_the_backbone()
        yield server


def _entries(received: list[Any]) -> list[Any]:
    """The url and topics of each entry of each update the subscriber got."""
    return [[(entry["url"], entry["topics"]) for entry in update["entries"]] for update in received]


async def _post(
    app: FastAPI, path: str, update: object, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://opal") as http:
        response = await http.post(path, json=update, headers=headers)
    return response.status_code, response.json()


async def _post_data_config(server: _Server, update: object) -> tuple[int, Any]:
    app = FastAPI()
    app.include_router(
        init_data_updates_router(
            DataUpdatePublisher(ServerSideTopicPublisher(server.endpoint)),
            ServerDataSourceConfig(config={"entries": []}),
            cast(JWTAuthenticator, _Authenticator(_datasource())),
        )
    )
    return await _post(app, opal_server_config.DATA_CONFIG_ROUTE, update, _HEADERS)


async def _post_scope_update(server: _Server, tmp_path: Path) -> tuple[int, Any]:
    scopes = cast(ScopeRepository, _Scopes([_scope(SCOPE)]))
    service = ScopesService(base_dir=tmp_path, scopes=scopes, pubsub_endpoint=server.endpoint)
    app = FastAPI()
    authenticator = cast(JWTAuthenticator, _ScopeAuthenticator(None))
    app.include_router(
        init_scope_router(scopes, authenticator, server.endpoint, service),
        prefix="/scopes",
    )
    return await _post(app, f"/scopes/{SCOPE}/data/update", _UPDATE)


async def _post_route(route: str, server: _Server, tmp_path: Path) -> tuple[int, Any]:
    """POST _UPDATE to ``route``.

    The subscriber is on the first topic the route publishes it on.
    """
    await server.subscribe(_PUBLISHED_ON[route][0])
    if route == "data-config":
        return await _post_data_config(server, _UPDATE)
    if route == "scope":
        return await _post_scope_update(server, tmp_path)
    msg = f"unknown route {route!r}: one of {ROUTES}"
    raise ValueError(msg)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("backbone", ["lost", "never held"])
async def test_a_route_answers_not_delivered_during_a_gap(
    frozen_counts: list[dict[str, str] | None], tmp_path: Path, route: str, backbone: str
) -> None:
    async with _serving(freeze=True, backbone=backbone) as server:
        status, body = await _post_route(route, server, tmp_path)
        received = server.received

    assert (status, body) == (200, _ANSWERED_FROZEN[route])
    assert received == []
    assert frozen_counts == [{"kind": "data"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("freeze", "backbone"),
    [
        pytest.param(True, "held", id="backbone-held"),
        pytest.param(False, "lost", id="freeze-off-during-a-gap"),
        pytest.param(False, "never held", id="freeze-off-before-a-first-subscription"),
    ],
)
async def test_a_route_answers_as_before_when_nothing_freezes(
    frozen_counts: list[dict[str, str] | None],
    tmp_path: Path,
    *,
    route: str,
    freeze: bool,
    backbone: str,
) -> None:
    """The update goes out once, with its topics expanded once, when nothing freezes.

    Asking whether it would freeze leaves the update to publish as it was.
    """
    async with _serving(freeze=freeze, backbone=backbone) as server:
        status, body = await _post_route(route, server, tmp_path)
        received = server.received

    assert (status, body) == (200, _ANSWERED_AS_BEFORE[route])
    assert _entries(received) == [[(_ENTRY["url"], _PUBLISHED_ON[route])]]
    assert frozen_counts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_an_update_on_exempt_topics_is_delivered_during_a_gap(
    frozen_counts: list[dict[str, str] | None], tmp_path: Path, route: str
) -> None:
    """A gap freezes no publish whose topics are all exempt.

    The update reaches its subscriber, is not counted, and the route answers
    as before.
    """
    exempt = _PUBLISHED_ON[route]
    async with _serving(freeze=True, backbone="lost", exempt=exempt) as server:
        status, body = await _post_route(route, server, tmp_path)
        received = server.received

    assert (status, body) == (200, _ANSWERED_AS_BEFORE[route])
    assert _entries(received) == [[(_ENTRY["url"], _PUBLISHED_ON[route])]]
    assert frozen_counts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exempt", "topics"),
    [
        pytest.param(
            ["policy_data"],
            ["policy_data", "tenants"],
            id="an-exempt-and-another-topic",
        ),
        pytest.param(["policy_data/users"], ["policy_data/users"], id="exempt-but-not-its-parent"),
    ],
)
async def test_an_update_with_a_topic_not_exempt_is_frozen_whole(
    frozen_counts: list[dict[str, str] | None], exempt: list[str], topics: list[str]
) -> None:
    """The update goes out in one publish, on its topics and their parents ('a/b' on 'a' and 'a/b').

    Unless every one of those is exempt, a gap freezes the whole publish, the exempt topic's
    subscriber gets nothing either, and the route says so.
    """
    update = {"entries": [{**_ENTRY, "topics": topics}], "reason": "test"}
    async with _serving(freeze=True, backbone="lost", exempt=exempt) as server:
        await server.subscribe(exempt[0])
        status, body = await _post_data_config(server, update)
        received = server.received

    assert (status, body) == (200, _ANSWERED_FROZEN["data-config"])
    assert received == []
    assert frozen_counts == [{"kind": "data"}]


@pytest.mark.asyncio
async def test_each_publish_of_an_update_on_several_topics_is_frozen_and_counted(
    frozen_counts: list[dict[str, str] | None],
) -> None:
    """Entries on two topics are two publishes, and a gap freezes both and counts each.

    Entries on two topics are two publishes, one for each topic with its
    own entry: a gap freezes both, and counts each.
    """
    groups = {
        **_ENTRY,
        "url": "https://data.example.test/groups",
        "dst_path": "/groups",
    }
    update = {
        "entries": [{**_ENTRY, "topics": ["users"]}, {**groups, "topics": ["groups"]}],
        "reason": "test",
    }
    async with _serving(freeze=True, backbone="lost") as server:
        await server.subscribe("users")
        await server.subscribe("groups")
        status, body = await _post_data_config(server, update)
        received = server.received

    assert (status, body) == (200, _ANSWERED_FROZEN["data-config"])
    assert received == []
    assert frozen_counts == [{"kind": "data"}, {"kind": "data"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_a_gap_that_opens_after_the_route_asked_still_counts_the_update(
    monkeypatch: pytest.MonkeyPatch,
    frozen_counts: list[dict[str, str] | None],
    tmp_path: Path,
    route: str,
) -> None:
    """The route asks before it publishes, and publishes in a task of its own.

    A gap that opens in between still freezes the update; the route asked too early and answers as
    before, but the update is counted.
    """
    async with _serving(freeze=True, backbone="held") as server:

        async def lose_the_backbone_then_publish(
            self: ServerSideTopicPublisher, topics: list[str], data: object = None
        ) -> None:
            await server.lose_the_backbone()
            await self._publish_impl(topics, data)

        monkeypatch.setattr(ServerSideTopicPublisher, "publish", lose_the_backbone_then_publish)
        status, body = await _post_route(route, server, tmp_path)
        received = server.received

    assert (status, body) == (200, _ANSWERED_AS_BEFORE[route])
    assert received == []
    assert frozen_counts == [{"kind": "data"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_an_update_too_big_during_a_gap_is_refused_and_not_counted(
    monkeypatch: pytest.MonkeyPatch,
    frozen_counts: list[dict[str, str] | None],
    tmp_path: Path,
    route: str,
) -> None:
    """OPAL_DATA_UPDATE_MAX_BYTES refuses an update during a gap as outside one.

    It refuses the update before it reaches the pub/sub endpoint, during a
    gap as outside one: 413, and nothing a gap froze.
    """
    monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", 10)
    async with _serving(freeze=True, backbone="lost") as server:
        status, _ = await _post_route(route, server, tmp_path)
        received = server.received

    assert status == 413
    assert received == []
    assert frozen_counts == []


@pytest.mark.asyncio
async def test_a_publisher_over_an_endpoint_without_the_freeze_never_freezes() -> None:
    """Over a stock PubSubEndpoint, which has no freeze, a gap freezes no update.

    And the question says so.
    """
    notifier = EventNotifier()
    backbone = SharedBackbone()
    broadcaster = _broadcaster(backbone, notifier)
    endpoint = PubSubEndpoint(broadcaster=broadcaster, notifier=notifier)
    backbone.fault()
    async with broadcaster.get_listening_context():
        await until(lambda: broadcaster.in_gap)
        publisher = DataUpdatePublisher(ServerSideTopicPublisher(endpoint))
        frozen = publisher.would_freeze(DataUpdate(**_UPDATE))

    assert frozen is False
