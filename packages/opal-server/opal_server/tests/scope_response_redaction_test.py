"""GET /scopes and GET /scopes/{id} mask the credentials a scope stores.

Neither route returns a scope's git auth (``policy.auth``): both drop it
through ``response_model_exclude``. For the list route the exclude addresses
every item (``__all__``), since a bare ``{"policy": {"auth"}}`` does not apply
to the items of a ``List[Scope]`` response model.

A scope's policy URL and data entry URLs can embed credentials
(``user:token@`` or ``?token=``), and an entry's fetcher config can carry
them anywhere: headers such as ``Authorization``, a database connection
string, a nested token. So can the data an entry holds inline. The two routes
mask the URLs' credentials and every string in each entry's config and inline
data; the stored scope keeps them, and GET /scopes/{id}/data, which scoped
clients fetch their data sources from, still serves them in full.

PUT /scopes refuses a policy URL with a credential in its query string, which
no sync can use; the scope here is stored as an earlier release stored it.
"""

import asyncio
import json
from collections.abc import Iterator
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.tests.scope_fakes import UNUSED_SCOPES_SERVICE, PutNewOnPut
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import NullPubSub as NullPubSubEndpoint

SCOPE_ID = "fake-scope"
FAKE_URL_PASSWORD = "FAKE-URL-PASS-123"
FAKE_URL_TOKEN = "FAKE-URL-TOKEN-456"
FAKE_BEARER = "FAKE-KEY-789"
FAKE_API_KEY = "FAKE-API-KEY-321"
FAKE_DATA_TOKEN = "FAKE-DATA-TOKEN-654"
FAKE_DB_PASSWORD = "FAKE-DB-PASS-987"
FAKE_DB_TOKEN = "FAKE-DB-TOKEN-246"
FAKE_VALUES = (
    FAKE_URL_PASSWORD,
    FAKE_URL_TOKEN,
    FAKE_BEARER,
    FAKE_API_KEY,
    FAKE_DATA_TOKEN,
    FAKE_DB_PASSWORD,
    FAKE_DB_TOKEN,
)

POLICY_URL = (
    f"https://fakeuser:{FAKE_URL_PASSWORD}@git.example.com/org/policy.git?token={FAKE_URL_TOKEN}"
)
DATA_URL = (
    f"https://reader:{FAKE_URL_PASSWORD}@data.example.com/v1/users"
    f"?token={FAKE_DATA_TOKEN}&api_key={FAKE_API_KEY}&region=eu"
)
HTTP_CONFIG = {
    "fetcher": "HttpFetchProvider",
    "headers": {
        "Authorization": f"Bearer {FAKE_BEARER}",
        "X-Api-Key": FAKE_API_KEY,
        "Accept": "application/json",
    },
    "method": "get",
    "is_json": True,
}
DB_URL = f"postgresql://reader:{FAKE_DB_PASSWORD}@db.example.com:5432/app"
DB_CONFIG = {
    "fetcher": "PostgresFetchProvider",
    "connection_string": DB_URL,
    "query": "SELECT id, role FROM roles",
    "connection_params": {
        "sslmode": "require",
        "auth": {"token": FAKE_DB_TOKEN},
        "port": 5432,
    },
    "hosts": ["db-1.example.com", "db-2.example.com"],
    "fetch_one": False,
    "dict_key": None,
}
PLAIN_ENTRY = {"url": "https://data.example.com/v1/plain", "topics": ["plain"]}
SCOPE = {
    "scope_id": SCOPE_ID,
    "policy": {
        "source_type": "git",
        "url": POLICY_URL,
        "auth": {"auth_type": "none"},
        "branch": "release",
        "directories": ["policies"],
        "poll_updates": True,
    },
    "data": {
        "entries": [
            {
                "url": DATA_URL,
                "config": HTTP_CONFIG,
                "topics": ["users"],
                "dst_path": "/users",
                "periodic_update_interval": 60.0,
            },
            {"url": DB_URL, "config": DB_CONFIG, "topics": ["roles"]},
            PLAIN_ENTRY,
        ]
    },
}
# Every string masked, keys and structure kept; the fetch provider's name and
# the non-string values stay.
MASKED_HTTP_CONFIG = {
    "fetcher": "HttpFetchProvider",
    "headers": {"Authorization": "***", "X-Api-Key": "***", "Accept": "***"},
    "method": "***",
    "is_json": True,
}
MASKED_DB_CONFIG = {
    "fetcher": "PostgresFetchProvider",
    "connection_string": "***",
    "query": "***",
    "connection_params": {"sslmode": "***", "auth": {"token": "***"}, "port": 5432},
    "hosts": ["***", "***"],
    "fetch_one": False,
    "dict_key": None,
}


class InMemoryScopeRepository(PutNewOnPut):
    def __init__(self) -> None:
        self._scopes: dict[str, Scope] = {}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def put(self, scope: Scope) -> None:
        self._scopes[scope.scope_id] = scope

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())


