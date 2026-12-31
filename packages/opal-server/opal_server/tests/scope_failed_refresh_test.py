"""A refresh whose fetch failed, or whose scope could not be read, is tried again until it works.

It asks once, and nothing else asked again before the next refresh or sync pass: a Git host that was
gone for a minute left every scope on the branch on its old policy.
"""

import contextlib
import datetime as dt
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Never

import pytest
import redis.exceptions
from opal_common.logger import logger
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_fetcher, source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, GitCliLocalError, GitCliTimeoutError
from opal_server.git_fetcher import GitConcurrencyLimitExceededError, GitPolicyFetcher
from opal_server.scopes import owed_fetches
from opal_server.scopes.owed import RETRY_PACE
from opal_server.scopes.record_encryption import ScopeRecordError
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.source_trouble import TroubleKind
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import ManualClock, TimeWith
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import GitHost, Leader
from opal_server.tests.scope_policy_clone_wait_test import until

NO_ANSWER = GitCliError(128, "fatal: unable to access the remote: Failed to connect to its port")
KEY_REJECTED = GitCliError(128, "git@git.example.com: Permission denied (publickey).")


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> GitHost:
    return GitHost(monkeypatch)


@pytest.fixture
def monotonic(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock of the failure backoff."""
    clock = ManualClock()
    monkeypatch.setattr(git_fetcher, "time", TimeWith(clock))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 10.0)
    return clock


async def _leader(tmp_path: Path, *scopes: Scope) -> Leader:
    """A leader after its first pass, whose clients were told everything so far."""
    leader = Leader(tmp_path / "base", scopes)
    await leader.service.sync_scopes()
    del leader.clients.notices[:]
    return leader


def _source_id(leader: Leader, scope_id: str = "s0") -> str:
    return GitPolicyFetcher.source_id(leader.store.scopes[scope_id].policy)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(NO_ANSWER, id="no answer"),
        pytest.param(GitCliTimeoutError("git fetch exceeded 60s"), id="timeout"),
        pytest.param(GitCliLocalError(128, "fatal: no address for git.example.com"), id="lookup"),
        pytest.param(GitConcurrencyLimitExceededError("too many git ops"), id="no slot free"),
    ],
)
async def test_a_refresh_that_failed_is_tried_until_it_works_and_tells_every_scope(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, failure: Exception
) -> None:
    """Without the change one fetch is made, and nobody is told until something else asks.

    The tries log nothing above INFO: the failure was logged as the refresh failed.
    """
    clock = LoopClock()
    scope_ids = ["s0", "s1", "s2"]
    leader = await _leader(tmp_path, *(git_scope(s, git_origin.url, "master") for s in scope_ids))
    pushed = git_origin.commit()
    host.fails = failure

    with capture_records() as refused:
        await leader.refresh("s1")
    assert len([r for r in refused.deployed if "trying again until it works" in r["message"]]) == 1
    with capture_records() as logs:
        async with leader.trying_again():
            await loop_turns()
            for wait in RETRY_PACE:
                made = len(host.asked)
                clock.advance(wait)
                await until(lambda made=made: len(host.asked) > made)
                await leader.between_tries()
            assert leader.clients.notices == []
            host.fails = None
            clock.advance(RETRY_PACE[-1])
            await until(lambda: not leader.service.fetches)
            await until(lambda: not leader.service.owed)

    assert sorted(leader.clients.notices) == [(s, pushed) for s in scope_ids]
    assert [message["hinted_hash"] for message in leader.clients.asked] == [pushed]
    assert [r["message"] for r in logs.emitted if r["level"].no > logger.level("INFO").no] == []
    assert source_trouble.troubles == {}


@pytest.mark.asyncio
async def test_a_refresh_that_fails_in_two_ways_in_turn_is_announced_to_be_tried_again_once(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """A refused key ends the tries, and the next refresh that gets no answer starts them again.

    Mutation: logging at INFO that the clone is tried again whenever its tries start.
    """
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))

    with capture_records() as logs:
        for failure in (NO_ANSWER, KEY_REJECTED, NO_ANSWER, KEY_REJECTED, NO_ANSWER):
            host.fails = failure
            await leader.refresh("s0")
    said = [r["level"].name for r in logs.emitted if "trying again until it works" in r["message"]]

    assert said == ["INFO", "DEBUG", "DEBUG"]


@pytest.mark.asyncio
async def test_without_the_remote_check_failed_fetches_say_that_a_required_repository_fails(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the second in a row until one works, and only while a stored scope uses the clone."""
    monkeypatch.setattr(
        opal_server_config,
        "SCOPES_READY_REQUIRED_REPOS",
        [f"{git_origin.url}-other", git_origin.url],
    )
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    source_id = _source_id(leader)
    failing = leader.service.required_failing
    host.fails = NO_ANSWER
    await leader.refresh("s0")
    assert failing() == {}
    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(failing)
        assert failing() == {source_id: source_trouble.troubles[source_id].since}
        await leader.between_tries()

        host.fails = None
        clock.advance(RETRY_PACE[-1])
        await until(lambda: not failing())

    for _ in range(2):
        source_trouble.note_failure(source_id, TroubleKind.UNREACHABLE, required=True)
    assert list(failing()) == [source_id]
    leader.service.forget_scope("s0")
    assert failing() == {}


@pytest.mark.asyncio
async def test_the_next_request_after_an_outage_of_an_hour_fetches_at_once(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, monotonic: ManualClock
) -> None:
    """Counted in the failure backoff, an hour of tries would keep it waiting for days."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    host.fails = NO_ANSWER
    await leader.refresh("s0")
    async with leader.trying_again():
        await loop_turns()
        for _ in range(60):
            made = len(host.asked)
            clock.advance(60)
            monotonic.now += 60
            await until(lambda made=made: len(host.asked) > made)
            await leader.between_tries()
    assert GitPolicyFetcher.source_backoff[_source_id(leader)].consecutive_failures == 1
    assert GitPolicyFetcher.fetch_failures == {_source_id(leader): 1}
    assert source_trouble.troubles[_source_id(leader)].failures == len(host.asked)

    host.fails = None
    pushed = git_origin.commit()
    await leader.service.sync_scope(
        scope_id="s0", force_fetch=True, honor_backoff=True, req_time=dt.datetime.now(dt.UTC)
    )

    assert leader.clients.told("s0") == [pushed]
    assert not leader.service.fetches


@pytest.mark.asyncio
@pytest.mark.usefixtures("monotonic")
async def test_after_a_day_the_source_s_backoff_says_when_the_next_try_is(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owed_fetches, "RETRY_TIME", 100.0)
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    host.fails = NO_ANSWER
    await leader.refresh("s0")
    GitPolicyFetcher.source_backoff[_source_id(leader)].consecutive_failures = 5
    async with leader.trying_again():
        await loop_turns()
        clock.advance(101)
        await until(lambda: len(host.asked) == 2)
        await leader.between_tries()
        assert GitPolicyFetcher.source_backoff[_source_id(leader)].consecutive_failures == 6
        left = GitPolicyFetcher.backoff_left(_source_id(leader))
        assert left / 2 > RETRY_PACE[-1]
        clock.advance(left / 2)
        await loop_turns()
        assert len(host.asked) == 2
        clock.advance(left / 2)
        await until(lambda: len(host.asked) == 3)


@pytest.mark.asyncio
async def test_a_full_pass_that_could_not_fetch_a_clone_is_made_good_with_one_fetch(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The pass after a backbone gap is what brings a refresh that was lost in it.

    Every server runs its own passes, so what it fetches is not announced.
    """
    clock = LoopClock()
    leader = await _leader(
        tmp_path,
        git_scope("s0", git_origin.url, "master"),
        git_scope("s1", git_origin.url, "dev"),
    )
    pushed = {"s0": git_origin.commit("master"), "s1": git_origin.commit("dev")}
    host.fails = NO_ANSWER
    await leader.service.sync_scopes()
    assert len(leader.service.fetches) == 1
    host.fails = None
    del host.asked[:]

    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.fetches)
        await until(lambda: not leader.service.owed)

    assert host.asked == [frozenset({"master", "dev"})]
    assert sorted(leader.clients.notices) == sorted(pushed.items())
    assert leader.clients.asked == []


