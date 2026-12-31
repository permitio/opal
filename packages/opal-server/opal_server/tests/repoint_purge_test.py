"""PUT and DELETE on /scopes broadcast a purge for the source they release.

PUT /scopes re-pointing a scope to a new URL/branch must broadcast a purge
for the OLD source — otherwise its clone + cache entries orphan (bed gate:
test_scope_repoint_releases_old_repo_cache). DELETE /scopes/{id} broadcasts
one for the deleted scope's source.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Never, cast, override

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint, Topic, TopicList
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import FirstOnAll, PutNewOnPut
from opal_server.tests.scope_fakes import git_scope as _scope


class FakeScopeRepository(FirstOnAll, PutNewOnPut):
    def __init__(self, scopes: list[Scope]) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())

    async def put(self, scope: Scope) -> None:
        self._scopes[scope.scope_id] = scope

    async def delete(self, scope_id: str) -> None:
        self._scopes.pop(scope_id, None)


class FakePubSubEndpoint:
    def __init__(self) -> None:
        self.published: list[tuple[TopicList, Any]] = []

    async def publish(self, topics: TopicList | Topic, data: object = None) -> None:
        topics = topics if isinstance(topics, list) else [topics]
        self.published.append((topics, data))


def _client(
    repo: FakeScopeRepository, pubsub: FakePubSubEndpoint | None, base_dir: Path
) -> TestClient:
    scopes = cast(ScopeRepository, repo)
    endpoint = cast(PubSubEndpoint, pubsub)
    service = ScopesService(base_dir=base_dir, scopes=scopes, pubsub_endpoint=endpoint)
    app = FastAPI()
    app.include_router(
        init_scope_router(scopes, cast(JWTAuthenticator, FakeAuthenticator()), endpoint, service),
        prefix="/scopes",
    )
    return TestClient(app)


def _purge_messages(pubsub: FakePubSubEndpoint) -> list[tuple[TopicList, Any]]:
    return [(t, d) for (t, d) in pubsub.published if t == [opal_server_config.SCOPES_PURGE_CHANNEL]]


@pytest.fixture(autouse=True)
def clear_caches() -> Iterator[None]:
    yield from cleared_fetcher_caches()


def test_repoint_publishes_purge_for_old_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    old = _scope("s1", "https://git/old.git")
    repo = FakeScopeRepository([old])
    pubsub = FakePubSubEndpoint()
    client = _client(repo, pubsub, tmp_path)

    new = _scope("s1", "https://git/new.git")
    resp = client.put("/scopes", json=new.model_dump())

    assert resp.status_code == 201
    old_sid = GitPolicyFetcher.source_id(old.policy)
    old_clone = str(GitPolicyFetcher.repo_clone_path(tmp_path, old.policy))
    purges = _purge_messages(pubsub)
    assert len(purges) == 1
    _, payload = purges[0]
    assert payload == {
        "source_id": old_sid,
        "clone_path": old_clone,
        "scope_id": "s1",
        "reason": "repoint",
        "confirmed": False,
    }


def test_put_same_source_publishes_no_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    old = _scope("s1", "https://git/same.git")
    repo = FakeScopeRepository([old])
    pubsub = FakePubSubEndpoint()
    client = _client(repo, pubsub, tmp_path)

    resp = client.put("/scopes", json=_scope("s1", "https://git/same.git").model_dump())

    assert resp.status_code == 201
    assert _purge_messages(pubsub) == []


def test_put_new_scope_publishes_no_purge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    repo = FakeScopeRepository([])
    pubsub = FakePubSubEndpoint()
    client = _client(repo, pubsub, tmp_path)

    resp = client.put("/scopes", json=_scope("brand-new", "https://git/x.git").model_dump())

    assert resp.status_code == 201
    assert _purge_messages(pubsub) == []


class _AmbiguousPutRepository(FakeScopeRepository):
    """Put() commits server-side but the client sees an error."""

    @override
    async def put(self, scope: Scope) -> Never:
        await super().put(scope)
        msg = "connection dropped after the put committed"
        raise ConnectionError(msg)


def test_repoint_purge_still_publishes_when_put_raises_ambiguously(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repoint purge fires from the PUT whose put() raised ambiguously.

    A retry after an ambiguous PUT sees old_source_id == new_source_id
    already (the store was updated) and would never re-trigger the repoint
    purge on its own — the purge must fire from this same call, mirroring
    delete_scope's try/finally.

    The error still propagates to the client.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    old = _scope("s1", "https://git/old.git")
    repo = _AmbiguousPutRepository([old])
    pubsub = FakePubSubEndpoint()
    client = _client(repo, pubsub, tmp_path)

    new = _scope("s1", "https://git/new.git")
    with pytest.raises(ConnectionError):
        client.put("/scopes", json=new.model_dump())

    old_sid = GitPolicyFetcher.source_id(old.policy)
    old_clone = str(GitPolicyFetcher.repo_clone_path(tmp_path, old.policy))
    purges = _purge_messages(pubsub)
    assert len(purges) == 1
    _, payload = purges[0]
    assert payload == {
        "source_id": old_sid,
        "clone_path": old_clone,
        "scope_id": "s1",
        "reason": "repoint",
        "confirmed": False,
    }


def test_put_with_unreadable_old_record_still_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A corrupted/unreadable prior record must not 500 the PUT that overwrites it.

    The purge is skipped, and the old clone dir then stays on disk until the
    orphan sweep reclaims it (nothing else will name that source).
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))

    class CorruptedReadRepository(FakeScopeRepository):
        @override
        async def get(self, scope_id: str) -> Never:
            msg = "stored record failed to parse"
            raise RuntimeError(msg)

    repo = CorruptedReadRepository([])
    pubsub = FakePubSubEndpoint()
    client = _client(repo, pubsub, tmp_path)

    resp = client.put("/scopes", json=_scope("s1", "https://git/new.git").model_dump())

    assert resp.status_code == 201
    assert _purge_messages(pubsub) == []


# --- DELETE /scopes/{id} ----------------------------------------------------------


def test_delete_route_missing_scope_stays_204(tmp_path: Path) -> None:
    """Deleting a nonexistent scope stays a silent no-op (204).

    It was one before the purge wiring and must remain one.
    """
    resp = _client(FakeScopeRepository([]), None, tmp_path).delete("/scopes/ghost")
    assert resp.status_code == 204


def test_delete_route_publishes_purge_request(tmp_path: Path) -> None:
    scope = _scope("only", "https://git/repo-a.git")
    repo = FakeScopeRepository([scope])
    pubsub = FakePubSubEndpoint()
    sid = GitPolicyFetcher.source_id(scope.policy)
    clone_path = str(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy))
    resp = _client(repo, pubsub, tmp_path).delete("/scopes/only")
    assert resp.status_code == 204
    assert "only" not in repo._scopes
    assert len(pubsub.published) == 1
    topics, payload = pubsub.published[0]
    assert topics == [opal_server_config.SCOPES_PURGE_CHANNEL]
    assert payload == {
        "source_id": sid,
        "clone_path": clone_path,
        "scope_id": "only",
        "reason": "delete",
        "confirmed": False,
    }
