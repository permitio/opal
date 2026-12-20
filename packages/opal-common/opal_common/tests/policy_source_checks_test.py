"""A policy source makes up for what it missed: a check that failed, an update it did not tell of.

With polling off, a push is told once, by one webhook. So a source checks when it starts, and
after a check that failed it checks again by itself until one succeeds. What a check brought is
told until the callbacks have taken it, by this source or by the next one on the same clone.
"""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast, override

import pytest
from git import Repo
from git.objects.commit import Commit
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.retry_waits import FIRST_RETRY_WAIT_SECONDS, MAX_RETRY_WAIT_SECONDS
from opal_common.sources.base_policy_source import BasePolicySource
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns

_AN_HOUR = 3600
#: Seconds a step that should take a moment gets on a slow machine.
_MOMENT = 30


def _head(clone: Path) -> Commit:
    with Repo(clone) as repo:
        return cast("Commit", repo.head.commit)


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
            msg = "the remote is down"
            raise ConnectionError(msg)
        if not self.pushed:
            return
        clone = Path(self.local_clone_path)
        before = _head(clone)
        while self.pushed:
            _commit(clone, self.pushed.pop(0))
        with Repo(clone) as repo:
            await self._on_new_policy(before, cast("Commit", repo.head.commit))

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


@asynccontextmanager
async def _running(source: _Source) -> AsyncGenerator[LoopClock]:
    """``source`` runs, and its first check has ended; the clock its waits read."""
    clock = LoopClock()
    await source.run()
    try:
        await _checked(source, 1)
        yield clock
    finally:
        await source.stop()


async def _until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(_MOMENT):
        while not condition():  # noqa: ASYNC110  # the source sets no event for what is awaited
            await asyncio.sleep(0.01)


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
        await asyncio.sleep(0.05)

    assert source.checks == 1
    assert source.told == [(before.hexsha, _head(clone).hexsha)]


@pytest.mark.asyncio
async def test_with_polling_on_a_source_checks_at_every_interval(clone: Path) -> None:
    source = _Source(clone, polling_interval=600)

    async with _running(source) as clock:
        for checks in (2, 3):
            clock.advance(590)
            await asyncio.sleep(0.05)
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
                await asyncio.sleep(0.05)
                assert source.checks == failed
                clock.advance(longest / 2 + 1)
                await _checked(source, failed + 1)

            source.down = False
            clock.advance(MAX_RETRY_WAIT_SECONDS)
            await _checked(source, 9)
            clock.advance(_AN_HOUR / 2)
            await asyncio.sleep(0.05)

    assert source.checks == 9
    assert len(source.told) == 1
    (error,) = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert "the remote is down" in error["message"]
    assert error["exception"] is None
    assert len(_lines(logs, "INFO", "works again")) == 1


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
async def test_an_update_that_was_not_told_is_told_with_the_next_one(clone: Path) -> None:
    source = _Source(clone)
    known = _head(clone)
    async with _running(source):
        source.refuse_updates = True
        source.pushed = ["second"]
        with pytest.raises(OSError, match="could not be told"):
            await source.check_for_changes()
        source.refuse_updates = False
        source.pushed = ["third"]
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
async def test_a_clone_that_the_first_load_made_is_not_told(tmp_path: Path) -> None:
    """Every client asks for the policy when it connects; what the checks bring later is told."""
    path = tmp_path / "clone"

    class _Cloned(_Source):
        @override
        async def get_initial_policy_state_from_remote(self) -> None:
            Repo.init(path).close()
            _commit(path, "first")

    source = _Cloned(path)

    async with _running(source):
        assert source.told == []
        known = _head(path)
        source.pushed = ["second"]
        await source.check_for_changes()

    assert source.told == [(known.hexsha, _head(path).hexsha)]


@pytest.mark.parametrize("record", ["1" * 40, ""], ids=["a commit git's gc removed", "cut short"])
@pytest.mark.parametrize("pushed", [[], ["second"]], ids=["nothing new", "a new commit"])
@pytest.mark.asyncio
async def test_after_a_record_the_clone_cannot_follow_the_whole_policy_is_told(
    clone: Path, record: str, pushed: list[str]
) -> None:
    source = _Source(clone)
    async with _running(source):
        pass
    (clone / ".git" / "opal-last-told").write_text(record)
    later = _Source(clone)
    later.pushed = list(pushed)

    async with _running(later):
        pass

    head = _head(clone).hexsha
    assert later.told == [(head, head)]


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
async def test_a_record_that_cannot_be_kept_fails_the_checks_and_not_the_start(clone: Path) -> None:
    """The disk is full, say: the clone is served, and the checks go on until it has room."""
    in_the_way = clone / ".git" / "opal-last-told"
    in_the_way.mkdir()
    source = _Source(clone)
    with capture_records() as logs:
        await source.run()
        try:
            await _until(lambda: _lines(logs, "ERROR", "Is a directory"))
            in_the_way.rmdir()
            source.pushed = ["second"]
            await source.check_for_changes()
        finally:
            await source.stop()

    assert len(source.told) == 1
