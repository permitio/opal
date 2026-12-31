"""A repoint tells the scope's clients to load every directory of its new source, once.

A repoint tells the scope's clients to load every directory of its new
source even when the repoint's own sync does not: refused at
SCOPES_GIT_MAX_ZOMBIES or at its host's share, given up while an earlier git
op of the scope still runs, or never started because the refresh was
published while the leader's backbone subscription was down. The scope's
next sync on the leader does it, once.

The remotes are repositories on local disk and the syncs are the real ones.
The scope moves back to a repository whose clone still holds the scope's ref
at the branch head, so a sync publishes only when it owes the notification.
"""

import asyncio
import contextlib
from collections.abc import Callable, Coroutine, Generator, Iterator
from pathlib import Path
from typing import Any, Never, cast

import git
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitHostShareExceededError,
    GitPolicyFetcher,
    _HostOp,
    _mark_git_op_done,
    _mark_git_op_started,
)
from opal_server.scopes.purge import ScopePurgeCommand
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import NewCommitsCallbacks, ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask, _SyncPassQueue
from opal_server.tests.conftest import GitOrigin

SCOPE_ID = "s"
# The topic a scope refresh arrives on, which trigger() does not read.
_WEBHOOK_TOPIC = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC


class Store:
    def __init__(self) -> None:
        self.scopes: dict[str, Scope] = {}

    def put(self, scope: Scope) -> None:
        self.scopes[scope.scope_id] = scope

    def remove(self, scope_id: str) -> None:
        self.scopes.pop(scope_id, None)

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self.scopes.values())


class PubSub:
    def __init__(self) -> None:
        self.published: list[tuple[str | list[str], Any]] = []

    async def publish(self, topics: str | list[str], data: object = None) -> None:
        self.published.append((topics, data))

    def heads_told(self, since: int = 0) -> list[str]:
        """The heads the policy notifications published after ``since`` name."""
        return [
            data.new_policy_hash
            for topics, data in self.published[since:]
            if any(topic.startswith(f"{SCOPE_ID}:policy:") for topic in topics)
        ]


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    def clear() -> None:
        for cache in (
            GitPolicyFetcher.repos,
            GitPolicyFetcher.repo_locks,
            GitPolicyFetcher.repos_last_fetched,
            GitPolicyFetcher.pending_branches,
            GitPolicyFetcher.branch_attempts,
            GitPolicyFetcher.source_backoff,
        ):
            cache.clear()

    clear()
    yield
    clear()


def _scope(url: str) -> Scope:
    return Scope(
        scope_id=SCOPE_ID,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData()),
    )


class Leader:
    """The scopes leader's watcher with its own service.

    The scopes leader's watcher with its own service: the refreshes it
    gets, its sync passes, and the pass after a backbone gap.
    """

    def __init__(self, base_dir: Path, store: Store, pubsub: PubSub) -> None:
        self.service = ScopesService(
            base_dir=base_dir,
            scopes=cast(ScopeRepository, store),
            pubsub_endpoint=cast(PubSubEndpoint, pubsub),
        )
        self._task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
        self._task._service = self.service
        self._task._passes = _SyncPassQueue(self._task._run_pass)

    async def refresh(self, *, repointed: bool) -> None:
        """The refresh PUT /scopes publishes."""
        await self._task.trigger(
            _WEBHOOK_TOPIC, {"scope_id": SCOPE_ID, "force_fetch": True, "repointed": repointed}
        )

    async def sync_pass(self) -> None:
        """A sync pass of every scope (the boot one, or POST /scopes/refresh's)."""
        await self._task._passes.request(only_poll_updates=False, honor_backoff=True)

    async def gap_ended(self) -> None:
        """The broadcaster reported the end of a backbone gap."""
        await self._task._catch_up_after_gap()
        await self._task._passes.request(only_poll_updates=False, honor_backoff=True)


