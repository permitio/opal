"""A server announces the commits its fetch brought, and one that lacks them fetches them.

Each server has clones of its own and fetches for itself. A refresh that one of them missed, or
whose fetch failed there, left its clients on the old policy until the next refresh or sync pass,
and a client that heard of a commit from one server and asked another one for it got the policy
before it.

The two servers of a test run in one process, one after the other: what the fetcher keeps in memory
is dropped as one hands over to the other.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Never, override

import pytest
import redis
from opal_common.monitoring import metrics
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import health
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliTimeoutError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.owed import retry_delay
from opal_server.scopes.owed_fetches import SEARCH_PACE, SEARCH_TIME
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import Clients, GitHost, Leader
from opal_server.tests.scope_policy_clone_wait_test import until


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    _hand_over()
    yield
    _hand_over()


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> GitHost:
    return GitHost(monkeypatch)


def _hand_over() -> None:
    GitPolicyFetcher.reset_caches()


async def _two_servers(tmp_path: Path, *scopes: Scope) -> tuple[Leader, Leader]:
    """Two servers whose clients were told everything so far; the first one's turn."""
    first = Leader(tmp_path / "first", scopes)
    second = Leader(tmp_path / "second", store=first.store)
    for server in (second, first):
        _hand_over()
        await server.service.sync_scopes()
        del server.clients.notices[:]
    _hand_over()
    return first, second


async def _all_told(server: Leader) -> None:
    async with server.telling_owed_scopes():
        await until(lambda: not server.service.owed)


def _on(origin: GitOrigin, branch: str, *scope_ids: str) -> list[Scope]:
    return [git_scope(scope_id, origin.url, branch) for scope_id in scope_ids]


