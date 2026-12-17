"""The orphan sweep beside what else removes or walks scope clones.

That is: real syncs of live scopes, the DELETE floor, ops taking a clone's
lock while the sweep unlinks it, the reflog removal thread (the one remover
that runs outside every lock), and the walks of git_sources that the bundle
route, the fetch metrics and readiness run.

The other removers and walks of a clone hold its lock, which the sweep's
removal takes without waiting, so they never run beside it: invalid-repo
recovery and a clone's wipe (_rmtree_unless_locked), the repack's leftover
and pack walks (_remove_repack_leftovers, the pack and ref counters, under
both locks), remove_kill_leftovers and _remove_clone_dirs (git ops, under the
clone lock), and the pre-fork preload's sweep_clone_leftovers and
_reclone_hung_under_lock (before any worker, so before any sweep).

Real git against local origins, real trees under tmp_path.
"""

import asyncio
import shutil
import threading
import time
from typing import TYPE_CHECKING, cast

import git
import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import git_cli, git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    clone_landed,
    fetch_mark_after,
    reclaim_clone_dir_unless_busy,
    remove_clone_dir_exclusive,
)
from opal_server.health import emit_repo_fetch_metrics
from opal_server.scopes.orphans import OrphanCloneSweeper
from opal_server.scopes.readiness import RequiredClonesLatch
from opal_server.scopes.service import ScopesService
from opal_server.tests.orphan_sweep_test import Clock, FakeStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint, TopicList
    from opal_server.scopes.orphans import SweepOutcome
    from opal_server.scopes.scope_repository import ScopeRepository

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_AUTHOR = git.Actor("test", "test@example.com")


class _PubSub:
    async def publish(self, topics: TopicList, data: object = None) -> None:
        del topics, data  # every publish is taken and dropped


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_MAX_SHARE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [])
    monkeypatch.setattr(metrics, "increment", lambda *_a, **_k: None)
    monkeypatch.setattr(metrics, "gauge", lambda *_a, **_k: None)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


def _origin(path: Path, text: str) -> str:
    repo = git.Repo.init(path, initial_branch="main")
    (path / "policy").mkdir()
    (path / "policy" / "a.rego").write_text(text)
    repo.index.add(["policy/a.rego"])
    repo.index.commit(text, author=_AUTHOR, committer=_AUTHOR)
    return path.as_uri()


def _commit(path: Path, text: str) -> None:
    repo = git.Repo(path)
    (path / "policy" / "a.rego").write_text(text)
    repo.index.add(["policy/a.rego"])
    repo.index.commit(text, author=_AUTHOR, committer=_AUTHOR)


def _scope(scope_id: str, url: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch="main", auth=NoAuthData()),
    )


@pytest.mark.asyncio
async def test_syncs_beside_the_sweep_keep_the_live_clone_and_lose_the_orphan(
    tmp_path: Path,
) -> None:
    live_url = _origin(tmp_path / "live-origin", "package live\n")
    gone_url = _origin(tmp_path / "gone-origin", "package gone\n")
    live, gone = _scope("live", live_url), _scope("gone", gone_url)
    store = FakeStore([live, gone])
    service = ScopesService(
        base_dir=tmp_path,
        scopes=cast("ScopeRepository", store),
        pubsub_endpoint=cast("PubSubEndpoint", _PubSub()),
    )
    await service.sync_scopes()
    clones = GitPolicyFetcher.base_dir(tmp_path)
    live_clone = clones / GitPolicyFetcher.source_id(live.policy)
    gone_clone = clones / GitPolicyFetcher.source_id(gone.policy)
    assert clone_landed(live_clone / ".git")
    assert clone_landed(gone_clone / ".git")
    store.remove("gone")
    clock = Clock()
    sweeper = OrphanCloneSweeper(tmp_path, cast("ScopeRepository", store), clock=clock)

    async def keep_syncing() -> None:
        for i in range(6):
            _commit(tmp_path / "live-origin", f"package live\n# {i}\n")
            await service.sync_scopes()

    async def keep_sweeping() -> list[SweepOutcome]:
        outcomes: list[SweepOutcome] = []
        for _ in range(6):
            outcomes.append(await sweeper.sweep_once(60.0))
            clock.advance(60.0)
            await asyncio.sleep(0)
        return outcomes

    _, outcomes = await asyncio.gather(keep_syncing(), keep_sweeping())

    assert sum(o.removed for o in outcomes) == 1
    assert not gone_clone.exists()
    assert clone_landed(live_clone / ".git")
    repo = pygit2.Repository(str(live_clone))
    head = repo.lookup_reference("refs/remotes/origin/main").peel(pygit2.Commit)
    assert head.message.strip().endswith("# 5")
    assert not set(GitPolicyFetcher.repo_locks) - {live_clone.name}


@pytest.mark.asyncio
async def test_the_delete_floor_and_the_sweep_remove_a_clone_once(tmp_path: Path) -> None:
    clones = GitPolicyFetcher.base_dir(tmp_path)
    clones.mkdir()
    for i in range(20):
        path = clones / f"{i:064x}-0"
        (path / ".git" / "objects").mkdir(parents=True)
        (path / ".git" / "objects" / "blob").write_bytes(b"x" * 4096)

        async def floor(path: Path) -> bool | None:
            try:
                return await remove_clone_dir_exclusive(str(path))
            except FileNotFoundError:
                return None  # the sweep was first: as the floor reads it

        swept, floored = await asyncio.gather(
            asyncio.to_thread(reclaim_clone_dir_unless_busy, str(path)), floor(path)
        )

        assert not path.exists()
        assert True in (swept, floored)
    assert git_cli._lock_fds == {}
    assert git_fetcher._repack_lock_fds == set()


