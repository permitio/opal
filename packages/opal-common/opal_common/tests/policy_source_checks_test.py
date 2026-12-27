"""A policy source makes up for what it missed: a check that failed, an update it did not tell of.

With polling off, a push is told once, by one webhook. So a source checks when it starts, and
after a check that failed it checks again by itself until one succeeds. What a check brought is
told until the callbacks have taken it, by this source or by the next one on the same clone.
"""

import asyncio
import math
import re
import resource
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from itertools import pairwise
from logging import WARNING
from pathlib import Path
from typing import cast, override

import pytest
from git import GitError, Repo
from git.objects.commit import Commit
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.retry_waits import FIRST_RETRY_WAIT_SECONDS, MAX_RETRY_WAIT_SECONDS
from opal_common.sources.base_policy_source import BasePolicySource
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import loop_turns

_AN_HOUR = 3600
_ANNOUNCED_REF = "refs/opal/announced"
#: Seconds a step that should take a moment gets on a slow machine.
_MOMENT = 30


def _head(clone: Path) -> Commit:
    with Repo(clone) as repo:
        return cast("Commit", repo.head.commit)


def _announced(clone: Path) -> str:
    """The commit that the next source on the clone takes as the last one told."""
    with Repo(clone) as repo:
        return str(repo.git.rev_parse("--verify", f"{_ANNOUNCED_REF}^{{commit}}"))


def _commit(clone: Path, name: str) -> Commit:
    """A commit on top of the clone's head, as a pull brings one."""
    with Repo(clone) as repo:
        (clone / name).write_text(name)
        repo.index.add([name])
        return repo.index.commit(name)


class _Source(BasePolicySource):
    """A source whose remote the test commits to (``pushed``), and takes down and up again."""

    def __init__(self, clone: Path, polling_interval: int = 0) -> None:
        super().__init__("https://policy.example", clone, polling_interval)
        self.pushed: list[str] = []
        self.down = False
        self.why_down = "the remote is down"
        self.checks = 0
        #: What the callbacks were told, as (old head, new head).
        self.told: list[tuple[str, str]] = []
        self.refuse_updates = False
        self.add_on_new_policy_callback(self._tell)

    @override
    async def get_initial_policy_state_from_remote(self) -> None:
        pass

    @override
    async def _check_for_changes(self) -> None:
        self.checks += 1
        if self.down:
            raise ConnectionError(self.why_down)
        while self.pushed:
            _commit(Path(self.local_clone_path), self.pushed.pop(0))
        await self._tell_of_new_policy()

    async def _tell(self, old: Commit, new: Commit) -> None:
        if self.refuse_updates:
            msg = "the update could not be told"
            raise OSError(msg)
        self.told.append((old.hexsha, new.hexsha))


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    path = tmp_path / "clone"
    Repo.init(path).close()
    _commit(path, "first")
    return path


