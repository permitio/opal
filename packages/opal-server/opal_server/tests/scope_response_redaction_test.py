"""GET /scopes and GET /scopes/{id} mask the credentials a scope stores.

A scope's policy URL and data entry URLs can embed credentials
(``user:token@`` or ``?token=``), and an entry's fetcher config can carry
them anywhere: headers such as ``Authorization``, a database connection
string, a nested token. The two routes mask the URLs' credentials and every
string in each entry's config; the stored scope keeps them, and
GET /scopes/{id}/data, which scoped clients fetch their data sources from,
still serves them in full.
"""

import asyncio
import json
from typing import Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.scopes import Scope
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError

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
    f"https://fakeuser:{FAKE_URL_PASSWORD}@git.example.com/org/policy.git"
    f"?token={FAKE_URL_TOKEN}"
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
            {"url": "https://data.example.com/v1/plain", "topics": ["plain"]},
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


class InMemoryScopeRepository:
    def __init__(self):
        self._scopes: Dict[str, Scope] = {}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def put(self, scope: Scope):
        self._scopes[scope.scope_id] = scope

    async def all(self) -> List[Scope]:
        return list(self._scopes.values())


class NullPubSubEndpoint:
    async def publish(self, topics, data=None):
        pass


class FakeAuthenticator:
    """Mimics a JWTAuthenticator whose verifier is disabled (no public key)."""

    enabled = False

    def __call__(self):
        return {}


@pytest.fixture
def scopes() -> InMemoryScopeRepository:
    return InMemoryScopeRepository()


@pytest.fixture
def client(scopes):
    app = FastAPI()
    app.include_router(
        init_scope_router(scopes, FakeAuthenticator(), NullPubSubEndpoint(), None),
        prefix="/scopes",
    )
    with TestClient(app) as client:
        response = client.put("/scopes", json=SCOPE)
        assert response.status_code == 201, response.text
        yield client


def _assert_masked(scope_json: dict):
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
    assert first["url"] == (
        "https://***@data.example.com/v1/users?token=***&api_key=***&region=eu"
    )
    assert first["config"] == MASKED_HTTP_CONFIG
    assert first["topics"] == ["users"]
    assert first["dst_path"] == "/users"
    assert first["save_method"] == "PUT"
    assert first["periodic_update_interval"] == 60.0
    assert second["url"] == "postgresql://***@db.example.com:5432/app"
    assert second["config"] == MASKED_DB_CONFIG
    assert second["topics"] == ["roles"]
    expected_third = SCOPE["data"]["entries"][2]
    assert {k: third[k] for k in expected_third} == expected_third
    assert third["config"] is None


def _assert_absent(text: str):
    for value in FAKE_VALUES:
        assert value not in text, text


def test_get_scope_masks_url_credentials_and_entry_configs(client):
    response = client.get(f"/scopes/{SCOPE_ID}")

    assert response.status_code == 200
    assert response.json()["scope_id"] == SCOPE_ID
    _assert_masked(response.json())
    _assert_absent(response.text)


def test_get_all_scopes_masks_url_credentials_and_entry_configs(client):
    response = client.get("/scopes")

    assert response.status_code == 200
    (scope_json,) = response.json()
    assert scope_json["scope_id"] == SCOPE_ID
    _assert_masked(scope_json)
    _assert_absent(response.text)


def test_the_stored_scope_keeps_its_credentials(client, scopes):
    client.get(f"/scopes/{SCOPE_ID}")
    client.get("/scopes")

    stored = asyncio.run(scopes.get(SCOPE_ID))
    assert stored.policy.url == POLICY_URL
    assert [(e.url, e.config) for e in stored.data.entries[:2]] == [
        (DATA_URL, HTTP_CONFIG),
        (DB_URL, DB_CONFIG),
    ]


def test_scoped_clients_still_get_the_entry_configs(client):
    response = client.get(f"/scopes/{SCOPE_ID}/data")

    assert response.status_code == 200
    first, second, _ = response.json()["entries"]
    assert (first["url"], first["config"]) == (DATA_URL, HTTP_CONFIG)
    assert (second["url"], second["config"]) == (DB_URL, DB_CONFIG)


@pytest.mark.parametrize(
    "config,masked",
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
def test_entry_configs_of_any_shape_are_masked(scopes, config, masked):
    """Only the top-level ``fetcher`` names the fetch provider."""
    body = json.loads(json.dumps(SCOPE))
    body["data"]["entries"][0]["config"] = config
    app = FastAPI()
    app.include_router(
        init_scope_router(scopes, FakeAuthenticator(), NullPubSubEndpoint(), None),
        prefix="/scopes",
    )
    with TestClient(app) as client:
        assert client.put("/scopes", json=body).status_code == 201
        response = client.get(f"/scopes/{SCOPE_ID}")

    assert response.status_code == 200
    assert response.json()["data"]["entries"][0]["config"] == masked
