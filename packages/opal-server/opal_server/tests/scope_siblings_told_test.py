"""A fetch tells every scope whose branch it moved, not only the scope that asked for it.

A clone is shared by the scopes on its repository, and a fetch for one of them moves the branch
for all of them. The others were told only by a sync of their own: one more refresh each, or the
next sync pass.
"""

import asyncio
import contextvars
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Never, cast

import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import ComparedBranch, GitPolicyFetcher
from opal_server.scopes.owed import RETRY_PACE
from opal_server.scopes.purge import LeaderScopePurger, ScopePurgeCommand
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import GitHost, Leader, polled
from opal_server.tests.scope_policy_clone_wait_test import until

TELLING = "Telling "


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> list[frozenset[str] | None]:
    """The branches each fetch asked for; None for every branch."""
    made: list[frozenset[str] | None] = []
    fetch = GitPolicyFetcher._fetch

    async def _fetch(
        self: GitPolicyFetcher, repo: pygit2.Repository, branches: frozenset[str] | None = None
    ) -> None:
        made.append(branches)
        await fetch(self, repo, branches)

    monkeypatch.setattr(GitPolicyFetcher, "_fetch", _fetch)
    return made


@pytest.fixture
def compared(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The branches whose scopes were compared with their head, in order."""
    branches: list[str] = []
    compare = GitPolicyFetcher.scopes_behind

    async def _compare(*args: Any, **options: Any) -> list[ComparedBranch]:
        found = await compare(*args, **options)
        branches.extend(branch.branch for branch in found)
        return found

    monkeypatch.setattr(GitPolicyFetcher, "scopes_behind", staticmethod(_compare))
    return branches


async def _started(leader: Leader) -> None:
    """The leader's first pass; its notices are forgotten."""
    await leader.service.sync_scopes()
    del leader.clients.notices[:]


async def _all_told(leader: Leader) -> None:
    async with leader.telling_owed_scopes():
        await until(lambda: not leader.service.owed)


@pytest.mark.asyncio
async def test_a_refresh_of_one_scope_tells_every_scope_on_its_branch_with_one_fetch(
    tmp_path: Path,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    fetches: list[frozenset[str] | None],
) -> None:
    """A server that missed a commit: without the change only the scope that asked is told."""
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None, value=1: counted.append((metric, value)),  # noqa: ARG005  # the facade's signature
    )
    scope_ids = [f"s{n}" for n in range(100)]
    leader = Leader(tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in scope_ids])
    await _started(leader)
    del fetches[:]
    pushed = git_origin.commit()

    with capture_records() as logs:
        await leader.refresh("s7")
        assert leader.clients.notices == [("s7", pushed)], "the scope that asked is told first"
        await _all_told(leader)

    assert fetches == [frozenset({"master"})]
    assert sorted(leader.clients.notices) == sorted((s, pushed) for s in scope_ids)
    assert {leader.told_ref(s) for s in scope_ids} == {pushed}
    [line] = starting_with(logs.deployed, TELLING)
    assert line["message"].startswith("Telling 99 more scopes on 1 branches of ")
    assert ("opal_server.scopes.siblings_told", 99) in counted
    assert len(starting_with(logs.deployed, "Triggering policy update for scope")) == 1


@pytest.mark.asyncio
async def test_a_branch_that_only_the_fetch_s_pattern_matched_is_compared_too(
    tmp_path: Path, git_origin: GitOrigin, compared: list[str]
) -> None:
    """A fetch for ``release`` brings ``release-2``; ``dev`` it does not bring."""
    for branch in ("release", "release-2"):
        git_origin.branch(branch)
    leader = Leader(
        tmp_path / "base",
        [git_scope(branch, git_origin.url, branch) for branch in ("release", "release-2", "dev")],
    )
    await _started(leader)
    del compared[:]
    pushed = {branch: git_origin.commit(branch) for branch in ("release", "release-2", "dev")}

    await leader.refresh("release")
    await _all_told(leader)

    assert compared == ["release", "release-2"]
    assert leader.clients.notices == [(b, pushed[b]) for b in ("release", "release-2")]


