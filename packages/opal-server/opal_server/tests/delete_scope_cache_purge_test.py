"""DELETE /scopes/{id}: record delete + local memory purge + purge broadcast.

Disk mutation moved to the leader's purge handler (purge_channel_test.py);
these tests pin the route-side contract. Two PR2-era tests are kept verbatim
at the bottom: the lock_source waiter-retry invariant and the stale-snapshot
sync skip — both still hold unchanged.
"""

import asyncio
import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING, Never, cast, override

import pytest
import redis.exceptions
from fastapi import APIRouter, FastAPI
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.schemas.data import DataSourceConfig, ServerDataSourceConfig
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import loop_turns
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    _mark_git_op_done,
    _mark_git_op_started,
)
from opal_server.scopes import api as opal_server_api
from opal_server.scopes.purge import confined_clone_path
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService
from opal_server.server import OpalServer
from opal_server.tests.scope_fakes import TopicListPubSub as FakePubSubEndpoint
from opal_server.tests.scope_policy_clone_wait_test import until

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    import pygit2
    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_server.pubsub import PubSub
    from opal_server.scopes.scope_repository import ScopeRepository


class FakeScopeRepository:
    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        await asyncio.sleep(0)
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self) -> list[Scope]:
        await asyncio.sleep(0)
        return list(self._scopes.values())

    async def delete(self, scope_id: str) -> None:
        await asyncio.sleep(0)
        self._scopes.pop(scope_id, None)


def _service(base_dir: Path, scopes: FakeScopeRepository, pubsub_endpoint: object) -> ScopesService:
    """A ScopesService on the fakes; a None ``pubsub_endpoint`` is the preload path's."""
    return ScopesService(
        base_dir=base_dir,
        scopes=cast("ScopeRepository", scopes),
        pubsub_endpoint=cast("PubSubEndpoint", pubsub_endpoint),
    )


def _scope(scope_id: str, url: str, branch: str = "main", *, poll_updates: bool = False) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch=branch,
            auth=NoAuthData(auth_type="none"),
            poll_updates=poll_updates,
        ),
        data={"entries": []},
    )


@pytest.fixture(autouse=True)
def clear_caches() -> Iterator[None]:
    # reset_caches leaves scope_branches: the forked leader keeps what the
    # preload recorded.
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.scope_branches.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.scope_branches.clear()


async def _drain_floor(svc: ScopesService) -> None:
    """Await the best-effort local clone purge delete_scope spawns.

    It is deliberately backgrounded (DELETE's latency is bounded by
    contract), so a test that asserts on its effect without draining is
    a coin flip.
    """
    while svc._local_purges:
        await asyncio.gather(*list(svc._local_purges), return_exceptions=True)


@pytest.mark.asyncio
async def test_delete_publishes_request_without_touching_local_memory(tmp_path: Path) -> None:
    scope = _scope("only", "https://git/repo-a.git")
    repo = FakeScopeRepository([scope])
    pubsub = FakePubSubEndpoint()
    svc = _service(tmp_path, repo, pubsub)

    sid = GitPolicyFetcher.source_id(scope.policy)
    clone_path = str(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy))
    GitPolicyFetcher.repos[clone_path] = cast("pygit2.Repository", object())
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)
    await svc.delete_scope("only")

    # Only the publish contract is asserted here. The cache state at this
    # instant depends on whether the backgrounded floor has been scheduled yet —
    # asserting either way would be a coin flip on the fake's timing, and
    # "local memory is untouched" stopped being the contract when the floor
    # landed. The floor's effect is pinned deterministically by the tests below,
    # which drain it.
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


