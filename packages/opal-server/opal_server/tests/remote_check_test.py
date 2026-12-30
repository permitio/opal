"""The remote check: what a repository's list of its branches says about our clone.

The task runs on a loop whose clock only the test moves (_StoppedClock), against
repositories that are plain dicts (_Server), so every check is made exactly when
it is due. The last tests use real git and a scope's clone.
"""

import asyncio
import contextlib
import datetime as dt
import errno
import math
import shutil
from collections.abc import AsyncGenerator, Collection, Generator, Mapping
from pathlib import Path
from typing import Any

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    CLONE_ID_MARKER,
    GitCliBusyError,
    GitCliError,
    GitCliHostKeyError,
    GitCliLocalError,
    GitCliLookupError,
    GitCliRefusedSourceError,
    GitCliTimeoutError,
    LowDiskSpaceError,
    UnusableBranchListError,
)
from opal_server.git_fetcher import (
    GitHostShareExceededError,
    GitPolicyFetcher,
    SourceLookupTimeoutError,
    branch_list_key,
)
from opal_server.scopes import remote_check
from opal_server.scopes.remote_check import (
    CheckedClone,
    Comparison,
    RemoteCheckTask,
    RemoteList,
    compare,
    remote_check_interval,
)
from opal_server.scopes.source_url import ScopeSourceRefusedError
from opal_server.source_trouble import TroubleKind
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import RecordedUpdates, fresh_fetcher_state, git_source

_OLD, _NEW, _NEWER = "a" * 40, "b" * 40, "c" * 40
# How long a list takes to fail on a host that hangs.
_HANGS_FOR = 60.0


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 10)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [])


def _every(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", seconds)


class _StoppedClock(LoopClock):
    """The loop's clock, which only the test moves. It starts at a whole second."""

    def __init__(self) -> None:
        super().__init__()
        self._real = lambda: 1000.0


class _Repo:
    """A repository, the clone a server has of it, and the scopes stored on it (a CheckedClone).

    Args:
        name: The clone's source id.
        host: The repository's host, as its URL writes it.
        branches: Its branches, all at one commit, which the clone has too and
            stored scopes name.
    """

    def __init__(
        self, name: str, host: str = "a.example", branches: Collection[str] = ("main",)
    ) -> None:
        self.name = name
        self.url = f"https://{host}/{name}.git"
        self.remote = dict.fromkeys(branches, _OLD)
        self.clone = dict.fromkeys(branches, _OLD)
        # The branches that scopes name as far as the server knows, and by their records.
        self.named = set(branches)
        self.stored = set(branches)
        # What a list of it does: it fails, hangs until its timeout, or waits for ``held``.
        self.error: Exception | None = None
        self.hangs = False
        self.held: asyncio.Event | None = None
        # Where a list that fails leaves its lane's key: its git is not gone.
        self.git_left: set[str] | None = None
        # When its list was asked for.
        self.asked_at: list[float] = []
        # The branches reported as missing, one entry for each report.
        self.reported_missing: list[str] = []
        self.server: _Server | None = None

    @property
    def source(self) -> GitPolicyScopeSource:
        return git_source(self.url)

    async def commits_of(self, branches: Collection[str]) -> Mapping[str, str]:
        return {branch: self.clone[branch] for branch in branches if branch in self.clone}

    async def list_remote_branches(self, lane: int) -> Mapping[str, str]:
        assert self.server is not None
        self.asked_at.append(asyncio.get_running_loop().time())
        with self.server.listing(self.name, lane):
            if self.hangs:
                await asyncio.sleep(_HANGS_FOR)
                msg = "git ran past its timeout"
                raise GitCliTimeoutError(msg)
            if self.held is not None:
                await self.held.wait()
            if self.error is not None:
                if self.git_left is not None:
                    self.git_left.add(branch_list_key(lane))
                raise self.error
            return dict(self.remote)

    def note_remote_answers(self) -> None:
        msg = "the server decides that, in note_answer"
        raise AssertionError(msg)

    def report_missing(self, branch: str) -> None:
        self.reported_missing.append(branch)


class _Server:
    """What a server knows of its scopes, without a store or git (a StoredClones)."""

    def __init__(self, *repos: _Repo) -> None:
        self.repos: dict[str, _Repo] = {}
        for repo in repos:
            self.add(repo)
        # The lists asked for, in order, their lanes, those under way, and the most at once.
        self.asked: list[str] = []
        self.lanes: list[int] = []
        self.under_way: list[str] = []
        self.most_at_once = 0
        self.fetched: list[tuple[str, frozenset[str]]] = []
        # The clones whose remote was said to answer again.
        self.back: list[str] = []
        # The records read: of which clones, and to see which branches scopes still name.
        self.opened: list[str] = []
        self.looked_up: list[frozenset[str]] = []
        # The clones whose scopes' records cannot be read.
        self.unreadable: set[str] = set()

    def add(self, repo: _Repo) -> None:
        self.repos[repo.name] = repo
        repo.server = self

    @contextlib.contextmanager
    def listing(self, name: str, lane: int) -> Generator[None]:
        self.asked.append(name)
        self.lanes.append(lane)
        self.under_way.append(name)
        self.most_at_once = max(self.most_at_once, len(self.under_way))
        try:
            yield
        finally:
            self.under_way.remove(name)

    def source_ids(self) -> Collection[str]:
        return self.repos.keys()

    def branches_of(self, source_id: str) -> Collection[str]:
        return self.repos[source_id].named

    async def open_clone(self, source_id: str) -> _Repo | None:
        self.opened.append(source_id)
        if source_id in self.unreadable:
            msg = "the store did not answer"
            raise ConnectionError(msg)
        return self.repos.get(source_id)

    async def still_named(self, source_id: str, branches: Collection[str]) -> Collection[str]:
        self.looked_up.append(frozenset(branches))
        return self.repos[source_id].stored.intersection(branches)

    def note_answer(
        self, source_id: str, clone: CheckedClone, behind: Collection[str], *, again: bool
    ) -> None:
        assert clone is self.repos[source_id]
        if behind:
            self.fetched.append((source_id, frozenset(behind)))
        if again:
            self.back.append(source_id)


class _Kit:
    """A check that runs, its server and clock, and the lists its reader was told of."""

    def __init__(self, server: _Server) -> None:
        self.server = server
        self.clock = _StoppedClock()
        self.lists: list[RemoteList] = []
        self.check = RemoteCheckTask(server, [self.on_list])

    async def on_list(self, seen: RemoteList) -> None:
        self.lists.append(seen)

    async def advance(self, seconds: float) -> None:
        """Move the clock on, and let every check that is due then come to its end."""
        self.clock.advance(seconds)
        await self.settled()

    async def settled(self) -> None:
        asked = -1
        while asked != len(self.server.asked):
            asked = len(self.server.asked)
            await loop_turns()

    async def hurry(self, name: str, *, noted_elsewhere: bool = False) -> None:
        self.check.hurry(name, noted_elsewhere=noted_elsewhere)
        await self.settled()

    async def asked_again_after(self, repo: _Repo, seconds: float) -> None:
        """Move the clock on to the next check of ``repo``, which is due in ``seconds``."""
        asked = len(repo.asked_at)
        await self.advance(seconds - 1)
        assert len(repo.asked_at) == asked, f"asked before the {seconds}s were over"
        await self.advance(1)
        assert len(repo.asked_at) == asked + 1, f"not asked after {seconds}s"

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncGenerator[_Kit]:
        task = asyncio.create_task(self.check.run())
        try:
            await self.settled()
            yield self
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _warnings(captured: CapturedRecords) -> list[str]:
    return [r["message"] for r in captured.deployed if r["level"].name == "WARNING"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, 0.0),
        (-5.0, 0.0),
        (math.nan, 0.0),
        (math.inf, 0.0),
        (30.0, 30.0),
        ("soon", 0.0),
        (None, 0.0),
    ],
)
def test_the_interval_reads_off_unless_positive_and_finite(
    monkeypatch: pytest.MonkeyPatch, value: object, expected: float
) -> None:
    """A value no check can be timed with is off, one assigned at runtime too."""
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", value)
    assert remote_check_interval() == expected