@pytest.mark.asyncio
async def test_a_poll_that_failed_is_left_to_the_next_poll(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    scope = git_scope("s0", git_origin.url, "master")
    polled = scope.policy.model_copy(update={"poll_updates": True})
    leader = await _leader(tmp_path, scope.model_copy(update={"policy": polled}))
    host.fails = NO_ANSWER

    await leader.service.sync_scopes(only_poll_updates=True)

    assert len(host.asked) == 1
    assert not leader.service.fetches


@pytest.mark.asyncio
async def test_one_fetch_makes_good_every_refresh_that_failed_on_the_clone(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    clock = LoopClock()
    branches = [f"b{n}" for n in range(20)]
    for branch in branches:
        git_origin.branch(branch)
    leader = await _leader(tmp_path, *(git_scope(b, git_origin.url, b) for b in branches))
    pushed = {branch: git_origin.commit(branch) for branch in branches}
    host.fails = NO_ANSWER
    for branch in branches:
        await leader.refresh(branch)
    host.fails = None
    del host.asked[:]

    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.fetches)
        await until(lambda: not leader.service.owed)

    assert host.asked == [frozenset(branches)]
    assert sorted(leader.clients.notices) == sorted(pushed.items())
    assert {m["branch"]: m["hinted_hash"] for m in leader.clients.asked} == pushed


@pytest.mark.asyncio
async def test_a_source_that_somebody_has_to_repair_is_not_tried_again(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """At once, and when a try again finds it so."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    host.fails = KEY_REJECTED
    await leader.refresh("s0")
    assert not leader.service.fetches
    assert source_trouble.kind_of(_source_id(leader)) is TroubleKind.NO_ACCESS

    host.fails = NO_ANSWER
    await leader.refresh("s0")
    assert len(leader.service.fetches) == 1
    host.fails = KEY_REJECTED
    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.fetches)
    assert len(host.asked) == 3


async def _moved_while_refused(tmp_path: Path, origin: GitOrigin, host: GitHost) -> Leader:
    """A leader whose key was refused as s0 moved from master, where s2 is, to dev, where s1 is."""
    branches = {"s0": "master", "s1": "dev", "s2": "master"}
    leader = await _leader(tmp_path, *(git_scope(s, origin.url, b) for s, b in branches.items()))
    host.fails = KEY_REJECTED
    await leader.store.put(git_scope("s0", origin.url, "dev"))
    await leader.refresh("s0", repointed=True)
    assert leader.clients.notices == []
    assert not leader.service.fetches
    return leader


@pytest.mark.asyncio
@pytest.mark.parametrize("then", [None, NO_ANSWER], ids=["repaired", "repaired in an outage"])
async def test_a_move_during_a_refused_key_is_told_once_a_fetch_of_another_branch_works(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, then: Exception | None
) -> None:
    """Without the change its clients stay on the old branch until something names the new one.

    Also when the last failure before the fetch that works was the host's.
    """
    leader = await _moved_while_refused(tmp_path, git_origin, host)
    if then is not None:
        host.fails = then
        await leader.refresh("s2")
    dev = str(git_origin.repo.references["refs/heads/dev"].target)
    host.fails = None
    del host.asked[:]

    await leader.refresh("s2")
    assert leader.clients.notices == []
    async with leader.trying_again():
        await until(lambda: leader.clients.notices)
        await until(lambda: not leader.service.fetches)
        await until(lambda: not leader.service.owed)

    assert host.asked == [frozenset({"master"}), frozenset({"dev"})]
    assert leader.clients.notices == [("s0", dev)]
    assert source_trouble.troubles == {}


@pytest.mark.asyncio
async def test_a_move_during_a_refused_key_is_told_by_the_fetch_of_its_own_branch(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """One fetch, though it is for another scope there."""
    leader = await _moved_while_refused(tmp_path, git_origin, host)
    dev = str(git_origin.repo.references["refs/heads/dev"].target)
    host.fails = None
    del host.asked[:]

    await leader.refresh("s1")
    assert not leader.service.fetches
    async with leader.trying_again():
        await until(lambda: not leader.service.owed)

    assert host.asked == [frozenset({"dev"})]
    assert leader.clients.notices == [("s0", dev)]


@pytest.mark.asyncio
async def test_a_repaired_key_costs_no_fetch_when_no_scope_moved(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, b) for s, b in (("s0", "master"), ("s1", "dev")))
    )
    host.fails = KEY_REJECTED
    await leader.refresh("s1")
    host.fails = None
    del host.asked[:]

    await leader.refresh("s0")

    assert host.asked == [frozenset({"master"})]
    assert not leader.service.fetches


@pytest.mark.asyncio
async def test_a_sync_that_was_skipped_leaves_a_failed_refresh_to_be_tried_again(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, monotonic: ManualClock
) -> None:
    """The key was repaired, and the refresh after that met a failure that passes by itself.

    A policy request's sync is then skipped, for the source is still in the backoff of the refused
    key. Without the change that ends the tries of the refresh, and its commit is not fetched.
    """
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    host.fails = KEY_REJECTED
    await leader.refresh("s0")
    host.fails = GitCliLocalError(128, "fatal: no address for git.example.com")
    await leader.refresh("s0")
    pushed = git_origin.commit()
    host.fails = None
    del host.asked[:]

    await leader.refresh("s0", honor_backoff=True, fresh_within=5.0)
    assert host.asked == [], "the source is not in its backoff any more"
    assert monotonic.now < GitPolicyFetcher.source_backoff[_source_id(leader)].next_attempt_at
    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[-1])
        await until(lambda: leader.clients.notices)

    assert leader.clients.told("s0") == [pushed]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "moved"])
async def test_a_branch_no_stored_scope_is_on_any_more_is_not_fetched(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, change: str
) -> None:
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    host.fails = NO_ANSWER
    await leader.refresh("s0")
    if change == "deleted":
        del leader.store.scopes["s0"]
    else:
        await leader.store.put(git_scope("s0", f"{git_origin.url}/other", "master"))

    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.fetches)

    assert len(host.asked) == 1


@pytest.mark.asyncio
async def test_a_refresh_that_works_settles_what_a_failed_one_owed(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The scopes of the failed one are told by it, and nothing is left to try."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, "master") for s in ("s0", "s1"))
    )
    pushed = git_origin.commit()
    host.fails = NO_ANSWER
    await leader.refresh("s0")
    host.fails = None

    await leader.refresh("s1")
    assert not leader.service.fetches
    async with leader.telling_owed_scopes():
        await until(lambda: not leader.service.owed)

    assert sorted(leader.clients.notices) == [("s0", pushed), ("s1", pushed)]


# --- a scope that cannot be read ----------------------------------------------------


@contextlib.contextmanager
def _store_away(leader: Leader, monkeypatch: pytest.MonkeyPatch) -> Generator[list[str]]:
    """The leader's store cannot be read within the block; the scope ids it was asked for."""
    asked: list[str] = []

    async def fails(scope_id: str) -> Never:
        asked.append(scope_id)
        msg = "Redis is away"
        raise redis.exceptions.ConnectionError(msg)

    with monkeypatch.context() as away:
        away.setattr(leader.store, "get", fails)
        yield asked


@pytest.mark.asyncio
async def test_a_refresh_that_cannot_read_its_scope_is_made_good_once_it_can(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever asked for it was told that all is well. The first try finds the store away too."""
    clock = LoopClock()
    scope_ids = ["s0", "s1"]
    leader = await _leader(tmp_path, *(git_scope(s, git_origin.url, "master") for s in scope_ids))
    pushed = git_origin.commit()
    del host.asked[:]

    async with leader.trying_again():
        with _store_away(leader, monkeypatch) as asked:
            with pytest.raises(redis.exceptions.ConnectionError):
                await leader.refresh("s0")
            await loop_turns()
            clock.advance(RETRY_PACE[0])
            await until(lambda: len(asked) > 1)
            await leader.between_tries()
        assert host.asked == []
        clock.advance(RETRY_PACE[1])
        await until(lambda: not leader.service.fetches)
        await until(lambda: not leader.service.owed)

    assert host.asked == [frozenset({"master"})]
    assert sorted(leader.clients.notices) == [(s, pushed) for s in scope_ids]


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["dev", "master"])
async def test_a_repoint_that_cannot_read_its_scope_tells_every_directory_once_it_can(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    """Also when the scope is back where it was: its clients may have asked in between.

    A fetch of the branch it was on would tell nobody.
    """
    clock = LoopClock()
    leader = await _leader(
        tmp_path,
        git_scope("s0", git_origin.url, "master"),
        git_scope("other", git_origin.url, "dev"),
    )
    del leader.clients.topics[:]
    await leader.store.put(git_scope("s0", git_origin.url, branch))

    with _store_away(leader, monkeypatch), pytest.raises(redis.exceptions.ConnectionError):
        await leader.refresh("s0", repointed=True)
    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.owed)

    head = str(git_origin.repo.references[f"refs/heads/{branch}"].target)
    assert leader.clients.notices == [("s0", head)]
    assert leader.clients.topics == [["s0:policy:."]]
    assert not leader.service.fetches


@pytest.mark.asyncio
@pytest.mark.parametrize("repointed", [False, True])
@pytest.mark.parametrize("answer", ["deleted", "unreadable", "unknown"])
async def test_a_refresh_whose_next_try_would_end_the_same_is_not_tried_again(
    tmp_path: Path,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: str,
    repointed: bool,
) -> None:
    """The scope is gone, its record does not open, or the leader does not know where it was."""
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "master"))
    scope_id = "new" if answer == "unknown" else "s0"
    raised = {
        "deleted": ScopeNotFoundError(scope_id),
        "unreadable": ScopeRecordError(scope_id, None, "it is not a scope"),
        "unknown": redis.exceptions.ConnectionError("Redis is away"),
    }[answer]

    async def fails(_scope_id: str) -> Never:
        raise raised

    monkeypatch.setattr(leader.store, "get", fails)
    with contextlib.suppress(type(raised)):
        await leader.refresh(scope_id, repointed=repointed)

    assert not leader.service.fetches
    assert not leader.service.owed


@pytest.mark.asyncio
async def test_a_branch_that_no_fetch_can_ask_for_is_not_waited_for_when_its_scope_is_unread(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No fetch would bring it, so nothing would take the clone off the list again."""
    leader = await _leader(tmp_path, git_scope("s0", git_origin.url, "no..ref"))

    with _store_away(leader, monkeypatch), pytest.raises(redis.exceptions.ConnectionError):
        await leader.refresh("s0")

    assert not leader.service.fetches