@pytest.fixture
def origins(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> tuple[GitOrigin, GitOrigin]:
    """Two repositories whose heads differ: x and y."""
    x = make_origin(tmp_path / "x.git")
    x.commit("master", {"x.rego": "package x\n"})
    y = make_origin(tmp_path / "y.git")
    y.commit("master", {"y.rego": "package y\n"})
    return x, y


def _head(origin: GitOrigin) -> str:
    return str(origin.repo.references["refs/heads/master"].target)


async def _moved_to_y_and_told(
    leader: Leader, store: Store, x: GitOrigin, y: GitOrigin, pubsub: PubSub
) -> None:
    """The scope on x, then repointed to y: its clients were told of y's head.

    The scope on x, then repointed to y: its clients were told of y's head,
    and x's clone still holds the scope's ref at x's head.
    """
    store.put(_scope(x.url))
    await leader.refresh(repointed=True)
    store.put(_scope(y.url))
    await leader.refresh(repointed=True)
    assert pubsub.heads_told() == [_head(x), _head(y)]


class _HeldSyncs:
    """Holds the syncs of a repository at their change check (on_update) until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._release: dict[str, asyncio.Event] = {}
        self._reached: dict[str, asyncio.Event] = {}
        on_update = NewCommitsCallbacks.on_update

        async def held(callbacks: NewCommitsCallbacks, previous_head: str, head: str) -> None:
            url = callbacks._source.url
            if url in self._release:
                self._reached[url].set()
                await self._release[url].wait()
            await on_update(callbacks, previous_head, head)

        monkeypatch.setattr(NewCommitsCallbacks, "on_update", held)

    async def start(self, url: str, sync: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Start ``sync``, a sync of ``url``; return its task once it is held."""
        self._release[url] = asyncio.Event()
        self._reached[url] = asyncio.Event()
        task = asyncio.create_task(sync)
        async with asyncio.timeout(30):
            await self._reached[url].wait()
        return task

    def release(self, url: str) -> None:
        self._release.pop(url).set()


@contextlib.contextmanager
def _at_the_zombie_cap() -> Generator[None]:
    """SCOPES_GIT_MAX_ZOMBIES reached by a git op of another source."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 1)
        _mark_git_op_started("a-source-whose-remote-hangs")
        try:
            yield
        finally:
            _mark_git_op_done("a-source-whose-remote-hangs")


@contextlib.contextmanager
def _at_its_host_share() -> Generator[None]:
    def refuse(_self: _HostOp, *, count: bool = True) -> Never:
        del count  # it refuses however it is asked
        msg = (
            "host git.example has taken its share (2) of timed-out git ops "
            "(SCOPES_GIT_HOST_SHARE) and has an op in flight"
        )
        raise GitHostShareExceededError(msg)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(_HostOp, "admit", refuse)
        yield


@contextlib.contextmanager
def _behind_an_earlier_op_of_the_scope() -> Generator[None]:
    """A git op the scope started earlier, which outlives the repoint's wait for it.

    A git op the scope started earlier, which has its git slot and
    outlives the repoint's wait for it (its bound, 0.05 s here).
    """
    earlier = _HostOp((), SCOPE_ID, bound=0.05)
    earlier.admit()
    earlier.start()
    try:
        yield
    finally:
        earlier.gone()


_LOST_HOW = {
    "refused at the zombie cap": _at_the_zombie_cap,
    "refused at its host's share": _at_its_host_share,
    "given up behind an earlier op": _behind_an_earlier_op_of_the_scope,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", sorted(_LOST_HOW))
async def test_a_move_back_whose_own_sync_did_not_run_is_told_by_the_next_pass(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin], how: str
) -> None:
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)

    store.put(_scope(x.url))
    with _LOST_HOW[how]():
        before = len(pubsub.published)
        await leader.refresh(repointed=True)
        assert pubsub.heads_told(before) == []

    before = len(pubsub.published)
    await leader.sync_pass()

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_move_back_published_during_a_backbone_gap_is_told_by_the_gap_s_pass(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)

    store.put(_scope(x.url))  # its refresh never reaches the leader
    before = len(pubsub.published)
    await leader.gap_ended()

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_sync_of_the_old_source_that_ends_after_a_repoint_leaves_its_record(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync of x still runs while the scope is repointed to y and its clients are told of y.

    When it ends they still hold y's policy, so a move back to x published during a backbone gap is
    told by the gap's pass.
    """
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    held = _HeldSyncs(monkeypatch)
    store.put(_scope(x.url))
    await leader.refresh(repointed=True)

    stale = await held.start(x.url, leader.refresh(repointed=False))
    store.put(_scope(y.url))
    await leader.refresh(repointed=True)
    held.release(x.url)
    await stale
    assert pubsub.heads_told() == [_head(x), _head(y)]

    store.put(_scope(x.url))  # its refresh never reaches the leader
    before = len(pubsub.published)
    await leader.gap_ended()

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_sync_of_the_old_source_that_ends_first_leaves_the_repoint_s_record(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repoint to x starts while a sync of y still runs, and that sync ends first.

    The clients are then told of x, so a move back to y published during a backbone gap is told by
    the gap's pass.
    """
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    held = _HeldSyncs(monkeypatch)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)

    stale = await held.start(y.url, leader.refresh(repointed=False))
    store.put(_scope(x.url))
    repoint = await held.start(x.url, leader.refresh(repointed=True))
    held.release(y.url)
    await stale
    held.release(x.url)
    await repoint
    assert pubsub.heads_told() == [_head(x), _head(y), _head(x)]

    store.put(_scope(y.url))  # its refresh never reaches the leader
    before = len(pubsub.published)
    await leader.gap_ended()

    assert pubsub.heads_told(before) == [_head(y)]


@pytest.mark.asyncio
async def test_a_move_back_is_told_once(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    """A move back is told once: by the repoint's own sync, not by the passes after it.

    The repoint's own sync tells the clients; the passes after it do not
    tell them again, nor does the pass after a refused repoint once it told
    them.
    """
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)

    store.put(_scope(x.url))
    await leader.refresh(repointed=True)
    before = len(pubsub.published)
    await leader.sync_pass()
    await leader.gap_ended()

    assert pubsub.heads_told(before) == []


@pytest.mark.asyncio
async def test_a_refused_move_back_is_told_once(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)
    store.put(_scope(x.url))
    with _at_the_zombie_cap():
        await leader.refresh(repointed=True)

    before = len(pubsub.published)
    await leader.sync_pass()
    await leader.sync_pass()
    await leader.refresh(repointed=False)

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_refused_repoint_is_told_after_a_pass_that_found_no_change(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    """A refused repoint is told after a new leader's pass that found no change.

    A new leader whose first pass synced the scope after its move back,
    before the repoint's refresh came and was refused: that pass found the
    head unmoved and told nobody, but the clients may still serve y's
    policy. The repoint's notification stays owed.
    """
    x, y = origins
    store, pubsub = Store(), PubSub()
    await _moved_to_y_and_told(Leader(tmp_path / "base", store, pubsub), store, x, y, pubsub)
    store.put(_scope(x.url))
    leader = Leader(tmp_path / "base", store, pubsub)
    before = len(pubsub.published)
    await leader.sync_pass()
    assert pubsub.heads_told(before) == []
    with _at_the_zombie_cap():
        await leader.refresh(repointed=True)

    await leader.sync_pass()

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_new_leader_tells_a_move_back_during_a_gap_after_a_pass_that_found_no_change(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    """A new leader tells a move back during a gap after a pass that found no change.

    The leader that told the clients of y stopped; the new one's first
    pass found y's head unmoved and told nobody. The move back, published
    during a gap, is still told.
    """
    x, y = origins
    store, pubsub = Store(), PubSub()
    await _moved_to_y_and_told(Leader(tmp_path / "base", store, pubsub), store, x, y, pubsub)
    leader = Leader(tmp_path / "base", store, pubsub)
    before = len(pubsub.published)
    await leader.sync_pass()
    assert pubsub.heads_told(before) == []

    store.put(_scope(x.url))
    await leader.gap_ended()

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_repoint_whose_notification_could_not_be_built_is_told_by_the_next_pass(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)
    x.commit()  # the notification of the head before was built already, and is kept
    store.put(_scope(x.url))

    def unreadable(path: str, *_args: Any, **_kwargs: Any) -> Never:
        raise git.InvalidGitRepositoryError(path)

    before = len(pubsub.published)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(git, "Repo", unreadable)
        await leader.refresh(repointed=True)
    assert pubsub.heads_told(before) == []

    await leader.sync_pass()

    assert pubsub.heads_told(before) == [_head(x)]


@pytest.mark.asyncio
async def test_a_refused_repoint_s_warning_says_its_notification_is_still_owed(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    x, y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    await _moved_to_y_and_told(leader, store, x, y, pubsub)
    store.put(_scope(x.url))

    with _at_the_zombie_cap(), capture_records() as captured:
        await leader.refresh(repointed=True)

    [warning] = [
        r["message"]
        for r in captured.deployed
        if r["level"].name == "WARNING" and r["message"].startswith("Did not sync")
    ]
    assert warning == (
        f"Did not sync scope {SCOPE_ID}: in-flight git ops (1) reached "
        "SCOPES_GIT_MAX_ZOMBIES (1); the scope's next sync does it, and tells "
        "the scope's clients to load its whole policy unless this leader stops "
        "first"
    )


@pytest.mark.asyncio
async def test_a_pass_forgets_the_scopes_that_are_no_longer_stored(
    tmp_path: Path, origins: tuple[GitOrigin, GitOrigin]
) -> None:
    """What the leader keeps per scope is kept for stored scopes only.

    A scope deleted and then created again with its id is a repoint to
    whatever source it gets (PUT /scopes finds no previous record).
    """
    x, _y = origins
    store, pubsub = Store(), PubSub()
    leader = Leader(tmp_path / "base", store, pubsub)
    store.put(_scope(x.url))
    await leader.refresh(repointed=True)

    store.remove(SCOPE_ID)
    await leader.sync_pass()

    assert getattr(leader.service, "_told", None) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "kept"), [("delete", False), ("repoint", True)])
async def test_the_leader_forgets_a_scope_when_its_delete_reaches_it(
    tmp_path: Path,
    origins: tuple[GitOrigin, GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    reason: str,
    kept: bool,
) -> None:
    """The leader forgets a scope when its delete reaches it; a repoint's purge keeps it.

    The leader's watcher drops what its service keeps for a scope when
    the scope's delete reaches it, not at the next sync pass, which by
    default only a backbone gap or POST /scopes/refresh runs. A repoint's
    purge keeps it.
    """
    x, _ = origins
    store, pubsub = Store(), PubSub()
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    watcher = ScopesPolicyWatcherTask(pubsub)
    scopes = cast(ScopeRepository, store)
    watcher._service._scopes = scopes
    watcher._purger._scopes = scopes
    store.put(_scope(x.url))
    await watcher._service.sync_scope(scope_id=SCOPE_ID, notify_all=True)
    assert SCOPE_ID in watcher._service._told

    store.remove(SCOPE_ID)
    await watcher._purger.handle(
        None,
        ScopePurgeCommand(
            source_id=GitPolicyFetcher.source_id(_scope(x.url).policy),
            clone_path="",
            scope_id=SCOPE_ID,
            reason=reason,
        ).model_dump(),
    )
    await watcher._purger.stop()

    assert (SCOPE_ID in watcher._service._told) is kept