@pytest.mark.asyncio
async def test_delete_reclaims_this_workers_clone_as_a_floor(tmp_path: Path) -> None:
    """The DELETE-serving worker reclaims its own clone, as master did inline.

    Master removed the clone dir INLINE in the DELETE-serving process, with
    no broadcast involved. The fleet purge that replaced it is droppable at
    shipped defaults, so without a local floor the lost-broadcast case is a
    regression against the merge base rather than parity with it.

    Mutation: dropping the _purge_local_clone_best_effort task leaves the dir
    and the cache entries and fails here.
    """
    scope = _scope("only", "https://git/repo-a.git")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)
    clone.mkdir(parents=True)
    sid = GitPolicyFetcher.source_id(scope.policy)
    GitPolicyFetcher.repos[str(clone)] = cast("pygit2.Repository", object())
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)
    GitPolicyFetcher.pending_branches[sid] = {"main": 1}
    GitPolicyFetcher.branch_attempts[sid] = {"main": (dt.datetime.now(dt.UTC), False)}
    GitPolicyFetcher.scope_branches[sid] = {"only": "main"}
    GitPolicyFetcher.repo_locks[sid] = asyncio.Lock()
    svc = _service(tmp_path, FakeScopeRepository([scope]), FakePubSubEndpoint())

    await svc.delete_scope("only")
    await _drain_floor(svc)

    assert not clone.exists(), "the serving worker's own copy was never reclaimed"
    assert sid not in GitPolicyFetcher.scope_branches
    assert str(clone) not in GitPolicyFetcher.repos
    assert sid not in GitPolicyFetcher.repos_last_fetched
    # A failed attempt kept would stand in for the first fetch of a scope made
    # again on the same repository.
    assert sid not in GitPolicyFetcher.pending_branches
    assert sid not in GitPolicyFetcher.branch_attempts
    assert sid not in GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_local_floor_skips_while_a_git_op_is_in_flight(tmp_path: Path) -> None:
    """Master freed the handle unconditionally here.

    Freeing one a lingering timed-out pygit2 call still holds on a pool
    thread is the use-after-free class 89e090be fixed — the leader's
    purge owned that case; since the disk-reclaim cut, only the orphan
    sweep does — the dir stays until it reclaims it.

    lock_source MINTS an entry on the way in, so this early return would
    leak one for a source nothing holds — invariant I4, which the leader
    path enforces with a finally. The source really is dead here, so
    draining is correct; the live-sibling branch keeps its entry and is
    covered by test_floor_keeps_a_live_siblings_repo_lock_entry.

    Mutation: dropping the floor's `finally` fails here.
    """
    scope = _scope("only", "https://git/repo-a.git")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)
    clone.mkdir(parents=True)
    sid = GitPolicyFetcher.source_id(scope.policy)
    GitPolicyFetcher.repos[str(clone)] = cast("pygit2.Repository", object())
    svc = _service(tmp_path, FakeScopeRepository([scope]), FakePubSubEndpoint())

    _mark_git_op_started(sid)
    try:
        await svc.delete_scope("only")
        await _drain_floor(svc)
    finally:
        _mark_git_op_done(sid)

    assert clone.exists(), "rmtree while a git thread touches the repo is unsafe"
    assert str(clone) in GitPolicyFetcher.repos, "handle freed under a live thread"
    assert sid not in GitPolicyFetcher.repo_locks, "early return leaked a lock (I4)"


@pytest.mark.asyncio
async def test_delete_without_pubsub_endpoint_still_reclaims_locally(tmp_path: Path) -> None:
    """pubsub_endpoint=None (preload path / degraded mode) must not crash.

    With no broadcast there is no leader-side purge at all, so the local
    floor is the ONLY thing that reclaims — which is the case master
    covered and the publish-only version did not.
    """
    scope = _scope("only", "https://git/repo-a.git")
    repo = FakeScopeRepository([scope])
    svc = _service(tmp_path, repo, None)
    sid = GitPolicyFetcher.source_id(scope.policy)
    clone_path = str(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy))
    GitPolicyFetcher.repos[clone_path] = cast("pygit2.Repository", object())
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)

    await svc.delete_scope("only")
    await _drain_floor(svc)

    with pytest.raises(ScopeNotFoundError):
        await repo.get("only")
    assert clone_path not in GitPolicyFetcher.repos
    assert sid not in GitPolicyFetcher.repos_last_fetched


