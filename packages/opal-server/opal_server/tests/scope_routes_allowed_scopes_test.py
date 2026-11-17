"""A token's allowed_scopes claim on every scope route.

A token that carries the claim is held to the scopes it lists. A route
that names a scope (in its path, or in PUT /scopes's body) answers 403
for any other scope, before it reads or changes anything, and logs a
WARNING that names the scope. GET /scopes lists only the token's scopes,
and POST /scopes/refresh, a pass over every scope, is refused. A claim
that is not a list is refused on every route.

A token without the claim, and every caller while authentication is off,
are not limited on the routes that manage scopes. GET
/scopes/{scope_id}/policy and /data serve, with authentication on, only
a token whose claim lists the scope, as before.
"""

import json
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService

_STORED = ["acme", "acme:prod", "other"]
_TOKEN = "sentinel-token-value"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}

_ALLOWED = "allowed"
# Refused for the scope it names: the WARNING names the scope.
_REFUSED_SCOPE = "refused-scope"
# Refused for its malformed claim, whatever the scope.
_REFUSED_CLAIM = "refused-claim"


def _scope(scope_id: str, branch: str = "main") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git.example.test/policy.git",
            branch=branch,
            auth=NoAuthData(),
        ),
    )


class _Scopes:
    """A scope store on a dict."""

    def __init__(self, scope_ids: List[str]) -> None:
        self.records = {scope_id: _scope(scope_id) for scope_id in scope_ids}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.records:
            raise ScopeNotFoundError(scope_id)
        return self.records[scope_id]

    async def all(self) -> List[Scope]:
        return list(self.records.values())

    async def put(self, scope: Scope) -> None:
        self.records[scope.scope_id] = scope

    async def delete(self, scope_id: str) -> None:
        self.records.pop(scope_id, None)


class _Authenticator:
    """A JWTAuthenticator's answer for every request: these claims, or, with
    None, authentication off (no public key), where every caller has empty
    claims."""

    def __init__(self, claims: Optional[Dict[str, Any]]) -> None:
        self.enabled = claims is not None
        self._claims = claims or {}

    def __call__(self) -> Dict[str, Any]:
        return dict(self._claims)


class _PubSub:
    def __init__(self) -> None:
        self.published: List[Any] = []

    async def publish(self, topics, data=None) -> None:
        self.published.append((topics, data))


class _Server:
    """The scope routes over a store holding ``_STORED``."""

    def __init__(self, tmp_path, claims: Optional[Dict[str, Any]], pubsub=True):
        self.store = _Scopes(_STORED)
        self.initial = dict(self.store.records)
        self.pubsub = _PubSub() if pubsub else None
        service = ScopesService(
            base_dir=tmp_path, scopes=self.store, pubsub_endpoint=self.pubsub
        )
        app = FastAPI()
        app.include_router(
            init_scope_router(self.store, _Authenticator(claims), self.pubsub, service),
            prefix="/scopes",
        )
        self.client = TestClient(app)

    def untouched(self) -> bool:
        published = self.pubsub.published if self.pubsub else []
        return self.store.records == self.initial and published == []


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))

    async def publish_now(self, topics, data=None):
        await self._publish_impl(topics, data)

    # The data update routes publish in a task of their own; publish within the
    # request instead, so that an update that went out is seen here.
    monkeypatch.setattr(ServerSideTopicPublisher, "publish", publish_now)
    monkeypatch.setattr(
        GitPolicyFetcher,
        "make_bundle",
        lambda self, base_hash: PolicyBundle(
            manifest=[],
            hash=f"{self._scope_id}-head",
            data_modules=[],
            policy_modules=[],
        ),
    )


def _datasource(**claims: Any) -> Dict[str, Any]:
    return {"peer_type": "datasource", **claims}