def test_the_check_is_off_by_default() -> None:
    """With the check on, a server takes commits nobody asked it to: never a default."""
    assert opal_server_config.entries["SCOPES_REMOTE_CHECK_INTERVAL"].default == 0.0


@pytest.mark.parametrize(
    ("listed", "before", "after", "expected"),
    [
        pytest.param(_OLD, _OLD, _OLD, "present", id="same commit"),
        pytest.param(_NEW, _OLD, _OLD, "behind", id="the remote moved"),
        pytest.param(_NEW, None, None, "behind", id="never fetched"),
        pytest.param(None, _OLD, _OLD, "lost", id="gone from the remote"),
        pytest.param(None, None, None, "missing", id="nowhere"),
        pytest.param(_NEW, _OLD, _NEW, "present", id="fetched meanwhile"),
        pytest.param(_NEW, _OLD, _NEWER, None, id="fetched past the list meanwhile"),
        pytest.param(None, _OLD, _NEW, None, id="pushed again after the list"),
        pytest.param(None, None, _NEW, None, id="created after the list"),
        pytest.param(None, _OLD, None, None, id="pruned meanwhile"),
    ],
)
def test_what_a_list_means_for_a_branch(
    listed: str | None, before: str | None, after: str | None, expected: str | None
) -> None:
    """A branch that moved in the clone while the list was read is never lost or missing."""

    def _at(commit: str | None) -> dict[str, str]:
        return {} if commit is None else {"env": commit}

    found = compare(["env"], {"other": _NEW, **_at(listed)}, _at(before), _at(after))

    assert found == Comparison(
        lost=_at(after) if expected == "lost" else {},
        present=_at(after) if expected == "present" else {},
        missing=frozenset(["env"] if expected == "missing" else []),
        behind=_at(listed) if expected == "behind" else {},
    )


# --- when a source is checked ----------------------------------------------------


@pytest.mark.asyncio
async def test_with_the_interval_at_0_nothing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The task ends at once: it reads no record and asks no remote, whoever hurries it."""
    _every(monkeypatch, 0)
    server = _Server(_Repo("r0"))
    kit = _Kit(server)
    kit.check.hurry("r0")

    await kit.check.run()

    assert await kit.check.check_now("r0") is None
    assert (server.opened, server.asked) == ([], [])


@pytest.mark.asyncio
async def test_the_checks_are_spread_over_the_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each source once an interval, and never all of them together."""
    _every(monkeypatch, 400)
    names = ["r0", "r1", "r2", "r3"]
    server = _Server(*(_Repo(name, f"{name}.example") for name in names))
    async with _Kit(server).running() as kit:
        await kit.advance(99)
        assert server.asked == []
        for turn in range(1, 9):
            await kit.advance(1)
            assert len(server.asked) == turn
            await kit.advance(99)
            assert len(server.asked) == turn

    assert server.asked == names * 2
    assert [seen.source_id for seen in kit.lists] == names * 2


@pytest.mark.asyncio
async def test_the_source_that_waited_longest_goes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before a required one that waited less, too."""
    _every(monkeypatch, 300)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 2)
    slow, required = _Repo("r0", "r0.example"), _Repo("r2", "r2.example")
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [required.url])
    server = _Server(slow, _Repo("r1", "r1.example"), required)
    async with _Kit(server).running() as kit:
        for _ in range(3):
            await kit.advance(100)
        slow.held = asyncio.Event()
        await kit.advance(100)
        assert server.asked == ["r0", "r1", "r2", "r0"]
        await kit.advance(300)  # all three are due, and the one lane is taken
        assert server.under_way == ["r0"]

        slow.held.set()
        await kit.settled()

    assert server.asked[4:] == ["r1", "r2", "r0"]


@pytest.mark.parametrize(("workers", "lanes"), [(20, 4), (8, 4), (7, 3), (2, 1), (1, 1)])
@pytest.mark.asyncio
async def test_the_lists_leave_half_of_the_git_workers_free(
    monkeypatch: pytest.MonkeyPatch, workers: int, lanes: int
) -> None:
    """At most four at once, and at most half of SCOPES_GIT_MAX_WORKERS, but one at least."""
    _every(monkeypatch, 300)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", workers)
    repos = [_Repo(f"r{i}", f"r{i}.example") for i in range(8)]
    release = asyncio.Event()
    for repo in repos:
        repo.held = release
    server = _Server(*repos)
    async with _Kit(server).running() as kit:
        await kit.advance(300)
        assert server.lanes == list(range(1, lanes + 1))

        release.set()
        await kit.settled()

    assert sorted(server.asked) == [repo.name for repo in repos]
    assert server.most_at_once == lanes


@pytest.mark.asyncio
async def test_a_host_gets_one_list_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """However its URLs write it; the check of another host does not wait for it."""
    _every(monkeypatch, 300)
    repos = [_Repo("r0"), _Repo("r1", "A.Example:443"), _Repo("r2"), _Repo("r3", "b.example")]
    release = asyncio.Event()
    for repo in repos[:3]:
        repo.held = release
    server = _Server(*repos)
    async with _Kit(server).running() as kit:
        await kit.advance(300)
        assert sorted(server.under_way) == ["r0"]
        assert sorted(server.asked) == ["r0", "r3"]

        release.set()
        await kit.settled()

    assert sorted(server.asked) == ["r0", "r1", "r2", "r3"]


@pytest.mark.asyncio
async def test_a_host_waits_for_a_git_that_outlived_its_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A git that is not gone yet still asks its host, and nobody else gets its lane."""
    _every(monkeypatch, 300)
    alive: set[str] = set()
    monkeypatch.setattr(remote_check, "git_op_in_flight", alive.__contains__)
    stuck = _Repo("r0")
    stuck.error, stuck.git_left = GitCliTimeoutError("git ran past its timeout"), alive
    server = _Server(stuck, _Repo("r1"), _Repo("r2", "b.example"))
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        await kit.advance(300)
        assert list(zip(server.asked, server.lanes, strict=True)) == [("r0", 1), ("r2", 2)]

        alive.clear()
        await kit.advance(30)

    assert server.asked[2:] == ["r1", "r0"]