@pytest.mark.asyncio
async def test_delete_non_git_scope_deletes_record_only(tmp_path: Path) -> None:
    # Scope.policy is a required field typed Union[GitPolicyScopeSource] (the
    # only concrete policy-source type today), so a non-git policy can't be
    # constructed through normal validation; .model_construct() bypasses it to
    # exercise the isinstance() early-return branch directly.
    scope = Scope.model_construct(scope_id="plain", policy=None, data={"entries": []})
    repo = FakeScopeRepository([scope])
    pubsub = FakePubSubEndpoint()
    svc = _service(tmp_path, repo, pubsub)

    await svc.delete_scope("plain")

    with pytest.raises(ScopeNotFoundError):
        await repo.get("plain")
    assert pubsub.published == []


class _AmbiguousDeleteRepository(FakeScopeRepository):
    """Delete commits server-side but the client sees an error."""

    @override
    async def delete(self, scope_id: str) -> Never:
        await super().delete(scope_id)
        msg = "connection dropped after the delete committed"
        raise ConnectionError(msg)


@pytest.mark.asyncio
async def test_publish_still_runs_when_record_delete_raises_ambiguously(tmp_path: Path) -> None:
    """The purge publish runs even when the record delete raises ambiguously.

    The retry is a 204 no-op (ScopeNotFoundError), so a publish gated on a
    clean delete would orphan the leader-side purge permanently.

    The error still propagates.
    """
    scope = _scope("only", "https://git/repo-a.git")
    repo = _AmbiguousDeleteRepository([scope])
    pubsub = FakePubSubEndpoint()
    svc = _service(tmp_path, repo, pubsub)
    clone_path = str(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy))
    GitPolicyFetcher.repos[clone_path] = cast("pygit2.Repository", object())

    with pytest.raises(ConnectionError):
        await svc.delete_scope("only")

    assert len(pubsub.published) == 1


# ---- PR2-era invariants that transfer unchanged ---------------------------


@pytest.mark.asyncio
async def test_lock_source_waiter_retries_after_delete_pops_entry() -> None:
    """A waiter queued on a lock whose entry a holder popped retries on a new lock.

    A waiter queued on the old lock must not proceed under it once a holder
    popped the entry — it retries on the freshly-minted lock.
    """
    sid = "some-source-id"
    events: list[str] = []

    async def deleter() -> None:
        async with GitPolicyFetcher.lock_source(sid):
            events.append("deleter-in")
            # the waiter is queued on the lock this holds
            await until(lambda: GitPolicyFetcher.repo_locks[sid]._waiters)
            GitPolicyFetcher.repo_locks.pop(sid, None)
        events.append("deleter-out")

    async def waiter() -> None:
        async with GitPolicyFetcher.lock_source(sid):
            events.append("waiter-in")
            assert GitPolicyFetcher.repo_locks.get(sid) is not None

    await asyncio.gather(deleter(), waiter())
    assert events == ["deleter-in", "deleter-out", "waiter-in"]


class _DeletedAfterSnapshotRepository(FakeScopeRepository):
    @override
    async def get(self, scope_id: str) -> Never:
        await asyncio.sleep(0)
        raise ScopeNotFoundError(scope_id)


@pytest.mark.asyncio
async def test_sync_scopes_skips_scope_deleted_after_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _scope("dead", "https://git/repo-a.git")
    repo = _DeletedAfterSnapshotRepository([scope])
    svc = _service(tmp_path, repo, None)

    fetch_calls: list[str] = []

    async def fake_fetch(self: GitPolicyFetcher, *_args: object, **_kwargs: object) -> None:
        fetch_calls.append(self._scope_id)

    monkeypatch.setattr(GitPolicyFetcher, "fetch_and_notify_on_changes", fake_fetch)

    await svc.sync_scopes()

    assert fetch_calls == []
    assert not GitPolicyFetcher.repos
    assert not GitPolicyFetcher.repos_last_fetched
    assert not GitPolicyFetcher.repo_locks


