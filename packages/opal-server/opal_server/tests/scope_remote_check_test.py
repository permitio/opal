"""The remote check on a scopes leader: what it finds is fetched and told, with nobody asking.

With real git and the real syncs. When a check is due and in what order is in remote_check_test.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_fetcher, source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, GitCliLocalError, LowDiskSpaceError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.owed import RETRY_PACE
from opal_server.scopes.record_encryption import ScopeRecordError
from opal_server.scopes.remote_check import RemoteCheckTask
from opal_server.source_trouble import TroubleKind
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import ManualClock, TimeWith
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import GitHost, Leader
from opal_server.tests.scope_policy_clone_wait_test import until

NO_ANSWER = GitCliError(128, "fatal: unable to access the remote: Failed to connect to its port")
KEY_REJECTED = GitCliError(128, "git@git.example.com: Permission denied (publickey).")


class _Remote(GitHost):
    """The host of every repository: what fails its fetches fails its clones and lists too."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        # How many lists it was asked for, and whether they work although fetches fail.
        self.lists = 0
        self.lists_work = False
        listed, cloned = GitPolicyFetcher.list_remote_branches, GitPolicyFetcher._clone_measured

        async def _list(fetcher: GitPolicyFetcher, lane: int) -> dict[str, str]:
            self.lists += 1
            if self.fails is not None and not self.lists_work:
                raise self.fails
            return await listed(fetcher, lane)

        async def _clone(fetcher: GitPolicyFetcher) -> object:
            if self.fails is not None:
                raise self.fails
            return await cloned(fetcher)

        monkeypatch.setattr(GitPolicyFetcher, "list_remote_branches", _list)
        monkeypatch.setattr(GitPolicyFetcher, "_clone_measured", _clone)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", 100_000.0)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> _Remote:
    return _Remote(monkeypatch)


async def _leader(tmp_path: Path, *scopes: Scope) -> Leader:
    """A leader after its first pass, whose clients were told everything so far."""
    leader = Leader(tmp_path / "base", scopes)
    await leader.service.sync_scopes()
    del leader.clients.notices[:]
    return leader


def _source_id(leader: Leader, scope_id: str = "s0") -> str:
    return GitPolicyFetcher.source_id(leader.store.scopes[scope_id].policy)


