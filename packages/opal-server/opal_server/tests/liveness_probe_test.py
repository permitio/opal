"""Scope-liveness check before clone (resurrection class).

A delete landing DURING a sync must not let the sync re-clone the dead
scope's repo (bed gate: the delete-vs-sync exclusion in
test_randomized_churn_holds_invariants is lifted once this holds).
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Never, cast, override

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.purge import ScopePurgeCommand, handle_purge_message
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.scope_fakes import git_scope as _git_scope
from redis.exceptions import ConnectionError as RedisConnectionError


def _source(url: str = "https://git/repo-a.git") -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )


@pytest.fixture(autouse=True)
def clear_caches() -> Iterator[None]:
    yield from cleared_fetcher_caches()


def _fetcher(tmp_path: Path, probe: Callable[[], Awaitable[bool]] | None) -> GitPolicyFetcher:
    return GitPolicyFetcher(tmp_path, "scope-1", _source(), liveness_probe=probe)


async def _run_with_clone_recorder(
    fetcher: GitPolicyFetcher, monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    clones: list[bool] = []

    async def fake_clone(_self: GitPolicyFetcher) -> None:
        clones.append(True)

    monkeypatch.setattr(GitPolicyFetcher, "_clone", fake_clone)
    await fetcher.fetch_and_notify_on_changes()
    return clones


@pytest.mark.asyncio
async def test_no_probe_clones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clones = await _run_with_clone_recorder(_fetcher(tmp_path, None), monkeypatch)
    assert clones == [True]


@pytest.mark.asyncio
async def test_raising_probe_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store hiccup must not block the sync — proceed with the clone, and log the reason."""

    async def probe() -> Never:
        msg = "Error 111 connecting to redis:6379."
        raise RedisConnectionError(msg)

    with capture_logs() as logs:
        clones = await _run_with_clone_recorder(_fetcher(tmp_path, probe), monkeypatch)
    assert clones == [True]
    assert "ConnectionError: Error 111 connecting to redis:6379." in "".join(logs.text)


class FakeScopeRepository:
    """Minimal ScopeRepository stand-in: ``get`` always returns whatever scope was configured.

    It does so regardless of the id passed in — enough to simulate a repoint
    (the stored record now differs from the one the caller started syncing).
    """

    def __init__(self, scope: Scope | None) -> None:
        self._scope = scope

    async def get(self, scope_id: str) -> Scope:
        await asyncio.sleep(0)
        if self._scope is None:
            raise ScopeNotFoundError(scope_id)
        return self._scope


async def _sync_with_clone_recorder(
    svc: ScopesService, scope: Scope, monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    clones: list[bool] = []

    async def fake_clone(_self: GitPolicyFetcher) -> None:
        clones.append(True)

    monkeypatch.setattr(GitPolicyFetcher, "_clone", fake_clone)
    await svc.sync_scope(scope=scope, notify_on_changes=False)
    return clones


@pytest.mark.asyncio
async def test_repointed_scope_is_not_cloned_against_stale_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync that captured source A before a PUT repoints the scope to B must not re-clone A.

    The repoint already purged A's cache entries, so cloning it again would
    strand a dir that only the orphan sweep reclaims (no later purge names
    that source).
    """
    stale = _git_scope("scope-1", "https://git/repo-a.git")
    repointed = _git_scope("scope-1", "https://git/repo-b.git")
    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository(repointed)),
        pubsub_endpoint=None,
    )

    clones = await _sync_with_clone_recorder(svc, stale, monkeypatch)
    assert clones == [], "sync re-cloned a source the scope no longer points at"


@pytest.mark.asyncio
async def test_unrepointed_scope_still_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: an unchanged source must still clone — the probe must not over-reject."""
    scope = _git_scope("scope-1", "https://git/repo-a.git")
    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository(scope)),
        pubsub_endpoint=None,
    )

    clones = await _sync_with_clone_recorder(svc, scope, monkeypatch)
    assert clones == [True]


