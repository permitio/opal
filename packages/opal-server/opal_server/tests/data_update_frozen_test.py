"""A data update a broadcaster backbone gap freezes is answered as such.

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

PUT /scopes sends a scope's data entries too. When a gap froze them, the scope
is stored, and a PUT with a revision answers 503: the same PUT again sends
them. One without a revision answers 201 as before, as its repeat sends nothing.
Once the gap is over, the worker sends the stored scope's entries itself, to the
clients of the workers that had no gap too.
"""

from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from broadcaster import Broadcast
from fastapi import FastAPI
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.monitoring import metrics
from opal_common.schemas.data import DataUpdate, ServerDataSourceConfig
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.backbone import FreezingPubSubEndpoint
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import api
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
from opal_server.tests.scope_revision_test import _TELL_EVERYONE, _Redis
from opal_server.tests.scope_revision_test import _scope as _numbered_scope
from opal_server.tests.scoped_datasource_publish_test import (
    _HEADERS,
    _Authenticator,
    _datasource,
)
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone
from opal_server.tests.statistics_backbone_gap_test import _Links
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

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


def _broadcaster(
    broadcast_type: Callable[[str], Broadcast], notifier: EventNotifier
) -> EventBroadcaster:
    return EventBroadcaster(
        "memory://",
        notifier,
        channel=CHANNEL,
        broadcast_type=broadcast_type,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
        settle_seconds=0,
    )


class _Server:
    """A worker's pub/sub endpoint over a broadcaster, and a subscriber on it.

    The subscriber records what it gets. The notifier runs a publish's
    callbacks before the publish returns, and the routes publish within the
    request here, so ``received`` is complete when the response is.
    """

    def __init__(self, *, freeze: bool, exempt: Sequence[str], shared: SharedBackbone) -> None:
        notifier = EventNotifier()
        # This worker's connections to the backbone, which it can lose alone.
        self.links = _Links(shared)
        self.broadcaster = _broadcaster(self.links, notifier)
        self.endpoint = FreezingPubSubEndpoint(
            broadcaster=self.broadcaster,
            notifier=notifier,
            freeze_on_disconnect=freeze,
            freeze_exempt_topics=exempt,
        )
        self.received: list[Any] = []

    async def lose_the_backbone(self) -> None:
        self.links.cut()
        await until(lambda: self.broadcaster.in_gap)

    async def subscribe(self, topic: str) -> None:
        async def on_update(_subscription: Subscription, data: object) -> None:
            self.received.append(data)

        await self.endpoint.subscribe([topic], on_update)


@asynccontextmanager
async def _serving(
    *,
    freeze: bool,
    backbone: str,
    exempt: Sequence[str] = (),
    shared: SharedBackbone | None = None,
) -> AsyncGenerator[_Server]:
    """A server with its broadcaster's reader running, freezing no publish on ``exempt``.

    Its backbone subscription is ``held``, ``lost`` (a gap) or ``never held``
    (the backbone was down when the reader started). Servers given the same
    ``shared`` backbone send each other their publishes, and lose it alone.

    A gap that is still open ends before the broadcaster closes, which then sends the
    broadcasts it holds. It would go on trying to send them after the test otherwise, and
    open a connection while the event loop ends, which nothing closes.
    """
    if backbone not in _BACKBONE:
        msg = f"unknown backbone state {backbone!r}: one of {_BACKBONE}"
        raise ValueError(msg)
    server = _Server(freeze=freeze, exempt=exempt, shared=shared or SharedBackbone())
    if backbone == "never held":
        server.links.cut()
    async with server.broadcaster.get_listening_context():
        if backbone == "never held":
            await until(lambda: server.broadcaster.in_gap)
        else:
            await until(lambda: server.broadcaster.is_connected)
        if backbone == "lost":
            await server.lose_the_backbone()
        try:
            yield server
        finally:
            server.links.restore()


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
    broadcaster = _broadcaster(backbone.factory, notifier)
    endpoint = PubSubEndpoint(broadcaster=broadcaster, notifier=notifier)
    backbone.fault()
    async with broadcaster.get_listening_context():
        await until(lambda: broadcaster.in_gap)
        publisher = DataUpdatePublisher(ServerSideTopicPublisher(endpoint))
        frozen = publisher.would_freeze(DataUpdate(**_UPDATE))

    assert frozen is False