@pytest.mark.asyncio
async def test_hosts_that_hang_do_not_hold_up_another_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eight hosts whose every list hangs could fill all four lanes: one is left for the rest."""
    _every(monkeypatch, 450)
    hanging = [_Repo(f"r{i}", f"r{i}.example") for i in range(8)]
    for repo in hanging:
        repo.hangs = True
    healthy = _Repo("up", "up.example")
    server = _Server(*hanging, healthy)
    async with _Kit(server).running() as kit:
        for _ in range(5 * 45):
            await kit.advance(10)

    assert healthy.asked_at[1:] == [1000 + 450 * turn for turn in range(2, 6)]
    assert all(len(repo.asked_at) > 5 for repo in hanging)


@pytest.mark.asyncio
async def test_a_hurried_source_is_checked_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Again after a check under way, whose list may be older than what the caller saw."""
    _every(monkeypatch, 3600)
    repo, server = _Repo("r0"), _Server()
    server.add(repo)
    repo.held = asyncio.Event()
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        assert server.asked == ["r0"]
        await kit.hurry("r0")
        assert server.asked == ["r0"]
        repo.held.set()
        await kit.settled()
        assert server.asked == ["r0", "r0"]

        # Of a clone that came since the check last looked.
        server.add(_Repo("r1"))
        await kit.hurry("r1")

    assert server.asked == ["r0", "r0", "r1"]


@pytest.mark.asyncio
async def test_a_source_that_is_hurried_all_the_time_leaves_the_others_their_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One that lacks a branch, say, and is fetched all the time."""
    _every(monkeypatch, 300)
    repos = [_Repo(f"r{i}") for i in range(4)]
    server = _Server(*repos)
    kit = _Kit(server)

    async def _hurry_again(_seen: RemoteList) -> None:
        if len(server.asked) < 20:
            kit.check.hurry("r0")

    kit.check = RemoteCheckTask(server, [_hurry_again])
    async with kit.running():
        await kit.advance(300)

    assert server.asked[:4] == ["r0", "r1", "r2", "r3"]
    assert len(repos[0].asked_at) == 17


@pytest.mark.asyncio
async def test_a_clone_no_scope_uses_any_more_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every(monkeypatch, 200)
    server = _Server(_Repo("r0"), _Repo("r1"))
    async with _Kit(server).running() as kit:
        await kit.advance(200)
        assert server.asked == ["r0", "r1"]

        gone = server.repos.pop("r1")
        await kit.advance(30)
        await kit.advance(400)
        assert set(server.asked[2:]) == {"r0"}

        server.add(gone)
        await kit.advance(30)
        assert "r1" not in server.asked[2:]
        await kit.advance(200)

    assert "r1" in server.asked[2:]


@pytest.mark.asyncio
async def test_check_now_returns_what_the_list_says(monkeypatch: pytest.MonkeyPatch) -> None:
    _every(monkeypatch, 3600)
    server = _Server(_Repo("r0"))
    async with _Kit(server).running() as kit:
        seen = await kit.check.check_now("r0")

    assert seen == RemoteList("r0", lost={}, present={"main": _OLD}, missing=frozenset())
    assert kit.lists == [seen]


@pytest.mark.asyncio
async def test_check_now_returns_none_when_no_list_will_come(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody is left waiting for a host that is down, or for a check that was stopped."""
    _every(monkeypatch, 3600)
    down, slow = _Repo("r0", "down.example"), _Repo("r1", "slow.example")
    down.error = GitCliTimeoutError("git ran past its timeout")
    slow.held = asyncio.Event()
    server = _Server(down, slow)
    async with _Kit(server).running() as kit:
        assert await kit.check.check_now("no such clone") is None
        assert await kit.check.check_now("r0") is None
        assert await kit.check.check_now("r0") is None
        assert server.asked == ["r0"], "a host that is down is not asked for each caller"
        waiting = asyncio.create_task(kit.check.check_now("r1"))
        await kit.settled()
        assert server.under_way == ["r1"]
        assert not waiting.done()

    assert await waiting is None


# --- a check that brings no list -------------------------------------------------


@pytest.mark.asyncio
async def test_a_host_that_is_down_is_asked_for_one_source_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every 30 s, a required repository first; once it answers, all of its sources are due."""
    _every(monkeypatch, 500)
    repos = [_Repo(f"r{i}") for i in range(5)]
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [repos[2].url])
    for repo in repos:
        repo.error = GitCliError(128, "fatal: unable to access: Connection refused")
    server = _Server(*repos)
    with capture_records() as captured:
        async with _Kit(server).running() as kit:
            await kit.advance(100)
            assert server.asked == ["r0", "r2"], "a second source tells whether the host is down"
            for turn, name in enumerate(["r1", "r3", "r4", "r2"], 3):
                await kit.advance(29)
                assert len(server.asked) == turn - 1
                await kit.advance(1)
                assert server.asked[-1] == name
                assert len(server.asked) == turn
            assert kit.lists == [], "an outage says nothing about a branch"
            assert len(_warnings(captured)) == 3, "two failed lists, then the host"
            assert "The git host a.example does not answer" in _warnings(captured)[-1]

            for repo in repos:
                repo.error = None
            await kit.advance(30)

    assert server.asked[6:] == ["r0", "r2", "r1", "r3", "r4"]
    assert server.back == server.asked[6:], "what waited for the host is not fetched at once"
    assert len(kit.lists) == 5
    assert server.most_at_once == 1


@pytest.mark.asyncio
async def test_once_a_host_answers_its_required_repository_goes_before_its_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also before those whose fetch failed meanwhile: how long it waits is not up to them."""
    _every(monkeypatch, 3600)
    repos = [_Repo(f"r{i}") for i in range(50)]
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [repos[25].url])
    for repo in repos:
        repo.error = GitCliTimeoutError("git ran past its timeout")
    server = _Server(*repos)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        assert server.asked == ["r0", "r25"], "the host was not found to be down"
        for repo in repos:
            await kit.hurry(repo.name)
        assert len(server.asked) == 2

        for repo in repos:
            repo.error = None
        await kit.advance(30)

    _, second, *_ = back = server.asked[2:]
    assert second == "r25"
    assert sorted(back) == sorted(server.repos), "not every repository was checked once"


