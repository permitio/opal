"""git in the policy repository's clone (CloneGit), with a ``git`` of the test's own on PATH.

Its process group, its limit, its stop, and what is left in the clone after one.
"""

import asyncio
import math
import os
import subprocess
import time
import tracemalloc
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from git import GitCommandError, GitError
from opal_common.git_utils import clone_git
from opal_common.git_utils.clone_git import CloneGit, GitTimeoutError
from opal_common.git_utils.process_group import _STDERR_TAIL_BYTES, live_members
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import loop_turns

_SETTING = "OPAL_A_TIMEOUT"
_AN_HOUR = 3600


class _StillClock:
    """``time`` for clone_git, whose ``monotonic`` stands still until the test sets ``now``."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


async def _until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.01)


class _FakeGit:
    """A ``git`` first on PATH that runs a script of the test's."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._started = folder / "started"

    def runs(self, script: str) -> None:
        """Have git run ``script`` (sh), once it has written its process group down."""
        executable = self._folder / "git"
        # Its parent is the sh that leads the group.
        executable.write_text(
            f'#!/bin/sh\necho "$PPID" > "{self._started}.new"\n'
            f'mv "{self._started}.new" "{self._started}"\n{script}\n'
        )
        executable.chmod(0o755)

    @property
    def group(self) -> int | None:
        """The process group of the git that ran last, None before the first."""
        return int(self._started.read_text()) if self._started.exists() else None

    async def starts(self) -> int:
        """Wait until git runs; its process group."""
        await _until(self._started.exists)
        group = self.group
        assert group is not None
        return group


@pytest.fixture
def fake_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeGit:
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return _FakeGit(folder)


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    (clone / ".git" / "refs" / "remotes" / "origin").mkdir(parents=True)
    return clone


def _locks(clone: Path) -> list[Path]:
    return [
        clone / ".git" / "index.lock",
        clone / ".git" / "refs" / "remotes" / "origin" / "master.lock",
    ]


def _makes(locks: list[Path]) -> str:
    """Their dates are long past, as on a volume whose clock is behind."""
    return "\n".join(f'touch -t 200001010000 "{lock}"' for lock in locks)


def _fetch(git: CloneGit, timeout: float = 0) -> Callable[[], None]:
    return partial(git.run, "fetch", timeout=timeout, timeout_setting=_SETTING)


