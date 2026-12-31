"""A scope that moves onto a branch is served that branch as it is now.

The case: a scope on a branch of its own, then on one it shares with others, then on its own again.
A server that had not fetched the own branch since still had the commit of the first time, and
served it at once, so rules that were removed since counted again.

Now a PUT that moves a scope stores the time, before it stores the scope. A server that has not
fetched the branch since asks for a fetch and waits for it before it answers, whatever commit the
client holds and also with OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS at 0. When no fetch succeeds
in time it answers from its clone, as before, and logs that. A fetch that failed since the move
answers requests for as long as one waits, and one that failed before it answers none.

The routes and the leader run here on the real ScopeRepository and SourceChanges, over a stand-in
for the Redis client, and on real clones of a repository on local disk. The server under test is
one that has not heard of the last PUT: its leader runs only what a policy request asks for.
"""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import httpx
import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData, UserPassAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, SourceBackoff
from opal_server.scopes import api as scopes_api
from opal_server.scopes import source_changes
from opal_server.tests import scope_filter_changes_test as filter_changes
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.repoint_notify_all_test import SCOPE_ID, PubSub
from opal_server.tests.scope_filter_changes_test import _RECORD, _Bed
from opal_server.tests.scope_policy_clone_wait_test import idle_clock, until
from opal_server.tests.token_cutoff_fakes import ManualTime

# The settings and caches of a test, of another module: autouse here too.
_state = filter_changes._state

# A repository of the tests that fetch nothing.
_URL = "https://git.example.test/policy.git"
_WARNING = f"Scope {SCOPE_ID} was moved to another repository or branch"
# How long a request is held for a fetch, in seconds.
_HELD = scopes_api._MOVED_SCOPE_WAIT_SECONDS
# The same in the tests that fetch: long enough that only a fetch that never ends outlasts it.
_GUARD = 50.0


class _AskedPubSub(PubSub):
    """Hands each sync a policy request asks for to ``on_ask``, in a task of its own."""

    def __init__(self) -> None:
        super().__init__()
        self.on_ask: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.running: list[asyncio.Future[None]] = []

    @override
    async def publish(self, topics: str | list[str], data: object = None) -> None:
        await super().publish(topics, data)
        if self.on_ask is not None and isinstance(data, dict) and "fresh_within" in data:
            self.running.append(asyncio.ensure_future(self.on_ask(data)))


class _Server(_Bed):
    """A server whose leader answers a policy request's ask with a sync, unless told otherwise."""

    def __init__(self, base_dir: Path) -> None:
        self.asked = _AskedPubSub()
        super().__init__(base_dir, pubsub=self.asked)
        self.asked.on_ask = self.lead

    @override
    async def policy(self, base_hash: str | None = None) -> httpx.Response:
        try:
            return await super().policy(base_hash)
        finally:
            await asyncio.gather(*self.asked.running)

    def asks(self) -> list[dict[str, Any]]:
        """The syncs the policy requests asked for."""
        return [data for data in self.syncs() if "fresh_within" in data]

    def moves(self) -> dict[bytes, bytes]:
        """The stored times of moves."""
        return self.redis.hashes.get(source_changes._MOVES_KEY, {})

    def date_moves(self, when: float) -> int:
        """Make every stored move one of ``when``, and return that as it is stored."""
        moved_at = int(when)
        moves = self.moves()
        moves.update(dict.fromkeys(moves, str(moved_at).encode()))
        return moved_at


@dataclass(frozen=True)
class _Heads:
    """The commits of the case: what the server's clone has of each branch, and what is new."""

    #: The own branch as the server fetched it when the scope was first on it.
    old: str
    #: The shared branch, whose policy the scope's clients got last.
    shared: str
    #: The own branch as it is now.
    new: str
    #: The clone's fetch marks.
    marks: Path


def _scope(url: str, branch: str, *, revision: int | None = None, **source: Any) -> Scope:
    fields: dict[str, Any] = {"auth": NoAuthData(), **source}
    policy = GitPolicyScopeSource(source_type="git", url=url, branch=branch, **fields)
    return Scope(scope_id=SCOPE_ID, policy=policy, revision=revision)