@pytest.mark.asyncio
async def test_a_poll_pass_tells_the_scopes_on_the_branch_that_are_not_polled(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    leader = Leader(
        tmp_path / "base",
        [
            polled(git_scope("polled", git_origin.url, "master")),
            git_scope("not-polled", git_origin.url, "master"),
        ],
    )
    await _started(leader)
    pushed = git_origin.commit()

    await leader.service.sync_scopes(only_poll_updates=True)
    assert leader.clients.notices == [("polled", pushed)]
    await _all_told(leader)

    assert leader.clients.notices == [("polled", pushed), ("not-polled", pushed)]


@pytest.mark.asyncio
async def test_a_scope_told_a_commit_that_was_taken_back_is_told_the_head_before_it_again(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each comparison finds the branch at the head it was last compared at, as if it never moved.

    A poll told its scope of the commit, and compares at its end; the branch went back before that.
    """
    leader = Leader(
        tmp_path / "base",
        [
            polled(git_scope("polled", git_origin.url, "master")),
            git_scope("other", git_origin.url, "master"),
        ],
    )
    await leader.runs_pass()
    before = leader.told_ref("polled")
    assert before is not None
    del leader.clients.notices[:]
    pushed = git_origin.commit()
    follow_up = leader.service._follow_up_pass

    async def _went_back(*args: Any, **options: Any) -> None:
        git_origin.repo.references["refs/heads/master"].set_target(before)
        await asyncio.create_task(leader.refresh("other"), context=contextvars.Context())
        await follow_up(*args, **options)

    monkeypatch.setattr(leader.service, "_follow_up_pass", _went_back)
    await leader.runs_pass(only_poll_updates=True)
    await _all_told(leader)
    assert leader.clients.notices == [("polled", pushed), ("polled", before)]


@pytest.mark.asyncio
async def test_a_new_scope_a_move_and_a_repeated_refresh_compare_nothing(
    tmp_path: Path, git_origin: GitOrigin, compared: list[str]
) -> None:
    """None of them moves a branch: compared each time, a branch of many scopes costs a lot."""
    leader = Leader(
        tmp_path / "base",
        [
            git_scope("s", git_origin.url, "master"),
            git_scope("moving", git_origin.url, "dev"),
        ],
    )
    await _started(leader)
    assert sorted(compared) == ["dev", "master"], "the first pass looks at every branch"
    del compared[:]

    await leader.store.put(git_scope("new", git_origin.url, "master"))
    await leader.refresh("new", repointed=True)
    await leader.store.put(git_scope("moving", git_origin.url, "master"))
    await leader.refresh("moving", repointed=True)
    await leader.refresh("s")

    assert compared == []
    assert not leader.service.owed


@pytest.mark.asyncio
async def test_a_scope_with_a_branch_of_its_own_is_told_before_the_many(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One fetch moved both branches; in the order of the list the own one would be last.

    A clone's scopes are synced eight at once, so it is among the first eight.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 0)
    shared = [git_scope(f"s{n}", git_origin.url, "master") for n in range(30)]
    leader = Leader(tmp_path / "base", [*shared, git_scope("own", git_origin.url, "dev")])
    await _started(leader)
    git_origin.commit()
    own = git_origin.commit("dev")

    await leader.refresh("s0")
    await _all_told(leader)

    assert len(leader.clients.notices) == 31
    assert ("own", own) in leader.clients.notices[1:9]


@pytest.mark.asyncio
async def test_a_newer_commit_during_the_run_reaches_every_scope(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scopes told of the older commit already are owed the newer one."""
    scope_ids = [f"s{n}" for n in range(30)]
    leader = Leader(tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in scope_ids])
    await _started(leader)
    git_origin.commit()
    newest: list[str] = []
    refreshed = asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        await publish(topics, data)
        if len(leader.clients.notices) == 12:
            newest.append(git_origin.commit())
            refreshed.set()

    monkeypatch.setattr(leader.clients, "publish", _publish)
    await leader.refresh("s0")
    async with leader.telling_owed_scopes():
        await refreshed.wait()
        await leader.refresh("s0")
        await until(lambda: not leader.service.owed)

    assert {leader.clients.told(s)[-1] for s in scope_ids} == set(newest)
    assert {leader.told_ref(s) for s in scope_ids} == set(newest)
    assert all(len(leader.clients.told(s)) <= 2 for s in scope_ids), "a commit was told twice"


@pytest.mark.asyncio
async def test_one_scope_that_cannot_be_told_does_not_hold_up_the_others(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    clock = LoopClock()
    scope_ids = [f"s{n}" for n in range(20)]
    leader = Leader(tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in scope_ids])
    await _started(leader)
    pushed = git_origin.commit()
    leader.clients.refuses = lambda scope_id: scope_id == "s3"

    await leader.refresh("s0")
    async with leader.telling_owed_scopes():
        await until(lambda: len(leader.service.owed) == 1)
        assert "s3" in leader.service.owed
        leader.clients.refuses = lambda _scope_id: False
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.owed)

    assert sorted(leader.clients.notices) == sorted((s, pushed) for s in scope_ids)