async def _pass_with_stubbed_syncs(
    svc: ScopesService, monkeypatch: pytest.MonkeyPatch, *, only_poll_updates: bool = False
) -> None:
    """Run a sync pass whose scope syncs do nothing.

    So what is left in scope_branches is what the pass itself kept.
    """

    async def no_sync(**_: object) -> None:
        return None

    monkeypatch.setattr(svc, "sync_scope", no_sync)
    await svc.sync_scopes(only_poll_updates=only_poll_updates, run_due_repacks=False)


@pytest.mark.asyncio
async def test_sync_pass_forgets_the_branch_of_a_scope_no_longer_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync pass forgets the branch of a deleted scope whose sibling still uses the clone.

    A deleted scope whose sibling still uses the clone keeps its entry:
    forget_fetches drops a whole source at a time, and only when no scope
    uses it. The pass drops that one scope's entry.

    Mutation: removing the pass's prune keeps b's entry and fails here.
    """
    a = _scope("a", "https://git/shared.git")
    sid = GitPolicyFetcher.source_id(a.policy)
    GitPolicyFetcher.scope_branches[sid] = {"a": "main", "b": "main"}
    svc = _service(tmp_path, FakeScopeRepository([a]), None)

    await _pass_with_stubbed_syncs(svc, monkeypatch)

    assert GitPolicyFetcher.scope_branches == {sid: {"a": "main"}}


@pytest.mark.asyncio
async def test_sync_pass_forgets_a_source_no_stored_scope_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: keeping a source's emptied dict fails here."""
    live = _scope("live", "https://git/repo-a.git")
    gone = _scope("gone", "https://git/repo-b.git")
    live_sid = GitPolicyFetcher.source_id(live.policy)
    gone_sid = GitPolicyFetcher.source_id(gone.policy)
    GitPolicyFetcher.scope_branches[live_sid] = {"live": "main"}
    GitPolicyFetcher.scope_branches[gone_sid] = {"gone": "main"}
    svc = _service(tmp_path, FakeScopeRepository([live]), None)

    await _pass_with_stubbed_syncs(svc, monkeypatch)

    assert GitPolicyFetcher.scope_branches == {live_sid: {"live": "main"}}