def _reclaim_until_removed(path: Path, times: int) -> int:
    """Make and reclaim the clone dir at ``path`` until it was removed ``times`` times.

    At most 200_000 tries; how many times it was removed.
    """
    removed = 0
    for _ in range(200_000):
        path.mkdir(exist_ok=True)
        if reclaim_clone_dir_unless_busy(str(path)) is True:
            removed += 1
            if removed == times:
                break
    return removed


def test_ops_taking_the_lock_never_hold_it_together_while_the_sweep_unlinks_it(
    tmp_path: Path,
) -> None:
    """No two ops ever hold a clone's lock at once while the sweep unlinks it.

    Ops on two threads take a clone's lock, hold it until the other has tried
    for it and drop it, while the sweep removes the clone and unlinks its lock
    file 100 times: no two ever hold it at once.

    An op that opened the lock file before the sweep unlinked it gets the
    flock on a file no path names once the sweep lets go, while the next op
    locks the new file at the path. Without take_clone_lock's check that its
    fd is on the file at the path (_locks_the_file_at), both hold it here.
    """
    clones = GitPolicyFetcher.base_dir(tmp_path)
    clones.mkdir()
    path = clones / ("9" * 64 + "-0")
    holders: list[int] = []
    overlaps: list[int] = []
    tries = [0, 0]  # finished, per op
    guard = threading.Lock()
    stop = threading.Event()

    def op(me: int, other: int) -> None:
        while not stop.is_set():
            fd = git_cli.take_clone_lock(path)
            tries[me] += 1
            if fd is None:
                continue
            with guard:
                holders.append(fd)
                if len(holders) > 1:
                    overlaps.append(len(holders))
            # Two more tries finished: the second began while this op held it.
            shown = tries[other] + 2
            while tries[other] < shown and len(holders) < 2 and not stop.is_set():
                time.sleep(0)
            with guard:
                holders.remove(fd)
            git_cli.drop_clone_lock(fd)

    threads = [threading.Thread(target=op, args=ops) for ops in ((0, 1), (1, 0))]
    for thread in threads:
        thread.start()
    try:
        removed = _reclaim_until_removed(path, 100)
    finally:
        stop.set()
        for thread in threads:
            thread.join()

    assert removed == 100
    assert overlaps == []
    assert git_cli._lock_fds == {}


@pytest.mark.asyncio
async def test_the_walks_of_git_sources_run_beside_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What reads git_sources never fails on a clone the sweep removes under it.

    That is what reads them on every worker or every heartbeat: the bundle
    route's clone-under-way check, the fetch marks, the fetch metrics,
    readiness.
    """
    url = "https://git.example/required.git"
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [url])
    clones = GitPolicyFetcher.base_dir(tmp_path)
    clones.mkdir()
    names = [f"{i:064x}-0" for i in range(60)]
    for name in names:
        git_dir = clones / name / ".git"
        (git_dir / "opal-fetched").mkdir(parents=True)
        (git_dir / "FETCH_HEAD").write_text("0" * 40 + "\t\tbranch 'main'\n")
        (git_dir / "opal-fetched" / "ALL").write_text("")
    errors: list[BaseException] = []
    stop = threading.Event()

    def walk() -> None:
        latch = RequiredClonesLatch()
        while not stop.is_set():
            try:
                for name in names:
                    git_cli.clone_under_way(clones / name)
                    fetch_mark_after(clones / name, "main", 0.0)
                emit_repo_fetch_metrics(tmp_path)
                latch.missing(tmp_path)
            except BaseException as e:
                errors.append(e)  # any error fails the test
                raise

    walker = threading.Thread(target=walk)
    walker.start()
    try:
        for name in names:
            assert (
                await asyncio.to_thread(reclaim_clone_dir_unless_busy, str(clones / name))
            ) is True
    finally:
        stop.set()
        walker.join()

    assert errors == []
    assert {p.name for p in clones.iterdir()} == set()


def test_the_sweep_removes_a_clone_while_its_reflogs_are_being_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep removes a clone beside the reflog removal thread; neither fails.

    The reflog removal thread deletes a clone's set-aside reflogs outside every
    lock; the sweep removing that clone at the same time never fails, and
    neither does the thread.
    """
    failed_steps: list[str] = []
    monkeypatch.setattr(git_fetcher, "_emit_ref_step_failed", failed_steps.append)
    clones = GitPolicyFetcher.base_dir(tmp_path)
    clones.mkdir()
    for i in range(5):
        path = clones / f"{i:064x}-1"
        aside = path / ".git" / f"{git_cli.REFLOGS_SET_ASIDE}x{i}"
        for d in range(40):
            leaf = aside / "refs" / "heads" / "scopes" / f"d{d}"
            leaf.mkdir(parents=True)
            for f in range(50):
                (leaf / f"s{f}").write_text("0" * 81 + "\n")
        remover = threading.Thread(target=git_fetcher._remove_reflogs, args=([aside],))
        remover.start()
        try:
            assert reclaim_clone_dir_unless_busy(str(path)) is True
        finally:
            remover.join()
        assert not path.exists()
    assert failed_steps == []