@pytest.mark.asyncio
async def test_a_new_leader_tells_what_the_last_one_owed_while_git_is_down(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its first pass cannot fetch the clone, and skips the clone's scopes for that reason."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60)
    scope_ids = ["s0", "s1", "s2"]
    last = Leader(tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in scope_ids])
    await _started(last)
    pushed = git_origin.commit()
    await last.refresh("s0")
    assert last.clients.notices == [("s0", pushed)]

    GitPolicyFetcher.reset_caches()
    git_origin.path.rename(git_origin.path.with_name("gone.git"))
    leader = Leader(last.base_dir, store=last.store)
    await leader.service.sync_scopes()
    await _all_told(leader)

    assert sorted(leader.clients.notices) == [("s1", pushed), ("s2", pushed)]


def _break_config(clone: Path) -> None:
    """The clone is found, and is no repository any more: the next sync deletes it."""
    (clone / ".git" / "config").write_text("[core\nbroken")
    GitPolicyFetcher.repos.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lose", [pytest.param(_break_config, id="broken"), pytest.param(shutil.rmtree, id="gone")]
)
async def test_after_a_clone_was_made_again_every_scope_in_it_is_told(
    tmp_path: Path, git_origin: GitOrigin, lose: Callable[[Path], None]
) -> None:
    """At the same heads: a client whose policy request failed meanwhile waits for a notice.

    With the heads kept that the old clone's scopes were told, or that its branches were compared
    at, nobody is found behind, and only the scope that asked is told.
    """
    leader = Leader(
        tmp_path / "base",
        [
            git_scope("s0", git_origin.url, "master"),
            git_scope("s1", git_origin.url, "master"),
            git_scope("own", git_origin.url, "dev"),
        ],
    )
    await leader.service.sync_scopes()
    first_told = sorted(leader.clients.notices)
    assert [scope_id for scope_id, _ in first_told] == ["own", "s0", "s1"]
    del leader.clients.notices[:]

    lose(leader.clone_of("s0"))
    await leader.refresh("s0")
    await _all_told(leader)

    assert sorted(leader.clients.notices) == first_told


