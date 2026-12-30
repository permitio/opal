"""Telling very many scopes of one commit holds up no other branch and no polled repository.

One branch can have very many scopes, and a pass, or a run of what is owed, is over only once the
clients of all of them were told.
"""

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Never

import pygit2
import pytest
import redis.exceptions
from opal_common.schemas.policy import PolicyUpdateMessage
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import loop_turns
from opal_server import git_fetcher
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import Leader, polled
from opal_server.tests.scope_policy_clone_wait_test import until

# The notice during which the test asks for something else: the runs are well under way.
ASKED_DURING = 10

# More scopes on a branch than a fetch has told while a pass of every scope runs (8).
MANY = 9


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


async def _started(leader: Leader) -> None:
    """The leader's first pass; its notices are forgotten."""
    await leader.runs_pass()
    del leader.clients.notices[:]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("a_pass", "owed", "most"),
    [
        pytest.param(True, False, 64, id="a pass"),
        pytest.param(False, True, 64, id="a run of what is owed"),
        pytest.param(True, True, 128, id="both"),
    ],
)
async def test_a_refresh_of_another_branch_waits_for_the_few_in_line_and_not_for_all(
    *,
    tmp_path: Path,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    a_pass: bool,
    owed: bool,
    most: int,
) -> None:
    """Both branches are in one clone, whose syncs take turns.

    With all the scopes in line at once, or told in one turn, the refresh would be the last.
    """
    shared = [git_scope(f"s{n}", git_origin.url, "master") for n in range(200)]
    leader = Leader(tmp_path / "base", [*shared, git_scope("own", git_origin.url, "dev")])
    await _started(leader)
    source_id = GitPolicyFetcher.source_id(shared[0].policy)
    git_origin.commit()
    own = git_origin.commit("dev")
    asked = asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        await publish(topics, data)
        if len(leader.clients.notices) == ASKED_DURING and not asked.is_set():
            asked.set()
            # In line for the clone.
            await until(lambda: "dev" in GitPolicyFetcher.pending_branches.get(source_id, {}))

    async def _refresh() -> None:
        await asked.wait()
        await leader.refresh("own")

    monkeypatch.setattr(leader.clients, "publish", _publish)
    if owed:
        await leader.refresh("s0")
        assert len(leader.service.owed) == 199
    async with leader.telling_owed_scopes():
        async with asyncio.TaskGroup() as tasks:
            # A task of its own, in no pass, as the sync of a request is.
            tasks.create_task(_refresh())
            if a_pass:
                await leader.runs_pass()
        await until(lambda: not leader.service.owed)

    notices = leader.clients.notices
    assert notices.index(("own", own)) - ASKED_DURING <= most
    assert len(notices) == 201, "every scope is told once"


class _InLine:
    """How many scopes are in line for their clone, and how many read the store at once.

    Counted while one of the first is being told, which has the clone meanwhile.
    """

    def __init__(self, leader: Leader, monkeypatch: pytest.MonkeyPatch) -> None:
        self.most_reading = self.in_line = 0
        self._reading: set[str] = set()
        self._read = self._told = 0
        self._get, self._publish = leader.store.get, leader.clients.publish
        monkeypatch.setattr(leader.store, "get", self._reads)
        monkeypatch.setattr(leader.clients, "publish", self._tells)

    async def _reads(self, scope_id: str) -> Scope:
        self._reading.add(scope_id)
        self.most_reading = max(self.most_reading, len(self._reading))
        await loop_turns()
        self._reading.remove(scope_id)
        self._read += 1
        return await self._get(scope_id)

    async def _tells(self, topics: list[str], data: object = None) -> None:
        if self._told == ASKED_DURING:
            read = -1
            while self._reading or read != self._read:
                read = self._read
                await loop_turns()
            self.in_line = self._read - self._told
        await self._publish(topics, data)
        # Not what a fetch announces to the other servers.
        self._told += isinstance(data, PolicyUpdateMessage)


@pytest.mark.asyncio
@pytest.mark.parametrize("a_pass", [True, False], ids=["a pass", "a run of what is owed"])
async def test_64_scopes_are_in_line_for_their_clone_and_8_of_them_read_the_store_at_once(
    *, tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, a_pass: bool
) -> None:
    """A fetch that waits for the clone lets through those in line, and each read has a connection.

    So the first number says how fast a commit reaches a branch's scopes while the clone is
    fetched again and again.
    """
    leader = Leader(
        tmp_path / "base", [git_scope(f"s{n}", git_origin.url, "master") for n in range(100)]
    )
    await _started(leader)
    git_origin.commit()
    if not a_pass:
        await leader.refresh("s0")
    counted = _InLine(leader, monkeypatch)
    if a_pass:
        await leader.runs_pass()
    async with leader.telling_owed_scopes():
        await until(lambda: not leader.service.owed)

    assert (counted.in_line, counted.most_reading) == (64, 8)