def test_git_gets_no_opal_setting_from_the_environment(
    fake_git: _FakeGit, clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPAL's settings hold its secrets; git, and what it runs, needs none of them.

    It gets the rest of the environment, and what the caller gives it.
    """
    monkeypatch.setenv("OPAL_AUTH_MASTER_TOKEN", "master")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com")
    seen = tmp_path / "seen"
    fake_git.runs(f'env > "{seen}"')

    CloneGit(clone).run("fetch", env={"OPAL_GIT_CREDENTIAL_HOST": "git.example.com"})

    variables = seen.read_text().splitlines()
    assert "HTTPS_PROXY=http://proxy.example.com" in variables
    assert [v for v in variables if v.startswith("OPAL_")] == [
        "OPAL_GIT_CREDENTIAL_HOST=git.example.com"
    ]


#: 20 MB of what a remote has git write to stderr, with --quiet too.
_THE_REMOTE_TALKS = "yes 'remote: welcome to this git server' | head -c 20000000 >&2"


@contextmanager
def _little_memory() -> Generator[None]:
    """Fail when the test's process takes more than a small part of those 20 MB."""
    tracemalloc.start()
    try:
        yield
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 5_000_000


@pytest.mark.asyncio
async def test_a_git_past_its_limit_is_stopped_with_the_processes_it_started(
    fake_git: _FakeGit, clone: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = _StillClock()
    monkeypatch.setattr(clone_git, "time", clock)
    ready = tmp_path / "ready"
    fake_git.runs(f'/bin/sleep 300 &\n: > "{ready}"\nwait')
    git = CloneGit(clone)
    fetch = asyncio.create_task(git.in_thread(_fetch(git, timeout=_AN_HOUR)))
    await _until(ready.exists)

    clock.now = math.inf  # past the limit, also if the thread reads the clock first only now
    async with asyncio.timeout(30):
        with pytest.raises(GitTimeoutError, match=f"fetch .* {_AN_HOUR} seconds .* {_SETTING}"):
            await fetch

    group = fake_git.group
    assert group is not None
    assert not live_members(group)


@pytest.mark.asyncio
async def test_the_locks_of_a_git_that_had_to_be_killed_are_removed(
    fake_git: _FakeGit, clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This git ignores the SIGTERM, on which git removes them; left, they fail every later one."""
    monkeypatch.setattr(clone_git, "_TERM_GRACE_SECONDS", 0.2)
    locks = _locks(clone)
    fake_git.runs(f"trap '' TERM\n{_makes(locks)}\nexec /bin/sleep 300")
    git = CloneGit(clone)
    fetch = asyncio.create_task(git.in_thread(_fetch(git)))
    group = await fake_git.starts()

    await _until(lambda: all(lock.exists() for lock in locks))

    with capture_records() as captured:
        fetch.cancel()
        async with asyncio.timeout(30):
            with pytest.raises(asyncio.CancelledError):
                await fetch

    assert any("sending SIGKILL" in r["message"] for r in captured.deployed)
    assert not live_members(group)
    assert [lock for lock in locks if lock.exists()] == []

    fake_git.runs("exit 0")
    await git.in_thread(_fetch(git, timeout=30))


@pytest.mark.asyncio
async def test_the_locks_of_a_git_that_something_else_killed_are_removed(
    fake_git: _FakeGit, clone: Path
) -> None:
    """The kernel, out of memory, say."""
    locks = _locks(clone)
    fake_git.runs(f"{_makes(locks)}\nkill -KILL $$")
    git = CloneGit(clone)

    with pytest.raises(GitCommandError):
        await git.in_thread(_fetch(git))

    assert [lock for lock in locks if lock.exists()] == []


@pytest.mark.asyncio
async def test_a_git_that_fails_leaves_no_partial_pack_and_the_lock_it_found(
    fake_git: _FakeGit, clone: Path
) -> None:
    """A cut connection, say: each try would leave one more. The lock is not this git's."""
    pack = clone / ".git" / "objects" / "pack" / "tmp_pack_Ab12Cd"
    pack.parent.mkdir(parents=True)
    lock = clone / ".git" / "index.lock"
    lock.touch()
    fake_git.runs(f": > '{pack}'\nexit 128")
    git = CloneGit(clone)

    with pytest.raises(GitCommandError):
        await git.in_thread(_fetch(git))

    assert not pack.exists()
    assert lock.exists()


@pytest.mark.asyncio
async def test_a_failed_git_raises_what_it_said(fake_git: _FakeGit, clone: Path) -> None:
    fake_git.runs("echo 'fatal: no such branch' >&2\nexit 128")
    git = CloneGit(clone)

    with pytest.raises(GitCommandError, match="no such branch") as failed:
        await git.in_thread(_fetch(git, timeout=30))

    assert failed.value.status == 128


@pytest.mark.asyncio
async def test_however_much_the_remote_writes_the_error_holds_the_end_of_it(
    fake_git: _FakeGit, clone: Path
) -> None:
    """Git's own error is there."""
    fake_git.runs(f"{_THE_REMOTE_TALKS}\necho >&2\necho 'fatal: no such branch' >&2\nexit 128")
    git = CloneGit(clone)

    with _little_memory(), pytest.raises(GitCommandError, match="no such branch") as failed:
        await git.in_thread(_fetch(git))

    assert len(str(failed.value)) < 20_000


@pytest.mark.asyncio
async def test_the_error_holds_no_part_of_a_line_that_is_cut(
    fake_git: _FakeGit, clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redaction finds a URL's credentials by the whole URL.

    The line's start fills what is kept of git's stderr; its end comes in a later read.
    """
    start_read = tmp_path / "start-read"
    wait_for_end = clone_git.wait_for_end

    def reading(proc: subprocess.Popen[bytes], timeout: float, stderr: bytearray) -> bool:
        ended = wait_for_end(proc, timeout, stderr)
        if len(stderr) == _STDERR_TAIL_BYTES:
            start_read.touch()
        return ended

    monkeypatch.setattr(clone_git, "wait_for_end", reading)
    fake_git.runs(
        f"head -c {_STDERR_TAIL_BYTES} /dev/zero | tr '\\0' 'x' >&2\n"
        f'while [ ! -e "{start_read}" ]; do /bin/sleep 0.01; done\n'
        "echo 'the-end-of-the-line' >&2\necho 'fatal: no such branch' >&2\nexit 128"
    )
    git = CloneGit(clone)

    async with asyncio.timeout(30):
        with pytest.raises(GitCommandError, match="no such branch") as failed:
            await git.in_thread(_fetch(git))

    assert "the-end-of-the-line" not in str(failed.value)


@pytest.mark.asyncio
async def test_a_git_that_is_stopped_while_the_remote_writes_takes_no_memory(
    fake_git: _FakeGit, clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A guard: no SIGKILL cuts git short before it has written all of it.
    monkeypatch.setattr(clone_git, "_TERM_GRACE_SECONDS", 30.0)
    ready = tmp_path / "ready"
    fake_git.runs(
        f'trap "{_THE_REMOTE_TALKS}; exit 1" TERM\n: > "{ready}"\nwhile :; do /bin/sleep 0.05; done'
    )
    git = CloneGit(clone)
    fetch = asyncio.create_task(git.in_thread(_fetch(git)))
    await _until(ready.exists)

    with _little_memory():
        fetch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await fetch


@pytest.mark.asyncio
async def test_a_process_that_outlives_the_git_that_started_it_is_killed(
    fake_git: _FakeGit, clone: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Git ends on the SIGTERM, which the helper it started ignores, with its stderr elsewhere."""
    monkeypatch.setattr(clone_git, "_TERM_GRACE_SECONDS", 0.5)
    ready = tmp_path / "ready"
    fake_git.runs(f"(trap '' TERM; : > \"{ready}\"; exec /bin/sleep 300) 2>/dev/null &\nwait")
    git = CloneGit(clone)
    fetch = asyncio.create_task(git.in_thread(_fetch(git)))
    group = await fake_git.starts()
    await _until(ready.exists)

    fetch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fetch

    assert not live_members(group)


@pytest.mark.asyncio
async def test_a_cancelled_caller_ends_once_its_git_is_gone(
    fake_git: _FakeGit, clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone is in use until then, also when the caller is cancelled again meanwhile.

    git here takes the SIGTERM, and ends only once the test lets it.
    """
    # A guard: no SIGKILL ends git before the test lets it.
    monkeypatch.setattr(clone_git, "_TERM_GRACE_SECONDS", 30.0)
    told, release = tmp_path / "told", tmp_path / "release"
    fake_git.runs(
        f'trap \': > "{told}"\' TERM\nwhile [ ! -e "{release}" ]; do /bin/sleep 0.05; done'
    )
    git = CloneGit(clone)
    fetch = asyncio.create_task(git.in_thread(_fetch(git)))
    group = await fake_git.starts()

    fetch.cancel()
    await _until(told.exists)
    fetch.cancel()
    await loop_turns()  # a second cancel that ended the caller would have by now
    ended_before_its_git = fetch.done()
    release.touch()
    async with asyncio.timeout(30):
        with pytest.raises(asyncio.CancelledError):
            await fetch

    assert not ended_before_its_git
    assert not live_members(group)

    fake_git.runs("exit 0")
    await git.in_thread(_fetch(git))


@pytest.mark.asyncio
async def test_no_git_runs_beside_one_that_outlived_its_kill(
    fake_git: _FakeGit, clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One stuck in I/O can still write in the clone; the next runs once it is gone.

    What it left is removed first. The stuck git is made up: no test can make
    a process that SIGKILL does not end.
    """
    stuck = True
    stop_group = clone_git.stop_group

    def _outlived(*args: Any, **kwargs: Any) -> bool:
        stop_group(*args, **kwargs)
        return False

    fake_git.runs("exec /bin/sleep 300")
    git = CloneGit(clone)
    with monkeypatch.context() as patch:
        patch.setattr(clone_git, "stop_group", _outlived)
        with pytest.raises(GitTimeoutError):
            await git.in_thread(_fetch(git, timeout=0.5))
    monkeypatch.setattr(clone_git, "live_members", lambda _group: stuck)
    locks = _locks(clone)
    for lock in locks:
        lock.touch()
    fake_git.runs("exit 0")

    with pytest.raises(GitError, match="outlived its SIGKILL"):
        await git.in_thread(_fetch(git))
    kept = [lock for lock in locks if lock.exists()]
    stuck = False
    await git.in_thread(_fetch(git))

    assert kept == locks
    assert [lock for lock in locks if lock.exists()] == []