@pytest.mark.asyncio
async def test_sync_pass_forgets_a_repointed_scopes_branch_under_its_old_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruned by source and scope, not by scope id.

    A scope a PUT moved to another repository is still stored, but no longer
    on its old clone.

    Mutation: pruning by scope id alone keeps moved's entry under the old
    source and fails here.
    """
    before = _scope("moved", "https://git/repo-a.git")
    after = _scope("moved", "https://git/repo-b.git")
    stay = _scope("stay", "https://git/repo-a.git")
    old_sid = GitPolicyFetcher.source_id(before.policy)
    new_sid = GitPolicyFetcher.source_id(after.policy)
    GitPolicyFetcher.scope_branches[old_sid] = {"moved": "main", "stay": "main"}
    GitPolicyFetcher.scope_branches[new_sid] = {"moved": "main"}
    svc = _service(tmp_path, FakeScopeRepository([after, stay]), None)

    await _pass_with_stubbed_syncs(svc, monkeypatch)

    assert GitPolicyFetcher.scope_branches == {
        old_sid: {"stay": "main"},
        new_sid: {"moved": "main"},
    }


@pytest.mark.asyncio
async def test_polling_pass_keeps_the_branch_of_a_stored_scope_that_does_not_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass prunes by every stored scope, before it narrows to the scopes that poll.

    A scope the periodic pass does not sync is stored all the same.

    Mutation: pruning after the only_poll_updates filter drops quiet's entry
    and fails here.
    """
    polled = _scope("polled", "https://git/repo-a.git", poll_updates=True)
    quiet = _scope("quiet", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(polled.policy)
    GitPolicyFetcher.scope_branches[sid] = {
        "polled": "main",
        "quiet": "main",
        "gone": "main",
    }
    svc = _service(tmp_path, FakeScopeRepository([polled, quiet]), None)

    await _pass_with_stubbed_syncs(svc, monkeypatch, only_poll_updates=True)

    assert GitPolicyFetcher.scope_branches == {sid: {"polled": "main", "quiet": "main"}}


class _RaisingPubSubEndpoint:
    """A broadcaster that is down.

    SCOPES_PURGE_CHANNEL is freeze-exempt, so a publish during a
    backbone gap is attempted and fails rather than deferred.
    """

    async def publish(self, *_args: object, **_kwargs: object) -> Never:
        msg = "broadcaster is down"
        raise ConnectionError(msg)


@pytest.mark.asyncio
async def test_floor_runs_even_when_the_purge_publish_raises(tmp_path: Path) -> None:
    """The floor runs even when the purge publish raises.

    The degraded case is the whole reason the floor exists, so the floor
    must not be downstream of the thing that is degraded.

    publish() can raise a broadcaster error (LeaderScopePurger._purge_and_log
    documents exactly that), and it runs in delete_scope's `finally`, so
    scheduling the floor after it skips the floor precisely when the broadcast
    is lost — the dir then leaks with nothing to reclaim it.

    Mutation: moving the create_task below the publish must fail here.
    """
    scope = _scope("only", "https://git/repo-a.git")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)
    clone.mkdir(parents=True)
    sid = GitPolicyFetcher.source_id(scope.policy)
    GitPolicyFetcher.repos[str(clone)] = cast("pygit2.Repository", object())
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)
    svc = _service(tmp_path, FakeScopeRepository([scope]), _RaisingPubSubEndpoint())

    # The broadcaster error still propagates — the caller must not be told the
    # fleet purge succeeded.
    with pytest.raises(ConnectionError):
        await svc.delete_scope("only")
    await _drain_floor(svc)

    assert not clone.exists(), "floor skipped when the purge broadcast failed"
    assert str(clone) not in GitPolicyFetcher.repos
    assert sid not in GitPolicyFetcher.repos_last_fetched


@pytest.mark.asyncio
async def test_local_floor_keeps_the_clone_of_a_re_created_scope(tmp_path: Path) -> None:
    """DELETE + re-create of the SAME scope id on the SAME source, before the floor runs.

    The re-create comes before the backgrounded floor runs.

    The floor's sibling check must not exclude the deleted scope_id: excluding
    it blinds the check to the re-created record and the rmtree then takes a
    live scope's clone. Delete-then-re-create is a normal workflow — the bed has
    test_delete_recreate_storm.

    Mutation: passing scope_id as excluded_scope_id to find_scope_sharing_source
    (what master did, and what this shipped as) fails here.
    """
    scope = _scope("only", "https://git/repo-a.git")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)
    clone.mkdir(parents=True)
    repo = FakeScopeRepository([scope])
    svc = _service(tmp_path, repo, FakePubSubEndpoint())

    await svc.delete_scope("only")
    # the operator re-creates it on the same source before the floor runs
    repo._scopes["only"] = _scope("only", "https://git/repo-a.git")
    await _drain_floor(svc)

    assert clone.exists(), "the floor deleted a live re-created scope's clone"