# (claims, the scope the request names, what the routes that manage scopes
# answer, what the policy and data routes answer)
_CASES = [
    pytest.param(
        _datasource(allowed_scopes=["acme"]), "acme", _ALLOWED, _ALLOWED, id="in-list"
    ),
    pytest.param(
        _datasource(allowed_scopes=["acme"]),
        "other",
        _REFUSED_SCOPE,
        _REFUSED_SCOPE,
        id="out-of-list",
    ),
    pytest.param(
        _datasource(allowed_scopes=["acme"]),
        "ghost",
        _REFUSED_SCOPE,
        _REFUSED_SCOPE,
        id="out-of-list-not-stored",
    ),
    pytest.param(_datasource(), "other", _ALLOWED, _REFUSED_SCOPE, id="no-claim"),
    pytest.param(
        _datasource(allowed_scopes="other"),
        "other",
        _REFUSED_CLAIM,
        _REFUSED_CLAIM,
        id="claim-is-a-string",
    ),
    pytest.param(
        _datasource(allowed_scopes={"other": True}),
        "other",
        _REFUSED_CLAIM,
        _REFUSED_CLAIM,
        id="claim-is-an-object",
    ),
    pytest.param(
        _datasource(allowed_scopes=None),
        "other",
        _REFUSED_CLAIM,
        _REFUSED_CLAIM,
        id="claim-is-null",
    ),
    pytest.param(
        _datasource(allowed_scopes=[]),
        "acme",
        _REFUSED_SCOPE,
        _REFUSED_SCOPE,
        id="empty-list",
    ),
    pytest.param(
        _datasource(allowed_scopes=["acme:prod"]),
        "acme:prod",
        _ALLOWED,
        _ALLOWED,
        id="colon-in-list",
    ),
    pytest.param(
        _datasource(allowed_scopes=["acme"]),
        "acme:prod",
        _REFUSED_SCOPE,
        _REFUSED_SCOPE,
        id="colon-prefix-listed",
    ),
    pytest.param(
        _datasource(allowed_scopes=["acme:prod"]),
        "acme",
        _REFUSED_SCOPE,
        _REFUSED_SCOPE,
        id="colon-longer-id-listed",
    ),
    pytest.param(None, "other", _ALLOWED, _ALLOWED, id="auth-disabled"),
]


def _logged(logs: CapturedLogs, level: str) -> List[str]:
    records = [json.loads(line)["record"] for line in logs.serialized]
    return [r["message"] for r in records if r["level"]["name"] == level]


def _warnings(logs: CapturedLogs) -> List[str]:
    return _logged(logs, "WARNING")


def _assert_refused(
    response: Response,
    server: _Server,
    logs: CapturedLogs,
    scope_id: str,
    outcome,
    level: str = "WARNING",
):
    """A 403 that changed nothing, logged at ``level`` (and at no higher
    level)."""
    assert response.status_code == 403, response.text
    assert server.untouched()
    assert "policy" not in response.json()
    logged = _logged(logs, level)
    if outcome == _REFUSED_SCOPE:
        assert any(f"scope {scope_id}:" in m for m in logged), logged
    else:
        assert any("allowed_scopes claim is not a list" in m for m in logged), logged
    if level != "WARNING":
        assert not [w for w in _warnings(logs) if "Refused" in w], _warnings(logs)
    assert _TOKEN not in logs.combined


# --- the routes that name a scope -------------------------------------------


def _manage(server: _Server, route: str, scope_id: str) -> Response:
    client = server.client
    match route:
        case "PUT /scopes":
            body = _scope(scope_id, branch="release").model_dump(mode="json")
            return client.put("/scopes", json=body, headers=_HEADERS)
        case "GET /scopes/{id}":
            return client.get(f"/scopes/{scope_id}", headers=_HEADERS)
        case "DELETE /scopes/{id}":
            return client.delete(f"/scopes/{scope_id}", headers=_HEADERS)
        case "POST /scopes/{id}/refresh":
            return client.post(f"/scopes/{scope_id}/refresh", headers=_HEADERS)
        case "POST /scopes/{id}/data/update":
            update = {
                "entries": [
                    {
                        "url": "http://data.example.test",
                        "topics": ["policy_data"],
                        "dst_path": "/x",
                    }
                ],
            }
            return client.post(
                f"/scopes/{scope_id}/data/update", json=update, headers=_HEADERS
            )
    raise AssertionError(f"no such route in this test: {route}")