# --- PUT /scopes ---------------------------------------------------------------


class _Store:
    """The scopes of several servers, in one stand-in for Redis."""

    def __init__(self) -> None:
        db = RedisDB("redis://localhost:1")
        self.redis = _Redis()
        db._redis = cast(Redis, self.redis)
        self.scopes = ScopeRepository(db)


def _api(server: _Server, store: _Store, tmp_path: Path) -> httpx.AsyncClient:
    """A caller of the scopes API of ``server``."""
    app = FastAPI()
    app.include_router(
        init_scope_router(
            store.scopes,
            cast(JWTAuthenticator, _ScopeAuthenticator(None)),
            server.endpoint,
            ScopesService(base_dir=tmp_path, scopes=store.scopes, pubsub_endpoint=server.endpoint),
        ),
        prefix="/scopes",
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opal")


async def _put(
    server: _Server, store: _Store, scope: Scope, tmp_path: Path
) -> tuple[httpx.Response, list[str], list[object]]:
    """PUT ``scope`` to ``server``.

    Returns:
        The answer, the header of each data update the scope's clients on this server got, and
        the syncs it asked for.
    """
    data: list[str] = []
    syncs: list[object] = []

    async def on_data(_subscription: Subscription, update: dict[str, Any]) -> None:
        data.append(update["entries"][0]["config"]["headers"]["Authorization"])

    async def on_sync(_subscription: Subscription, sync: object) -> None:
        syncs.append(sync)

    await server.endpoint.subscribe(["a:data:users"], on_data)
    await server.endpoint.subscribe([opal_server_config.POLICY_REPO_WEBHOOK_TOPIC], on_sync)
    async with _api(server, store, tmp_path) as http:
        response = await http.put("/scopes", json=scope.model_dump(mode="json"))
    return response, data, syncs


def _worker(
    *, backbone: str, freeze: bool = True, shared: SharedBackbone | None = None
) -> AbstractAsyncContextManager[_Server]:
    """A server whose syncs, as in opal-server, are never frozen."""
    return _serving(
        freeze=freeze,
        backbone=backbone,
        exempt=[opal_server_config.POLICY_REPO_WEBHOOK_TOPIC],
        shared=shared,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backbone", ["lost", "never held"])
async def test_a_put_whose_data_update_was_frozen_answers_503_and_its_repeat_sends_the_data(
    tmp_path: Path, backbone: str
) -> None:
    """One worker is in a gap; the repeat goes to another one, or to the same one after it.

    Mutation: without the question the first PUT answers 201, and the clients of the other
    workers never get the entries.
    """
    store = _Store()
    scope = _numbered_scope(10, header="new")
    async with _worker(backbone=backbone) as in_a_gap:
        with capture_records() as logs:
            first, first_data, first_syncs = await _put(in_a_gap, store, scope, tmp_path)
    stored = await store.scopes.get("a")
    async with _worker(backbone="held") as other:
        repeat, repeat_data, _ = await _put(other, store, scope, tmp_path)

    assert (first.status_code, first.headers["Retry-After"]) == (503, "5")
    assert "is stored" in first.json()["detail"]
    assert stored == scope
    assert first_data == []
    assert first_syncs == [_TELL_EVERYONE]
    # Its repeat loses nothing.
    assert not starting_with(logs.emitted, "The data update of scope a")
    assert (repeat.status_code, repeat_data) == (201, ["Bearer new"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        pytest.param(None, id="new-scope"),
        pytest.param(_numbered_scope(9, header="old"), id="over-a-numbered-scope"),
    ],
)
async def test_a_put_without_a_revision_whose_data_update_was_frozen_answers_201_and_warns(
    tmp_path: Path, stored: Scope | None
) -> None:
    """Its repeat finds the data stored and sends nothing: a 503 would ask for it in vain.

    What counts is the number the PUT carries, not the stored scope's.
    """
    store = _Store()
    if stored is not None:
        await store.scopes.put(stored)
    scope = _numbered_scope(None, header="new")
    async with _worker(backbone="lost") as in_a_gap:
        with capture_records() as logs:
            first, first_data, syncs = await _put(in_a_gap, store, scope, tmp_path)
    async with _worker(backbone="held") as other:
        repeat, repeat_data, _ = await _put(other, store, scope, tmp_path)

    assert (first.status_code, first_data) == (201, [])
    assert len(syncs) == 1
    assert (await store.scopes.get("a")).data == scope.data
    [line] = starting_with(logs.deployed, "The data update of scope a was not published")
    assert line["level"].name == "WARNING"
    assert not starting_with(logs.emitted, "Repoint of scope a")
    assert (repeat.status_code, repeat_data) == (201, [])


@pytest.mark.asyncio
async def test_an_ignored_put_answers_503_while_the_stored_data_reaches_no_client(
    tmp_path: Path,
) -> None:
    """It is what makes up for a PUT that told nobody: 200 would end the repeats too early."""
    store = _Store()
    await store.scopes.put(_numbered_scope(11, header="new"))
    late = _numbered_scope(10, header="old")
    async with _worker(backbone="lost") as in_a_gap:
        first, first_data, syncs = await _put(in_a_gap, store, late, tmp_path)
    async with _worker(backbone="held") as other:
        repeat, repeat_data, _ = await _put(other, store, late, tmp_path)

    assert (first.status_code, first.headers["Retry-After"]) == (503, "5")
    assert (first_data, syncs) == ([], [_TELL_EVERYONE])
    assert repeat.status_code == 200
    assert repeat.json() == {"ignored": True, "revision": 11}
    assert repeat_data == ["Bearer new"]
    assert (await store.scopes.get("a")).revision == 11


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "put", "freeze", "sent"),
    [
        pytest.param(None, _numbered_scope(10), True, [], id="no-data"),
        pytest.param(
            _numbered_scope(9, header="same"),
            _numbered_scope(10, header="same"),
            True,
            [],
            id="data-unchanged",
        ),
        pytest.param(
            None, _numbered_scope(10, header="new"), False, ["Bearer new"], id="freeze-off"
        ),
    ],
)
async def test_a_put_that_a_gap_keeps_no_data_update_from_answers_201(
    tmp_path: Path, stored: Scope | None, put: Scope, *, freeze: bool, sent: list[str]
) -> None:
    store = _Store()
    if stored is not None:
        await store.scopes.put(stored)
    async with _worker(backbone="lost", freeze=freeze) as in_a_gap:
        response, data, syncs = await _put(in_a_gap, store, put, tmp_path)

    assert (response.status_code, data) == (201, sent)
    assert len(syncs) == 1