@pytest.mark.asyncio
async def test_local_floor_keeps_the_clone_when_the_sibling_check_raises(tmp_path: Path) -> None:
    """A store blip must not take a live tenant's policy offline.

    Master purged defensively on any scan failure. Here that would rmtree a
    clone a sibling scope may still share, 503ing that tenant until the
    re-clone finishes — triggered by a transient Redis error, which is far more
    common than the ambiguous-delete case master was protecting against. The
    cost of keeping is an orphan dir, the orphan sweep's to reclaim. The
    warning gives the error's message, which a Redis error's repr leaves out
    from redis-py 7.2 on.

    Mutation: restoring `sharer = None` on the exception fails here.
    """

    class _RaisingStore(FakeScopeRepository):
        @override
        async def all(self) -> Never:
            msg = "Connection closed by server."
            raise redis.exceptions.ConnectionError(msg)

    scope = _scope("only", "https://git/repo-a.git")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)
    clone.mkdir(parents=True)
    svc = _service(tmp_path, _RaisingStore([scope]), FakePubSubEndpoint())

    with capture_logs() as logs:
        await svc.delete_scope("only")
        await _drain_floor(svc)

    assert clone.exists(), "a store fault deleted a clone a sibling may still share"
    assert any(
        "Local sibling check" in line and "ConnectionError: Connection closed by server." in line
        for line in logs.text
    ), logs.text


@pytest.mark.asyncio
async def test_service_stop_drains_the_floor(tmp_path: Path) -> None:
    """A DELETE returns 204, then SIGTERM arrives.

    Without a drain the floor is a detached task nobody references and the dir survives with nothing
    left to reclaim it.

    Mutation: making ScopesService.stop() a no-op fails here.
    """
    scope = _scope("only", "https://git/repo-a.git")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)
    clone.mkdir(parents=True)
    svc = _service(tmp_path, FakeScopeRepository([scope]), FakePubSubEndpoint())

    await svc.delete_scope("only")
    assert svc._local_purges, "nothing was spawned to drain"
    await svc.stop()

    assert not svc._local_purges, "stop() returned with the floor still in flight"
    assert not clone.exists(), "the drained floor never completed"