def _manage_acted(server: _Server, route: str, scope_id: str, response) -> bool:
    """Whether the route did, for the scope, what it does when allowed."""
    published = server.pubsub.published
    match route:
        case "PUT /scopes":
            stored = server.store.records.get(scope_id)
            return (
                response.status_code == 201
                and stored is not None
                and stored.policy.branch == "release"
            )
        case "GET /scopes/{id}":
            served = _scope(scope_id).model_dump(
                mode="json", exclude={"policy": {"auth"}}
            )
            return response.status_code == 200 and response.json() == served
        case "DELETE /scopes/{id}":
            return response.status_code == 204 and scope_id not in server.store.records
        case "POST /scopes/{id}/refresh":
            return response.status_code == 200 and [
                data["scope_id"] for _, data in published
            ] == [scope_id]
        case "POST /scopes/{id}/data/update":
            return response.status_code == 200 and [
                list(topics) for topics, _ in published
            ] == [[f"{scope_id}:data:policy_data"]]
    raise AssertionError(f"no such route in this test: {route}")


_MANAGE_ROUTES = [
    "PUT /scopes",
    "GET /scopes/{id}",
    "DELETE /scopes/{id}",
    "POST /scopes/{id}/refresh",
    "POST /scopes/{id}/data/update",
]


@pytest.mark.parametrize("route", _MANAGE_ROUTES)
@pytest.mark.parametrize("claims, scope_id, outcome, _served", _CASES)
def test_a_route_that_names_a_scope_holds_the_token_to_its_scopes(
    tmp_path, route, claims, scope_id, outcome, _served
):
    server = _Server(tmp_path, claims)

    with capture_logs() as logs:
        response = _manage(server, route, scope_id)

    if outcome == _ALLOWED:
        assert _manage_acted(server, route, scope_id, response), response.text
    else:
        _assert_refused(response, server, logs, scope_id, outcome)


@pytest.mark.parametrize("route", _MANAGE_ROUTES)
def test_a_token_of_another_peer_type_is_refused_as_before(tmp_path, route):
    server = _Server(
        tmp_path, {"peer_type": "client", "allowed_scopes": ["acme", "other"]}
    )

    response = _manage(server, route, "other")

    assert response.status_code == 401
    assert server.untouched()


# --- the policy and data routes ---------------------------------------------


def _serve(server: _Server, route: str, scope_id: str) -> Response:
    # A base hash keeps the policy route from waiting for a fetch of the branch.
    path = {
        "policy": f"/scopes/{scope_id}/policy?base_hash=abc",
        "data": f"/scopes/{scope_id}/data",
    }[route]
    return server.client.get(path, headers=_HEADERS)


@pytest.mark.parametrize("route", ["policy", "data"])
@pytest.mark.parametrize("claims, scope_id, _managed, outcome", _CASES)
def test_the_policy_and_data_routes_serve_only_the_token_s_scopes(
    tmp_path, route, claims, scope_id, _managed, outcome
):
    server = _Server(tmp_path, claims, pubsub=False)

    with capture_logs() as logs:
        response = _serve(server, route, scope_id)

    if outcome == _ALLOWED:
        assert response.status_code == 200, response.text
        if route == "policy":
            assert response.json()["hash"] == f"{scope_id}-head"
        else:
            assert response.json() == {"entries": []}
    else:
        # Clients poll these routes: a refusal is logged at DEBUG, not once per
        # retry at WARNING.
        _assert_refused(response, server, logs, scope_id, outcome, level="DEBUG")


