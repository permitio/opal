"""The topics of a scope's data entries, on every route that serves or publishes them.

A client of scope ``acme`` subscribes to ``acme:data:<topic>`` for each of
its data topics, and drops a data entry none of whose topics is one of
those. So every route gives an entry's topics as ``<scope_id>:data:<topic>``:
GET /scopes/{scope_id}/data serves them so, POST
/scopes/{scope_id}/data/update publishes them so (on the channel and in the
entries), and a PUT /scopes that stores new or changed data entries
publishes them so to the scope's connected clients. A topic already written
``<scope_id>:data:<topic>`` keeps the prefix once; a topic with another
scope's prefix gets this scope's as well. A scope that is not stored has no
data entries to serve.
"""

import json
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from opal_common.schemas.data import (
    DataSourceConfig,
    DataSourceEntry,
    ServerDataSourceConfig,
)
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_common.urls import set_url_query_param
from opal_server.config import opal_server_config
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService
from opal_server.tests.data_config_external_fetch_test import _fetch_setting
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.scope_fakes import FixedClaimsAuthenticator as _Authenticator
from opal_server.tests.scoped_topic_subscriptions_test import _serving

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    import httpx2
    from fastapi_websocket_pubsub import PubSubEndpoint, TopicList
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_common.tests.redaction_fixtures import CapturedLogs
    from opal_server.scopes.scope_repository import ScopeRepository

_URL = "http://data.example.test/acme"
_HEADERS = {"Authorization": "Bearer sentinel-token-value"}


def _entry(topics: list[str], **fields: Any) -> dict[str, Any]:
    return {"url": _URL, "topics": topics, "dst_path": "/acme", **fields}


def _scope(
    scope_id: str = "acme",
    entries: list[dict[str, Any]] | None = None,
    branch: str = "main",
) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git.example.test/policy.git",
            branch=branch,
            auth=NoAuthData(),
        ),
        data=DataSourceConfig(entries=entries or []),
    )


class _Scopes:
    def __init__(self, scopes: Iterable[Scope] = ()) -> None:
        self.records = {scope.scope_id: scope for scope in scopes}
        self.unreadable = False
        self.put_fails = False
        self.put_stores_then_fails = False

    async def get(self, scope_id: str) -> Scope:
        if self.unreadable:
            msg = "the stored record does not parse"
            raise ValueError(msg)
        if scope_id not in self.records:
            raise ScopeNotFoundError(scope_id)
        return self.records[scope_id]

    async def all(self) -> list[Scope]:
        return list(self.records.values())

    async def put(self, scope: Scope) -> None:
        if self.put_fails:
            msg = "the scope store is down"
            raise ConnectionError(msg)
        self.records[scope.scope_id] = scope
        if self.put_stores_then_fails:
            msg = "the scope store went away after the write"
            raise ConnectionError(msg)


class _PubSub:
    def __init__(self) -> None:
        self.published: list[Any] = []
        self.sync_request_fails = False

    async def publish(self, topics: str | list[str], data: object = None) -> None:
        if topics == opal_server_config.POLICY_REPO_WEBHOOK_TOPIC and self.sync_request_fails:
            msg = "the broadcaster is down"
            raise ConnectionError(msg)
        self.published.append((topics, data))

    def data_updates(self) -> list[Any]:
        return [
            (sorted(topics), data)
            for topics, data in self.published
            if isinstance(data, dict) and "entries" in data
        ]


