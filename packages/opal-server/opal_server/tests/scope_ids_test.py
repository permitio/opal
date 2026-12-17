"""GET /scopes/ids: the id of every stored scope, read from the store's keys alone.

GET /scopes reads and serializes every record. The ids come from a SCAN
of the scope keys, with no read of a record, and are the ids GET /scopes
returns.
"""

import fnmatch
from typing import TYPE_CHECKING, Any, Self, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.redis_utils import RedisDB
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.tests.scope_fakes import NO_PUBSUB_ENDPOINT, UNUSED_SCOPES_SERVICE

if TYPE_CHECKING:
    from opal_common.authentication.deps import JWTAuthenticator
    from redis.asyncio import Redis


class _Redis:
    """The redis.asyncio client calls a ScopeRepository makes, on a dict.

    SCAN answers ``page`` keys per call, in insertion order, and repeats
    the last key of each page at the start of the next, as Redis may
    return a key more than once.
    """

    def __init__(self, page: int = 3) -> None:
        self.values: dict[bytes, bytes] = {}
        self.page = page
        self.gets: list[bytes] = []
        self.scan_counts: list[int | None] = []

    async def scan(
        self, cursor: int, match: str | bytes | None = None, count: int | None = None
    ) -> tuple[int, list[bytes]]:
        self.scan_counts.append(count)
        start = int(cursor)
        keys = list(self.values)
        page = keys[max(start - 1, 0) : start + self.page]
        following = start + self.page
        if following >= len(keys):
            following = 0
        pattern = match.decode() if isinstance(match, bytes) else match
        assert pattern is not None
        return following, [k for k in page if fnmatch.fnmatchcase(k.decode(), pattern)]

    async def get(self, key: str | bytes) -> bytes | None:
        key = key.encode() if isinstance(key, str) else key
        self.gets.append(key)
        return self.values.get(key)

    async def set(self, key: str, value: str, **_options: object) -> None:
        self.values[key.encode()] = value.encode()

    def pipeline(self, **_options: object) -> _Pipeline:
        return _Pipeline(self)


class _Pipeline:
    """The pipeline of GETs RedisDB.scan reads a SCAN page's values with."""

    def __init__(self, redis: _Redis) -> None:
        self._redis = redis
        self._keys: list[bytes] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, key: bytes) -> None:
        self._keys.append(key)

    async def execute(self) -> list[bytes | None]:
        return [await self._redis.get(key) for key in self._keys]


def _scope(scope_id: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git.example.test/policy.git",
            branch="main",
            auth=NoAuthData(),
        ),
    )


def _repository(redis: _Redis) -> ScopeRepository:
    db = RedisDB("redis://localhost:1")
    db._redis = cast("Redis", redis)
    return ScopeRepository(db)


@pytest.mark.asyncio
async def test_the_ids_are_the_ids_of_every_stored_scope() -> None:
    redis = _Redis()
    repository = _repository(redis)
    for scope_id in ["b", "a", "env:with:colons", "d", "c", "default", "e"]:
        await repository.put(_scope(scope_id))
    redis.values[b"another/Prefix:x"] = b"{}"
    redis.values[b"permit.io/Scopes:y"] = b"{}"

    ids = await repository.ids()

    assert ids == sorted({s.scope_id for s in await repository.all()})
    assert ids == ["a", "b", "c", "d", "default", "e", "env:with:colons"]


@pytest.mark.asyncio
async def test_the_ids_read_no_record() -> None:
    redis = _Redis()
    repository = _repository(redis)
    for scope_id in ["a", "b", "c", "d"]:
        await repository.put(_scope(scope_id))

    await repository.ids()

    assert redis.gets == []
    assert set(redis.scan_counts) == {1000}


@pytest.mark.asyncio
async def test_no_stored_scope_has_no_ids() -> None:
    assert await _repository(_Redis()).ids() == []


class _Scopes:
    def __init__(self, ids: list[str]) -> None:
        self._ids = ids
        self.reads = 0

    async def ids(self) -> list[str]:
        return list(self._ids)

    async def all(self) -> list[Scope]:
        self.reads += 1
        return [_scope(scope_id) for scope_id in self._ids]

    async def get(self, scope_id: str) -> Scope:
        self.reads += 1
        if scope_id not in self._ids:
            raise ScopeNotFoundError(scope_id)
        return _scope(scope_id)


class _Authenticator:
    def __init__(self, claims: dict[str, Any] | None = None) -> None:
        self.enabled = claims is not None
        self._claims = claims or {}

    def __call__(self) -> dict[str, Any]:
        return self._claims


def _client(scopes: _Scopes, authenticator: _Authenticator | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast("ScopeRepository", scopes),
            cast("JWTAuthenticator", authenticator or _Authenticator()),
            NO_PUBSUB_ENDPOINT,
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )
    return TestClient(app)


def test_the_route_answers_the_ids() -> None:
    scopes = _Scopes(["a", "b", "ids"])

    response = _client(scopes).get("/scopes/ids")

    assert response.status_code == 200
    assert response.json() == ["a", "b", "ids"]
    assert scopes.reads == 0


def test_the_route_leaves_the_scope_routes_alone() -> None:
    client = _client(_Scopes(["a"]))

    assert client.get("/scopes/a").json()["scope_id"] == "a"
    assert client.get("/scopes/missing").status_code == 404


@pytest.mark.parametrize(
    ("claims", "status"),
    [({"peer_type": "datasource"}, 200), ({"peer_type": "client"}, 401)],
    ids=["datasource", "client"],
)
def test_the_route_answers_a_datasource_only(claims: dict[str, str], status: int) -> None:
    response = _client(_Scopes(["a"]), _Authenticator(claims)).get("/scopes/ids")

    assert response.status_code == status


def test_a_token_with_allowed_scopes_gets_the_ids_of_its_scopes_only() -> None:
    """As GET /scopes lists them: a scoped token learns of no other scope.

    Mutation: answering every stored id fails here.
    """
    claims = {"peer_type": "datasource", "allowed_scopes": ["b", "zz"]}
    scopes = _Scopes(["a", "b", "c"])

    response = _client(scopes, _Authenticator(claims)).get("/scopes/ids")

    assert response.status_code == 200
    assert response.json() == ["b"]
    assert scopes.reads == 0