@pytest.mark.asyncio
async def test_a_server_that_missed_a_refresh_fetches_the_commit_and_tells_every_scope(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """Without the announcement the second server hears nothing, and its clients neither."""
    first, second = await _two_servers(tmp_path, *_on(git_origin, "master", "s0", "s1", "s2"))
    pushed = git_origin.commit()

    await first.refresh("s1")
    [announced] = first.clients.asked
    assert announced == {
        "scope_id": "s1",
        "hinted_hash": pushed,
        "force_fetch": False,
        "announced": True,
        "source_id": GitPolicyFetcher.source_id(first.store.scopes["s1"].policy),
        "branch": "master",
    }

    _hand_over()
    del host.asked[:]
    await second.hears(announced)
    await _all_told(second)

    assert host.asked == [frozenset({"master"})]
    assert sorted(second.clients.notices) == [("s0", pushed), ("s1", pushed), ("s2", pushed)]
    assert second.clients.asked == [], "a commit announced to it is announced by it again"


@pytest.mark.asyncio
async def test_the_announcement_goes_out_before_the_notice(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """A client that hears of the commit first asks a server that has not heard of it."""
    order: list[str] = []

    class InOrder(Clients):
        @override
        async def publish(self, topics: list[str], data: object = None) -> None:
            announced = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC in topics
            order.append("servers" if announced else "clients")
            await super().publish(topics, data)

    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"), endpoint=InOrder())
    await server.service.sync_scopes()
    git_origin.commit()
    del order[:]

    await server.refresh("s")

    assert order == ["servers", "clients"]


@pytest.mark.asyncio
async def test_only_a_fetch_for_a_sync_that_moved_a_branch_is_announced(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """With an announcement for each scope or pass, a branch of many scopes floods the servers."""
    server = Leader(
        tmp_path / "base",
        [*_on(git_origin, "master", "s0", "s1"), *_on(git_origin, "dev", "moving")],
    )
    announced = server.clients.asked

    await server.service.sync_scopes()
    git_origin.commit()
    await server.service.sync_scopes()
    await _all_told(server)
    assert announced == [], "a sync pass announced: each server runs its own"

    pushed = git_origin.commit()
    await server.refresh("s0")
    await server.refresh("s1")
    await server.refresh("s0")
    await _all_told(server)
    await server.store.put(git_scope("new", git_origin.url, "master"))
    await server.store.put(git_scope("moving", git_origin.url, "master"))
    await server.refresh("new", repointed=True)
    await server.refresh("moving", repointed=True)

    assert [message["hinted_hash"] for message in announced] == [pushed]
    assert server.clients.told("moving")[-1] == server.clients.told("new")[-1] == pushed


@pytest.mark.asyncio
async def test_twenty_moves_to_a_branch_that_does_not_change_announce_nothing(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The branch's head is new to each scope that moves there, and to no server.

    Announced for what a scope was told last, each move costs every other server a sync.
    """
    moving = [f"moving{n}" for n in range(20)]
    for scope_id in moving:
        git_origin.branch(f"own-{scope_id}")
        git_origin.commit(f"own-{scope_id}")
    server = Leader(
        tmp_path / "base",
        [
            *_on(git_origin, "master", "s"),
            *(git_scope(scope_id, git_origin.url, f"own-{scope_id}") for scope_id in moving),
        ],
    )
    await server.service.sync_scopes()
    del server.clients.notices[:]

    for scope in _on(git_origin, "master", *moving):
        await server.store.put(scope)
    await asyncio.gather(*(server.refresh(scope_id, repointed=True) for scope_id in moving))

    head = str(git_origin.repo.references["refs/heads/master"].target)
    assert sorted(server.clients.notices) == sorted((scope_id, head) for scope_id in moving)
    assert server.clients.asked == []


@pytest.mark.asyncio
async def test_a_branch_new_to_the_clone_and_a_new_clone_are_announced(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    first = git_origin.commit()
    await server.refresh("s")
    git_origin.branch("later")
    later = git_origin.commit("later")
    await server.store.put(git_scope("new", git_origin.url, "later"))

    await server.refresh("new", repointed=True)

    assert [(m["branch"], m["hinted_hash"]) for m in server.clients.asked] == [
        ("master", first),
        ("later", later),
    ]


@pytest.mark.asyncio
async def test_a_newer_commit_found_on_the_way_is_announced_in_turn(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    first, second = await _two_servers(tmp_path, *_on(git_origin, "master", "s"))
    git_origin.commit()
    await first.refresh("s")
    newer = git_origin.commit()

    _hand_over()
    await second.hears(first.clients.asked[0])
    assert second.clients.told("s") == [newer]
    [announced] = second.clients.asked
    assert announced["hinted_hash"] == newer

    _hand_over()
    await first.hears(announced)
    assert first.clients.told("s")[-1] == newer
    assert len(first.clients.asked) == 1, "the two servers announce to each other without end"


@pytest.mark.asyncio
async def test_a_server_that_has_the_commit_does_nothing(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the branch's head or below it: neither a fetch, nor a look at the branch's scopes."""
    first, second = await _two_servers(tmp_path, *_on(git_origin, "master", "s0", "s1"))
    git_origin.commit()
    await first.refresh("s0")
    [older] = first.clients.asked
    git_origin.commit()
    _hand_over()
    await second.refresh("s0")
    await _all_told(second)
    [its_own] = second.clients.asked

    async def synced(**_options: object) -> Never:
        msg = "a scope was synced for a commit the server has"
        raise AssertionError(msg)

    monkeypatch.setattr(second.service, "sync_scope", synced)
    await second.hears(older)
    await second.hears(its_own)
    await second.hears(older)

    assert not second.service.owed
    assert not second.service.fetches


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", ["store", "clone"])
async def test_a_commit_announced_while_something_cannot_be_read_is_fetched_once_it_can(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    """Nobody announces it again, and whoever asked for the refresh was told that all is well."""
    clock = LoopClock()
    first, second = await _two_servers(tmp_path, *_on(git_origin, "master", "s0", "s1"))
    pushed = git_origin.commit()
    await first.refresh("s0")
    _hand_over()

    with monkeypatch.context() as down:

        async def fails(*_args: object) -> Never:
            msg = "it cannot be read"
            raise redis.exceptions.ConnectionError(msg) if unreadable == "store" else OSError(msg)

        if unreadable == "store":
            down.setattr(second.store, "get", fails)
        else:
            down.setattr(second.service, "_branch_state", fails)
        with pytest.raises((redis.exceptions.ConnectionError, OSError), match="cannot be read"):
            await second.hears(first.clients.asked[0])
    assert second.clients.notices == []

    async with second.trying_again():
        await loop_turns()
        clock.advance(retry_delay(1))
        await until(lambda: not second.service.fetches)
        await until(lambda: not second.service.owed)

    assert sorted(second.clients.notices) == [("s0", pushed), ("s1", pushed)]
    assert second.clients.asked == [], "a commit announced to it is announced by it again"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"source_id": f"{'0' * 64}-0", "scope_id": "gone"}, id="no-such-clone"),
        pytest.param({"branch": "none", "scope_id": "gone"}, id="no-such-branch"),
        pytest.param({"source_id": ["x"]}, id="source-id-no-text"),
        pytest.param({"source_id": "../x"}, id="no-source-id"),
        pytest.param({"branch": None}, id="branch-no-text"),
        pytest.param({"hinted_hash": 1}, id="commit-no-text"),
        pytest.param({"hinted_hash": "HEAD"}, id="no-full-hash"),
    ],
)
async def test_an_announcement_of_nothing_the_server_has_leaves_nothing_behind(
    tmp_path: Path,
    git_origin: GitOrigin,
    host: GitHost,
    monkeypatch: pytest.MonkeyPatch,
    changed: dict[str, object],
) -> None:
    """Neither a sync, nor a commit that the leader remembers, nor a word in its heartbeat."""
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    await server.service.sync_scopes()
    del host.asked[:]
    noted: list[bool] = []
    monkeypatch.setattr(health.leader_heartbeat, "note_attempt", lambda *, ok: noted.append(ok))

    await server.hears(
        {
            "scope_id": "s",
            "hinted_hash": "1" * 40,
            "force_fetch": False,
            "announced": True,
            "source_id": GitPolicyFetcher.source_id(server.store.scopes["s"].policy),
            "branch": "master",
        }
        | changed
    )

    assert host.asked == []
    assert not server.service.fetches
    assert not server.service._known_commits._last
    assert noted == []


@pytest.mark.asyncio
async def test_a_commit_that_went_back_and_came_again_is_announced_again(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Remembered for good, the first one would keep the other servers on the commit between."""
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    await server.refresh("s")
    before = server.clients.told("s")[0]
    pushed = git_origin.commit()
    await server.refresh("s")
    for head in (before, pushed):
        git_origin.repo.references["refs/heads/master"].set_target(head)
        await server.refresh("s")

    heads = [message["hinted_hash"] for message in server.clients.asked]
    assert heads == [before, pushed, before, pushed]


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["deleted", "moved"])
async def test_the_scope_an_announcement_names_need_not_be_on_the_branch_any_more(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost, gone: str
) -> None:
    first, second = await _two_servers(tmp_path, *_on(git_origin, "master", "s0", "s1"))
    pushed = git_origin.commit()
    await first.refresh("s0")
    if gone == "deleted":
        del second.store.scopes["s0"]
    else:
        await second.store.put(git_scope("s0", git_origin.url, "dev"))

    _hand_over()
    await second.hears(first.clients.asked[0])
    assert second.clients.notices == [("s1", pushed)]

    pushed = git_origin.commit()
    _hand_over()
    await first.refresh("s1")
    del second.store.scopes["s1"]
    del host.asked[:]
    _hand_over()
    await second.hears(first.clients.asked[1])
    assert host.asked == [], "fetched a branch that no stored scope is on"


@pytest.mark.asyncio
async def test_a_commit_the_clone_has_on_another_branch_only_is_fetched_and_told(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """A merge that fast-forwards, in a refresh with a commit hint and in an announcement.

    Looked for in the whole clone, the commit is found, and nothing is fetched or told.
    """
    first, second = await _two_servers(
        tmp_path, *_on(git_origin, "master", "s"), *_on(git_origin, "dev", "on-dev")
    )
    merged = str(git_origin.repo.references["refs/heads/dev"].target)
    git_origin.repo.references["refs/heads/master"].set_target(merged)
    del host.asked[:]

    await first.refresh("s", force_fetch=False, hinted_hash=merged)
    assert host.asked == [frozenset({"master"})]
    assert first.clients.told("s") == [merged]

    _hand_over()
    await second.hears(first.clients.asked[0])
    assert second.clients.told("s") == [merged]


@pytest.mark.asyncio
async def test_a_commit_the_git_host_does_not_give_yet_is_looked_for_every_30_seconds(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """A fetch that works and brings nothing: taken for done, the commit waits for the next one.

    One fetch for all commits that are looked for in the clone.
    """
    clock = LoopClock()
    server = Leader(
        tmp_path / "base", [*_on(git_origin, "master", "s"), *_on(git_origin, "dev", "on-dev")]
    )
    await server.service.sync_scopes()
    del server.clients.notices[:]
    pushed = {branch: git_origin.commit(branch) for branch in ("master", "dev")}
    host.is_behind = True
    with capture_records() as logs:
        await server.refresh("s", hinted_hash=pushed["master"])
        await server.refresh("on-dev", hinted_hash=pushed["dev"])
    assert len(starting_with(logs.deployed, "Commit ")) == 2
    assert server.clients.notices == []
    del host.asked[:]

    async with server.trying_again():
        await loop_turns()
        clock.advance(SEARCH_PACE / 2)
        await loop_turns()
        assert host.asked == []
        clock.advance(SEARCH_PACE / 2)
        await until(lambda: len(host.asked) == 1)
        host.is_behind = False
        await server.between_tries()
        clock.advance(SEARCH_PACE)
        await until(lambda: not server.service.fetches)
        await until(lambda: not server.service.owed)

    assert host.asked == [frozenset({"master", "dev"})] * 2
    assert server.clients.told("s") == [pushed["master"]]
    assert server.clients.told("on-dev") == [pushed["dev"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["another head", "no branch", "no scope"])
async def test_the_search_ends_when_the_commit_cannot_come_any_more(
    *,
    tmp_path: Path,
    git_origin: GitOrigin,
    host: GitHost,
    monkeypatch: pytest.MonkeyPatch,
    ends: str,
) -> None:
    """With one more fetch at most, not with one every 30 seconds for 10 minutes."""
    # Else the clone keeps a branch that the remote has no more.
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", True)
    clock = LoopClock()
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    await server.service.sync_scopes()
    told = server.clients.told("s")[0]
    lost = git_origin.commit()
    host.is_behind = True
    await server.refresh("s", hinted_hash=lost)
    assert len(server.service.fetches) == 1
    host.is_behind = False
    del host.asked[:]

    git_origin.repo.references["refs/heads/master"].set_target(told)
    if ends == "another head":
        git_origin.commit()
    elif ends == "no branch":
        git_origin.delete("master")
    else:
        del server.store.scopes["s"]
    async with server.trying_again():
        await loop_turns()
        clock.advance(SEARCH_PACE)
        await until(lambda: not server.service.fetches)

    assert len(host.asked) == (0 if ends == "no scope" else 1)


@pytest.mark.asyncio
async def test_the_search_is_given_up_after_10_minutes(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    clock = LoopClock()
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    await server.service.sync_scopes()
    host.is_behind = True
    await server.refresh("s", hinted_hash="1" * 40)

    with capture_records() as logs:
        async with server.trying_again():
            await loop_turns()
            clock.advance(SEARCH_TIME)
            await until(lambda: not server.service.fetches)

    [line] = starting_with(logs.deployed, "Not looking for commit ")
    assert "in 10 minutes" in line["message"]


@pytest.mark.asyncio
async def test_a_search_in_a_clone_that_cannot_be_fetched_is_no_news(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """Its failure was logged, and each refresh that names a commit begins a search again.

    Mutation: leaving the line that begins a search, or the one that gives it
    up, at INFO.
    """
    clock = LoopClock()
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    await server.service.sync_scopes()
    host.fails = GitCliTimeoutError("git fetch exceeded 60s")

    with capture_records() as logs:
        await server.refresh("s", hinted_hash="1" * 40)
        async with server.trying_again():
            await loop_turns()
            clock.advance(SEARCH_TIME)
            await until(lambda: starting_with(logs.emitted, "Not looking for commit "))

    assert len(starting_with(logs.emitted, "Commit ")) == 1
    assert starting_with(logs.deployed, "Commit ") == []
    assert starting_with(logs.deployed, "Not looking for commit ") == []


@pytest.mark.asyncio
async def test_a_hint_that_is_no_commit_hash_is_not_looked_for(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """It comes from whoever calls the refresh, and would cost a fetch every 30 seconds."""
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"))
    await server.service.sync_scopes()

    await server.refresh("s", hinted_hash="release")

    assert not server.service.fetches


@pytest.mark.asyncio
async def test_a_commit_that_could_not_be_announced_is_told_all_the_same(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None, **_more: counted.append((metric, tags)),
    )

    class Unannounced(Clients):
        @override
        async def publish(self, topics: list[str], data: object = None) -> None:
            if opal_server_config.POLICY_REPO_WEBHOOK_TOPIC in topics:
                msg = "the broker is gone"
                raise ConnectionError(msg)
            await super().publish(topics, data)

    clients = Unannounced()
    server = Leader(tmp_path / "base", _on(git_origin, "master", "s"), endpoint=clients)
    with capture_records() as logs:
        await server.refresh("s")

    assert len(clients.told("s")) == 1
    [line] = starting_with(logs.deployed, "Could not announce commit ")
    assert line["level"].name == "WARNING"
    assert "opal_server.scopes.commit_announcements" not in dict(counted)


@pytest.mark.asyncio
async def test_the_syncs_that_waited_for_one_fetch_share_its_announcements(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The fetch is for the branches of all of them; one that nobody waited for is not announced."""
    names = ("one", "two", "three")
    for name in names:
        git_origin.branch(name)
    server = Leader(tmp_path / "base", [git_scope(name, git_origin.url, name) for name in names])
    await server.service.sync_scopes()
    pushed = {name: git_origin.commit(name) for name in names}
    del host.asked[:]
    source_id = GitPolicyFetcher.source_id(server.store.scopes["one"].policy)
    lock = GitPolicyFetcher.repo_locks.setdefault(source_id, asyncio.Lock())

    async with lock:
        waiting = [asyncio.create_task(server.refresh(name)) for name in ("one", "two")]
        await until(lambda: len(lock._waiters or ()) == len(waiting))
    await asyncio.gather(*waiting)

    assert host.asked == [frozenset({"one", "two"})]
    announced: list[dict[str, Any]] = server.clients.asked
    assert {(m["scope_id"], m["branch"], m["hinted_hash"]) for m in announced} == {
        ("one", "one", pushed["one"]),
        ("two", "two", pushed["two"]),
    }
    assert len(announced) == 2