# --- the end of the gap ----------------------------------------------------------

_SCOPES = ("a", "b", "c", "d")


class _TwoWorkers:
    """Two workers with their scopes API, one of which loses the backbone alone.

    ``got`` holds each data update that the clients of ``other``, the worker that keeps the
    backbone, got: the scope, and the header of its entry.
    """

    def __init__(self, cut_off: _Server, other: _Server, store: _Store) -> None:
        self.cut_off = cut_off
        self.other = other
        self.store = store
        self.got: list[tuple[str, str]] = []
        self._ended = 0

    async def start(self) -> None:
        """Connect the clients, and count the ends of the gaps, after the API's own hook."""

        async def on_data(subscription: Subscription, update: dict[str, Any]) -> None:
            header = update["entries"][0]["config"]["headers"]["Authorization"]
            self.got.append((str(subscription.topic).split(":", maxsplit=1)[0], header))

        async def on_gap_over() -> None:
            self._ended += 1

        for scope_id in _SCOPES:
            await self.other.endpoint.subscribe([f"{scope_id}:data:users"], on_data)
        self.cut_off.broadcaster.on_reconnect(on_gap_over)

    async def end_the_gap(self) -> None:
        """Give the worker its backbone back, and wait for what it sends to arrive.

        A marker, sent last, arrives last: events keep their order.
        """
        ended = self._ended
        self.cut_off.links.restore()
        await until(lambda: self._ended > ended)
        if self.cut_off.broadcaster.in_gap:
            return
        arrived: list[object] = []

        async def on_marker(_subscription: Subscription, marker: object) -> None:
            arrived.append(marker)

        await self.other.endpoint.subscribe(["marker"], on_marker)
        await self.cut_off.endpoint.publish(["marker"], ended)
        await until(lambda: ended in arrived)