@pytest.mark.asyncio
async def test_a_push_that_no_refresh_named_reaches_every_scope_with_one_fetch(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """Without the check it waits for the next refresh. Every server checks: not announced."""
    branches = [f"env/{n}" for n in range(20)]
    for branch in branches:
        git_origin.branch(branch)
    leader = await _leader(
        tmp_path,
        git_scope("s0", git_origin.url, "master"),
        *(
            git_scope(f"{twin}{n}", git_origin.url, b)
            for n, b in enumerate(branches)
            for twin in "ab"
        ),
    )
    pushed = {branch: git_origin.commit(branch) for branch in branches}
    del remote.asked[:]

    async with leader.checking() as check:
        seen = await check.check_now(_source_id(leader))
        assert seen is not None
        assert list(seen.present) == ["master"]
        await until(lambda: not leader.service.fetches)
        await until(lambda: not leader.service.owed)

    assert remote.asked == [frozenset(branches)]
    assert sorted(leader.clients.notices) == sorted(
        (f"{twin}{n}", pushed[b]) for n, b in enumerate(branches) for twin in "ab"
    )
    assert leader.clients.asked == []


async def _repaired(leader: Leader, remote: _Remote, expected: set[tuple[str, str]]) -> None:
    """The key is refused, then accepted again; what is ``expected`` is told with nobody asking."""
    clock = LoopClock()
    async with leader.checking() as check:
        assert await check.check_now(_source_id(leader)) is None
        assert not leader.service.fetches
        assert leader.clients.notices == []

        remote.fails = None
        clock.advance(30)
        await until(lambda: expected <= set(leader.clients.notices))
        await until(lambda: not leader.service.fetches)

    assert set(leader.clients.notices) == expected
    assert source_trouble.troubles == {}
    assert GitPolicyFetcher.source_backoff == {}


@pytest.mark.asyncio
async def test_a_push_during_a_refused_key_is_told_once_the_key_is_accepted(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """A refresh that somebody has to repair the source for is not tried again by itself."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, "master") for s in ("s0", "s1"))
    )
    pushed = git_origin.commit()
    remote.fails = KEY_REJECTED
    await leader.refresh("s0")

    await _repaired(leader, remote, {("s0", pushed), ("s1", pushed)})


@pytest.mark.asyncio
async def test_a_first_clone_that_was_refused_is_made_once_the_key_is_accepted(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    head = git_origin.commit()
    remote.fails = KEY_REJECTED
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, "master") for s in ("s0", "s1"))
    )

    await _repaired(leader, remote, {("s0", head), ("s1", head)})


@pytest.mark.asyncio
async def test_a_move_during_a_refused_key_is_told_once_the_key_is_accepted(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """Also to a branch that has not changed since: its scope's clients hold the other one."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, b) for s, b in (("s0", "master"), ("s1", "dev")))
    )
    dev = str(git_origin.repo.references["refs/heads/dev"].target)
    remote.fails = KEY_REJECTED
    await leader.store.put(git_scope("s0", git_origin.url, "dev"))
    await leader.refresh("s0", repointed=True)

    await _repaired(leader, remote, {("s0", dev)})


@pytest.mark.asyncio
async def test_a_failed_refresh_is_fetched_as_soon_as_its_host_answers(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """Not a minute later, as the pace of its tries has it after a few failures."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    pushed = git_origin.commit()
    source_id = _source_id(leader)
    remote.fails = NO_ANSWER
    async with leader.checking():
        await leader.refresh("s0")
        await until(lambda: remote.lists == 1)
        clone = leader.service.fetches._clones[source_id]
        clone.failures, clone.due = 10, clock.time() + 3600

        remote.fails = None
        clock.advance(30)
        await until(lambda: leader.clients.told("s0") == [pushed])

    assert source_trouble.troubles == {}


@pytest.mark.asyncio
async def test_a_required_repository_fails_until_its_host_answers(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Though no fetch of it is tried again meanwhile, by which it would count otherwise."""
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [git_origin.url])
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    failing = leader.service.required_failing
    remote.fails = NO_ANSWER
    async with leader.checking():
        await leader.refresh("s0")
        await until(failing)
        assert list(failing()) == [_source_id(leader)]

        remote.fails = None
        clock.advance(30)
        await until(lambda: not failing())


@pytest.mark.parametrize(
    "error",
    [
        LowDiskSpaceError("the clones' filesystem is full"),
        GitCliLocalError(127, "git not found on PATH"),
    ],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.asyncio
async def test_a_required_repository_fails_while_this_server_cannot_run_git_to_ask_it(
    tmp_path: Path,
    git_origin: GitOrigin,
    remote: _Remote,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """From the second check on, with no fetch that fails for it too, and until one gets to ask."""
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [git_origin.url])
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    failing = leader.service.required_failing
    remote.fails = error
    async with leader.checking() as check:
        assert await check.check_now(_source_id(leader)) is None
        assert failing() == {}
        clock.advance(30)
        await until(failing)
        assert list(failing()) == [_source_id(leader)]

        remote.fails = None
        clock.advance(30)
        await until(lambda: not failing())


@pytest.mark.asyncio
async def test_while_the_check_waits_for_a_host_no_failed_fetch_is_tried_again(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """A second git would wait beside the list for the same host, up to a fetch's timeout."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    pushed = git_origin.commit()
    del remote.asked[:]
    remote.fails = NO_ANSWER
    async with leader.checking():
        await leader.refresh("s0")
        await until(lambda: remote.lists == 1)
        clone = leader.service.fetches._clones[_source_id(leader)]
        for _ in range(10):
            lists, due = remote.lists, clone.failures
            clock.advance(RETRY_PACE[-1])
            await until(lambda lists=lists, due=due: remote.lists > lists and clone.failures > due)
            await leader.between_tries()
        assert len(remote.asked) == 1, "a fetch was tried although the host does not answer"

        remote.fails = None
        clock.advance(30)
        await until(lambda: leader.clients.told("s0") == [pushed])

    assert len(remote.asked) == 2


@pytest.mark.asyncio
async def test_a_fetch_that_fails_although_the_remote_lists_its_branches_is_tried_again(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """One that takes longer than its timeout, say. No failed list is there to be followed."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    pushed = git_origin.commit()
    source_id = _source_id(leader)
    remote.fails, remote.lists_work = NO_ANSWER, True
    async with leader.checking() as check:
        await leader.refresh("s0")
        for wait in RETRY_PACE:
            made = len(remote.asked)
            assert await check.check_now(source_id) is not None
            clock.advance(wait)
            await until(lambda made=made: len(remote.asked) > made)
            await leader.between_tries()

        remote.fails = None
        assert await check.check_now(source_id) is not None
        clock.advance(RETRY_PACE[-1])
        await until(lambda: leader.clients.told("s0") == [pushed])


@pytest.mark.asyncio
async def test_an_outage_that_ends_with_a_refused_key_is_reported_as_one(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """The list is refused too, so a fetch that waited for a good one would not find it out."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    source_id = _source_id(leader)
    remote.fails = NO_ANSWER
    async with leader.checking() as check:
        await leader.refresh("s0")
        await until(lambda: remote.lists == 1)
        assert check.awaits_answer(source_id)

        remote.fails = KEY_REJECTED
        clock.advance(30)
        await until(lambda: not check.awaits_answer(source_id))
        clock.advance(RETRY_PACE[-1])
        await until(lambda: not leader.service.fetches)

    assert source_trouble.kind_of(source_id) is TroubleKind.NO_ACCESS


@pytest.mark.asyncio
async def test_a_source_whose_list_works_and_whose_fetch_is_refused_keeps_its_backoff(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone past its size limit, say: every check would else download it once more."""
    backoff = ManualClock()
    monkeypatch.setattr(git_fetcher, "time", TimeWith(backoff))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 10.0)
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    git_origin.commit()
    source_id = _source_id(leader)
    del remote.asked[:]
    remote.fails, remote.lists_work = KEY_REJECTED, True

    async def _checked(check: RemoteCheckTask, *, fetches: int) -> None:
        """The source is checked, and its clone was fetched ``fetches`` times by then."""
        assert await check.check_now(source_id) is not None
        await until(lambda: len(remote.asked) == fetches and not leader.service.fetches)
        # The next check may have the same commits fetched again.
        clock.advance(30)

    async with leader.checking() as check:
        await _checked(check, fetches=1)
        await _checked(check, fetches=2)
        assert GitPolicyFetcher.source_backoff[source_id].consecutive_failures == 1

        await _checked(check, fetches=2)
        assert source_trouble.kind_of(source_id) is TroubleKind.NO_ACCESS

        backoff.now += GitPolicyFetcher.backoff_left(source_id)
        await _checked(check, fetches=3)

    assert GitPolicyFetcher.source_backoff[source_id].consecutive_failures == 2


@pytest.mark.asyncio
async def test_a_lost_branch_is_served_from_the_clone_and_a_refresh_ends_the_loss(
    tmp_path: Path, git_origin: GitOrigin, remote: _Remote
) -> None:
    """A fetch without the branch works as if nothing were missing."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, b) for s, b in (("s0", "master"), ("s1", "dev")))
    )
    had = str(git_origin.repo.references["refs/heads/dev"].target)
    git_origin.delete("dev")
    source_id = _source_id(leader)
    with capture_records() as logs:
        async with leader.checking() as check:
            await leader.refresh("s0")
            seen = await check.check_now(source_id)
            assert seen is not None
            assert seen.lost == {"dev": had}

            git_origin.branch("dev")
            pushed = git_origin.commit("dev")
            lists = remote.lists
            await leader.refresh("s1")
            await until(lambda: remote.lists > lists)
            seen = await check.check_now(source_id)

    assert seen is not None
    assert seen.present["dev"] == pushed
    assert leader.clients.told("s1") == [pushed]
    [lost, back] = [r["message"] for r in logs.deployed if "of the branches" in r["message"]]
    assert "no longer lists 1 of the branches" in lost
    assert "lists 1 of the branches again" in back


@pytest.mark.asyncio
async def test_a_branch_that_nobody_has_is_the_error_that_a_fetch_logs(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Once for the branch, whichever finds it first."""
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    await leader.store.put(git_scope("s1", git_origin.url, "typo"))
    leader.service.branches.note("s1", _source_id(leader), "typo", "filters")
    with capture_records() as logs:
        async with leader.checking() as check:
            seen = await check.check_now(_source_id(leader))
        await leader.refresh("s1")

    assert seen is not None
    assert seen.missing == {"typo"}
    errors = [r["message"] for r in logs.deployed if r["level"].name == "ERROR"]
    assert len(errors) == 1
    assert errors[0].startswith("Did not find target branch on remote: typo (")


@pytest.mark.asyncio
async def test_a_scope_stored_on_head_is_on_no_lost_branch(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """PUT refuses the name now; the clone has a commit for it, and no remote lists it."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, b) for s, b in (("s0", "HEAD"), ("s1", "dev")))
    )
    with capture_records() as logs:
        async with leader.checking() as check:
            seen = await check.check_now(_source_id(leader))

    assert seen is not None
    assert (seen.lost, list(seen.present), seen.missing) == ({}, ["dev"], frozenset())
    assert [r["message"] for r in logs.deployed if r["level"].name in {"WARNING", "ERROR"}] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "moved"])
async def test_a_branch_whose_scope_went_unheard_is_no_loss(
    tmp_path: Path, git_origin: GitOrigin, change: str
) -> None:
    """The branch was deleted with its scope, and the message of that did not get here."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, b) for s, b in (("s0", "master"), ("s1", "dev")))
    )
    if change == "deleted":
        del leader.store.scopes["s1"]
    else:
        await leader.store.put(git_scope("s1", git_origin.url, "feature/x"))
    git_origin.delete("dev")
    source_id = _source_id(leader)
    with capture_records() as logs:
        async with leader.checking() as check:
            seen = await check.check_now(source_id)

    assert seen is not None
    assert (seen.lost, seen.missing) == ({}, frozenset())
    assert [r["message"] for r in logs.deployed if r["level"].name in {"WARNING", "ERROR"}] == []
    assert "dev" not in leader.service.branches.on(source_id)


@pytest.mark.asyncio
async def test_a_branch_is_named_as_long_as_one_of_its_scopes_is_on_it(tmp_path: Path) -> None:
    """The scopes that the index has there and that left are found out on the way."""
    url = "https://git.example.com/policy.git"
    leader = Leader(tmp_path / "base", [git_scope("s1", url, "main"), git_scope("s2", url, "dev")])
    source_id, index = _source_id(leader, "s2"), leader.service.branches
    for scope_id in ("s0", "s1", "s2"):
        index.note(scope_id, source_id, "dev", "filters")

    assert set(await leader.service.still_named(source_id, ["dev", "unknown"])) == {"dev"}

    assert {branch: set(ids) for branch, ids in index.on(source_id).items()} == {
        "main": {"s1"},
        "dev": {"s2"},
    }


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_does_not_keep_its_clone_from_being_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another scope on the clone names the same source. Without one, the error says why."""
    url = "https://git.example.com/policy.git"
    leader = Leader(tmp_path / "base", [git_scope(f"s{n}", url, "main") for n in range(100)])
    source_id, get = _source_id(leader), leader.store.get
    for scope_id in leader.store.scopes:
        leader.service.branches.note(scope_id, source_id, "main", "filters")
    bad, read = {"s0", "s1"}, list[str]()

    async def _get(scope_id: str) -> Scope:
        read.append(scope_id)
        if scope_id in bad:
            raise ScopeRecordError(scope_id, "key", "it does not open")
        return await get(scope_id)

    monkeypatch.setattr(leader.store, "get", _get)
    clone = await leader.service.open_clone(source_id)
    assert clone is not None
    assert read == ["s0", "s1", "s2"]

    bad.update(leader.store.scopes)
    del read[:]
    with pytest.raises(ScopeRecordError, match="s0"):
        await leader.service.open_clone(source_id)
    assert len(read) == 20, "with a wrong key it reads every record of the clone"


@pytest.mark.asyncio
async def test_a_store_that_does_not_answer_holds_no_check_for_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check has one of a few turns while it waits."""
    clock = LoopClock()
    leader = Leader(tmp_path / "base", [git_scope("s0", "https://git.example.com/policy.git")])
    source_id = _source_id(leader)
    leader.service.branches.note("s0", source_id, "main", "filters")

    async def _never(*_: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(leader.store, "get", _never)
    monkeypatch.setattr(leader.store, "get_many", _never)
    for read in (
        leader.service.open_clone(source_id),
        leader.service.still_named(source_id, ["main"]),
    ):
        reading = asyncio.create_task(read)
        await loop_turns()
        clock.advance(opal_server_config.SCOPES_STORE_READ_TIMEOUT)
        with pytest.raises(TimeoutError, match="reading the scopes took more than"):
            await reading