def test_a_listed_scope_that_is_not_stored_is_answered_as_an_unknown_scope(
    tmp_path,
):
    server = _Server(tmp_path, _datasource(allowed_scopes=["ghost"]), pubsub=False)

    # No "default" scope is stored, so the policy route has no bundle to serve.
    assert _serve(server, "policy", "ghost").status_code == 404
    data = _serve(server, "data", "ghost")
    assert data.status_code == 200
    assert data.json() == opal_server_config.DATA_CONFIG_SOURCES.config.model_dump(
        mode="json"
    )


# --- the routes that list scopes --------------------------------------------


def _listed(response: Response) -> List[str]:
    assert response.status_code == 200, response.text
    return [scope["scope_id"] for scope in response.json()]


@pytest.mark.parametrize(
    "claims, listed",
    [
        pytest.param(
            _datasource(allowed_scopes=["other", "acme"]),
            ["acme", "other"],
            id="in-list",
        ),
        pytest.param(
            _datasource(allowed_scopes=["acme", "ghost"]),
            ["acme"],
            id="a-listed-scope-not-stored",
        ),
        pytest.param(_datasource(allowed_scopes=[]), [], id="empty-list"),
        pytest.param(
            _datasource(allowed_scopes=["acme:prod"]), ["acme:prod"], id="colon"
        ),
        pytest.param(_datasource(allowed_scopes=["acme"]), ["acme"], id="colon-prefix"),
        pytest.param(_datasource(), _STORED, id="no-claim"),
        pytest.param(None, _STORED, id="auth-disabled"),
    ],
)
def test_a_listing_shows_only_the_token_s_scopes(tmp_path, claims, listed):
    server = _Server(tmp_path, claims)

    response = server.client.get("/scopes", headers=_HEADERS)

    assert _listed(response) == listed
    assert server.untouched()


def test_a_listed_scope_is_answered_as_a_token_without_the_claim_gets_it(tmp_path):
    unconfined = _Server(tmp_path, _datasource()).client.get("/scopes").json()
    confined = (
        _Server(tmp_path, _datasource(allowed_scopes=["acme:prod"]))
        .client.get("/scopes")
        .json()
    )

    assert confined == [s for s in unconfined if s["scope_id"] == "acme:prod"]
    assert "auth" not in confined[0]["policy"]


@pytest.mark.parametrize("claim", ["acme", {"acme": True}, None], ids=repr)
def test_a_listing_refuses_a_claim_that_is_not_a_list(tmp_path, claim):
    server = _Server(tmp_path, _datasource(allowed_scopes=claim))

    with capture_logs() as logs:
        response = server.client.get("/scopes", headers=_HEADERS)

    _assert_refused(response, server, logs, "", _REFUSED_CLAIM)


# --- POST /scopes/refresh: a pass over every scope --------------------------


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_datasource(allowed_scopes=["acme"]), id="in-list"),
        pytest.param(_datasource(allowed_scopes=_STORED), id="every-stored-scope"),
        pytest.param(_datasource(allowed_scopes=[]), id="empty-list"),
        pytest.param(_datasource(allowed_scopes=["acme:prod"]), id="colon"),
    ],
)
def test_refreshing_all_scopes_is_refused_to_a_confined_token(tmp_path, claims):
    server = _Server(tmp_path, claims)

    with capture_logs() as logs:
        response = server.client.post("/scopes/refresh", headers=_HEADERS)

    assert response.status_code == 403
    assert "POST /scopes/{scope_id}/refresh" in response.json()["detail"]
    assert server.untouched()
    assert any("Refused to refresh all scopes" in w for w in _warnings(logs))
    assert _TOKEN not in logs.combined