def _clone(scope: Scope) -> Path:
    return GitPolicyFetcher.repo_clone_path(Path(opal_server_config.BASE_DIR), scope.policy)


async def _put(server: _Server, scope: Scope) -> None:
    response = await server.put(scope)
    assert response.status_code == 201, response.text


async def _left_its_own_branch(server: _Server, origin: GitOrigin) -> _Heads:
    """The scope is on the shared branch, an hour after it left its own, which has moved on."""
    origin.branch("own")
    origin.branch("shared")
    old = origin.commit("own", {"own.rego": "package old\n"})
    await _put(server, _scope(origin.url, "own"))
    await server.deliver()
    shared = origin.commit("shared", {"shared.rego": "package shared\n"})
    await _put(server, _scope(origin.url, "shared"))
    await server.deliver()
    new = origin.commit("own", {"own.rego": "package new\n"})

    clone = _clone(_scope(origin.url, "own"))
    repo = pygit2.Repository(str(clone))
    held = {
        name: str(repo.references[f"refs/remotes/origin/{name}"].target)
        for name in ("own", "shared")
    }
    repo.free()
    assert held == {"own": old, "shared": shared}
    return _Heads(old, shared, new, _fetched_an_hour_ago(clone))


def _fetched_an_hour_ago(clone: Path) -> Path:
    """Date the fetches of a clone an hour back, and return the directory of its marks."""
    marks = clone / ".git" / git_fetcher._FETCH_MARKS_DIR
    for mark in marks.iterdir():
        dated = mark.stat().st_mtime - 3600
        os.utime(mark, (dated, dated))
    return marks


async def _put_on_a_new_branch(server: _Server, origin: GitOrigin) -> str:
    """Move the scope to a branch pushed after this server's last fetch, and return its old head."""
    origin.branch("shared")
    shared = origin.commit("shared", {"shared.rego": "package shared\n"})
    await _put(server, _scope(origin.url, "shared"))
    await server.deliver()
    _fetched_an_hour_ago(_clone(_scope(origin.url, "shared")))
    origin.branch("new")
    await _put(server, _scope(origin.url, "new"))
    return shared


def _failed_at(heads: _Heads, when: float) -> None:
    """The last fetch that failed, of the own branch and of every branch, started ``when``."""
    names = [git_fetcher._fetch_failed_mark_name("own"), git_fetcher._FETCH_MARK_FAILED]
    git_fetcher._write_fetch_marks(heads.marks, names, when)


class _HeldFetches:
    """Holds each fetch of a clone, once it has started, until ``let_go`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = asyncio.Event()
        self.let_go = asyncio.Event()
        fetch = GitPolicyFetcher._fetch

        async def held(
            fetcher: GitPolicyFetcher,
            repo: pygit2.Repository,
            branches: frozenset[str] | None = None,
        ) -> None:
            self.started.set()
            await self.let_go.wait()
            await fetch(fetcher, repo, branches)

        monkeypatch.setattr(GitPolicyFetcher, "_fetch", held)


@pytest.fixture(autouse=True)
def _short_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scopes_api, "_FRESH_FETCH_POLL_SECONDS", 0.02)


@pytest.fixture(autouse=True)
def _no_fetch_is_too_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fetches are real, and a slow machine must not make a request give up on one."""
    monkeypatch.setattr(scopes_api, "_MOVED_SCOPE_WAIT_SECONDS", _GUARD)
    monkeypatch.setattr(scopes_api, "_AHEAD_WAIT_SECONDS", _GUARD)