@pytest.mark.asyncio
async def test_deleted_scope_is_not_cloned_through_real_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete landing mid-sync keeps the real ScopesService closure from cloning the scope.

    The delete-resurrection counterpart to
    test_repointed_scope_is_not_cloned_against_stale_source: a delete landing
    mid-sync must not let the REAL ScopesService closure (not the hand-rolled
    probe above) clone a deleted scope's repo — ``_scope_still_exists``'s
    ``except ScopeNotFoundError: return False`` branch must actually fire.
    """
    stale = _git_scope("scope-1", "https://git/repo-a.git")
    svc = ScopesService(
        base_dir=tmp_path,
        # get() raises ScopeNotFoundError
        scopes=cast(ScopeRepository, FakeScopeRepository(None)),
        pubsub_endpoint=None,
    )

    clones = await _sync_with_clone_recorder(svc, stale, monkeypatch)
    assert clones == [], "sync resurrected a deleted scope's clone"


class _StoreWithDelete(FakeScopeRepository):
    """The store ``ScopesService.delete_scope`` and its local purge need: get, all and delete.

    ``all`` waits for ``read_gate`` when one is set, so a test can hold the purge inside its
    lock_source. ``gets`` counts the reads of one scope: the sync's liveness check is one.
    """

    def __init__(self, scope: Scope | None) -> None:
        super().__init__(scope)
        self.read_gate: asyncio.Event | None = None
        self.gets = 0

    @override
    async def get(self, scope_id: str) -> Scope:
        self.gets += 1
        return await super().get(scope_id)

    async def all(self) -> list[Scope]:
        if self.read_gate is not None:
            await self.read_gate.wait()
        await asyncio.sleep(0)
        return [] if self._scope is None else [self._scope]

    async def delete(self, _scope_id: str) -> None:
        await asyncio.sleep(0)
        self._scope = None


async def _yield_until(condition: Callable[[], bool]) -> None:
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    msg = "the awaited state was never reached"
    raise AssertionError(msg)


def _has_waiter(lock: asyncio.Lock) -> bool:
    """Whether a task is queued for ``lock``: the queue _lock_is_busy reads."""
    return any(not w.cancelled() for w in getattr(lock, "_waiters", None) or ())


async def _drain_local_purges(svc: ScopesService) -> None:
    while svc._local_purges:
        await asyncio.gather(*list(svc._local_purges), return_exceptions=True)


def _record_clones(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    clones: list[str] = []

    async def fake_clone(self: GitPolicyFetcher) -> None:
        clones.append(self._source_id)

    monkeypatch.setattr(GitPolicyFetcher, "_clone", fake_clone)
    return clones


@pytest.mark.asyncio
async def test_sync_after_the_delete_purge_leaves_no_repo_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync that reaches lock_source after the delete's purge dropped the lock leaves none.

    The sync started before a DELETE (it holds the scope it read) and reaches
    lock_source after the delete's purge dropped the source's lock: it must
    not leave a lock behind, as no purge names the source again, so that
    entry would stay for the life of the process.
    """
    scope = _git_scope("scope-1", "https://git/repo-a.git")
    store = _StoreWithDelete(scope)
    svc = ScopesService(
        base_dir=tmp_path, scopes=cast(ScopeRepository, store), pubsub_endpoint=None
    )
    sid = GitPolicyFetcher.source_id(scope.policy)
    clones = _record_clones(monkeypatch)

    await svc.delete_scope("scope-1")
    await _drain_local_purges(svc)
    assert sid not in GitPolicyFetcher.repo_locks
    gets = store.gets

    await svc.sync_scope(scope=scope, notify_on_changes=False)

    assert store.gets == gets + 1, "the sync never reached its liveness check"
    assert sid not in GitPolicyFetcher.repo_locks
    assert clones == [], "sync cloned a deleted scope's source"


@pytest.mark.asyncio
async def test_sync_after_the_fleet_purge_leaves_no_repo_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same on a worker that did not serve the DELETE.

    The leader's confirmed purge reaches it, its handler drops the lock, and a
    sync of the deleted scope that runs there afterwards must not add one back.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    scope = _git_scope("scope-1", "https://git/repo-a.git")
    store = _StoreWithDelete(scope)
    svc = ScopesService(
        base_dir=tmp_path, scopes=cast(ScopeRepository, store), pubsub_endpoint=None
    )
    sid = GitPolicyFetcher.source_id(scope.policy)
    clones = _record_clones(monkeypatch)

    await store.delete("scope-1")
    await handle_purge_message(
        None,
        ScopePurgeCommand(
            source_id=sid,
            clone_path=str(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)),
            scope_id="scope-1",
            reason="delete",
            confirmed=True,
        ).model_dump(),
    )
    assert sid not in GitPolicyFetcher.repo_locks
    gets = store.gets

    await svc.sync_scope(scope=scope, notify_on_changes=False)

    assert store.gets == gets + 1, "the sync never reached its liveness check"
    assert sid not in GitPolicyFetcher.repo_locks
    assert clones == [], "sync cloned a deleted scope's source"


@pytest.mark.asyncio
async def test_sync_queued_behind_the_delete_purge_leaves_no_repo_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same, for a sync already waiting for the source's lock while the delete's purge holds it.

    The purge drops that lock as it ends, the sync takes a new one on its
    retry, finds the scope gone, and must drop the new one too.
    """
    scope = _git_scope("scope-1", "https://git/repo-a.git")
    store = _StoreWithDelete(scope)
    read_gate = asyncio.Event()
    store.read_gate = read_gate
    svc = ScopesService(
        base_dir=tmp_path, scopes=cast(ScopeRepository, store), pubsub_endpoint=None
    )
    sid = GitPolicyFetcher.source_id(scope.policy)
    clones = _record_clones(monkeypatch)

    await svc.delete_scope("scope-1")
    await _yield_until(
        lambda: sid in GitPolicyFetcher.repo_locks and GitPolicyFetcher.repo_locks[sid].locked()
    )
    purge_lock = GitPolicyFetcher.repo_locks[sid]
    gets = store.gets
    sync = asyncio.create_task(svc.sync_scope(scope=scope, notify_on_changes=False))
    await _yield_until(lambda: _has_waiter(purge_lock))

    read_gate.set()
    await _drain_local_purges(svc)
    await sync

    assert store.gets == gets + 1, "the sync never reached its liveness check"
    assert sid not in GitPolicyFetcher.repo_locks
    assert clones == [], "sync cloned a deleted scope's source"


@pytest.mark.asyncio
async def test_dead_scope_sync_keeps_a_lock_it_did_not_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock already in the table when the sync took it is left there.

    The sync drops only the entry it added. Whoever added that one owns it: a
    live sibling scope's sync, or the deleted scope's own, whose purge then
    waits behind this sync for the lock and drops it.
    """

    async def probe() -> bool:
        return False

    sid = GitPolicyFetcher.source_id(_source())
    existing = asyncio.Lock()
    GitPolicyFetcher.repo_locks[sid] = existing
    clones = _record_clones(monkeypatch)

    await _fetcher(tmp_path, probe).fetch_and_notify_on_changes()

    assert GitPolicyFetcher.repo_locks.get(sid) is existing
    assert clones == [], "sync cloned a deleted scope's source"
