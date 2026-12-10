"""DELETE /scopes/{scope_id} and a clone other scopes still use.

A clone directory is removed only once no stored scope maps to it: the
scopes of one repository share a clone, which stays until the last of them
is deleted.
"""

import asyncio
from pathlib import Path
from typing import Dict, List

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.purge import LeaderScopePurger, handle_purge_message
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService

_URL = "https://git.example.test/org/policies.git"


class _Store:
    def __init__(self, scopes: List[Scope]) -> None:
        self.stored: Dict[str, Scope] = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        if scope_id not in self.stored:
            raise ScopeNotFoundError(scope_id)
        return self.stored[scope_id]

    async def all(self):
        return list(self.stored.values())

    async def delete(self, scope_id):
        self.stored.pop(scope_id, None)


class _PubSub:
    """Runs the purge requests through the leader, and its confirmations
    through every worker's handler, as the broadcaster would."""

    def __init__(self) -> None:
        self.purger = None

    async def publish(self, topics, data=None):
        if data.get("confirmed"):
            await handle_purge_message(None, data)
            return
        task = await self.purger.handle(None, data)
        if task is not None:
            await task


def _scope(scope_id: str, branch: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git", url=_URL, branch=branch, auth=NoAuthData()
        ),
        data={"entries": []},
    )


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))


async def _delete(service: ScopesService, scope_id: str) -> None:
    await service.delete_scope(scope_id)
    while service._local_purges:
        await asyncio.gather(*list(service._local_purges), return_exceptions=True)


def _setup(tmp_path: Path, branches: List[str]):
    scopes = [_scope(f"dl-{x}", b) for x, b in zip("abc", branches)]
    store = _Store(scopes)
    pubsub = _PubSub()
    pubsub.purger = LeaderScopePurger(
        base_dir=tmp_path, scopes=store, pubsub_endpoint=pubsub
    )
    service = ScopesService(base_dir=tmp_path, scopes=store, pubsub_endpoint=pubsub)
    clones = [GitPolicyFetcher.repo_clone_path(tmp_path, s.policy) for s in scopes]
    for clone in clones:
        (clone / ".git").mkdir(parents=True, exist_ok=True)
    return service, clones


@pytest.mark.asyncio
async def test_a_clone_stays_until_the_last_scope_that_uses_it_is_deleted(
    tmp_path,
):
    service, clones = _setup(tmp_path, ["main", "dev", "prod"])
    assert len(set(clones)) == 1

    await _delete(service, "dl-a")
    assert clones[0].exists()
    await _delete(service, "dl-b")
    assert clones[0].exists()
    await _delete(service, "dl-c")
    assert not clones[0].exists()