@pytest.mark.asyncio
async def test_repositories_that_are_broken_on_their_own_do_not_pass_for_their_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However many: another one, which gave a list the last time, tells that the host answers.

    Two that break at the same time may have it taken for down, but only once.
    """
    _every(monkeypatch, 300)
    repos = [_Repo(f"r{i}") for i in range(10)]
    server, broken = _Server(*repos), repos[3:6]
    with capture_records() as captured:
        async with _Kit(server).running() as kit:
            await kit.advance(300)
            for repo in broken:
                repo.error = GitCliError(128, "The requested URL returned error: 451")
            for _ in range(60):
                await kit.advance(10)

            asked = {repo.name: len(repo.asked_at) for repo in repos}
            for _ in range(5 * 30):
                await kit.advance(10)

    healthy = [repo for repo in repos if repo not in broken]
    assert [len(r.asked_at) - asked[r.name] for r in healthy] == [5] * 7, "once an interval"
    assert [len(r.asked_at) - asked[r.name] for r in broken] == [50] * 3, "every 30 s"
    down = [line for line in _warnings(captured) if "does not answer" in line]
    assert len(down) == 1


@pytest.mark.asyncio
async def test_each_repository_of_a_silent_host_has_its_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also when one was broken before the others: a required one that stays so holds none back."""
    _every(monkeypatch, 100_000)
    required, healthy, broken = _Repo("r0"), _Repo("r1"), _Repo("r2")
    _requires(monkeypatch, required)
    server = _Server(required, healthy, broken)
    async with _Kit(server).running() as kit:
        broken.error = GitCliError(128, "fatal: the remote end hung up unexpectedly")
        await kit.hurry("r2")
        assert server.asked == ["r2", "r0"]
        required.error = healthy.error = GitCliTimeoutError("git ran past its timeout")
        await kit.hurry("r1")
        assert server.asked[2:] == ["r1", "r0"]

        for _ in range(6):
            await kit.advance(30)
        assert sorted(server.asked[4:]) == ["r0", "r0", "r1", "r1", "r2", "r2"]

        healthy.error = None
        for _ in range(3):
            await kit.advance(30)

    assert "r1" in [seen.source_id for seen in kit.lists]


