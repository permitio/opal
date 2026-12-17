"""PUT /scopes refuses a scope id whose own topics would also be another scope's.

A scope's topics are ``<scope_id>:policy:...`` and ``<scope_id>:data:...``,
and the server takes the text before each ``:policy:`` and ``:data:`` in a
topic for a scope the topic belongs to. A scope id that holds one of those
markers (``x:data:y``), or ends where its topics would complete one
(``x:data``), makes its topics another scope's too, so a client whose token
lists only that scope could not subscribe to them. The Scope model refuses
such an id, so PUT /scopes answers 422 for it and stores nothing. A scope
stored with one before is still read, listed and served.
"""

import json
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope, scope_id_refusal
from opal_server.config import opal_server_config
from opal_server.pubsub import foreign_topics_for_log
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint
    from httpx2 import Response
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_server.redis_utils import RedisDB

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
        self.records: dict[str, Scope] = {}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.records:
            raise ScopeNotFoundError(scope_id)
        return self.records[scope_id]

    async def put(self, scope: Scope) -> None:
        self.records[scope.scope_id] = scope

    async def all(self) -> list[Scope]:
        return list(self.records.values())


class _PubSub:
    def __init__(self) -> None:
        self.published: list[Any] = []

    async def publish(self, topics: list[str] | str, data: object = None) -> None:
        self.published.append((topics, data))


def _record(scope_id: str) -> dict[str, Any]:
    """A scope with ``scope_id``, as PUT /scopes takes it and as it is stored.

    The Scope model may refuse ``scope_id``.
    """
    record = Scope(
        scope_id="any",
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git.example.test/policy.git",
            branch="main",
            auth=NoAuthData(),
        ),
    ).model_dump(mode="json")
    record["scope_id"] = scope_id
    return record


def _app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: _Scopes, pubsub: _PubSub
) -> TestClient:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    scopes = cast("ScopeRepository", store)
    endpoint = cast("PubSubEndpoint", pubsub)
    service = ScopesService(base_dir=tmp_path, scopes=scopes, pubsub_endpoint=endpoint)
    app = FastAPI()
    app.include_router(
        init_scope_router(scopes, cast("JWTAuthenticator", _Authenticator()), endpoint, service),
        prefix="/scopes",
    )
    return TestClient(app)


def _put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope_id: str
) -> tuple[Response, _Scopes, _PubSub]:
    store, pubsub = _Scopes(), _PubSub()
    http = _app(tmp_path, monkeypatch, store, pubsub)
    response = http.put("/scopes", json=_record(scope_id))
    return response, store, pubsub


@pytest.mark.parametrize("scope_id", _REFUSED)
def test_put_refuses_a_scope_id_whose_topics_are_another_scope_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope_id: str
) -> None:
    response, store, pubsub = _put(tmp_path, monkeypatch, scope_id)

    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "scope_id"]
    message = error["msg"]
    assert repr(scope_id) in message
    assert ":data:" in message
    assert ":policy:" in message
    assert store.records == {}
    assert pubsub.published == []


@pytest.mark.parametrize("scope_id", _REFUSED)
def test_the_scope_model_refuses_such_an_id(scope_id: str) -> None:
    """Code that builds a Scope (opal_common's model) gets the same refusal as PUT /scopes."""
    with pytest.raises(ValidationError, match="another scope's"):
        Scope.model_validate(_record(scope_id))
    with pytest.raises(ValidationError, match="another scope's"):
        Scope.model_validate_json(json.dumps(_record(scope_id)))


class _RedisDB:
    """What ScopeRepository reads stored scopes from."""

    def __init__(self, records: dict[str, dict[str, Any]]) -> None:
        self.values = {
            f"permit.io/Scope:{scope_id}": json.dumps(record).encode()
            for scope_id, record in records.items()
        }

    async def get(self, key: str) -> bytes | None:
        return self.values.get(key)

    async def scan(self, _pattern: str) -> AsyncIterator[tuple[str, bytes]]:
        for key, value in self.values.items():
            yield key, value


@pytest.mark.asyncio
async def test_a_scope_stored_with_such_an_id_before_is_still_read() -> None:
    """A scope id is refused when it is written, not when it is read.

    A scope an earlier release stored with such an id is read, so a sync pass, which reads every
    scope, does not fail on it.
    """
    stored = {"x:data:y": _record("x:data:y"), "acme": _record("acme")}
    repository = ScopeRepository(cast("RedisDB", _RedisDB(stored)))

    assert (await repository.get("x:data:y")).scope_id == "x:data:y"
    assert sorted(s.scope_id for s in await repository.all()) == ["acme", "x:data:y"]


@pytest.mark.asyncio
async def test_a_scope_stored_with_such_an_id_before_is_still_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = ScopeRepository(cast("RedisDB", _RedisDB({"x:data": _record("x:data")})))
    store = _Scopes()
    store.records["x:data"] = await repository.get("x:data")
    http = _app(tmp_path, monkeypatch, store, _PubSub())

    listed = http.get("/scopes")
    one = http.get("/scopes/x:data")

    assert listed.status_code == 200, listed.text
    assert [s["scope_id"] for s in listed.json()] == ["x:data"]
    assert one.status_code == 200, one.text
    assert one.json()["scope_id"] == "x:data"


@pytest.mark.parametrize("scope_id", _TAKEN)
def test_put_takes_any_other_scope_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope_id: str
) -> None:
    response, store, _ = _put(tmp_path, monkeypatch, scope_id)

    assert response.status_code == 201, response.text
    assert list(store.records) == [scope_id]


@pytest.mark.parametrize(
    ("scope_id", "refused"),
    [(s, True) for s in _REFUSED] + [(s, False) for s in _TAKEN],
)
def test_the_ids_refused_are_those_whose_token_could_not_subscribe(
    scope_id: str, *, refused: bool
) -> None:
    """A token for the scope may subscribe to its topics exactly when PUT /scopes takes its id.

    That is what the rule is for: the token lists only the scope.
    """
    own_topics = [f"{scope_id}:policy:.", f"{scope_id}:data:policy_data"]

    assert (foreign_topics_for_log(own_topics, [scope_id]) is not None) == refused
    assert (scope_id_refusal(scope_id) is not None) == refused