@pytest.mark.asyncio
async def test_a_run_that_one_owed_scope_began_has_64_in_line_once_many_more_are_owed(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That one waits for a fetch, which brings the commit of a branch with many scopes."""
    many = [git_scope(f"s{n}", git_origin.url, "master") for n in range(100)]
    few = [git_scope(s, git_origin.url, "dev") for s in ("first", "second")]
    leader = Leader(tmp_path / "base", [*many, *few])
    await _started(leader)
    source_id = GitPolicyFetcher.source_id(many[0].policy)
    git_origin.commit("dev")
    await leader.refresh("first")
    assert len(leader.service.owed) == 1
    git_origin.commit()
    fetch = GitPolicyFetcher._fetch
    fetching, go_on = asyncio.Event(), asyncio.Event()

    async def _fetch(
        fetcher: GitPolicyFetcher, repo: pygit2.Repository, branches: frozenset[str] | None = None
    ) -> None:
        fetching.set()
        await go_on.wait()
        await fetch(fetcher, repo, branches)

    monkeypatch.setattr(GitPolicyFetcher, "_fetch", _fetch)
    counted = _InLine(leader, monkeypatch)
    refresh = asyncio.create_task(leader.refresh("s0"))
    await asyncio.wait_for(fetching.wait(), timeout=30)
    async with leader.telling_owed_scopes():
        # The run has its one scope in line for the clone.
        await until(lambda: "dev" in GitPolicyFetcher.pending_branches.get(source_id, {}))
        go_on.set()
        await refresh
        await until(lambda: not leader.service.owed)

    assert counted.in_line == 64
    assert len(leader.clients.notices) == 102


@pytest.mark.asyncio
async def test_a_polled_repository_is_fetched_and_told_while_a_pass_tells_another_s_scopes(
    tmp_path: Path,
    git_origin: GitOrigin,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In one line with the pass, the poll starts only once the pass is over."""
    polled_origin = make_origin(tmp_path / "polled.git")
    shared = ["s0", "s1", "s2"]
    leader = Leader(
        tmp_path / "base",
        [
            *(git_scope(s, git_origin.url, "master") for s in shared),
            polled(git_scope("polled", polled_origin.url, "master")),
        ],
    )
    await _started(leader)
    pushed = git_origin.commit()
    held, go_on = asyncio.Event(), asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        # Told once every repository was fetched: the pass does not fetch the polled one again.
        if topics[0].startswith("s1:"):
            held.set()
            await go_on.wait()
        await publish(topics, data)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    full = asyncio.create_task(leader.runs_pass())
    try:
        await asyncio.wait_for(held.wait(), timeout=30)
        polled_commit = polled_origin.commit()
        await asyncio.wait_for(leader.runs_pass(only_poll_updates=True), timeout=30)

        assert leader.clients.told("polled") == [polled_commit]
        assert not full.done()
    finally:
        go_on.set()
    await asyncio.wait_for(full, timeout=30)
    assert leader.clients.told("polled") == [polled_commit]
    assert all(leader.clients.told(s) == [pushed] for s in shared)


@pytest.mark.asyncio
async def test_a_refresh_during_a_pass_tells_the_few_scopes_on_its_branch_before_the_pass_ends(
    tmp_path: Path,
    git_origin: GitOrigin,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Left to the pass, the other two wait until it is through with another repository.

    A branch with more scopes than a few is left to it, and told by it.
    """
    held_origin = make_origin(tmp_path / "held.git")
    few = ["few0", "few1", "few2"]
    many = [f"many{n}" for n in range(MANY)]
    leader = Leader(
        tmp_path / "base",
        [
            git_scope("held", held_origin.url, "master"),
            *(git_scope(s, git_origin.url, "dev") for s in few),
            *(git_scope(s, git_origin.url, "master") for s in many),
        ],
    )
    await _started(leader)
    held_origin.commit()
    held, go_on = asyncio.Event(), asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        if topics[0].startswith("held:"):
            held.set()
            await go_on.wait()
        await publish(topics, data)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    full = asyncio.create_task(leader.runs_pass())
    try:
        await asyncio.wait_for(held.wait(), timeout=30)
        pushed = {branch: git_origin.commit(branch) for branch in ("dev", "master")}
        await asyncio.wait_for(leader.refresh("few0"), timeout=30)
        await asyncio.wait_for(leader.refresh("many0"), timeout=30)

        assert [s for s in [*few, *many] if s in leader.service.owed] == ["few1", "few2"]
        async with leader.telling_owed_scopes():
            await until(lambda: not leader.service.owed)
        assert all(leader.clients.told(s) == [pushed["dev"]] for s in few)
        assert not full.done()
    finally:
        go_on.set()
    await asyncio.wait_for(full, timeout=30)
    assert not leader.service.owed
    assert all(leader.clients.told(s) == [pushed["dev"]] for s in few), "told twice"
    assert all(leader.clients.told(s) == [pushed["master"]] for s in many)


@pytest.mark.asyncio
async def test_the_many_scopes_of_a_repository_that_is_new_during_a_pass_are_told_at_its_end(
    tmp_path: Path,
    git_origin: GitOrigin,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They are left to the pass, which read the stored scopes before there were any of them."""
    new_origin = make_origin(tmp_path / "new.git")
    many = [f"many{n}" for n in range(MANY)]
    leader = Leader(tmp_path / "base", [git_scope("held", git_origin.url, "master")])
    await _started(leader)
    git_origin.commit()
    held, go_on = asyncio.Event(), asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        if topics[0].startswith("held:"):
            held.set()
            await go_on.wait()
        await publish(topics, data)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    full = asyncio.create_task(leader.runs_pass())
    try:
        await asyncio.wait_for(held.wait(), timeout=30)
        for scope_id in many:
            await leader.store.put(git_scope(scope_id, new_origin.url, "master"))
            await asyncio.wait_for(leader.refresh(scope_id, repointed=True), timeout=30)
        pushed = new_origin.commit()
        await asyncio.wait_for(leader.refresh("many0"), timeout=30)
        assert not leader.service.owed
    finally:
        go_on.set()
    await asyncio.wait_for(full, timeout=30)
    async with leader.telling_owed_scopes():
        await until(lambda: not leader.service.owed)
    assert {leader.clients.told(s)[-1] for s in many} == {pushed}


@pytest.mark.asyncio
async def test_a_poll_that_brings_a_newer_commit_during_a_pass_reaches_every_scope(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass told some scopes of the older commit by then, and goes on with the newer one.

    A poll leaves a branch of so many scopes to the pass of every scope that runs. That pass
    compares it at its end, or the scopes it told first would keep the older commit.
    """
    scope_ids = [f"s{n}" for n in range(30)]
    first, *others = (git_scope(s, git_origin.url, "master") for s in scope_ids)
    leader = Leader(tmp_path / "base", [polled(first), *others])
    await _started(leader)
    git_origin.commit()
    newest: list[str] = []
    asked = asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        await publish(topics, data)
        if len(leader.clients.notices) == ASKED_DURING and not asked.is_set():
            newest.append(git_origin.commit())
            asked.set()
            await until(lambda: git_fetcher._sync_passes_in_flight == 2)

    async def _poll() -> None:
        await asked.wait()
        await leader.runs_pass(only_poll_updates=True)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    async with leader.telling_owed_scopes():
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_poll())
            await leader.runs_pass()
        await until(lambda: not leader.service.owed)

    assert {leader.clients.told(s)[-1] for s in scope_ids} == set(newest)
    assert {leader.told_ref(s) for s in scope_ids} == set(newest)
    for scope_id in scope_ids:
        told = leader.clients.told(scope_id)
        assert len(set(told)) == len(told), "a commit was told twice"


@pytest.mark.asyncio
async def test_a_refresh_does_not_wait_for_a_fetch_of_each_owed_scope_whose_branch_is_gone(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remote has none of their branches, and one fetch asks for those of all in line."""
    gone = [f"gone{n}" for n in range(70)]
    leader = Leader(
        tmp_path / "base",
        [
            git_scope("own", git_origin.url, "dev"),
            *(git_scope(s, git_origin.url, s) for s in gone),
        ],
    )
    await _started(leader)
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["own"].policy)

    async def _away(_scope_id: str) -> Never:
        msg = "Redis is away"
        raise redis.exceptions.ConnectionError(msg)

    with monkeypatch.context() as store_away:
        store_away.setattr(leader.store, "get", _away)
        for scope_id in gone:
            with pytest.raises(redis.exceptions.ConnectionError):
                await leader.refresh(scope_id, repointed=True)
    pushed = git_origin.commit("dev")
    fetch = GitPolicyFetcher._fetch
    asked: list[frozenset[str] | None] = []
    first = asyncio.Event()

    async def _fetch(
        fetcher: GitPolicyFetcher, repo: pygit2.Repository, branches: frozenset[str] | None = None
    ) -> None:
        asked.append(branches)
        if not first.is_set():
            first.set()
            # The refresh is in line for the clone, behind the owed scopes.
            await until(lambda: "dev" in GitPolicyFetcher.pending_branches.get(source_id, {}))
        await fetch(fetcher, repo, branches)

    monkeypatch.setattr(GitPolicyFetcher, "_fetch", _fetch)
    async with leader.telling_owed_scopes():
        await asyncio.wait_for(first.wait(), timeout=30)
        await leader.refresh("own")
        # The first one's, one for those that came in line during it, and the refresh's own.
        assert len(asked) <= 3
        await until(lambda: not leader.service.owed)

    assert leader.clients.notices == [("own", pushed)]