class _Server:
    def __init__(
        self,
        tmp_path: Path,
        scopes: Iterable[Scope] = (),
        claims: dict[str, Any] | None = None,
    ) -> None:
        self.store = _Scopes(scopes)
        self.pubsub = _PubSub()
        scope_repository = cast("ScopeRepository", self.store)
        pubsub_endpoint = cast("PubSubEndpoint", self.pubsub)
        service = ScopesService(
            base_dir=tmp_path, scopes=scope_repository, pubsub_endpoint=pubsub_endpoint
        )
        app = FastAPI()
        app.include_router(
            init_scope_router(
                scope_repository,
                cast("JWTAuthenticator", _Authenticator(claims)),
                pubsub_endpoint,
                service,
            ),
            prefix="/scopes",
        )
        self.app = app
        self.client = TestClient(app, raise_server_exceptions=False)

    def put(self, scope: Scope) -> httpx2.Response:
        return self.client.put("/scopes", json=scope.model_dump(mode="json"), headers=_HEADERS)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))

    async def publish_now(
        self: ServerSideTopicPublisher, topics: TopicList, data: object = None
    ) -> None:
        await self._publish_impl(topics, data)

    # The data update routes publish in a task of their own; publish within the
    # request instead, so that an update that went out (or did not) is seen.
    monkeypatch.setattr(ServerSideTopicPublisher, "publish", publish_now)


def _entry_topics(data: dict[str, Any]) -> list[list[str]]:
    return [sorted(entry["topics"]) for entry in data["entries"]]


# --- POST /scopes/{scope_id}/data/update ---------------------------------------


@pytest.mark.parametrize(
    ("topics", "published"),
    [
        pytest.param(["policy_data"], ["acme:data:policy_data"], id="bare"),
        pytest.param(
            ["policy_data/users"],
            ["acme:data:policy_data", "acme:data:policy_data/users"],
            id="hierarchy",
        ),
        pytest.param(["acme:data:policy_data"], ["acme:data:policy_data"], id="already-prefixed"),
        pytest.param(["acme:policy_data"], ["acme:data:acme:policy_data"], id="scope-id-only"),
    ],
)
@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"peer_type": "datasource", "allowed_scopes": ["acme"]}, id="scoped"),
        pytest.param({"peer_type": "datasource"}, id="no-claim"),
        pytest.param(None, id="auth-disabled"),
    ],
)
def test_a_data_update_s_entries_carry_the_topics_its_scope_s_clients_take(
    tmp_path: Path, claims: dict[str, Any] | None, topics: list[str], published: list[str]
) -> None:
    """The channel and the entries' topics are both ones the scope's clients subscribe to.

    The channel and the entries' topics are both what the scope's clients
    subscribe to, so they do not drop the entries.
    """
    server = _Server(tmp_path, [_scope()], claims)

    response = server.client.post(
        "/scopes/acme/data/update",
        json={"entries": [_entry(topics)]},
        headers=_HEADERS,
    )

    assert response.status_code == 200, response.text
    [(channel, data)] = server.pubsub.data_updates()
    assert channel == sorted(published)
    assert _entry_topics(data) == [sorted(published)]


def test_a_data_update_on_another_scope_s_topic_gets_this_scope_s_prefix(tmp_path: Path) -> None:
    """An update sent for one scope never reaches another scope's clients.

    (A token whose allowed_scopes leaves out ``acme:data:other`` is refused it, as a PUT is below.).
    """
    server = _Server(tmp_path, [_scope()])

    response = server.client.post(
        "/scopes/acme/data/update",
        json={"entries": [_entry(["other:data:data"])]},
        headers=_HEADERS,
    )

    assert response.status_code == 200, response.text
    [(channel, data)] = server.pubsub.data_updates()
    assert channel == ["acme:data:other:data:data"]
    assert _entry_topics(data) == [["acme:data:other:data:data"]]


# --- GET /scopes/{scope_id}/data -----------------------------------------------


def test_a_stored_scope_s_entries_are_served_with_its_clients_topics(tmp_path: Path) -> None:
    entries = [
        _entry(["policy_data"], periodic_update_interval=30),
        _entry(["acme:data:users", "groups"], config={"headers": {"X": "1"}}),
    ]
    stored = _scope(entries=entries)
    server = _Server(tmp_path, [stored])

    response = server.client.get("/scopes/acme/data", headers=_HEADERS)

    assert response.status_code == 200, response.text
    served = response.json()["entries"]
    assert [entry["topics"] for entry in served] == [
        ["acme:data:policy_data"],
        ["acme:data:users", "acme:data:groups"],
    ]
    assert served[0]["periodic_update_interval"] == 30
    assert served[1]["config"] == {"headers": {"X": "1"}}
    # The stored record keeps its topics as they were written.
    assert server.store.records["acme"].data.entries[0].topics == ["policy_data"]
    assert server.store.records["acme"].data.entries[1].topics == [
        "acme:data:users",
        "groups",
    ]