@pytest.fixture
def scopes() -> InMemoryScopeRepository:
    return InMemoryScopeRepository()


def _app(scopes: InMemoryScopeRepository) -> FastAPI:
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, scopes),
            cast(JWTAuthenticator, FakeAuthenticator()),
            cast(PubSubEndpoint, NullPubSubEndpoint()),
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )
    return app


def _store(scopes: InMemoryScopeRepository, body: dict[str, Any]) -> None:
    """Store ``body`` as a scope, past PUT /scopes, which refuses POLICY_URL now."""
    asyncio.run(scopes.put(Scope.model_validate(body)))


@pytest.fixture
def client(scopes: InMemoryScopeRepository) -> Iterator[TestClient]:
    _store(scopes, SCOPE)
    with TestClient(_app(scopes)) as client:
        yield client


def _assert_masked(scope_json: dict[str, Any]) -> None:
    policy = scope_json["policy"]
    assert "auth" not in policy
    assert policy == {
        "source_type": "git",
        "url": "https://***@git.example.com/org/policy.git?token=***",
        "branch": "release",
        "directories": ["policies"],
        "extensions": [".rego", ".json"],
        "bundle_ignore": None,
        "manifest": ".manifest",
        "poll_updates": True,
    }
    first, second, third = scope_json["data"]["entries"]
    assert first["url"] == ("https://***@data.example.com/v1/users?token=***&api_key=***&region=eu")
    assert first["config"] == MASKED_HTTP_CONFIG
    assert first["topics"] == ["users"]
    assert first["dst_path"] == "/users"
    assert first["save_method"] == "PUT"
    assert first["periodic_update_interval"] == 60.0
    assert second["url"] == "postgresql://***@db.example.com:5432/app"
    assert second["config"] == MASKED_DB_CONFIG
    assert second["topics"] == ["roles"]
    assert {k: third[k] for k in PLAIN_ENTRY} == PLAIN_ENTRY
    assert third["config"] is None


def _assert_absent(text: str) -> None:
    for value in FAKE_VALUES:
        assert value not in text, text


def test_get_scope_masks_url_credentials_and_entry_configs(client: TestClient) -> None:
    response = client.get(f"/scopes/{SCOPE_ID}")

    assert response.status_code == 200
    assert response.json()["scope_id"] == SCOPE_ID
    _assert_masked(response.json())
    _assert_absent(response.text)


def test_get_all_scopes_masks_url_credentials_and_entry_configs(client: TestClient) -> None:
    response = client.get("/scopes")

    assert response.status_code == 200
    (scope_json,) = response.json()
    assert scope_json["scope_id"] == SCOPE_ID
    _assert_masked(scope_json)
    _assert_absent(response.text)


def test_the_stored_scope_keeps_its_credentials(
    client: TestClient, scopes: InMemoryScopeRepository
) -> None:
    client.get(f"/scopes/{SCOPE_ID}")
    client.get("/scopes")

    stored = asyncio.run(scopes.get(SCOPE_ID))
    assert stored.policy.url == POLICY_URL
    assert [(e.url, e.config) for e in stored.data.entries[:2]] == [
        (DATA_URL, HTTP_CONFIG),
        (DB_URL, DB_CONFIG),
    ]


def test_scoped_clients_still_get_the_entry_configs(client: TestClient) -> None:
    response = client.get(f"/scopes/{SCOPE_ID}/data")

    assert response.status_code == 200
    first, second, _ = response.json()["entries"]
    assert (first["url"], first["config"]) == (DATA_URL, HTTP_CONFIG)
    assert (second["url"], second["config"]) == (DB_URL, DB_CONFIG)


@pytest.mark.parametrize(
    ("config", "masked"),
    [
        ({}, {}),
        ({"headers": None}, {"headers": None}),
        ({"headers": [["Authorization", "x"]]}, {"headers": [["***", "***"]]}),
        (
            {"retries": 3, "ratio": 0.5, "verify": False, "proxy": None},
            {"retries": 3, "ratio": 0.5, "verify": False, "proxy": None},
        ),
        (
            {"fetcher": "SomeFetchProvider", "inner": {"fetcher": "x", "ids": [1]}},
            {"fetcher": "SomeFetchProvider", "inner": {"fetcher": "***", "ids": [1]}},
        ),
    ],
    ids=["empty", "null-headers", "header-pairs", "non-strings", "nested-fetcher"],
)
def test_entry_configs_of_any_shape_are_masked(
    scopes: InMemoryScopeRepository, config: dict[str, object], masked: dict[str, object]
) -> None:
    """Only the top-level ``fetcher`` names the fetch provider."""
    body = json.loads(json.dumps(SCOPE))
    body["data"]["entries"][0]["config"] = config
    _store(scopes, body)
    with TestClient(_app(scopes)) as client:
        response = client.get(f"/scopes/{SCOPE_ID}")

    assert response.status_code == 200
    assert response.json()["data"]["entries"][0]["config"] == masked


FAKE_INLINE = "FAKE-INLINE-135"