@pytest.mark.asyncio
async def test_a_comparison_in_a_clone_that_is_made_again_meanwhile_does_not_count(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noted for the new clone, it would have the branch left out there, and s0 not told again."""
    leader = Leader(
        tmp_path / "base",
        [git_scope("s0", git_origin.url, "master"), git_scope("own", git_origin.url, "dev")],
    )
    await _started(leader)
    pushed = git_origin.commit()
    found, go_on = asyncio.Event(), asyncio.Event()
    compare, make_clone = GitPolicyFetcher.scopes_behind, GitPolicyFetcher._clone_measured

    async def _compare(*args: Any, **options: Any) -> list[ComparedBranch]:
        compared = await compare(*args, **options)
        if not found.is_set():
            found.set()
            await go_on.wait()
        return compared

    async def _clone_measured(
        self: GitPolicyFetcher, *, replace: bool = False
    ) -> pygit2.Repository:
        go_on.set()
        await before
        return await make_clone(self, replace=replace)

    monkeypatch.setattr(GitPolicyFetcher, "scopes_behind", staticmethod(_compare))
    monkeypatch.setattr(GitPolicyFetcher, "_clone_measured", _clone_measured)
    before = asyncio.create_task(leader.service.sync_scope(scope_id="s0", force_fetch=True))
    await asyncio.wait_for(found.wait(), timeout=30)
    assert leader.clients.told("s0") == [pushed]

    _break_config(leader.clone_of("s0"))
    await asyncio.wait_for(leader.refresh("own"), timeout=30)
    await _all_told(leader)

    assert len(leader.clients.told("own")) == 1
    assert leader.clients.told("s0") == [pushed, pushed]


@pytest.mark.asyncio
async def test_a_move_that_the_remote_refused_is_told_by_the_next_fetch_that_works(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing tries a refused key again, and the fetch after its repair does not move the branch.

    The clients of the scope that moved would keep the policy of the branch it left.
    """
    host = GitHost(monkeypatch)
    leader = Leader(
        tmp_path / "base",
        [git_scope("s", git_origin.url, "master"), git_scope("moving", git_origin.url, "dev")],
    )
    await _started(leader)
    host.fails = GitCliError(128, "git@git.example.com: Permission denied (publickey).")
    await leader.store.put(git_scope("moving", git_origin.url, "master"))
    await leader.refresh("moving", repointed=True)
    assert leader.clients.notices == []
    assert not leader.service.fetches

    host.fails = None
    await leader.refresh("s")
    await _all_told(leader)
    assert leader.clients.notices == [("moving", leader.told_ref("s"))]
    assert leader.clients.topics[-1] == ["moving:policy:."]


async def _unreadable(*_args: object, **_options: object) -> Never:
    msg = "too many open files"
    raise OSError(msg)


@pytest.mark.asyncio
async def test_when_a_comparison_fails_each_scope_on_the_branch_is_looked_at_by_itself(
    tmp_path: Path,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    fetches: list[frozenset[str] | None],
) -> None:
    """The next fetch may be the next push. Nobody is told twice, and the remote is not asked."""
    leader = Leader(
        tmp_path / "base",
        [
            git_scope("s0", git_origin.url, "master"),
            git_scope("s1", git_origin.url, "master"),
            git_scope("own", git_origin.url, "dev"),
        ],
    )
    await _started(leader)
    del fetches[:]
    pushed = git_origin.commit()

    with monkeypatch.context() as patched, capture_records() as logs:
        patched.setattr(GitPolicyFetcher, "scopes_behind", _unreadable)
        await leader.refresh("s0")
    [line] = starting_with(logs.deployed, "Could not find which scopes of ")
    assert line["level"].name == "WARNING"
    assert "looking at each of the 2 by itself" in line["message"]

    await _all_told(leader)
    assert leader.clients.notices == [("s0", pushed), ("s1", pushed)]
    assert fetches == [frozenset({"master"})]


@pytest.mark.asyncio
async def test_a_search_for_a_commit_that_fails_does_not_keep_the_others_from_being_told(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch settled what was owed for them, so nothing else would have them told."""
    leader = Leader(
        tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in ("s0", "s1")]
    )
    await _started(leader)
    await leader.refresh("s0", hinted_hash="0" * 40)
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["s0"].policy)
    assert leader.service.fetches.wanted(source_id)
    pushed = git_origin.commit()

    with monkeypatch.context() as patched:
        patched.setattr(GitPolicyFetcher, "branch_state", _unreadable)
        with pytest.raises(OSError, match="too many open files"):
            await leader.refresh("s0")
    await _all_told(leader)
    assert leader.clients.notices == [("s0", pushed), ("s1", pushed)]


@pytest.mark.asyncio
async def test_a_scope_stored_while_a_pass_reads_the_store_is_told_of_the_next_commit(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's list lacks it: dropped for that, it would miss the next commit on its branch."""
    leader = Leader(tmp_path / "base", [git_scope("s", git_origin.url, "master")])
    read = leader.store.all

    async def _read_and_store() -> list[Scope]:
        listed = await read()
        await leader.store.put(git_scope("new", git_origin.url, "master"))
        await leader.refresh("new", repointed=True)
        return listed

    with monkeypatch.context() as patched:
        patched.setattr(leader.store, "all", _read_and_store)
        await _started(leader)
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["new"].policy)
    assert GitPolicyFetcher.scope_branches[source_id] == {"new": "master", "s": "master"}

    pushed = git_origin.commit()
    await leader.refresh("s")
    await _all_told(leader)
    assert leader.clients.notices == [("s", pushed), ("new", pushed)]


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.asyncio
async def test_a_scope_stored_again_before_its_delete_is_heard_is_told_of_the_next_commit(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, *, readable: bool
) -> None:
    """The leader synced the new record first: forgotten then, it misses the branch's next commit.

    The same when the leader can't read whether the scope is stored.
    """
    leader = Leader(
        tmp_path / "base", [git_scope(s, git_origin.url, "master") for s in ("s", "again")]
    )
    await _started(leader)
    deleted = leader.store.scopes.pop("again")
    await leader.store.put(deleted)
    await leader.refresh("again", repointed=True)
    del leader.clients.notices[:]

    async def _is_away(_scope_id: str) -> Never:
        msg = "Redis is away"
        raise ConnectionError(msg)

    purger = LeaderScopePurger(
        base_dir=leader.base_dir,
        scopes=cast(ScopeRepository, leader.store),
        pubsub_endpoint=None,
        forget_scope=leader.service.forget_scope,
    )
    with monkeypatch.context() as patched:
        if not readable:
            patched.setattr(leader.store, "get", _is_away)
        await purger.handle(
            None,
            ScopePurgeCommand(
                source_id=GitPolicyFetcher.source_id(deleted.policy),
                clone_path="",
                scope_id="again",
                reason="delete",
            ).model_dump(),
        )
        await purger.stop()

    pushed = git_origin.commit()
    await leader.refresh("s")
    await _all_told(leader)
    assert leader.clients.notices == [("s", pushed), ("again", pushed)]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "moved"])