@pytest.mark.parametrize("claim", ["acme", {"acme": True}, None], ids=repr)
def test_refreshing_all_scopes_refuses_a_claim_that_is_not_a_list(tmp_path, claim):
    server = _Server(tmp_path, _datasource(allowed_scopes=claim))

    with capture_logs() as logs:
        response = server.client.post("/scopes/refresh", headers=_HEADERS)

    _assert_refused(response, server, logs, "", _REFUSED_CLAIM)


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_datasource(), id="no-claim"),
        pytest.param(None, id="auth-disabled"),
    ],
)
def test_refreshing_all_scopes_is_unchanged_for_an_unconfined_caller(tmp_path, claims):
    server = _Server(tmp_path, claims)

    response = server.client.post("/scopes/refresh", headers=_HEADERS)

    assert response.status_code == 200
    assert server.pubsub.published == [
        (opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, None)
    ]


# --- POST /scopes/{scope_id}/data/update: the topics it publishes on ---------


def _update(server: _Server, scope_id: str, *entry_topics: List[str]) -> Response:
    entries = [
        {"url": "http://data.example.test", "topics": topics, "dst_path": "/x"}
        for topics in entry_topics
    ]
    return server.client.post(
        f"/scopes/{scope_id}/data/update", json={"entries": entries}, headers=_HEADERS
    )


def _published_topics(server: _Server) -> List[List[str]]:
    return [sorted(topics) for topics, _ in server.pubsub.published]


@pytest.mark.parametrize(
    "claims, entry_topics, published",
    [
        pytest.param(
            _datasource(allowed_scopes=["acme"]),
            [["policy_data/users"]],
            ["acme:data:policy_data", "acme:data:policy_data/users"],
            id="own-scope",
        ),
        pytest.param(
            _datasource(allowed_scopes=["acme"]),
            [["a:b"]],
            ["acme:data:a:b"],
            id="colon-but-no-scope-marker",
        ),
        pytest.param(
            _datasource(allowed_scopes=["acme", "acme:data:other"]),
            [["other:data:policy_data"]],
            ["acme:data:other:data:policy_data"],
            id="both-scopes-listed",
        ),
        pytest.param(
            _datasource(),
            [["other:data:policy_data"]],
            ["acme:data:other:data:policy_data"],
            id="no-claim",
        ),
        pytest.param(
            None,
            [["other:data:policy_data"]],
            ["acme:data:other:data:policy_data"],
            id="auth-disabled",
        ),
    ],
)
def test_a_scope_data_update_publishes_on_the_token_s_scopes_topics(
    tmp_path, claims, entry_topics, published
):
    server = _Server(tmp_path, claims)

    response = _update(server, "acme", *entry_topics)

    assert response.status_code == 200, response.text
    assert _published_topics(server) == [sorted(published)]


@pytest.mark.parametrize(
    "entry_topics, foreign",
    [
        pytest.param(
            [["other:data:policy_data"]],
            "acme:data:other:data:policy_data",
            id="another-scope-s-data-topic",
        ),
        pytest.param(
            [["other:policy:."]],
            "acme:data:other:policy:.",
            id="another-scope-s-policy-topic",
        ),
        pytest.param(
            [["policy_data"], ["other:data:policy_data"]],
            "acme:data:other:data:policy_data",
            id="one-entry-of-two",
        ),
        pytest.param(
            [["policy_data", "x:data:y"]],
            "acme:data:x:data:y",
            id="one-topic-of-two",
        ),
    ],
)
def test_a_scope_data_update_may_not_reach_another_scope_s_topic(
    tmp_path, entry_topics, foreign
):
    """The route prefixes each topic with "<scope_id>:data:", and a topic that
    holds ":data:" or ":policy:" itself would then also be a topic of another
    scope ("acme:data:other"), which the token's claim does not list.

    /ws and POST /data/config refuse such a topic to the same token.
    """
    server = _Server(tmp_path, _datasource(allowed_scopes=["acme"]))

    with capture_logs() as logs:
        response = _update(server, "acme", *entry_topics)

    assert response.status_code == 403, response.text
    assert server.untouched()
    assert foreign in response.json()["detail"]
    warnings = _warnings(logs)
    assert any("scope acme:" in w and foreign in w for w in warnings), warnings
    assert _TOKEN not in logs.combined