@pytest.mark.parametrize(
    ("save_method", "data", "masked"),
    [
        pytest.param(
            "PUT",
            {"api_key": FAKE_INLINE, "plan": {"seats": 5, "owners": [FAKE_INLINE]}, "on": True},
            {"api_key": "***", "plan": {"seats": 5, "owners": ["***"]}, "on": True},
            id="dict",
        ),
        pytest.param(
            "PUT",
            [FAKE_INLINE, {"token": FAKE_INLINE}, 7, None],
            ["***", {"token": "***"}, 7, None],
            id="list",
        ),
        pytest.param(
            "PATCH",
            [
                {"op": "add", "path": "/users/1", "value": {"key": FAKE_INLINE}, "from": None},
                {"op": "replace", "path": "/key", "value": FAKE_INLINE, "from": None},
                {"op": "move", "path": "/new", "value": None, "from": "/old"},
            ],
            [
                {"op": "add", "path": "/users/1", "value": {"key": "***"}, "from": None},
                {"op": "replace", "path": "/key", "value": "***", "from": None},
                {"op": "move", "path": "/new", "value": None, "from": "/old"},
            ],
            id="json-patch",
        ),
        pytest.param("PUT", {}, {}, id="empty"),
        pytest.param("PUT", None, None, id="none"),
    ],
)
def test_an_entry_s_inline_data_is_masked_but_for_its_clients(
    scopes: InMemoryScopeRepository, save_method: str, data: object, masked: object
) -> None:
    """Unmasked, both routes return the data as it is stored."""
    entry = {**PLAIN_ENTRY, "save_method": save_method, "data": data}
    body = {**SCOPE, "data": {"entries": [entry]}}
    _store(scopes, body)

    with TestClient(_app(scopes)) as client:
        one = client.get(f"/scopes/{SCOPE_ID}")
        every = client.get("/scopes")
        served = client.get(f"/scopes/{SCOPE_ID}/data")

    assert [r.status_code for r in (one, every, served)] == [200, 200, 200]
    for scope_json in (one.json(), *every.json()):
        assert [e["data"] for e in scope_json["data"]["entries"]] == [masked]
    for response in (one, every):
        assert FAKE_INLINE not in response.text
    assert [e["data"] for e in served.json()["entries"]] == [data]
    assert asyncio.run(scopes.get(SCOPE_ID)) == Scope.model_validate(body)


# --- policy.auth: dropped for every kind of git auth --------------------------

FAKE_GIT_TOKEN = "FAKE-KEY-123"
FAKE_GIT_PASSWORD = "fakepass-FAKE-456"
FAKE_GIT_PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKE-PRIVATE-KEY-789\n-----END OPENSSH PRIVATE KEY-----"
)
FAKE_GIT_AUTH_VALUES = (
    FAKE_GIT_TOKEN,
    FAKE_GIT_PASSWORD,
    FAKE_GIT_PRIVATE_KEY,
    "FAKE-PRIVATE-KEY-789",
)

GIT_AUTHS = {
    "token": GitHubTokenAuthData(token=FAKE_GIT_TOKEN),
    "userpass": UserPassAuthData(username="fakeuser", password=FAKE_GIT_PASSWORD),
    "ssh": SSHAuthData(username="git", private_key=FAKE_GIT_PRIVATE_KEY),
    "none": NoAuthData(),
}


def _scope(
    scope_id: str, auth: GitHubTokenAuthData | UserPassAuthData | SSHAuthData | NoAuthData
) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=f"https://git.example.com/org/{scope_id}.git",
            auth=auth,
        ),
    )


@pytest.fixture
def auth_client(scopes: InMemoryScopeRepository) -> Iterator[TestClient]:
    for name, auth in GIT_AUTHS.items():
        asyncio.run(scopes.put(_scope(name, auth)))
    with TestClient(_app(scopes)) as client:
        yield client


def _assert_no_auth(scope_json: dict[str, Any]) -> None:
    assert "auth" not in scope_json["policy"], scope_json
    # The rest of the policy source is still returned.
    assert scope_json["policy"]["url"].startswith("https://git.example.com/org/")


def test_get_all_scopes_omits_policy_auth(auth_client: TestClient) -> None:
    response = auth_client.get("/scopes")

    assert response.status_code == 200
    scopes = response.json()
    assert {s["scope_id"] for s in scopes} == set(GIT_AUTHS)
    for scope_json in scopes:
        _assert_no_auth(scope_json)
    for value in FAKE_GIT_AUTH_VALUES:
        assert value not in response.text
        assert value not in json.dumps(scopes)


@pytest.mark.parametrize("scope_id", sorted(GIT_AUTHS))
def test_get_scope_omits_policy_auth(auth_client: TestClient, scope_id: str) -> None:
    response = auth_client.get(f"/scopes/{scope_id}")

    assert response.status_code == 200
    _assert_no_auth(response.json())
    for value in FAKE_GIT_AUTH_VALUES:
        assert value not in response.text
