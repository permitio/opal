"""PUT /scopes refuses a scope id whose own topics would also be another
scope's.

A scope's topics are ``<scope_id>:policy:...`` and ``<scope_id>:data:...``,
and the server takes the text before each ``:policy:`` and ``:data:`` in a
topic for a scope the topic belongs to. A scope id that holds one of those
markers (``x:data:y``), or ends where its topics would complete one
(``x:data``), makes its topics another scope's too, so a client whose token
lists only that scope could not subscribe to them. PUT /scopes answers 422
for such an id and stores nothing.
"""

from typing import Any, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.pubsub import foreign_topics_for_log
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService

_REFUSED = [
    "x:data:y",
    "x:policy:y",
    ":data:",
    ":policy:",
    "x:data:",
    "x:data",
    "x:policy",
    ":data",
    "a::policy",
]
_TAKEN = [
    "0123456789abcdef0123456789abcdef",
    "acme",
    "acme:prod",
    "data",
    "policy",
    "x:datax",
    "x:data-y",
    "x:dat",
    "x:policyy",
    "data:x",
    "x:",
    "x::y",
]


class _Scopes:
    def __init__(self) -> None:
        self.records: dict = {}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.records:
            raise ScopeNotFoundError(scope_id)
        return self.records[scope_id]

    async def put(self, scope: Scope) -> None:
        self.records[scope.scope_id] = scope


class _PubSub:
    def __init__(self) -> None:
        self.published: List[Any] = []

    async def publish(self, topics, data=None) -> None:
        self.published.append((topics, data))


class _Authenticator:
    enabled = False

    def __call__(self):
        return {}


def _put(tmp_path, monkeypatch, scope_id: str):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store, pubsub = _Scopes(), _PubSub()
    service = ScopesService(base_dir=tmp_path, scopes=store, pubsub_endpoint=pubsub)
    app = FastAPI()
    app.include_router(
        init_scope_router(store, _Authenticator(), pubsub, service), prefix="/scopes"
    )
    scope = Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git.example.test/policy.git",
            branch="main",
            auth=NoAuthData(),
        ),
    )
    response = TestClient(app).put("/scopes", json=scope.model_dump(mode="json"))
    return response, store, pubsub


@pytest.mark.parametrize("scope_id", _REFUSED)
def test_put_refuses_a_scope_id_whose_topics_are_another_scope_s(
    tmp_path, monkeypatch, scope_id
):
    response, store, pubsub = _put(tmp_path, monkeypatch, scope_id)

    assert response.status_code == 422, response.text
    error = response.json()["detail"]["error"]
    assert repr(scope_id) in error and ":data:" in error and ":policy:" in error
    assert store.records == {}
    assert pubsub.published == []


@pytest.mark.parametrize("scope_id", _TAKEN)
def test_put_takes_any_other_scope_id(tmp_path, monkeypatch, scope_id):
    response, store, _ = _put(tmp_path, monkeypatch, scope_id)

    assert response.status_code == 201, response.text
    assert list(store.records) == [scope_id]


@pytest.mark.parametrize(
    "scope_id, refused",
    [(s, True) for s in _REFUSED] + [(s, False) for s in _TAKEN],
)
def test_the_ids_refused_are_those_whose_token_could_not_subscribe(scope_id, refused):
    """What the rule is for: a token that lists only the scope may subscribe
    to the scope's topics exactly when PUT /scopes takes its id."""
    own_topics = [f"{scope_id}:policy:.", f"{scope_id}:data:policy_data"]

    assert (foreign_topics_for_log(own_topics, [scope_id]) is not None) == refused