@asynccontextmanager
async def _two_workers(
    tmp_path: Path, *, backbone: str = "lost"
) -> AsyncGenerator[tuple[_TwoWorkers, httpx.AsyncClient, httpx.AsyncClient]]:
    """Two workers, and a caller of each: first of the one that is ``backbone``."""
    shared, store = SharedBackbone(), _Store()
    async with (
        _worker(backbone=backbone, shared=shared) as cut_off,
        _worker(backbone="held", shared=shared) as other,
        _api(cut_off, store, tmp_path) as to_cut_off,
        _api(other, store, tmp_path) as to_other,
    ):
        workers = _TwoWorkers(cut_off, other, store)
        await workers.start()
        yield workers, to_cut_off, to_other


def _named(scope_id: str, header: str, revision: int | None = None) -> Scope:
    return _numbered_scope(revision, header=header).model_copy(update={"scope_id": scope_id})


async def _put_all(http: httpx.AsyncClient, *scopes: Scope) -> list[int]:
    """PUT each of ``scopes``; the status of each answer."""
    answers = [await http.put("/scopes", json=scope.model_dump(mode="json")) for scope in scopes]
    return [answer.status_code for answer in answers]


@pytest.mark.asyncio
@pytest.mark.parametrize("backbone", ["lost", "never held"])
@pytest.mark.parametrize(("revision", "status"), [(10, 503), (None, 201)])
async def test_the_other_workers_clients_get_the_stored_data_when_the_gap_is_over(
    tmp_path: Path, backbone: str, revision: int | None, status: int
) -> None:
    """Nobody sends a PUT again. Two of one scope in the gap: the entries stored last, once."""
    async with _two_workers(tmp_path, backbone=backbone) as (workers, http, _):
        answers = await _put_all(
            http, _named("a", "first", revision), _named("a", "last", revision and revision + 1)
        )
        before = list(workers.got)
        await workers.end_the_gap()
        after = list(workers.got)
        await workers.cut_off.lose_the_backbone()
        await workers.end_the_gap()

    assert answers == [status, status]
    assert before == []
    assert after == [("a", "Bearer last")]
    # Sent once: the next gap froze nothing.
    assert workers.got == after


@pytest.mark.asyncio
async def test_the_stored_data_of_an_ignored_put_is_sent_when_the_gap_is_over(
    tmp_path: Path,
) -> None:
    async with _two_workers(tmp_path) as (workers, http, _):
        await workers.store.scopes.put(_named("a", "stored", 11))
        answers = await _put_all(http, _named("a", "late", 10))
        await workers.end_the_gap()

    assert answers == [503]
    assert workers.got == [("a", "Bearer stored")]


@pytest.mark.asyncio
async def test_a_worker_sends_nothing_after_a_gap_that_froze_no_data_of_its_own(
    tmp_path: Path,
) -> None:
    """The PUT went to the worker that had no gap, which sent its data then."""
    async with _two_workers(tmp_path) as (workers, http, to_other):
        answers = await _put_all(to_other, _named("a", "new", 10))
        answers += await _put_all(http, _numbered_scope(10).model_copy(update={"scope_id": "b"}))
        before = list(workers.got)
        reads = workers.store.redis.reads
        await workers.end_the_gap()

    assert answers == [201, 201]
    assert before == [("a", "Bearer new")]
    assert workers.got == before
    assert workers.store.redis.reads == reads