class _StillClock:
    """The running event loop's clock, which moves only when the test moves it on.

    Unlike LoopClock, no real time goes on underneath: a wait that the test
    moves to a second before its end never ends by itself, however slow the
    machine. It starts at a whole second, so that steps of whole seconds add up
    exactly: 600 seconds are never 599.9999999999998.
    """

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self._now = float(math.ceil(loop.time()))
        loop.time = self.time

    def time(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


@asynccontextmanager
async def _running(source: _Source) -> AsyncGenerator[_StillClock]:
    """``source`` runs, and its first check has ended; the clock its waits read."""
    clock = _StillClock()
    await source.run()
    try:
        await _checked(source, 1)
        yield clock
    finally:
        await source.stop()


async def _until(condition: Callable[[], object]) -> None:
    """Wait until ``condition`` holds; on real time, as the loop's clock stands still."""
    give_up = time.monotonic() + _MOMENT
    while not condition():
        if time.monotonic() > give_up:
            msg = f"Still not so after {_MOMENT} seconds"
            raise TimeoutError(msg)
        await asyncio.sleep(0)


async def _checked(source: _Source, checks: int) -> None:
    """Wait until ``source`` has made ``checks`` checks, and waits for the next one."""
    await _until(lambda: source.checks >= checks and not source._update_lock.locked())
    await loop_turns()
    assert source.checks == checks


def _lines(logs: CapturedRecords, level: str, words: str) -> list[str]:
    lines = [r["message"] for r in logs.deployed if r["level"].name == level]
    return [line for line in lines if words in line]


@pytest.mark.asyncio
async def test_with_polling_off_a_source_checks_when_it_starts_and_then_waits(
    clone: Path,
) -> None:
    source = _Source(clone)
    source.pushed = ["while-it-was-down"]
    before = _head(clone)

    async with _running(source) as clock:
        clock.advance(_AN_HOUR)
        await loop_turns()

    assert source.checks == 1
    assert source.told == [(before.hexsha, _head(clone).hexsha)]


@pytest.mark.asyncio
async def test_with_polling_on_a_source_checks_at_every_interval(clone: Path) -> None:
    source = _Source(clone, polling_interval=600)

    async with _running(source) as clock:
        for checks in (2, 3):
            clock.advance(590)
            await loop_turns()
            assert source.checks == checks - 1
            clock.advance(10)
            await _checked(source, checks)


@pytest.mark.parametrize("polling_interval", [0, _AN_HOUR])
@pytest.mark.asyncio
async def test_a_failed_check_is_made_again_until_one_succeeds(
    clone: Path, polling_interval: int
) -> None:
    """The wait grows to two minutes; one ERROR says it fails, and one INFO that it works."""
    source = _Source(clone, polling_interval)
    with capture_records() as logs:
        async with _running(source) as clock:
            source.down = True
            source.pushed = ["missed"]
            with pytest.raises(ConnectionError):
                await source.check_for_changes()
            await _checked(source, 2)

            for failed in range(2, 8):
                longest = min(FIRST_RETRY_WAIT_SECONDS * 2 ** (failed - 2), MAX_RETRY_WAIT_SECONDS)
                clock.advance(longest / 2 - 1)
                await loop_turns()
                assert source.checks == failed
                clock.advance(longest / 2 + 1)
                await _checked(source, failed + 1)

            source.down = False
            clock.advance(MAX_RETRY_WAIT_SECONDS)
            await _checked(source, 9)
            clock.advance(_AN_HOUR / 2)
            await loop_turns()

    assert source.checks == 9
    assert len(source.told) == 1
    (error,) = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert "the remote is down" in error["message"]
    assert error["exception"] is None
    assert len(_lines(logs, "INFO", "works again")) == 1


@pytest.mark.asyncio
async def test_checks_that_keep_failing_say_so_again_every_ten_minutes(clone: Path) -> None:
    """Who looks at the log hours after the first failure sees that they fail, and since when."""
    source = _Source(clone, polling_interval=100)
    with capture_records() as logs:
        async with _running(source) as clock:
            source.down = True
            for checks in range(2, 21):  # half an hour
                clock.advance(100)
                await _checked(source, checks)
            source.down = False
            clock.advance(100)
            await _checked(source, 21)

    errors = _lines(logs, "ERROR", "the remote is down")
    assert len(errors) == 4
    (works_again,) = _lines(logs, "INFO", "works again")
    times = {
        re.findall(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\S*", line)[0] for line in [*errors, works_again]
    }
    assert len(times) == 1


@pytest.mark.asyncio
async def test_checks_that_fail_for_another_reason_say_so_at_once(clone: Path) -> None:
    """How long git ran, or curl waited, is no other reason."""
    source = _Source(clone)
    reasons = [
        "git fetch ran for 120 seconds and was stopped",
        "git fetch ran for 119.5 seconds and was stopped",
        "Failed to connect to git.example port 443 after 75003 ms: Timeout was reached",
        "Failed to connect to git.example port 443 after 75121 ms: Timeout was reached",
        "The requested URL returned error: 503",
        "The requested URL returned error: 403",
        "The requested URL returned error: 403",
    ]
    with capture_records() as logs:
        async with _running(source):
            source.down = True
            for source.why_down in reasons:
                with pytest.raises(ConnectionError):
                    await source.check_for_changes()

    errors = _lines(logs, "ERROR", "fail")
    told = [reason for reason in reasons if any(reason in error for error in errors)]
    assert told == [reasons[0], reasons[2], reasons[4], *reasons[5:]]
    assert len(errors) == 4


@pytest.mark.asyncio
async def test_a_failed_check_does_not_wait_longer_than_the_polling_interval(clone: Path) -> None:
    source = _Source(clone, polling_interval=2)
    async with _running(source) as clock:
        source.down = True
        for checks in range(2, 9):
            clock.advance(2)
            await _checked(source, checks)


@pytest.mark.asyncio
async def test_a_source_that_fails_again_says_so_again(clone: Path) -> None:
    source = _Source(clone)
    with capture_records() as logs:
        async with _running(source):
            for _ in range(2):
                source.down = True
                with pytest.raises(ConnectionError):
                    await source.check_for_changes()
                source.down = False
                await source.check_for_changes()

    assert len(_lines(logs, "ERROR", "the remote is down")) == 2
    assert len(_lines(logs, "INFO", "works again")) == 2


@pytest.mark.asyncio
async def test_an_update_that_was_not_told_is_told_by_the_next_check(clone: Path) -> None:
    """From the last commit the callbacks know, and with no webhook for it."""
    source = _Source(clone)
    known = _head(clone)
    with capture_records() as logs:
        async with _running(source) as clock:
            source.refuse_updates = True
            source.pushed = ["second"]
            with pytest.raises(OSError, match="could not be told"):
                await source.check_for_changes()
            await _checked(source, 2)
            source.refuse_updates = False
            clock.advance(FIRST_RETRY_WAIT_SECONDS)
            await _checked(source, 3)

    assert source.told == [(known.hexsha, _head(clone).hexsha)]
    assert len(_lines(logs, "ERROR", "the update could not be told")) == 1


@pytest.mark.asyncio
async def test_an_update_that_can_never_be_told_is_told_with_the_next_one(clone: Path) -> None:
    """The checks that cannot tell of it still bring what is pushed after it."""
    source = _Source(clone)
    known = _head(clone)

    async def _refuse_the_second(_old: Commit, new: Commit) -> None:
        if new.message == "second":
            msg = "the update could not be told"
            raise OSError(msg)

    source.add_on_new_policy_callback(_refuse_the_second)
    async with _running(source):
        source.pushed = ["second"]
        for _ in range(3):
            with pytest.raises(OSError, match="could not be told"):
                await source.check_for_changes()
        source.told.clear()
        assert _announced(clone) == known.hexsha
        source.pushed = ["third"]
        await source.check_for_changes()
        await source.check_for_changes()

    assert source.told == [(known.hexsha, _head(clone).hexsha)]


@pytest.mark.asyncio
async def test_an_update_a_stopped_source_did_not_tell_is_told_by_the_next_source(
    clone: Path,
) -> None:
    """The next one is another worker, or the server after a restart: it has only the clone."""
    known = _head(clone)
    stopped = _Source(clone)
    async with _running(stopped):
        stopped.refuse_updates = True
        stopped.pushed = ["second"]
        with pytest.raises(OSError, match="could not be told"):
            await stopped.check_for_changes()
    later = _Source(clone)

    async with _running(later):
        pass
    again = _Source(clone)
    async with _running(again):
        pass

    assert later.told == [(known.hexsha, _head(clone).hexsha)]
    assert again.told == []


@pytest.mark.asyncio
async def test_what_the_first_load_changed_in_a_clone_is_told(clone: Path) -> None:
    """The clone of an earlier release, say, which does not say what the callbacks know."""

    class _NewAtLoad(_Source):
        @override
        async def get_initial_policy_state_from_remote(self) -> None:
            _commit(clone, "at the load")

    known = _head(clone)
    source = _NewAtLoad(clone)

    async with _running(source):
        pass

    assert source.told == [(known.hexsha, _head(clone).hexsha)]


@pytest.mark.asyncio
async def test_a_clone_that_the_first_load_made_is_told_of_what_came_after_it(
    tmp_path: Path,
) -> None:
    """Every client asks for the policy when it connects, and can do so before the first check."""
    path = tmp_path / "clone"
    cloned: list[str] = []

    class _Cloned(_Source):
        @override
        async def get_initial_policy_state_from_remote(self) -> None:
            Repo.init(path).close()
            cloned.append(_commit(path, "first").hexsha)
            self.pushed = ["second"]

    source = _Cloned(path)

    async with _running(source):
        pass

    assert source.told == [(cloned[0], _head(path).hexsha)]


@pytest.mark.parametrize("record", ["", "not a hash", "1" * 40, "a file's"])
@pytest.mark.asyncio
async def test_a_record_that_names_no_commit_of_the_clone_is_made_again(
    clone: Path, record: str
) -> None:
    """As one that is missing: from the head that the source finds, with no error."""
    source = _Source(clone)
    async with _running(source):
        pass
    if record == "a file's":
        record = _head(clone).tree["first"].hexsha
    (clone / ".git" / _ANNOUNCED_REF).write_text(record)
    known = _head(clone)
    later = _Source(clone)
    later.pushed = ["second"]

    with capture_records() as logs:
        async with _running(later):
            pass

    assert later.told == [(known.hexsha, _head(clone).hexsha)]
    assert _announced(clone) == _head(clone).hexsha
    assert [r["message"] for r in logs.deployed if r["level"].no >= WARNING] == []


@pytest.mark.asyncio
async def test_a_commit_to_tell_from_outlives_a_rewritten_history_and_gits_gc(clone: Path) -> None:
    known = _head(clone)
    stopped = _Source(clone)
    async with _running(stopped):
        stopped.refuse_updates = True
        with Repo(clone) as repo:
            (clone / "rewritten").touch()
            repo.index.add(["rewritten"])
            rewritten = repo.index.commit("rewritten", parent_commits=[])
        with pytest.raises(OSError, match="could not be told"):
            await stopped.check_for_changes()
    with Repo(clone) as repo:
        repo.git.reflog("expire", "--expire=now", "--all")
        repo.git.gc("--quiet", "--prune=now")
        assert [head.name for head in repo.heads] == [repo.active_branch.name]
    later = _Source(clone)

    async with _running(later):
        pass

    assert later.told == [(known.hexsha, rewritten.hexsha)]


@contextmanager
def _no_file_can_be_opened(_clone: Path) -> Generator[None]:
    """As when the clients' connections hold every file descriptor of the process."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (3, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@contextmanager
def _git_fails(clone: Path) -> Generator[None]:
    config = clone / ".git" / "config"
    text = config.read_text()
    config.write_text("not a config")
    try:
        yield
    finally:
        config.write_text(text)


@pytest.mark.parametrize("trouble", [_no_file_can_be_opened, _git_fails])
@pytest.mark.asyncio
async def test_an_update_whose_commit_cannot_be_read_is_told_by_the_next_check(
    clone: Path, trouble: Callable[[Path], AbstractContextManager[None]]
) -> None:
    """Mutation: taken for a clone with no commit, it is a check that worked, and told nobody."""

    class _Troubled(_Source):
        trouble = False

        @override
        async def _tell_of_new_policy(self) -> None:
            with trouble(clone) if self.trouble else nullcontext():
                await super()._tell_of_new_policy()

    source = _Troubled(clone)
    known = _head(clone)
    async with _running(source):
        source.trouble = True
        source.pushed = ["second"]
        with pytest.raises((OSError, GitError)):
            await source.check_for_changes()
        source.trouble = False
        await source.check_for_changes()

    assert source.told == [(known.hexsha, _head(clone).hexsha)]


@pytest.mark.asyncio
async def test_a_source_whose_first_load_failed_makes_no_check(clone: Path) -> None:
    """Its failure callbacks stop the worker."""
    asked = []

    class _FailedLoad(_Source):
        @override
        async def get_initial_policy_state_from_remote(self) -> None:
            await self._on_git_failed(GitFailedError(RuntimeError("no such repository")))

        @override
        async def check_for_changes(self) -> None:
            asked.append("a check")

    source = _FailedLoad(clone)

    await source.run()
    await loop_turns()
    await source.stop()

    assert asked == []


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_written_fails_neither_the_start_nor_a_check(
    clone: Path,
) -> None:
    """The disk is full, say: the source goes on from what it told, until it has room."""
    lock = clone / ".git" / f"{_ANNOUNCED_REF}.lock"
    lock.parent.mkdir()
    lock.touch()
    heads = [_head(clone).hexsha]
    source = _Source(clone)
    with capture_records() as logs:
        async with _running(source):
            for name in ("second", "third"):
                source.pushed = [name]
                await source.check_for_changes()
                heads.append(_head(clone).hexsha)
            lock.unlink()
            source.pushed = ["fourth"]
            await source.check_for_changes()
            heads.append(_head(clone).hexsha)

    assert source.told == list(pairwise(heads))
    assert _announced(clone) == heads[-1]
    assert _lines(logs, "ERROR", "") == []
    assert len(_lines(logs, "WARNING", _ANNOUNCED_REF)) == 3