def test_a_scope_that_is_not_stored_has_no_data_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's own OPAL_DATA_CONFIG_SOURCES entries are not the scope's.

    Not the server's own OPAL_DATA_CONFIG_SOURCES entries, which are not the
    scope's and whose topics no client of a scope takes.
    """
    server_entries = DataSourceConfig(entries=[DataSourceEntry(url=_URL, topics=["policy_data"])])
    monkeypatch.setattr(
        opal_server_config,
        "DATA_CONFIG_SOURCES",
        ServerDataSourceConfig(config=server_entries),
    )
    server = _Server(tmp_path)

    response = server.client.get("/scopes/ghost/data", headers=_HEADERS)

    assert response.status_code == 200, response.text
    assert response.json()["entries"] == []


def _external_source(monkeypatch: pytest.MonkeyPatch, url: str) -> str:
    """Points OPAL_DATA_CONFIG_SOURCES at ``url``; returns it as the server renders it."""
    config = ServerDataSourceConfig(external_source_url=url)
    monkeypatch.setattr(opal_server_config, "DATA_CONFIG_SOURCES", config)
    return str(config.external_source_url)


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic ZmFrZTpmYWtl"}, {"Authorization": "Bearer"}],
    ids=["no-header", "not-bearer", "no-token"],
)
def test_the_redirect_for_a_scope_not_stored_adds_no_token_it_was_not_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    """Without external fetch and with authentication off, the redirect carries no ``token=None``.

    With OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH false, and authentication
    off, a request can come without a bearer token; the redirect then goes to
    the external source URL as configured, not with ``token=None``.
    """
    monkeypatch.setattr(opal_server_config, "DATA_CONFIG_EXTERNAL_SOURCE_FETCH", False)
    external_url = _external_source(monkeypatch, "http://external.test/data?region=eu")
    server = _Server(tmp_path)

    response = server.client.get("/scopes/ghost/data", headers=headers, follow_redirects=False)

    assert response.status_code == 307, response.text
    assert response.headers["location"] == external_url


def test_the_redirect_for_a_scope_not_stored_passes_the_bearer_token_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "DATA_CONFIG_EXTERNAL_SOURCE_FETCH", False)
    external_url = _external_source(monkeypatch, "http://external.test/data?region=eu")
    server = _Server(tmp_path)

    response = server.client.get(
        "/scopes/ghost/data",
        headers={"Authorization": "Bearer fake.client.jwt"},
        follow_redirects=False,
    )

    assert response.status_code == 307, response.text
    assert response.headers["location"] == set_url_query_param(
        external_url, "token", "fake.client.jwt"
    )


class _ExternalSource:
    """The external data config source: records what it is sent."""

    def __init__(self, status_code: int = 200) -> None:
        self.requests: list[dict[str, Any]] = []
        self.app = FastAPI()

        @self.app.get("/config")
        async def config(request: Request) -> JSONResponse:
            self.requests.append(
                {
                    "authorization": request.headers.get("authorization"),
                    "query": dict(request.query_params),
                }
            )
            return JSONResponse(_EXTERNAL_CONFIG, status_code=status_code)


_EXTERNAL_CONFIG = {"entries": [{"url": "https://data.example.com/eu", "topics": ["policy_data"]}]}


async def _get_ghost(server: _Server, headers: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://opal-server"
    ) as client:
        return await client.get("/scopes/ghost/data", headers=headers)


@pytest.mark.parametrize(
    ("headers", "sent"),
    [
        ({"Authorization": "Bearer fake.client.jwt"}, "Bearer fake.client.jwt"),
        ({}, None),
    ],
    ids=["token", "no-token"],
)
@pytest.mark.asyncio
async def test_by_default_a_scope_not_stored_gets_the_config_the_server_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], sent: str | None
) -> None:
    """OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH covers this route as it does GET /data/config.

    OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH, on by default, covers this route
    as it does GET /data/config: the server fetches the external config with
    the caller's token in a header (none without one), and serves it; no
    redirect, no token in a URL.
    """
    _fetch_setting(monkeypatch, None)
    source = _ExternalSource()
    async with _serving(source.app) as host:
        _external_source(monkeypatch, f"http://{host}/config?region=eu")
        response = await _get_ghost(_Server(tmp_path), headers)

    assert response.status_code == 200, response.text
    assert "location" not in response.headers
    assert response.json()["entries"][0]["url"] == "https://data.example.com/eu"
    assert source.requests == [{"authorization": sent, "query": {"region": "eu"}}]


@pytest.mark.asyncio
async def test_by_default_a_source_that_fails_is_a_502(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fetch_setting(monkeypatch, None)
    source = _ExternalSource(status_code=500)
    async with _serving(source.app) as host:
        _external_source(monkeypatch, f"http://{host}/config")
        response = await _get_ghost(_Server(tmp_path), {"Authorization": "Bearer fake.client.jwt"})

    assert response.status_code == 502, response.text
    assert "fake.client.jwt" not in response.text


# --- PUT /scopes ---------------------------------------------------------------


@pytest.mark.parametrize(
    "authored",
    [["policy_data"], ["acme:data:policy_data"]],
    ids=["plain", "already-prefixed"],
)
def test_a_new_scope_s_data_entries_go_to_its_connected_clients(
    tmp_path: Path, authored: list[str]
) -> None:
    entries = [
        _entry(
            authored,
            config={"headers": {"Authorization": "Bearer abc"}},
            periodic_update_interval=30,
        )
    ]
    server = _Server(tmp_path)

    response = server.put(_scope(entries=entries))

    assert response.status_code == 201, response.text
    [(channel, data)] = server.pubsub.data_updates()
    assert channel == ["acme:data:policy_data"]
    [entry] = data["entries"]
    assert entry["topics"] == ["acme:data:policy_data"]
    assert entry["url"] == _URL
    assert entry["dst_path"] == "/acme"
    assert entry["config"] == {"headers": {"Authorization": "Bearer abc"}}
    assert entry["periodic_update_interval"] == 30
    # Published before the scope's sync is requested.
    assert [topics for topics, _ in server.pubsub.published] == [
        ["acme:data:policy_data"],
        opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
    ]
    assert server.store.records["acme"].data.entries[0].topics == authored


@pytest.mark.parametrize(
    ("stored", "put", "published"),
    [
        pytest.param(
            _scope(entries=[_entry(["policy_data"])]),
            _scope(entries=[_entry(["policy_data"])], branch="release"),
            [],
            id="only-the-policy-changed",
        ),
        pytest.param(
            _scope(entries=[_entry(["policy_data"])]),
            _scope(entries=[_entry(["users"])]),
            [["acme:data:users"]],
            id="the-data-changed",
        ),
        pytest.param(None, _scope(), [], id="new-scope-without-entries"),
    ],
)
def test_a_put_publishes_data_entries_only_when_they_are_new_or_changed(
    tmp_path: Path, stored: Scope | None, put: Scope, published: list[list[str]]
) -> None:
    server = _Server(tmp_path, [stored] if stored else [])

    response = server.put(put)

    assert response.status_code == 201, response.text
    assert [_entry_topics(data)[0] for _, data in server.pubsub.data_updates()] == published


def test_a_put_over_a_record_that_cannot_be_read_publishes_the_entries(tmp_path: Path) -> None:
    server = _Server(tmp_path, [_scope(entries=[_entry(["policy_data"])])])
    server.store.unreadable = True

    response = server.put(_scope(entries=[_entry(["policy_data"])]))

    assert response.status_code == 201, response.text
    assert len(server.pubsub.data_updates()) == 1


def _not_published_warnings(logs: CapturedLogs) -> list[str]:
    records = [json.loads(line)["record"] for line in logs.serialized]
    return [
        r["message"]
        for r in records
        if r["level"]["name"] == "WARNING"
        and "data update of scope acme was not published" in r["message"]
    ]


def test_a_put_the_store_refuses_publishes_no_data_update_and_says_so(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.store.put_fails = True

    with capture_logs() as logs:
        response = server.put(_scope(entries=[_entry(["policy_data"])]))

    assert response.status_code == 500
    assert server.pubsub.data_updates() == []
    [warning] = _not_published_warnings(logs)
    assert "a retry will not publish it" in warning


def test_a_put_stored_before_its_store_failed_is_not_published_by_its_retry(tmp_path: Path) -> None:
    """The store kept the record but answered an error: the retry publishes nothing.

    The store kept the record but answered an error: the retry finds the
    data stored and publishes nothing, so the failed request's WARNING is what
    says the clients get the entries only at their next connect.
    """
    server = _Server(tmp_path)
    server.store.put_stores_then_fails = True
    scope = _scope(entries=[_entry(["policy_data"])])

    with capture_logs() as logs:
        assert server.put(scope).status_code == 500
        server.store.put_stores_then_fails = False
        assert server.put(scope).status_code == 201

    assert server.pubsub.data_updates() == []
    assert len(_not_published_warnings(logs)) == 1


def test_a_failed_sync_request_still_leaves_the_data_update_published(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.pubsub.sync_request_fails = True

    response = server.put(_scope(entries=[_entry(["policy_data"])]))

    assert response.status_code == 500
    assert len(server.pubsub.data_updates()) == 1


@pytest.mark.parametrize(
    "topics",
    [
        pytest.param(["other:data:policy_data"], id="another-scope-s-data-topic"),
        pytest.param(["other:policy:."], id="another-scope-s-policy-topic"),
    ],
)
def test_a_put_may_not_publish_data_entries_on_another_scope_s_topic(
    tmp_path: Path, topics: list[str]
) -> None:
    """A topic that is also another scope's, not in the token's allowed_scopes, is refused.

    ``acme:data:other:data:policy_data`` is also a topic of scope
    ``acme:data:other``, which the token's allowed_scopes does not list: the
    PUT is refused, as POST /scopes/{scope_id}/data/update refuses it.
    """
    server = _Server(tmp_path, claims={"peer_type": "datasource", "allowed_scopes": ["acme"]})

    response = server.put(_scope(entries=[_entry(topics)]))

    assert response.status_code == 403, response.text
    assert server.store.records == {}
    assert server.pubsub.published == []


# --- a scope that is not stored, with SCOPES_MISSING_SCOPE_DATA_NOT_FOUND -------


@pytest.mark.parametrize("external", [False, True], ids=["inline", "redirect"])
def test_a_scope_not_stored_gets_404_with_the_setting_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, external: bool
) -> None:
    """A scope that is not stored gets 404.

    Neither the redirect to OPAL_DATA_CONFIG_SOURCES's external source (with
    the caller's token) nor an empty config: 404, for a scope that is not
    stored.
    """
    if external:
        _external_source(monkeypatch, "http://external.test/data")
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_DATA_NOT_FOUND", True)
    server = _Server(tmp_path)

    response = server.client.get("/scopes/ghost/data", headers=_HEADERS, follow_redirects=False)

    assert response.status_code == 404, response.text
    assert "location" not in response.headers
    assert "sentinel-token-value" not in response.text


def test_a_stored_scope_is_served_with_the_setting_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_MISSING_SCOPE_DATA_NOT_FOUND", True)
    server = _Server(tmp_path, scopes=[_scope(entries=[_entry(["policy_data"])])])

    response = server.client.get("/scopes/acme/data", headers=_HEADERS)

    assert response.status_code == 200, response.text
    assert _entry_topics(response.json()) == [["acme:data:policy_data"]]


def test_the_missing_scope_setting_is_off_by_default() -> None:
    """The declared default: a scope not stored is answered as before."""
    entry = opal_server_config.entries["SCOPES_MISSING_SCOPE_DATA_NOT_FOUND"]

    assert entry.default is False