@pytest.mark.parametrize(
    "error",
    [
        GitCliTimeoutError("git ran past its timeout"),
        SourceLookupTimeoutError("the lookup ran past the timeout"),
        GitCliLookupError(128, "fatal: a host name of the source could not be looked up"),
        GitCliError(128, "fatal: the remote end hung up unexpectedly"),
    ],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.asyncio
async def test_a_source_that_does_not_answer_is_asked_every_30_s(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """However long it lasts. Its host answers another source, so that one is not held back."""
    _every(monkeypatch, 1000)
    broken, other = _Repo("r0"), _Repo("r1")
    broken.error = error
    server = _Server(broken, other)
    with capture_records() as captured:
        async with _Kit(server).running() as kit:
            await kit.advance(500)
            assert server.asked == ["r0", "r1"]
            for _ in range(10):
                await kit.asked_again_after(broken, 30)
            assert len(other.asked_at) == 1
            await kit.advance(200)
            assert len(other.asked_at) == 2, "the other source's own turn did not come"

            broken.error = None
            await kit.advance(30)

    assert {seen.source_id for seen in kit.lists} == {"r0", "r1"}
    assert server.back == ["r0"]
    assert len(_warnings(captured)) == 1, "the same failure is one WARNING"


@pytest.mark.asyncio
async def test_a_source_that_fails_for_two_reasons_in_turn_is_one_warning_for_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Until it gives a list again. Mutation: a WARNING whenever the reason changes."""
    _every(monkeypatch, 100_000)
    broken, other = _Repo("r0"), _Repo("r1")
    no_answer = GitCliError(128, "fatal: the remote end hung up unexpectedly")
    refused = GitCliError(128, "remote: Repository not found.")
    broken.error = no_answer
    async with _Kit(_Server(broken, other)).running() as kit:
        with capture_records() as first:
            await kit.hurry("r0")
            for error in (refused, no_answer, refused, no_answer):
                broken.error = error
                await kit.asked_again_after(broken, 30)
        broken.error = None
        await kit.advance(30)
        broken.error = no_answer
        with capture_records() as later:
            await kit.hurry("r0")

    assert len(_warnings(first)) == 2
    assert len(_warnings(later)) == 1


@pytest.mark.parametrize(
    "error",
    [
        GitCliError(128, "fatal: Authentication failed for 'https://a.example/r0.git/'"),
        GitCliError(128, "remote: Repository not found."),
        GitCliHostKeyError(128, "Host key verification failed."),
        GitCliRefusedSourceError(128, "the URL cannot be given to git safely"),
        ScopeSourceRefusedError("its host is not in SCOPES_GIT_ALLOWED_HOSTS"),
        UnusableBranchListError(0, "the list breaks off in the middle of a line"),
    ],
    ids=["key", "not found", "host key", "unsafe URL", "refused by a setting", "no list"],
)
@pytest.mark.asyncio
async def test_a_source_somebody_has_to_repair_is_asked_ever_less(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """After 30 s, then twice as long each time up to an hour; no other source is asked for it."""
    _every(monkeypatch, 100_000)
    refused, other = _Repo("r0"), _Repo("r1")
    refused.error = error
    server = _Server(refused, other)
    async with _Kit(server).running() as kit:
        await kit.advance(50_000)
        for wait in (30, 60, 120, 240, 480, 960, 1920, 3600, 3600):
            await kit.asked_again_after(refused, wait)
        assert other.asked_at == []
        assert kit.lists == [], "a refused key says nothing about a branch"

        refused.error = None
        await kit.asked_again_after(refused, 3600)

    assert len(kit.lists) == 1
    assert server.back == ["r0"]


@pytest.mark.parametrize(
    "error",
    [
        GitCliBusyError(128, "fatal: the lane's lock is held"),
        GitHostShareExceededError("the host has taken its share"),
        LowDiskSpaceError("the disk is full"),
        GitCliLocalError(127, "could not start git: [Errno 24] Too many open files"),
        OSError(24, "Too many open files"),
    ],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.asyncio
async def test_trouble_of_this_server_says_nothing_about_the_host(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """The source is asked again after 30 s, and no other one to see whether the host is down."""
    _every(monkeypatch, 1000)
    repo, other = _Repo("r0"), _Repo("r1")
    repo.error = error
    server = _Server(repo, other)
    with capture_records() as captured:
        async with _Kit(server).running() as kit:
            await kit.advance(500)
            for _ in range(3):
                await kit.asked_again_after(repo, 30)
            assert other.asked_at == []
            assert kit.lists == []

            repo.error = None
            await kit.asked_again_after(repo, 30)

    assert server.back == [], "the remote was never away"
    assert len(_warnings(captured)) == 1
    assert "for a reason on this server" in _warnings(captured)[0]


@pytest.mark.asyncio
async def test_a_list_this_server_cannot_use_leaves_an_outage_to_be_ended_by_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What failed because the remote did not answer is fetched at once, and not at its own pace."""
    _every(monkeypatch, 100_000)
    repo = _Repo("r0")
    repo.error = GitCliTimeoutError("git ran past its timeout")
    server = _Server(repo)
    reads: list[Exception | None] = [None, OSError(errno.EMFILE, "Too many open files")]
    commits_of = repo.commits_of

    async def _commits_of(branches: Collection[str]) -> Mapping[str, str]:
        error = reads.pop(0) if reads else None
        if error is not None:
            raise error
        return await commits_of(branches)

    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        repo.error = None
        monkeypatch.setattr(repo, "commits_of", _commits_of)
        await kit.advance(30)
        assert (len(server.asked), kit.lists, server.back) == (2, [], [])
        await kit.advance(30)

    assert len(kit.lists) == 1
    assert server.back == ["r0"]


@pytest.mark.asyncio
async def test_an_answer_is_awaited_from_the_question_until_the_remote_lists_its_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Meanwhile a failed fetch is not tried again: it would wait beside the list."""
    _every(monkeypatch, 1000)
    repo, server = _Repo("r0"), _Server()
    server.add(repo)
    kit = _Kit(server)
    kit.check.hurry("r0")
    assert not kit.check.awaits_answer("r0"), "no check runs, so none will tell"

    async with kit.running():
        assert server.asked == ["r0"]
        assert not kit.check.awaits_answer("r0")

        repo.error = GitCliTimeoutError("git ran past its timeout")
        repo.held = asyncio.Event()
        await kit.hurry("r0")
        assert server.under_way == ["r0"]
        assert kit.check.awaits_answer("r0")
        repo.held.set()
        await kit.settled()
        assert kit.check.awaits_answer("r0")

        repo.error = None
        await kit.advance(30)
        assert not kit.check.awaits_answer("r0")

        # Of a clone that came since the check last looked.
        server.add(_Repo("r1", "b.example"))
        kit.check.hurry("r1")
        assert kit.check.awaits_answer("r1")
        await kit.settled()
        assert not kit.check.awaits_answer("r1")


@pytest.mark.parametrize(
    "error",
    [
        GitCliError(128, "remote: Repository not found."),
        UnusableBranchListError(0, "the list breaks off in the middle of a line"),
        LowDiskSpaceError("the disk is full"),
    ],
    ids=["refused", "no list", "not asked"],
)
@pytest.mark.asyncio
async def test_no_answer_is_awaited_from_a_remote_that_refuses_or_is_not_asked(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A failed fetch that waited for a good list could wait for good, though it may work."""
    _every(monkeypatch, 1000)
    repo = _Repo("r0")
    repo.error = error
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")

        assert server.asked == ["r0"]
        assert not kit.check.awaits_answer("r0")


@pytest.mark.asyncio
async def test_once_a_host_answers_no_answer_is_awaited_from_its_other_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their lists are asked for one at a time, and their fetches need not wait for that."""
    _every(monkeypatch, 1000)
    repos = [_Repo(f"r{i}") for i in range(3)]
    for repo in repos:
        repo.error = GitCliTimeoutError("git ran past its timeout")
    server = _Server(*repos)

    def _awaited() -> list[str]:
        return [repo.name for repo in repos if kit.check.awaits_answer(repo.name)]

    async with _Kit(server).running() as kit:
        for repo in repos:
            await kit.hurry(repo.name)
        assert _awaited() == ["r0", "r1", "r2"]

        for repo in repos:
            repo.error, repo.held = None, asyncio.Event()
        await kit.advance(30)
        [first] = server.under_way
        assert _awaited() == ["r0", "r1", "r2"]
        held = server.repos[first].held
        assert held is not None
        held.set()
        await kit.settled()

        assert len(server.under_way) == 1, "the next list did not begin"
        assert _awaited() == []


@pytest.mark.asyncio
async def test_no_answer_is_awaited_from_the_one_source_of_a_host_that_gives_no_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its host answers, so a fetch of it may work although its list never comes in time."""
    _every(monkeypatch, 1000)
    broken, other = _Repo("r0"), _Repo("r1")
    broken.error = GitCliTimeoutError("git ran past its timeout")
    server = _Server(broken, other)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        await kit.settled()
        assert server.asked[-1] == "r1", "the host's other source was not asked"
        for _ in range(3):
            await kit.advance(30)
            assert not kit.check.awaits_answer("r0")
        assert server.asked.count("r0") > 1, "it was not asked again"


# --- which required repositories cannot be read -----------------------------------


def _requires(monkeypatch: pytest.MonkeyPatch, repo: _Repo) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [repo.url])


@pytest.mark.asyncio
async def test_a_required_repository_fails_with_its_host_and_no_longer_once_that_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever number of repositories the host has, which are tried in turn while it is down.

    By its own failures alone it would count when its turn comes again, after all the others'.
    """
    _every(monkeypatch, 300)
    repos = [_Repo(f"r{i}") for i in range(50)]
    required = repos[25]
    _requires(monkeypatch, required)
    for repo in repos:
        repo.hangs = True
    server = _Server(*repos)
    async with _Kit(server).running() as kit:
        await kit.advance(10)
        await kit.advance(_HANGS_FOR)
        assert len(server.asked) == 2, "the first list did not fail"
        assert kit.check.required_failing() == {}, "one failure may be a hiccup"
        first_failed_by = dt.datetime.now(dt.UTC)
        await kit.advance(_HANGS_FOR)
        assert server.asked == ["r0", required.name], "it failed more than once itself"
        assert list(kit.check.required_failing()) == [required.name]

        await kit.advance(30)
        assert server.under_way == ["r1"]
        await kit.advance(_HANGS_FOR)
        assert kit.check.required_failing()[required.name] <= first_failed_by

        for repo in repos:
            repo.hangs = False
        required.held = asyncio.Event()
        asked = len(server.asked)
        await kit.advance(30)
        assert server.under_way == [required.name], "it is not the first one checked"
        assert kit.check.required_failing() == {}, "another repository of the host was read"
        required.held.set()
        await kit.settled()

    assert sorted(server.asked[asked:]) == sorted(server.repos)


@pytest.mark.parametrize(
    "error",
    [
        GitCliTimeoutError("git ran past its timeout"),
        GitCliError(128, "remote: Repository not found."),
        UnusableBranchListError(0, "the list breaks off in the middle of a line"),
    ],
    ids=["no answer", "refused", "no list"],
)
@pytest.mark.asyncio
async def test_a_required_repository_fails_from_its_second_failed_list_in_a_row(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """While its host answers others. One that readiness does not wait for never counts."""
    _every(monkeypatch, 100_000)
    required, healthy, other = _Repo("r0"), _Repo("r1"), _Repo("r2")
    _requires(monkeypatch, required)
    required.error = other.error = error
    server = _Server(required, healthy, other)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        await kit.hurry("r2")
        assert kit.check.required_failing() == {}
        await kit.advance(30)
        assert (len(required.asked_at), len(other.asked_at)) == (2, 2)
        assert list(kit.check.required_failing()) == ["r0"]

        required.error = None
        await kit.advance(60)
        assert kit.check.required_failing() == {}


@pytest.mark.asyncio
async def test_a_full_disk_after_an_outage_has_a_required_repository_fail_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its host answers, which would end it. But its own next check does not get to ask."""
    _every(monkeypatch, 100_000)
    required, other = _Repo("r0"), _Repo("r1")
    _requires(monkeypatch, required)
    for repo in (required, other):
        repo.error = GitCliTimeoutError("git ran past its timeout")
    async with _Kit(_Server(required, other)).running() as kit:
        await kit.hurry("r0")
        assert list(kit.check.required_failing()) == ["r0"]

        required.error, other.error = LowDiskSpaceError("the disk is full"), None
        required.held = asyncio.Event()
        kit.check.fetched("r1")
        await kit.settled()
        assert kit.server.under_way == ["r0"]
        assert kit.check.required_failing() == {}
        required.held.set()
        await kit.settled()
        await kit.advance(30)
        assert list(kit.check.required_failing()) == ["r0"]


@pytest.mark.asyncio
async def test_the_only_repository_of_a_host_fails_with_its_first_unanswered_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is no other one to tell whether the host is down."""
    _every(monkeypatch, 3600)
    repo = _Repo("r0")
    _requires(monkeypatch, repo)
    repo.error = GitCliTimeoutError("git ran past its timeout")
    async with _Kit(_Server(repo)).running() as kit:
        await kit.hurry("r0")

        assert list(kit.check.required_failing()) == ["r0"]


@pytest.mark.asyncio
async def test_a_failed_fetch_and_a_failed_list_are_two_failures_in_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It fails since the first of the two."""
    _every(monkeypatch, 3600)
    required, healthy = _Repo("r0"), _Repo("r1")
    _requires(monkeypatch, required)
    required.error = GitCliTimeoutError("git ran past its timeout")
    async with _Kit(_Server(required, healthy)).running() as kit:
        source_trouble.note_failure("r0", TroubleKind.UNREACHABLE, required=True)
        assert kit.check.required_failing() == {}
        await kit.hurry("r0")
        assert kit.check.required_failing() == {"r0": source_trouble.troubles["r0"].since}

        required.error = None
        await kit.advance(30)
        assert kit.check.required_failing() == {}


@pytest.mark.asyncio
async def test_fetches_that_fail_although_the_lists_work_count_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also of a clone the check does not know yet: its record could not be read, say."""
    _every(monkeypatch, 3600)
    repo = _Repo("r0")
    _requires(monkeypatch, repo)
    async with _Kit(_Server(repo)).running() as kit:
        await kit.hurry("r0")
        for name in ("r0", "r1"):
            for _ in range(2):
                source_trouble.note_failure(name, TroubleKind.UNREACHABLE, required=True)

        assert kit.lists
        assert sorted(kit.check.required_failing()) == ["r0", "r1"]


@pytest.mark.asyncio
async def test_a_fetch_that_worked_has_a_source_that_gave_no_list_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a repaired key, say, its next check may be an hour away.

    It counts as failing no more, unless that check fails too.
    """
    _every(monkeypatch, 100_000)
    repo = _Repo("r0")
    _requires(monkeypatch, repo)
    repo.error = GitCliError(128, "remote: Repository not found.")
    async with _Kit(_Server(repo)).running() as kit:
        await kit.hurry("r0")
        for wait in (30, 60, 120, 240):
            await kit.asked_again_after(repo, wait)
        failing = kit.check.required_failing()
        assert list(failing) == ["r0"]

        kit.check.fetched("r0")
        assert kit.check.required_failing() == {}
        await kit.settled()
        assert kit.check.required_failing() == failing

        repo.error = None
        kit.check.fetched("r0")
        await kit.settled()
        assert kit.check.required_failing() == {}


@pytest.mark.asyncio
async def test_a_fetch_that_worked_shows_that_a_silent_host_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All of its sources are checked then, without a wait for the next try."""
    _every(monkeypatch, 3600)
    repos = [_Repo(f"r{i}") for i in range(4)]
    _requires(monkeypatch, repos[3])
    for repo in repos:
        repo.error = GitCliTimeoutError("git ran past its timeout")
    server = _Server(*repos)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        assert list(kit.check.required_failing()) == ["r3"]
        asked = len(server.asked)

        for repo in repos:
            repo.error = None
        kit.check.fetched("r1")
        assert kit.check.required_failing() == {}
        await kit.settled()

    assert {"r0", "r2", "r3"} <= set(server.asked[asked:])


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_keeps_only_its_own_clone_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every(monkeypatch, 300)
    server = _Server(_Repo("r0"), _Repo("r1"), _Repo("r2"))
    server.unreadable = {"r0"}
    async with _Kit(server).running() as kit:
        await kit.advance(30)
        await kit.advance(300)
        assert sorted(server.asked) == ["r1", "r2"]

        server.unreadable = {"r1"}
        await kit.advance(30)
        await kit.advance(300)
        assert sorted(server.asked) == ["r0", "r1", "r2", "r2"]

        server.unreadable = set()
        await kit.advance(30)

    assert server.asked[-1] == "r1"


@pytest.mark.asyncio
async def test_no_log_line_names_a_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    _every(monkeypatch, 300)
    repo = _Repo("r0")
    repo.url = "https://deploy:s3cret-pw@a.example/r0.git"
    repo.error = GitCliError(128, f"fatal: unable to access '{repo.url}/': timed out")
    server = _Server(repo)
    with capture_records() as captured:
        async with _Kit(server).running() as kit:
            await kit.advance(300)
            await kit.advance(30)
            repo.error = OSError(5, f"cannot read {repo.url}")
            await kit.advance(30)
            repo.error, repo.remote = None, {}
            await kit.advance(30)

    logged = [record["message"] for record in captured.emitted]
    assert len(server.asked) == 4
    assert any("a.example/r0.git" in message for message in logged)
    assert not any("s3cret-pw" in f"{r['message']} {r['extra']}" for r in captured.emitted)


# --- what a good list leads to ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_list_sorts_the_branches_that_scopes_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """The readers hear of lost, present and missing ones, and one fetch brings all others."""
    _every(monkeypatch, 300)
    pushed = [f"env/{i}" for i in range(50)]
    repo = _Repo("r0", branches=["main", "deleted", "typo", "created", *pushed])
    repo.remote = dict.fromkeys(["main", "created", "unused"], _OLD) | dict.fromkeys(pushed, _NEW)
    del repo.clone["typo"], repo.clone["created"]
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.advance(300)

    assert kit.lists == [
        RemoteList(
            "r0", lost={"deleted": _OLD}, present={"main": _OLD}, missing=frozenset({"typo"})
        )
    ]
    assert server.fetched == [("r0", frozenset({"created", *pushed}))]
    assert repo.reported_missing == ["typo"]


@pytest.mark.asyncio
async def test_commits_that_a_fetch_did_not_bring_are_not_fetched_over_and_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A git host can answer a fetch from a copy that is behind its list of branches.

    The next fetch of the same commits waits 30 s, however often the source is hurried. One of
    newer commits does not.
    """
    _every(monkeypatch, 3600)
    repo = _Repo("r0")
    repo.remote["main"] = _NEW
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        for _ in range(3):
            await kit.hurry("r0")
        assert (len(server.asked), len(server.fetched)) == (3, 1)

        repo.remote["main"] = _NEWER
        await kit.hurry("r0")
        assert len(server.fetched) == 2

        await kit.advance(30)
        await kit.hurry("r0")

    assert len(server.fetched) == 3


def _of_lost_branches(captured: CapturedRecords) -> list[tuple[str, str]]:
    return [
        (r["level"].name, r["message"])
        for r in captured.deployed
        if "that stored scopes name" in r["message"] or "that it had lost" in r["message"]
    ]


@pytest.mark.asyncio
async def test_a_loss_is_one_warning_until_more_is_lost_and_its_end_is_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One line for each repository, not for each branch or check."""
    _every(monkeypatch, 300)
    repo = _Repo("r0", branches=["main", "dev", "a", "b", "c"])
    server = _Server(repo)
    with capture_records() as captured:
        async with _Kit(server).running() as kit:
            for lost in (["b"], [], ["a"]):
                for branch in lost:
                    del repo.remote[branch]
                await kit.advance(300)
            repo.remote["b"] = _NEW
            await kit.advance(300)

    after = "Until they are pushed again, their scopes get what this server's clone still has"
    assert _of_lost_branches(captured) == [
        (
            "WARNING",
            (
                "The remote of https://a.example/r0.git no longer lists 1 of the branches that "
                f"stored scopes name: b. {after} of them"
            ),
        ),
        (
            "WARNING",
            (
                "The remote of https://a.example/r0.git no longer lists 2 of the branches that "
                f"stored scopes name: a, b. {after} of them"
            ),
        ),
        (
            "INFO",
            (
                "The remote of https://a.example/r0.git lists 1 of the branches again that it "
                "had lost: b"
            ),
        ),
    ]


@pytest.mark.asyncio
async def test_the_warning_of_a_loss_names_ten_branches_at_most(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every(monkeypatch, 300)
    branches = [f"b{i:02}" for i in range(30)]
    repo = _Repo("r0", branches=branches)
    for branch in branches[:12]:
        del repo.remote[branch]
    with capture_records() as captured:
        async with _Kit(_Server(repo)).running() as kit:
            await kit.advance(300)

    [(_, message)] = _of_lost_branches(captured)
    assert "no longer lists 12 of the branches" in message
    assert f"name: {', '.join(branches[:10])} and 2 more. " in message


@pytest.mark.asyncio
async def test_the_number_of_lost_branches_is_sent_every_30_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of all repositories together, without a name of any; 0 when nothing is lost."""
    _every(monkeypatch, 300)
    sent: list[tuple[str, float, object]] = []
    monkeypatch.setattr(
        metrics, "gauge", lambda name, value, tags=None: sent.append((name, value, tags))
    )
    repos = [_Repo(f"r{i}", f"{i}.example", ["main", "dev", "a", "b"]) for i in range(2)]
    server = _Server(*repos)
    async with _Kit(server).running() as kit:
        assert sent == [("opal_server.scopes.lost_branches", 0, None)]
        del repos[0].remote["a"], repos[0].remote["b"], repos[1].remote["a"]
        await kit.advance(300)
        del sent[:]
        await kit.advance(30)
        assert sent == [("opal_server.scopes.lost_branches", 3, None)]

        del server.repos["r0"]
        await kit.advance(30)
        await kit.advance(30)

    assert sent[-1] == ("opal_server.scopes.lost_branches", 1, None)


@pytest.mark.parametrize("gone", ["lost", "missing", None])
@pytest.mark.asyncio
async def test_a_fetch_that_worked_has_a_source_with_lost_branches_checked(
    monkeypatch: pytest.MonkeyPatch, gone: str | None
) -> None:
    """It may have brought them back, which only a list shows. Any other source is left alone."""
    _every(monkeypatch, 3600)
    repo = _Repo("r0", branches=["main", "dev"])
    if gone is not None:
        del repo.remote["dev"]
    if gone == "missing":
        del repo.clone["dev"]
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        kit.check.fetched("r0")
        kit.check.fetched("unknown")
        await kit.settled()

    assert len(server.asked) == (1 if gone is None else 2)


@pytest.mark.asyncio
async def test_a_branch_no_stored_scope_names_any_more_is_no_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its scope was deleted or moved, and this server did not hear of it: the record decides."""
    _every(monkeypatch, 300)
    repo = _Repo("r0", branches=["main", "dev", "stage", "deleted", "typo"])
    del repo.remote["deleted"], repo.remote["typo"], repo.clone["typo"]
    repo.stored -= {"deleted", "typo"}
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.advance(300)
        assert server.looked_up == [frozenset({"deleted", "typo"})]
        repo.named -= {"deleted", "typo"}
        await kit.advance(300)

    assert [(seen.lost, seen.missing) for seen in kit.lists] == [({}, frozenset())] * 2
    assert repo.reported_missing == []
    assert len(server.looked_up) == 1, "no record is read when every branch is there"


@pytest.mark.parametrize(
    ("left", "asked_twice"),
    [
        pytest.param(["b0", "b1"], False, id="half of them gone"),
        pytest.param(["b0"], True, id="more than half gone"),
        pytest.param([], True, id="an empty list"),
    ],
)
@pytest.mark.asyncio
async def test_a_list_that_lacks_most_branches_is_asked_for_again(
    monkeypatch: pytest.MonkeyPatch, left: list[str], *, asked_twice: bool
) -> None:
    """After 60 s it is believed, and from then on at once."""
    _every(monkeypatch, 300)
    branches = ["b0", "b1", "b2", "b3"]
    repo = _Repo("r0", branches=branches)
    repo.remote = dict.fromkeys(left, _OLD)
    lost = {branch: _OLD for branch in branches if branch not in left}
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.advance(300)
        assert len(kit.lists) == (0 if asked_twice else 1)
        if asked_twice:
            await kit.asked_again_after(repo, 60)
        assert [seen.lost for seen in kit.lists] == [lost]

        await kit.advance(240 if asked_twice else 300)

    assert [seen.lost for seen in kit.lists] == [lost, lost]


@pytest.mark.asyncio
async def test_a_list_that_was_empty_once_loses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nor does the next empty one count as the second: a full list came in between."""
    _every(monkeypatch, 300)
    repo = _Repo("r0", branches=["main", "dev"])
    full, repo.remote = repo.remote, {}
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.advance(300)
        repo.remote = full
        await kit.advance(60)
        assert [dict(seen.present) for seen in kit.lists] == [full]
        repo.remote = {}
        await kit.advance(240)

    assert len(server.asked) == 3
    assert [seen.lost for seen in kit.lists] == [{}]


@pytest.mark.asyncio
async def test_an_empty_list_another_server_got_too_is_believed_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every(monkeypatch, 3600)
    repo = _Repo("r0", branches=["main", "dev"])
    repo.remote = {}
    server = _Server(repo)
    async with _Kit(server).running() as kit:
        await kit.hurry("r0")
        assert kit.lists == []
        await kit.hurry("r0", noted_elsewhere=True)

    assert [seen.lost for seen in kit.lists] == [{"main": _OLD, "dev": _OLD}]


@pytest.mark.asyncio
async def test_a_reader_that_fails_keeps_no_list_from_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every(monkeypatch, 300)

    async def _fails(seen: RemoteList) -> None:
        raise RuntimeError(seen.source_id)

    server = _Server(_Repo("r0"))
    kit = _Kit(server)
    kit.check = RemoteCheckTask(server, [_fails, kit.on_list])
    async with kit.running():
        await kit.advance(300)
        await kit.advance(300)

    assert len(kit.lists) == 2


# --- with a scope's clone and real git -------------------------------------------


class _ClonesWithGit:
    """The clone of one fetcher, whose branches ``named`` stored scopes name (a StoredClones)."""

    def __init__(self, fetcher: GitPolicyFetcher, named: Collection[str]) -> None:
        self.fetcher = fetcher
        self.named = named
        self.fetched: list[frozenset[str]] = []

    def source_ids(self) -> Collection[str]:
        return [self.fetcher.clone_source_id]

    def branches_of(self, source_id: str) -> Collection[str]:
        assert source_id == self.fetcher.clone_source_id
        return self.named

    async def open_clone(self, source_id: str) -> GitPolicyFetcher:
        assert source_id == self.fetcher.clone_source_id
        return self.fetcher

    async def still_named(self, source_id: str, branches: Collection[str]) -> Collection[str]:
        assert source_id == self.fetcher.clone_source_id
        return branches

    def note_answer(
        self, source_id: str, clone: CheckedClone, behind: Collection[str], *, again: bool
    ) -> None:
        assert (source_id, clone, again) == (self.fetcher.clone_source_id, self.fetcher, False)
        self.fetched.append(frozenset(behind))


def _fetcher(tmp_path: Path, origin: GitOrigin) -> GitPolicyFetcher:
    return GitPolicyFetcher(
        tmp_path / "base", "s0", git_source(origin.url), callbacks=RecordedUpdates()
    )


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@needs_git
@pytest.mark.asyncio
async def test_a_real_remote_that_lost_a_branch(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch succeeds as if nothing were missing; the list tells, and the clone keeps its ref."""
    _every(monkeypatch, 3600)
    fetcher = _fetcher(tmp_path, git_origin)
    await fetcher.fetch_and_notify_on_changes()
    named = ["master", "dev", "feature/x", "typo"]
    had = await fetcher.commits_of(named)
    assert sorted(had) == ["dev", "feature/x", "master"]
    git_origin.delete("dev")
    git_origin.commit("feature/x")
    clones = _ClonesWithGit(fetcher, named)
    check = RemoteCheckTask(clones)
    running = asyncio.create_task(check.run())
    await loop_turns()
    try:
        async with asyncio.timeout(30):
            seen = await check.check_now(fetcher.clone_source_id)
    finally:
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running

    assert seen == RemoteList(
        fetcher.clone_source_id,
        lost={"dev": had["dev"]},
        present={"master": had["master"]},
        missing=frozenset({"typo"}),
    )
    assert clones.fetched == [frozenset({"feature/x"})]
    assert await fetcher.commits_of(["dev"]) == {"dev": had["dev"]}


@needs_git
@pytest.mark.asyncio
async def test_a_clone_that_is_not_there_or_not_the_sources_has_no_commit(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its branches are then to be fetched, and one the remote lacks is missing, never lost."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", True)
    fetcher = _fetcher(tmp_path, git_origin)
    assert await fetcher.commits_of(["master"]) == {}

    await fetcher.fetch_and_notify_on_changes()
    assert list(await fetcher.commits_of(["master"])) == ["master"]

    (fetcher._repo_path / ".git" / CLONE_ID_MARKER).unlink()
    assert await fetcher.commits_of(["master"]) == {}


@needs_git
@pytest.mark.asyncio
async def test_a_clone_this_server_cannot_read_is_no_clone_without_branches(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Too many open files would else make every branch look as if the clone never had it."""
    fetcher = _fetcher(tmp_path, git_origin)
    await fetcher.fetch_and_notify_on_changes()

    def _no_files(self: Path, *_: Any, **__: Any) -> str:
        raise OSError(24, "Too many open files", str(self))

    monkeypatch.setattr(Path, "read_text", _no_files)
    with pytest.raises(OSError, match="Too many open files"):
        await fetcher.commits_of(["master"])