@pytest.mark.asyncio
async def test_what_a_second_gap_freezes_again_is_sent_when_that_one_is_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second gap opens after the first scope was sent, while the second is read."""
    async with _two_workers(tmp_path) as (workers, http, _):
        await _put_all(http, _named("a", "a"), _named("b", "b"), _named("c", "c"))
        read = workers.store.scopes.get
        gaps = [workers.cut_off.lose_the_backbone]
        asked_for: list[str] = []

        async def get(scope_id: str) -> Scope:
            asked_for.append(scope_id)
            if scope_id == "b" and gaps:
                await gaps.pop()()
            return await read(scope_id)

        monkeypatch.setattr(workers.store.scopes, "get", get)
        await workers.end_the_gap()
        assert workers.cut_off.broadcaster.in_gap
        await until(lambda: workers.got)
        in_the_second_gap = list(workers.got)
        assert asked_for == ["a", "b"]
        await workers.end_the_gap()

    assert in_the_second_gap == [("a", "Bearer a")]
    assert sorted(workers.got) == [("a", "Bearer a"), ("b", "Bearer b"), ("c", "Bearer c")]


@pytest.mark.asyncio
async def test_a_scope_deleted_during_the_gap_is_skipped(tmp_path: Path) -> None:
    async with _two_workers(tmp_path) as (workers, http, _):
        await _put_all(http, _named("a", "a"), _named("b", "b"))
        await workers.store.scopes.delete("a")
        with capture_records() as logs:
            await workers.end_the_gap()

    assert workers.got == [("b", "Bearer b")]
    assert not starting_with(logs.emitted, "Could not")


@pytest.mark.asyncio
async def test_a_scope_that_redis_did_not_give_is_sent_when_the_next_gap_is_over(
    tmp_path: Path,
) -> None:
    """The broadcaster waits for the sending, so it ends there instead of asking for each scope."""
    async with _two_workers(tmp_path) as (workers, http, _):
        await _put_all(http, _named("a", "a"), _named("b", "b"))
        redis = workers.store.redis
        redis.read_error = RedisConnectionError("down")
        reads = redis.reads
        with capture_records() as logs:
            await workers.end_the_gap()
        reads = redis.reads - reads
        before = list(workers.got)
        redis.read_error = None
        await workers.cut_off.lose_the_backbone()
        await workers.end_the_gap()

    [line] = starting_with(logs.deployed, "Could not read scope a to send its data entries")
    assert line["level"].name == "WARNING"
    assert "2 scope(s) wait" in line["message"]
    assert reads == 2
    assert before == []
    assert sorted(workers.got) == [("a", "Bearer a"), ("b", "Bearer b")]


@pytest.mark.asyncio
async def test_a_scope_that_cannot_be_opened_keeps_no_other_from_being_sent(
    tmp_path: Path,
) -> None:
    async with _two_workers(tmp_path) as (workers, http, _):
        await _put_all(http, _named("a", "a"), _named("b", "b"))
        workers.store.redis.values["permit.io/Scope:a"] = b"{"
        with capture_records() as logs:
            await workers.end_the_gap()

    [line] = starting_with(logs.deployed, "Could not send the data entries of scope a")
    assert line["level"].name == "WARNING"
    assert workers.got == [("b", "Bearer b")]


@pytest.mark.asyncio
async def test_a_gap_that_freezes_the_data_of_too_many_scopes_logs_one_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope that waits already takes no second place."""
    monkeypatch.setattr(api, "_MAX_FROZEN_DATA_SCOPES", 2)
    async with _two_workers(tmp_path) as (workers, http, _):
        with capture_records() as logs:
            await _put_all(http, *(_named(scope_id, "old") for scope_id in _SCOPES))
            await _put_all(http, _named("b", "new"))
        await workers.end_the_gap()

    [line] = starting_with(logs.deployed, "2 scopes wait for the end of the broadcaster's")
    assert line["level"].name == "WARNING"
    assert workers.got == [("a", "Bearer old"), ("b", "Bearer new")]