@pytest.fixture
def _held_as_long_as_ever(_no_fetch_is_too_slow: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test of how long a request is held, on the idle clock and with no fetch."""
    monkeypatch.setattr(scopes_api, "_MOVED_SCOPE_WAIT_SECONDS", _HELD)


@pytest.fixture
def server(tmp_path: Path) -> _Server:
    return _Server(tmp_path / "base")


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> float:
    """The time by the clock the policy requests and the stored moves read, which stands still."""
    clock = ManualTime()
    clock.now = time.time()
    monkeypatch.setattr(scopes_api, "time", clock)
    monkeypatch.setattr(source_changes, "time", clock)
    return clock.now


# --- a server that has the branch as it was -----------------------------------------


@pytest.mark.parametrize("setting", [0.0, 0.05, _GUARD])
@pytest.mark.parametrize("holds", [None, "shared", "old"])
@pytest.mark.asyncio
async def test_a_scope_back_on_its_own_branch_is_served_the_branch_as_it_is_now(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    setting: float,
    holds: str | None,
) -> None:
    """By a server that did not hear of the PUT, and whatever policy the client holds.

    Without the time of the move every one of them gets the old commit, but for a client with no
    policy while the setting is long enough for a fetch.
    """
    heads = await _left_its_own_branch(server, git_origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)
    await _put(server, _scope(git_origin.url, "own"))

    response = await server.policy(None if holds is None else getattr(heads, holds))

    assert response.status_code == 200, response.text
    assert response.json()["hash"] == heads.new
    assert server.asks() == [
        {
            "scope_id": SCOPE_ID,
            "force_fetch": True,
            "honor_backoff": True,
            "fresh_within": _GUARD,
        }
    ]


@pytest.mark.asyncio
async def test_once_the_branch_is_fetched_the_clients_are_answered_at_once(
    server: _Server, git_origin: GitOrigin
) -> None:
    """The time of the move stays stored. Fails when it alone makes a request ask and wait.

    A client with no policy still asks for a fetch, as one of any other scope, and does not
    wait for it with the setting at 0.
    """
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    await server.deliver()

    for base in (heads.shared, heads.new):
        assert (await server.policy(base)).json()["hash"] == heads.new
    assert server.asks() == []

    server.asked.on_ask = None
    with idle_clock.driving():
        asked_at = idle_clock.now
        response = await server.policy()
        held = idle_clock.now - asked_at
    assert response.json()["hash"] == heads.new
    assert held == 0
    assert len(server.asks()) == 1


@pytest.mark.parametrize(("before_the_move", "asks"), [(59, 0), (60, 1)])
@pytest.mark.asyncio
async def test_a_fetch_from_the_minute_before_the_move_counts(
    server: _Server, git_origin: GitOrigin, before_the_move: int, asks: int
) -> None:
    """A branch that other scopes are on was most often fetched just now: no client waits for it."""
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    moved_at = max(int(value) for value in server.moves().values())
    git_fetcher._write_fetch_marks(
        heads.marks, [git_fetcher._fetch_mark_name("own")], moved_at - before_the_move
    )

    assert (await server.policy(heads.shared)).status_code == 200

    assert len(server.asks()) == asks


@pytest.mark.asyncio
async def test_a_move_dated_by_a_clock_that_is_ahead_is_fetched_for_once(
    server: _Server, git_origin: GitOrigin, now: float
) -> None:
    """The server that took the PUT is minutes ahead of this one.

    Fails when no fetch counts until this server's clock reaches the time of the move: each request
    then waits for a fetch of its own.
    """
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    server.date_moves(now + 300)

    hashes = [(await server.policy(heads.shared)).json()["hash"] for _ in range(3)]

    assert hashes == [heads.new] * 3
    assert len(server.asks()) == 1


@pytest.mark.asyncio
async def test_a_branch_the_remote_lacks_is_refused_for_good_whatever_clock_dated_the_move(
    server: _Server, git_origin: GitOrigin, now: float
) -> None:
    """Fails when no fetch counts as one since the move: the client is told to try again."""
    git_origin.branch("shared")
    shared = git_origin.commit("shared", {"shared.rego": "package shared\n"})
    await _put(server, _scope(git_origin.url, "shared"))
    await server.deliver()
    await _put(server, _scope(git_origin.url, "never-pushed"))
    server.date_moves(now + 300)

    response = await server.policy(shared)

    assert response.status_code == 409, response.text


@pytest.mark.parametrize("succeeds", [True, False])
@pytest.mark.asyncio
async def test_the_fetch_that_the_put_asked_for_ends_the_wait(
    server: _Server, git_origin: GitOrigin, now: float, *, succeeds: bool
) -> None:
    """It started before the request asked for one of its own.

    Fails when only a fetch from after that ask counts, as for a client with no policy: the wait
    runs out.
    """
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    started = server.date_moves(now - 5) + 1

    async def the_fetch_ends(_data: dict[str, Any]) -> None:
        if succeeds:
            marks = [git_fetcher._fetch_mark_name("own")]
            git_fetcher._write_fetch_marks(heads.marks, marks, started)
        else:
            _failed_at(heads, started)

    server.asked.on_ask = the_fetch_ends
    with capture_records() as logs, idle_clock.driving():
        asked_at = idle_clock.now
        response = await server.policy(heads.shared)
        held = idle_clock.now - asked_at

    assert response.status_code == 200, response.text
    assert held < scopes_api._MOVED_SCOPE_WAIT_SECONDS
    warned = [record["message"] for record in starting_with(logs.emitted, _WARNING)]
    assert ["(failed)" in line for line in warned] == ([] if succeeds else [True])


@pytest.mark.parametrize(
    ("setting", "takes_it"), [(0.0, True), (0.05, True), (_GUARD, False)], ids=["0", "0.05", "long"]
)
@pytest.mark.asyncio
async def test_a_client_with_no_policy_takes_the_fetch_the_put_asked_for_unless_the_setting_is_long(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    setting: float,
    *,
    takes_it: bool,
) -> None:
    """That fetch runs when the client asks. The client's own runs only if it is still held after.

    Fails at 0.05 when a short setting makes the client wait for its own fetch, longer than at 0;
    and at a long one when it no longer waits for it, as a client of a scope that did not move does.
    """
    heads = await _left_its_own_branch(server, git_origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)
    await _put(server, _scope(git_origin.url, "own"))
    server.asked.on_ask = None
    looks: list[float] = []
    look = scopes_api.fetch_mark_after

    def noted(repo_path: Path, branch: str, since: float) -> bool | None:
        looks.append(since)
        return look(repo_path, branch, since)

    monkeypatch.setattr(scopes_api, "fetch_mark_after", noted)
    fetches = _HeldFetches(monkeypatch)
    puts_sync = asyncio.ensure_future(server.deliver())
    await until(fetches.started.is_set)
    client = asyncio.ensure_future(server.policy())
    await until(server.asks)

    fetches.let_go.set()
    await puts_sync
    newer = git_origin.commit("own", {"own.rego": "package newer\n"})
    # The look after the one that may be under way sees that fetch. A client that takes it looks
    # no more, and one that does not has looked again.
    looked = len(looks)
    await until(lambda: client.done() or len(looks) > looked + 1)
    if not client.done():
        await server.lead(server.asks()[0])

    response = await client
    assert response.status_code == 200, response.text
    assert response.json()["hash"] == (heads.new if takes_it else newer)


@pytest.mark.asyncio
async def test_a_client_that_rides_the_ask_of_another_takes_the_fetch_the_put_asked_for(
    server: _Server, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other holds a newer commit than this server, and waits for the fetch it asked for.

    Fails when a request that rides an ask waits as the one that made it does.
    """
    heads = await _left_its_own_branch(server, git_origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.05)
    await _put(server, _scope(git_origin.url, "own"))
    server.asked.on_ask = None
    fetches = _HeldFetches(monkeypatch)
    puts_sync = asyncio.ensure_future(server.deliver())
    await until(fetches.started.is_set)
    ahead = asyncio.ensure_future(server.policy(heads.new))
    await until(server.asks)

    with capture_records() as logs:
        client = asyncio.ensure_future(server.policy())
        await until(lambda: scopes_api._clone_wait_inflight == 2)
        fetches.let_go.set()
        await puts_sync
        response = await client

    assert response.json()["hash"] == heads.new
    about = f"Scope {SCOPE_ID}: a client of a scope that was just moved waited"
    [waited] = starting_with(logs.emitted, about)
    assert "(fetched)" in waited["message"]
    [ask] = server.asks()
    await server.lead(ask)
    assert (await ahead).json()["hash"] == heads.new


# --- no fetch succeeds -------------------------------------------------------------


@pytest.mark.usefixtures("now")
@pytest.mark.asyncio
async def test_when_the_fetch_fails_the_old_commit_is_served_and_a_warning_names_the_scope(
    server: _Server, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """As before, and never a 503. The next request finds the failure: it asks and warns no more."""
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    git_origin.path.rename(tmp_path / "gone.git")

    with capture_records() as logs:
        responses = [await server.policy(heads.shared) for _ in range(3)]

    assert [(r.status_code, r.json()["hash"]) for r in responses] == [(200, heads.old)] * 3
    assert len(server.asks()) == 1
    [warned] = starting_with(logs.emitted, _WARNING)
    assert warned["level"].name == "WARNING"
    assert "(failed)" in warned["message"]


@pytest.mark.parametrize("before_the_move", [3, 30])
@pytest.mark.parametrize("setting", [0.0, _GUARD])
@pytest.mark.asyncio
async def test_a_fetch_that_failed_before_the_move_answers_no_request_after_it(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    now: float,
    *,
    setting: float,
    before_the_move: int,
) -> None:
    """Git is up again: the client gets the branch as it is now.

    Fails when a failure counts from the minute before the move on, as a fetch that succeeded does,
    or for the seconds before the request alone: the old commit is served, and nobody asks. With
    the long setting that is a client with no policy, which waits for a scope that did not move as
    well.
    """
    heads = await _left_its_own_branch(server, git_origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)
    await _put(server, _scope(git_origin.url, "own"))
    _failed_at(heads, server.date_moves(now - 2) - before_the_move)

    response = await server.policy()

    assert response.json()["hash"] == heads.new
    assert len(server.asks()) == 1


@pytest.mark.asyncio
async def test_a_request_takes_no_ask_from_before_the_move(
    server: _Server, git_origin: GitOrigin, now: float
) -> None:
    """Git did not answer while the scope was on the branch. It left it, and is back at once.

    Fails when the request rides the ask of that time: its fetch failed before the move, which ends
    no wait, and no other one comes.
    """
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    server.date_moves(now - 8)

    async def the_fetch_fails(_data: dict[str, Any]) -> None:
        _failed_at(heads, now)

    server.asked.on_ask = the_fetch_fails
    assert (await server.policy(heads.shared)).json()["hash"] == heads.old
    # That was five seconds ago, and the scope came back two seconds later.
    claims = scopes_api._fresh_fetch_claims
    claims.update({key: claim - 5 for key, claim in claims.items()})
    _failed_at(heads, now - 5)
    server.date_moves(now - 3)
    server.asked.on_ask = server.lead

    response = await server.policy(heads.shared)

    assert response.json()["hash"] == heads.new
    assert len(server.asks()) == 2


@pytest.mark.asyncio
async def test_a_fetch_that_failed_just_now_answers_at_once(
    server: _Server, git_origin: GitOrigin, now: float
) -> None:
    """It started since the move. Fails when each request asks git again while it is down."""
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    server.date_moves(now - 5)
    _failed_at(heads, now - 2)

    with capture_records() as logs:
        response = await server.policy(heads.shared)

    assert response.json()["hash"] == heads.old
    assert server.asks() == []
    [warned] = starting_with(logs.emitted, _WARNING)
    assert "(failed)" in warned["message"]


@pytest.mark.asyncio
async def test_after_a_failed_fetch_a_request_asks_again_once_one_would_have_waited(
    server: _Server, git_origin: GitOrigin, now: float
) -> None:
    """Git is up again: the client gets the branch as it is now.

    Fails when a failure since the move counts for good: until some other sync fetches the branch,
    every client gets the old commit, and nobody asks.
    """
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    server.date_moves(now - 60)
    _failed_at(heads, now - scopes_api._MOVED_SCOPE_WAIT_SECONDS - 1)

    response = await server.policy(heads.shared)

    assert response.json()["hash"] == heads.new
    assert len(server.asks()) == 1


@pytest.mark.asyncio
async def test_while_the_source_is_in_its_backoff_the_wait_ends_at_once(
    server: _Server, git_origin: GitOrigin, now: float
) -> None:
    """The last failure is too old to count. The sync the request asks for gives up, which counts.

    Fails when only a fetch that ran and failed ends the wait: it then runs out.
    """
    heads = await _left_its_own_branch(server, git_origin)
    scope = _scope(git_origin.url, "own")
    await _put(server, scope)
    server.date_moves(now - 60)
    _failed_at(heads, now - scopes_api._MOVED_SCOPE_WAIT_SECONDS - 1)
    GitPolicyFetcher.source_backoff[GitPolicyFetcher.source_id(scope.policy)] = SourceBackoff(
        consecutive_failures=2, next_attempt_at=time.monotonic() + 3600, last_error="gone"
    )

    with capture_records() as logs:
        response = await server.policy(heads.shared)

    assert response.json()["hash"] == heads.old
    assert len(server.asks()) == 1
    [warned] = starting_with(logs.emitted, _WARNING)
    assert "(failed)" in warned["message"]


@pytest.mark.usefixtures("_held_as_long_as_ever")
@pytest.mark.parametrize(("setting", "held"), [(0.0, 10.0), (3.0, 10.0), (20.0, 20.0)])
@pytest.mark.asyncio
async def test_a_fetch_that_does_not_end_is_waited_for_ten_seconds_or_as_long_as_the_setting_says(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    setting: float,
    held: float,
) -> None:
    """Then the clone is served, and the wait is logged as one for a scope that was moved."""
    heads = await _left_its_own_branch(server, git_origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)
    await _put(server, _scope(git_origin.url, "own"))
    server.asked.on_ask = None

    with capture_records() as logs, idle_clock.driving():
        started = idle_clock.now
        response = await server.policy(heads.shared)
        waited = idle_clock.now - started

    assert waited == pytest.approx(held)
    assert response.status_code == 200, response.text
    assert response.json()["hash"] == heads.old
    assert [data["fresh_within"] for data in server.asks()] == [held]
    assert len(starting_with(logs.emitted, _WARNING)) == 1
    about = f"Scope {SCOPE_ID}: a client of a scope that was just moved waited {held:.1f}s"
    assert len(starting_with(logs.emitted, about)) == 1


@pytest.mark.parametrize("setting", [0.0, 3.0])
@pytest.mark.parametrize("has_policy", [False, True])
@pytest.mark.asyncio
async def test_a_scope_put_on_a_branch_the_clone_lacks_is_held_for_its_fetch(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    setting: float,
    *,
    has_policy: bool,
) -> None:
    """By a server that did not hear of the PUT, and whatever the setting.

    Without the change the first answer of a new environment is a 409, or a 503 once a short
    setting has run out.
    """
    held = await _put_on_a_new_branch(server, git_origin)
    new = git_origin.commit("new", {"own.rego": "package new\n"})
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)

    response = await server.policy(held if has_policy else None)

    assert response.status_code == 200, response.text
    assert response.json()["hash"] == new
    assert [data["fresh_within"] for data in server.asks()] == [_GUARD]


@pytest.mark.usefixtures("_held_as_long_as_ever")
@pytest.mark.parametrize(("setting", "held"), [(0.0, 10.0), (3.0, 10.0), (20.0, 20.0)])
@pytest.mark.asyncio
async def test_a_scope_whose_new_branch_does_not_come_in_time_is_refused_for_now(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    setting: float,
    held: float,
) -> None:
    """A 503 that names no other branch's policy; no warning, for nothing older was served."""
    await _put_on_a_new_branch(server, git_origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)
    server.asked.on_ask = None

    with capture_records() as logs, idle_clock.driving():
        started = idle_clock.now
        response = await server.policy()
        waited = idle_clock.now - started

    assert waited == pytest.approx(held)
    assert (response.status_code, response.headers.get("retry-after")) == (503, "5")
    assert starting_with(logs.emitted, _WARNING) == []


@pytest.mark.asyncio
async def test_a_request_that_may_not_wait_is_served_from_the_clone(
    server: _Server, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No slot is free for it. Fails when that is a 503: the client would be left with nothing.

    It asks for the fetch all the same, whose notice then brings the client the new commit.
    """
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    server.asked.on_ask = None
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 1)

    with capture_records() as logs:
        response = await server.policy(heads.shared)

    assert response.status_code == 200, response.text
    assert response.json()["hash"] == heads.old
    assert len(server.asks()) == 1
    [warned] = starting_with(logs.emitted, _WARNING)
    assert "(shed)" in warned["message"]


@pytest.mark.asyncio
async def test_while_redis_does_not_answer_a_moved_scope_is_served_as_before(
    server: _Server, git_origin: GitOrigin
) -> None:
    """One WARNING for the outage. Fails when a failed read makes the request wait, or fail."""
    heads = await _left_its_own_branch(server, git_origin)
    await _put(server, _scope(git_origin.url, "own"))
    server.redis.hash_error = ConnectionError("Redis is away")

    with capture_records() as logs:
        responses = [await server.policy(heads.shared) for _ in range(2)]

    assert [(r.status_code, r.json()["hash"]) for r in responses] == [(200, heads.old)] * 2
    assert server.asks() == []
    about = "Could not read from Redis when the sources of scopes last changed"
    assert len(starting_with(logs.emitted, about)) == 1


# --- what a PUT stores -------------------------------------------------------------


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"branch": "dev"}, id="branch"),
        pytest.param({"url": "https://git.example.test/other.git"}, id="repository"),
        pytest.param({"auth": UserPassAuthData(username="u", password="p")}, id="credentials"),
    ],
)
@pytest.mark.asyncio
async def test_the_time_of_a_move_is_stored_before_the_scope(
    server: _Server, changed: dict[str, Any]
) -> None:
    """A request that finds the new record between the two writes finds the time too."""
    await _put(server, _scope(_URL, "master"))
    server.redis.written.clear()
    before = int(time.time())

    source: dict[str, Any] = {"url": _URL, "branch": "master", **changed}
    await _put(server, _scope(**source))

    assert server.redis.written == [source_changes._MOVES_KEY, _RECORD]
    assert before <= int(list(server.moves().values())[-1]) <= time.time()


@pytest.mark.parametrize("stored", [None, b"no scope"], ids=["none", "unreadable"])
@pytest.mark.asyncio
async def test_a_scope_with_no_record_to_compare_with_counts_as_moved(
    server: _Server, stored: bytes | None
) -> None:
    """A server may have the branch from an earlier scope, or from before this one was deleted."""
    if stored is not None:
        server.redis.values[_RECORD] = stored

    await _put(server, _scope(_URL, "master"))

    assert len(server.moves()) == 1


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({}, id="nothing"),
        pytest.param({"directories": ["b"]}, id="filters"),
        pytest.param({"poll_updates": True}, id="poll_updates"),
    ],
)
@pytest.mark.asyncio
async def test_a_put_that_leaves_the_scope_where_it_is_stores_no_time(
    server: _Server, changed: dict[str, Any]
) -> None:
    """With one, its clients would wait for a fetch that nothing calls for."""
    await _put(server, _scope(_URL, "master"))
    server.redis.hashes.clear()

    await _put(server, _scope(_URL, "master", **changed))

    assert server.moves() == {}


@pytest.mark.asyncio
async def test_a_put_that_lost_against_a_newer_one_takes_nothing_from_it(
    server: _Server, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older PUT stores the time of its move last, and then no scope.

    Fails with one time per scope: the older PUT's then replaces the newer one's, and the clients
    get the old commit of the branch the scope is on.
    """
    heads = await _left_its_own_branch(server, git_origin)
    real = server.redis.hset

    async def overtaken(key: str, field: str, value: str) -> int:
        monkeypatch.setattr(server.redis, "hset", real)
        await _put(server, _scope(git_origin.url, "own", revision=11))
        return await real(key, field, value)

    monkeypatch.setattr(server.redis, "hset", overtaken)
    older = await server.put(_scope(git_origin.url, "dev", revision=10))
    assert older.json() == {"ignored": True, "revision": 11}

    response = await server.policy(heads.shared)

    assert response.json()["hash"] == heads.new
    assert len(server.asks()) == 1