@pytest.mark.asyncio
async def test_shutdown_drains_the_routers_scopes_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain must target the instance init_scope_router received.

    There are TWO ScopesService objects per process: the one server.py builds
    for the router (which delete_scope runs on, so its _local_purges holds the
    floor tasks) and a second one ScopesPolicyWatcherTask builds for itself. An
    earlier version drained the watcher's — always an empty set — so a DELETE
    followed by SIGTERM stranded the clone dir, which is a regression against
    the merge base, where the rmtree completed before the 204.

    This asserts on the object the router was handed, because that is the only
    thing the bug could distinguish. Both prior tests used a locally built or
    hand-injected service and passed throughout.

    Mutation: pointing OpalServer._drain_scopes_service at any other instance,
    or dropping it from stop_server_background_tasks, fails here.
    """
    captured: dict[str, ScopesService] = {}
    real_init = opal_server_api.init_scope_router

    def _capture(
        scopes: ScopeRepository,
        authenticator: JWTAuthenticator,
        pubsub_endpoint: PubSubEndpoint,
        scopes_service: ScopesService,
    ) -> APIRouter:
        captured["service"] = scopes_service
        return real_init(scopes, authenticator, pubsub_endpoint, scopes_service)

    monkeypatch.setattr("opal_server.server.init_scope_router", _capture)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))

    server = OpalServer.__new__(OpalServer)
    server._scopes_service = None
    server._scopes = cast(
        "ScopeRepository", FakeScopeRepository([_scope("only", "https://git/repo-a.git")])
    )
    server.watcher = None
    server.publisher = None
    server.broadcast_keepalive = None
    server.opal_statistics = None
    server.jwks_endpoint = None
    server.master_token = None
    server.loadlimit_notation = None
    server.loadlimit_per_token_notation = None
    server.data_sources_config = ServerDataSourceConfig(config=DataSourceConfig(entries=[]))
    # keys=None -> verifier disabled, which is all the router needs here
    server.signer = JWTSigner(
        private_key=None,
        public_key=None,
        algorithm=JWTAlgorithm.RS256,
        audience="test",
        issuer="test",
    )

    class _FakePubSub:
        endpoint = FakePubSubEndpoint()
        pubsub_router = APIRouter()
        api_router = APIRouter()

    server.pubsub = cast("PubSub", _FakePubSub())
    app = FastAPI()
    server._configure_api_routes(app)

    assert captured["service"] is server._scopes_service, (
        "the drained instance is not the one the router serves DELETE on"
    )

    # a real pending floor task on that instance must be awaited by shutdown:
    # it takes more turns of the loop than a shutdown that does not wait for
    # it, and the bound on that wait is too far off to run out
    monkeypatch.setattr("opal_server.server._SCOPES_DRAIN_TIMEOUT", 3600)
    drained: list[bool] = []

    async def _slow_floor() -> None:
        await loop_turns()
        drained.append(True)

    task = asyncio.create_task(_slow_floor())
    server._scopes_service._local_purges.add(task)
    task.add_done_callback(server._scopes_service._local_purges.discard)

    await server.stop_server_background_tasks()

    assert drained == [True], "shutdown returned without awaiting the floor"


@pytest.mark.asyncio
async def test_floor_keeps_a_live_siblings_repo_lock_entry(tmp_path: Path) -> None:
    """The floor's copy of d359ffb2's I4 fix had no test.

    The leader's identical guard is pinned by two tests; this one — the copy
    that runs on whichever worker served the DELETE — reddened nothing. The
    bed's test_shared_repo_survives_sibling_scope_delete does not cover it
    either: single-worker against a healthy backbone, so the LEADER's
    confirmation drives the drain and the floor's branch is never isolated.

    Mutation: removing `minted = None` on the floor's live-sibling path fails
    here.
    """
    doomed = _scope("doomed", "https://git/shared.git")
    sibling = _scope("sibling", "https://git/shared.git")
    sid = GitPolicyFetcher.source_id(doomed.policy)
    assert sid == GitPolicyFetcher.source_id(sibling.policy)
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, doomed.policy)
    clone.mkdir(parents=True)
    svc = _service(tmp_path, FakeScopeRepository([doomed, sibling]), FakePubSubEndpoint())

    await svc.delete_scope("doomed")
    await _drain_floor(svc)

    assert clone.exists(), "purged a clone a live sibling still shares"
    assert sid in GitPolicyFetcher.repo_locks, (
        "drained the lock entry of a source a live sibling is actively using"
    )


def _populated_dir(path: str) -> Path:
    """Make the directory ``path``, with a file in it."""
    made = Path(path)
    made.mkdir(parents=True)
    (made / "marker").write_text("x")
    return made


@pytest.mark.asyncio
async def test_floor_aborts_when_the_derived_path_disagrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The confinement COMPARISON must abort the floor, not merely assert.

    An earlier version of this pin only died when the derived-path usage was
    ALSO reverted, so the comparison itself was unpinned and its docstring said
    so — which invites deleting it. Here the DERIVED path is real and populated
    while the caller's scope_dir points elsewhere: with the comparison removed
    the floor proceeds and rmtree's the derived path, which is exactly the
    mismatch the check exists to refuse.

    Mutation: removing `if safe_path is None or safe_path != str(scope_dir)`
    fails here.
    """
    scope = _scope("only", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(scope.policy)
    confined = confined_clone_path(tmp_path, sid)
    assert confined is not None
    derived = _populated_dir(confined)

    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    monkeypatch.setattr(
        GitPolicyFetcher, "repo_clone_path", staticmethod(lambda *_args, **_kwargs: elsewhere)
    )

    svc = _service(tmp_path, FakeScopeRepository([scope]), FakePubSubEndpoint())
    await svc.delete_scope("only")
    await _drain_floor(svc)

    assert derived.exists(), (
        "the floor acted on the derived path even though the caller's path "
        "disagreed — the mismatch must abort, not be silently reconciled"
    )
    assert elsewhere.exists(), "rmtree'd the caller-supplied path"