async def test_nothing_is_kept_of_a_scope_that_left_a_clone_that_others_use(
    tmp_path: Path, git_origin: GitOrigin, change: str
) -> None:
    """No pass runs after the leader's start by default, so none may be needed for it.

    Without the change a leader keeps an entry of every scope and branch it ever had.
    """
    leader = Leader(
        tmp_path / "base",
        [git_scope("stays", git_origin.url, "master"), git_scope("goes", git_origin.url, "dev")],
    )
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["stays"].policy)
    await leader.service.sync_scopes()
    await leader.refresh("goes")
    assert set(GitPolicyFetcher.told_heads[source_id]) == {"stays", "goes"}
    assert set(GitPolicyFetcher.compared_heads[source_id]) == {"master", "dev"}

    if change == "deleted":
        leader.service.forget_scope("goes")
    else:
        await leader.store.put(git_scope("goes", f"{git_origin.url}/other", "dev"))
        await leader.refresh("goes")

    assert set(GitPolicyFetcher.told_heads[source_id]) == {"stays"}
    assert set(GitPolicyFetcher.scope_branches[source_id]) == {"stays"}
    assert set(GitPolicyFetcher.compared_heads[source_id]) == {"master"}


@pytest.mark.asyncio
async def test_nothing_is_kept_of_a_branch_that_its_last_scope_left_for_another(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The scope is still on the clone, so what it was told stays.

    Mutation: with only a scope's clone compared, not its branch, each branch keeps an entry.
    """
    leader = Leader(
        tmp_path / "base",
        [git_scope("stays", git_origin.url, "master"), git_scope("moves", git_origin.url, "dev")],
    )
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["stays"].policy)
    await leader.service.sync_scopes()
    await leader.refresh("moves")
    assert set(GitPolicyFetcher.compared_heads[source_id]) == {"master", "dev"}
    assert "dev" in GitPolicyFetcher.branch_attempts[source_id]

    await leader.store.put(git_scope("moves", git_origin.url, "master"))
    await leader.refresh("moves")

    assert set(GitPolicyFetcher.told_heads[source_id]) == {"stays", "moves"}
    assert set(GitPolicyFetcher.compared_heads[source_id]) == {"master"}
    assert "dev" not in GitPolicyFetcher.branch_attempts.get(source_id, {})
