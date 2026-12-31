"""DELETE /scopes/{id} of a scope whose stored record this server cannot read.

The delete reads the record first, for the clone it names. A record that did not open, or was no
scope, made that a 500 each time, so nothing but Redis itself could remove it. Now the record goes,
and the clone, which only the record names, stays for the orphan sweep.

The routes run here on the real ScopeRepository, SourceChanges and ScopesService, over a stand-in
for the Redis client.
"""

import base64
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.scopes import source_changes
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.record_encryption import RecordKeys
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_changes import SourceChanges
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.scope_fakes import DisabledAuthenticator, RecordingPubSub, git_scope
from opal_server.tests.scope_redis_fake import FakeRedis
from redis.exceptions import ConnectionError as RedisConnectionError

_URL = "https://git.example.test/policy.git"
_SECRET = "do-not-log-this"  # a marker the log is searched for


def _key(scope_id: str) -> str:
    return f"permit.io/Scope:{scope_id}"


def _new_key(key_id: str) -> str:
    return f"{key_id}:{base64.b64encode(secrets.token_bytes(32)).decode()}"


def _sealed(key: str, scope_id: str) -> str:
    record = git_scope(scope_id, _URL).model_dump_json().encode()
    return RecordKeys(key, []).seal(scope_id, record)


def _sealed_with_a_lost_key(scope_id: str) -> str:
    return _sealed(_new_key("lost"), scope_id)


def _sealed_with_other_bytes_for_the_key_id(scope_id: str) -> str:
    return _sealed(_new_key("current"), scope_id)


def _cut_off(scope_id: str) -> str:
    record = git_scope(scope_id, _URL).model_dump_json()
    return record[: len(record) // 2]


def _not_a_scope(scope_id: str) -> str:
    return f'{{"scope_id": "{scope_id}", "policy": "{_SECRET}"}}'


_UNREADABLE = [
    _sealed_with_a_lost_key,
    _sealed_with_other_bytes_for_the_key_id,
    _cut_off,
    _not_a_scope,
]


class _Server:
    """The scope routes and their service on one stand-in for Redis."""

    def __init__(self, base_dir: Path) -> None:
        self.redis = FakeRedis()
        self.pubsub = RecordingPubSub()
        db = self.redis.db()
        scopes, changes = ScopeRepository(db), SourceChanges(db)
        endpoint = cast(PubSubEndpoint, self.pubsub)
        self.service = ScopesService(base_dir, scopes, endpoint, source_changes=changes)
        app = FastAPI()
        app.include_router(
            init_scope_router(
                scopes,
                cast(JWTAuthenticator, DisabledAuthenticator()),
                endpoint,
                self.service,
                source_changes=changes,
            ),
            prefix="/scopes",
        )
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        )

    async def put(self, scope_id: str) -> int:
        body = git_scope(scope_id, _URL).model_dump(mode="json")
        return (await self.http.put("/scopes", json=body)).status_code

    async def summary(self) -> dict[str, list[str]]:
        page = (await self.http.get("/scopes/summary")).json()
        return {
            "scopes": [scope["scope_id"] for scope in page["scopes"]],
            "unreadable": page["unreadable"],
        }


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", _new_key("current"))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    yield from cleared_fetcher_caches()


@pytest.fixture
def server(tmp_path: Path) -> _Server:
    return _Server(tmp_path)


@pytest.mark.parametrize("record", _UNREADABLE)
@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_is_deleted(
    server: _Server, record: Callable[[str], str]
) -> None:
    """It is a 204, the other scope stays, and the same id can be stored again.

    Mutation: without the ``except`` in delete_scope it is a 500, and the record stays.
    """
    assert await server.put("good") == 201
    server.redis.values[_key("bad")] = record("bad").encode()
    assert await server.summary() == {"scopes": ["good"], "unreadable": ["bad"]}

    assert (await server.http.delete("/scopes/bad")).status_code == 204

    assert set(server.redis.values) == {_key("good")}
    assert (await server.http.get("/scopes/ids")).json() == ["good"]
    assert await server.summary() == {"scopes": ["good"], "unreadable": []}
    assert await server.put("bad") == 201
    assert await server.summary() == {"scopes": ["bad", "good"], "unreadable": []}


@pytest.mark.parametrize("record", _UNREADABLE)
@pytest.mark.asyncio
async def test_the_log_names_the_scope_and_not_what_its_record_holds(
    server: _Server, record: Callable[[str], str]
) -> None:
    stored = record("bad")
    server.redis.values[_key("bad")] = stored.encode()

    with capture_records() as records:
        await server.http.delete("/scopes/bad")

    [warning] = [r["message"] for r in records.emitted if r["level"].name == "WARNING"]
    assert "scope bad," in warning
    assert "orphan sweep" in warning
    logged = "\n".join(r["message"] for r in records.emitted)
    assert _SECRET not in logged
    assert stored not in logged
    assert _URL not in logged


@pytest.mark.asyncio
async def test_the_time_of_the_delete_is_stored_before_the_record_goes(server: _Server) -> None:
    """The scope's clients may hold a policy made with other filters than it is stored with next.

    Mutation: without the note, or with the record deleted first, this fails.
    """
    server.redis.values[_key("bad")] = _cut_off("bad").encode()

    await server.http.delete("/scopes/bad")

    assert server.redis.written == [source_changes._FILTERS_KEY, _key("bad")]


@pytest.mark.asyncio
async def test_no_clone_is_purged_for_it(server: _Server) -> None:
    """Which clone it used is in the record, so nothing can name it."""
    server.redis.values[_key("bad")] = _cut_off("bad").encode()

    await server.http.delete("/scopes/bad")

    assert server.pubsub.published == []
    assert not server.service._local_purges


@pytest.mark.asyncio
async def test_redis_away_is_still_a_503_that_deletes_nothing(server: _Server) -> None:
    server.redis.values[_key("bad")] = _cut_off("bad").encode()
    server.redis.hash_error = RedisConnectionError("Redis is away")

    response = await server.http.delete("/scopes/bad")

    assert response.status_code == 503
    assert _key("bad") in server.redis.values
