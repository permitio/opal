"""A scope git op whose first git is slow starts over once, on a new connection.

A connection to a git host can crawl: git goes on, slowly, until its timeout.
The first git of an op therefore gets a share of the timeout
(SCOPES_GIT_FIRST_TRY_SHARE); past it git is stopped and runs once more, with
the whole timeout. It stays one op: its clone's lock is held throughout, what
the first git left is removed before the second starts, and only the second
one's end counts as the op's.

Real git, against a local ``git http-backend`` that stops in the middle of a
pack. The timeouts are of an hour, and run out only when a test moves the
loop's clock (LoopClock).
"""

import asyncio
import math
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from opal_common.git_utils.kill_leftovers import partial_downloads
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli, git_fetcher, source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    CloneTooLargeError,
    GitCliBusyError,
    GitCliTimeoutError,
    cli_clone,
    cli_fetch,
    first_try_seconds,
    validate_git_cli_settings,
)
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    cli_op_bound,
    cli_ops_past_bound,
    hung_marker_dir,
    run_git_cli_op,
)
from opal_server.source_trouble import TroubleKind
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import (
    clone_at,
    fresh_fetcher_state,
    git_op_failures,
    git_source,
    out_of_reach,
    remote_refs,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_TIMEOUT = 3600.0
_FIRST_TRY = _TIMEOUT / 4
_STARTED_OVER = "opal_server.scopes.git_ops_started_over"
_MASTER = "refs/remotes/origin/master"

type _Emitted = list[tuple[str, dict[str, str] | None]]


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.25)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", True)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 30.0)


@pytest.fixture
def log() -> Iterator[CapturedRecords]:
    with capture_records() as captured:
        yield captured


def _info(log: CapturedRecords, kind: str) -> list[str]:
    """What a deployed server logs at INFO of the first and the second try of an op."""
    lines = starting_with(log.deployed, f"git {kind} ")
    return [
        r["message"]
        for r in lines
        if r["level"].name == "INFO" and (" first try" in r["message"] or "over" in r["message"])
    ]


async def _until(predicate: Callable[[], object], seconds: float = 30.0) -> None:
    """Bounded poll for a condition another thread or process sets, on the wall clock."""
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.01)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


class _Remote:
    """A repository whose server stops in the middle of a pack until ``answer`` is called."""

    def __init__(self, server: GitHttpServer, origin: GitOrigin) -> None:
        self._server = server
        self._origin = origin
        self.url = server.url("repo.git")
        self.head = origin.commit("master", {"big.bin": os.urandom(1024 * 1024)})
        self.stall()

    def stall(self, after: int = 1024) -> None:
        self._server.stall_after = after
        self._server.stalled.clear()

    async def stalled(self) -> None:
        """Wait until a git waits for the rest of a pack, and forget that one did."""
        await _until(self._server.stalled.is_set)
        self._server.stalled.clear()

    def answer(self) -> None:
        self._server.stall_after = None


@pytest.fixture
def remote(git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]) -> _Remote:
    return _Remote(git_http, make_origin(git_http.root / "repo.git"))


class _Op:
    """A clone or a fetch of ``remote`` that runs, and what it told its caller."""

    def __init__(self, kind: str, remote: _Remote, git_origin: GitOrigin, base: Path) -> None:
        self.path = base / "clones" / "src"
        self.gone: list[bool | None] = []
        self.started = 0
        source = git_source(remote.url)
        if kind == "fetch":
            clone_at(self.path, git_origin.url, remote.url)
            op = partial(cli_fetch, self.path, "origin", source, prune=False)
        else:
            self.path.parent.mkdir(parents=True)
            op = partial(cli_clone, remote.url, self.path, source, remote="origin")
        self.task = asyncio.ensure_future(
            op(timeout=_TIMEOUT, on_gone=self.gone.append, on_started=self._git_started)
        )

    def _git_started(self) -> None:
        self.started += 1

    async def end(self) -> None:
        async with asyncio.timeout(30):
            await self.task

    def locked(self) -> bool:
        try:
            fd = git_cli.take_clone_lock(self.path)
        except GitCliBusyError:
            return True
        if fd is None:
            return True
        git_cli.drop_clone_lock(fd)
        return False

    def beside(self) -> list[str]:
        """What is in the clone's directory besides the clone and its lock."""
        kept = {self.path.name, git_cli.clone_lock_path(self.path).name}
        return sorted(p.name for p in self.path.parent.iterdir() if p.name not in kept)


type _Start = Callable[[str], _Op]


@pytest.fixture
def start(remote: _Remote, git_origin: GitOrigin, tmp_path: Path) -> _Start:
    return lambda kind: _Op(kind, remote, git_origin, tmp_path)


_KINDS = pytest.mark.parametrize("kind", ["fetch", "clone"])


class _Removal:
    """The removal between an op's two gits, held on its thread until ``go`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.begun, self.go = threading.Event(), threading.Event()
        # Whether a clone of the path was seen to be under way as the removal ended.
        self.clone_under_way: bool | None = None
        real = git_cli._left_to_start_over

        async def _held_back(op: git_cli._Op) -> bool:
            op.clean_to_start_over = partial(self._hold, op, op.clean_to_start_over)
            return await real(op)

        monkeypatch.setattr(git_cli, "_left_to_start_over", _held_back)

    def _hold(self, op: git_cli._Op, clean: Callable[[], bool] | None) -> bool:
        assert clean is not None
        self.begun.set()
        assert self.go.wait(30)
        clean_now = clean()
        self.clone_under_way = git_cli.clone_under_way(op.repo_path)
        return clean_now


@pytest.fixture
def removal(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Removal]:
    held = _Removal(monkeypatch)
    yield held
    held.go.set()


def _end_the_stops() -> None:
    """Cancel every stop that runs, as the end of the event loop does."""
    for stop in tuple(git_cli._background):
        stop.cancel()


@pytest.mark.asyncio
@_KINDS
async def test_a_git_past_its_first_try_starts_over_as_the_same_op(
    kind: str, start: _Start, remote: _Remote, emitted: _Emitted, log: CapturedRecords
) -> None:
    """The second git gets the commit, in a clone nothing else could touch between the two."""
    clock = LoopClock()
    op = start(kind)
    await remote.stalled()
    clock.advance(_FIRST_TRY - 60)
    await asyncio.sleep(0.05)
    assert op.started == 1
    clock.advance(60)
    await remote.stalled()  # the second git's, which waits for the rest of the pack too

    assert op.started == 2
    assert op.locked()
    assert op.gone == []
    downloads = [
        path
        for objects in op.path.parent.glob("*/.git/objects")
        for path in partial_downloads(objects)[0]
    ]
    assert len(downloads) <= 1, "what the first git was downloading is still there"

    # The connection is as slow as the first, and gets the rest within the timeout.
    clock.advance(_TIMEOUT - 60)
    await asyncio.sleep(0.05)
    assert not op.task.done()
    clock.advance(60)
    with pytest.raises(
        GitCliTimeoutError, match=f"exceeded {_TIMEOUT}s, after a first try of {_FIRST_TRY:g}s"
    ):
        await op.end()

    assert op.started == 2
    assert op.gone == [False]
    assert not op.locked()
    assert op.beside() == []
    assert [tags for metric, tags in emitted if metric == _STARTED_OVER] == [{"op": kind}]
    [line] = _info(log, kind)
    assert f" was not done after {_FIRST_TRY:g}s, its first try: stopped, " in line
    assert line.endswith(f"starting over on a new connection, with {_TIMEOUT:g}s")


@pytest.mark.asyncio
@_KINDS
@pytest.mark.parametrize("grace", [30.0, 0.0], ids=["sigterm", "sigkill"])
async def test_the_stops_of_a_source_that_keeps_failing_are_at_debug(
    kind: str, grace: float, start: _Start, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both tries run out as those of the source's last op did, whose failure was logged.

    Mutation: leaving one of the lines at INFO: that git starts over, how each
    of the two was stopped, or that what a fetch was downloading is removed.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", grace)
    remote.stall(after=512 * 1024)  # past what a connection holds: git writes part of the pack
    clock = LoopClock()
    op = start(kind)
    source_trouble.note_failure(op.path.name, TroubleKind.UNREACHABLE)

    async def downloads() -> None:
        await remote.stalled()
        if kind == "fetch":
            await _until(lambda: partial_downloads(op.path / ".git" / "objects")[0])

    with capture_records() as log:
        await downloads()
        clock.advance(_FIRST_TRY)
        await downloads()
        clock.advance(_TIMEOUT)
        with pytest.raises(GitCliTimeoutError):
            await op.end()

    assert len(starting_with(log.emitted, f"Stopped git {kind} ")) == 2
    assert len(starting_with(log.emitted, f"git {kind} ")) == 1
    # What a stopped clone was downloading goes with its directory.
    assert bool(starting_with(log.emitted, "Removed ")) is (kind == "fetch")
    assert [r["message"] for r in log.deployed] == []


@pytest.mark.asyncio
@_KINDS
async def test_a_new_connection_that_answers_ends_the_op_as_a_success(
    kind: str, start: _Start, remote: _Remote, log: CapturedRecords
) -> None:
    clock = LoopClock()
    op = start(kind)
    await remote.stalled()
    remote.answer()
    clock.advance(_FIRST_TRY)
    await op.end()

    assert op.gone == [True]
    assert op.started == 2
    assert remote_refs(op.path)[_MASTER] == remote.head
    assert _info(log, kind)[-1].endswith("s after it started over")
    assert not op.locked()
    assert op.beside() == []


@pytest.mark.asyncio
@_KINDS
async def test_a_git_done_within_its_first_try_runs_once(
    kind: str, start: _Start, remote: _Remote, emitted: _Emitted
) -> None:
    remote.answer()
    op = start(kind)
    await op.end()

    assert op.gone == [True]
    assert op.started == 1
    assert _STARTED_OVER not in [metric for metric, _tags in emitted]


@pytest.mark.asyncio
async def test_a_share_of_0_gives_git_the_whole_timeout_once(
    start: _Start, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.0)
    clock = LoopClock()
    op = start("fetch")
    await remote.stalled()
    clock.advance(_TIMEOUT - 60)
    await asyncio.sleep(0.05)
    assert not op.task.done()
    clock.advance(60)
    with pytest.raises(GitCliTimeoutError):
        await op.end()

    assert op.started == 1


@pytest.mark.asyncio
@_KINDS
async def test_an_op_cancelled_in_its_first_try_starts_no_other_git(
    kind: str, start: _Start, remote: _Remote
) -> None:
    LoopClock()
    op = start(kind)
    await remote.stalled()
    op.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await op.end()

    assert op.started == 1
    assert op.gone == [False]
    assert not op.locked()
    assert op.beside() == []


@pytest.mark.asyncio
@_KINDS
async def test_an_op_cancelled_between_its_two_gits_starts_no_other_git(
    kind: str, start: _Start, remote: _Remote, removal: _Removal
) -> None:
    """The cancel comes while what the first git left is removed: the op ends there.

    Mutation: leaving the op to its cancelled caller keeps the clone's lock for good.
    """
    clock = LoopClock()
    op = start(kind)
    await remote.stalled()
    clock.advance(_FIRST_TRY)
    await _until(removal.begun.is_set)
    op.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await op.end()
    assert op.gone == []
    assert op.locked()
    removal.go.set()
    await _until(lambda: git_cli.background_ops() == 0)

    assert op.started == 1
    assert op.gone == [False]
    assert not op.locked()
    assert op.beside() == []


@pytest.mark.asyncio
@_KINDS
async def test_an_op_cancelled_as_its_removal_ends_starts_no_other_git(
    kind: str, start: _Start, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop has just left the op with its caller, which the cancel ends.

    Mutation: not finishing the op there keeps the clone's lock for good.
    """
    clock = LoopClock()
    op = start(kind)
    real = git_cli._left_to_start_over

    async def _cancelled_after(git_op: git_cli._Op) -> bool:
        kept = await real(git_op)
        op.task.cancel()
        return kept

    monkeypatch.setattr(git_cli, "_left_to_start_over", _cancelled_after)
    await remote.stalled()
    clock.advance(_FIRST_TRY)
    with pytest.raises(asyncio.CancelledError):
        await op.end()

    assert op.started == 1
    assert op.gone == [False]
    assert not op.locked()
    assert op.beside() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("share", [0.25, 0.0])
@_KINDS
async def test_a_loop_that_ends_as_git_is_stopped_ends_the_op(
    kind: str,
    share: float,
    start: _Start,
    remote: _Remote,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The end of the loop cancels the stop before its first step: git is killed all the same.

    Mutation: seeing to it in the stop's own task leaves git running, the lock held and
    the op's caller waiting for good.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", share)
    real = git_cli._background_stop

    def _cut_off(group: git_cli._Group, op: git_cli._Op) -> asyncio.Future[bool]:
        stopped = real(group, op)
        _end_the_stops()
        return stopped

    clock = LoopClock()
    op = start(kind)
    await remote.stalled()
    monkeypatch.setattr(git_cli, "_background_stop", _cut_off)
    clock.advance(_FIRST_TRY if share else _TIMEOUT)
    with pytest.raises(asyncio.CancelledError):
        await op.end()

    assert op.started == 1
    assert op.gone == [None]
    # git holds the lock too, for as long as it lives.
    await _until(lambda: not op.locked())


@pytest.mark.asyncio
@_KINDS
async def test_a_loop_that_ends_between_the_two_gits_keeps_the_lock_for_the_removal(
    kind: str, start: _Start, remote: _Remote, removal: _Removal
) -> None:
    """Another process may take the clone only once nothing removes files in it any more."""
    clock = LoopClock()
    op = start(kind)
    await remote.stalled()
    clock.advance(_FIRST_TRY)
    await _until(removal.begun.is_set)
    _end_the_stops()
    with pytest.raises(asyncio.CancelledError):
        await op.end()

    assert op.gone == [None]
    assert op.locked()
    removal.go.set()
    await _until(lambda: not op.locked())


@pytest.mark.asyncio
async def test_a_clone_is_under_way_all_through_its_start_over(
    start: _Start, remote: _Remote, removal: _Removal
) -> None:
    """A bundle request held for the clone goes on waiting for it."""
    clock = LoopClock()
    op = start("clone")
    await remote.stalled()
    remote.answer()
    clock.advance(_FIRST_TRY)
    removal.go.set()
    await op.end()

    assert op.started == 2
    assert removal.clone_under_way is True


@pytest.mark.asyncio
async def test_a_clone_cancelled_as_its_directory_is_made_leaves_none(
    start: _Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock is held until the directory is there, and gone again."""
    making, go = threading.Event(), threading.Event()
    real = git_cli._make_clone_dir

    def _held(repo_path: Path, new_dir: Path) -> None:
        making.set()
        assert go.wait(30)
        real(repo_path, new_dir)

    monkeypatch.setattr(git_cli, "_make_clone_dir", _held)
    op = start("clone")
    await _until(making.is_set)
    op.task.cancel()
    await asyncio.sleep(0.05)
    assert op.gone == []
    assert op.locked()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await op.end()

    assert op.started == 0
    assert op.gone == [False]
    assert not op.locked()
    assert op.beside() == []


@pytest.mark.asyncio
async def test_no_other_git_starts_beside_one_that_outlives_its_stop(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The op ends as at its timeout, and keeps its clone until that git exits."""
    shims, started, release = tmp_path / "bin", tmp_path / "moved", tmp_path / "release"
    shims.mkdir()
    ssh = shims / "ssh"
    ssh.write_text(f"#!/bin/sh\n{out_of_reach(started, release)}\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.3)
    clone = tmp_path / "clones" / "src"
    clone_at(clone, git_origin.url, "ssh://git@127.0.0.1:1/survivor.git")
    gone: list[bool | None] = []
    starts: list[float] = []
    clock = LoopClock()
    try:
        op = asyncio.ensure_future(
            cli_fetch(
                clone,
                "origin",
                git_source(git_origin.url),
                prune=False,
                timeout=_TIMEOUT,
                on_gone=gone.append,
                on_started=lambda: starts.append(clock.time()),
            )
        )
        await _until(started.exists)
        clock.advance(_FIRST_TRY)
        with pytest.raises(GitCliTimeoutError, match=f"exceeded {_FIRST_TRY}s"):
            async with asyncio.timeout(30):
                await op
        assert gone == []
        assert len(starts) == 1
    finally:
        release.touch()
    await _until(lambda: gone == [False])


@pytest.mark.asyncio
@_KINDS
async def test_no_other_git_starts_when_the_first_ones_stop_failed(
    kind: str, start: _Start, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing says that git is gone: the op ends as at its timeout."""
    clock = LoopClock()
    op = start(kind)
    await remote.stalled()

    async def _broken(*_args: object) -> bool:
        msg = "the stop failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(git_cli, "_stop", _broken)
    clock.advance(_FIRST_TRY)
    with pytest.raises(GitCliTimeoutError, match=f"exceeded {_FIRST_TRY}s$"):
        await op.end()

    assert op.started == 1
    assert op.gone == [False]
    # git holds the lock too, for as long as it lives.
    await _until(lambda: not op.locked())


@pytest.mark.asyncio
async def test_a_second_git_is_held_to_the_clone_size_limit(
    start: _Start, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 500_000)
    monkeypatch.setattr(git_cli, "_DISK_POLL_SECONDS", 0.02)
    clock = LoopClock()
    op = start("clone")
    await remote.stalled()
    remote.stall(after=900_000)
    clock.advance(_FIRST_TRY)
    with pytest.raises(CloneTooLargeError):
        await op.end()

    assert op.started == 2
    assert op.gone == [False]
    assert not op.locked()
    assert op.beside() == []


@pytest.mark.asyncio
async def test_the_fetch_past_a_ref_clash_does_not_start_over(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is the op's last git, with what is left of the timeout."""
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("release", {"a": b"1"})
    url = git_http.url("repo.git")
    clone = tmp_path / "clones" / "src"
    clone_at(clone, url, url)
    origin.delete("release")
    origin.commit("release/1.0", {"big": os.urandom(200_000)})
    real = git_cli._RefClash.second_refspecs

    def _then_stall(clash: git_cli._RefClash, asked: Sequence[str]) -> Sequence[str]:
        origin.commit("release/1.0", {"big": os.urandom(300_000)})
        git_http.stalled.clear()
        git_http.stall_after = 1024
        return real(clash, asked)

    monkeypatch.setattr(git_cli._RefClash, "second_refspecs", _then_stall)
    limits: list[float | None] = []
    waited = git_cli._wait_for_group

    async def _noting(*args: Any, limit: float | None, **kwargs: Any) -> bool:
        limits.append(limit)
        return await waited(*args, limit=limit, **kwargs)

    monkeypatch.setattr(git_cli, "_wait_for_group", _noting)
    clock = LoopClock()
    op = asyncio.ensure_future(
        cli_fetch(clone, "origin", git_source(url), prune=False, timeout=_TIMEOUT)
    )
    await _until(git_http.stalled.is_set)
    clock.advance(_TIMEOUT)
    with pytest.raises(GitCliTimeoutError):
        async with asyncio.timeout(30):
            await op

    first, second = limits
    assert first == _FIRST_TRY
    assert second is not None
    assert _TIMEOUT - 60 < second <= _TIMEOUT


@pytest.mark.asyncio
@_KINDS
async def test_no_other_git_starts_over_what_the_first_one_left(
    kind: str, start: _Start, remote: _Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What git left could not be removed: the op ends, for the next one to clean up."""
    monkeypatch.setattr(git_cli, "_empty_dir", lambda _path: False)
    monkeypatch.setattr(git_cli, "remove_kill_leftovers", lambda _path, **_kwargs: False)
    clock = LoopClock()
    op = start(kind)
    await remote.stalled()
    clock.advance(_FIRST_TRY)
    with pytest.raises(GitCliTimeoutError, match=f"exceeded {_FIRST_TRY}s$"):
        await op.end()

    assert op.started == 1
    assert op.gone == [False]
    assert not op.locked()


def test_a_clone_directory_is_emptied_and_kept(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    (clone / ".git" / "objects").mkdir(parents=True)
    (clone / ".git" / "HEAD").touch()
    (clone / "file").touch()
    (clone / "link").symlink_to(tmp_path)

    assert git_cli._empty_dir(clone)
    assert list(clone.iterdir()) == []
    assert tmp_path.is_dir()


def test_a_clone_directory_that_is_not_empty_afterwards_is_said_to_be_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not git_cli._empty_dir(tmp_path / "none")
    (tmp_path / "clone" / ".git").mkdir(parents=True)
    monkeypatch.setattr(git_cli, "remove_tree", lambda _path: False)
    assert not git_cli._empty_dir(tmp_path / "clone")


@pytest.mark.asyncio
async def test_a_sync_whose_fetch_started_over_is_neither_a_failure_nor_a_hang(
    remote: _Remote, tmp_path: Path, emitted: _Emitted
) -> None:
    """The first try backs nothing off, times no host out and marks no clone as hung."""
    remote.answer()
    fetcher = GitPolicyFetcher(tmp_path / "base", "scope-1", git_source(remote.url))
    await fetcher.fetch_and_notify_on_changes()
    remote.head = remote._origin.commit("master", {"big.bin": os.urandom(1024 * 1024)})
    remote.stall()
    clock = LoopClock()

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await remote.stalled()
    clock.advance(_FIRST_TRY)
    await remote.stalled()
    # Past the timeout from the first git's start, within it from the second's.
    clock.advance(_TIMEOUT - 60)
    await asyncio.sleep(0.05)
    assert not sync.done()
    assert [host for host, ops in git_fetcher._host_ops.items() if ops.unanswered] == []
    assert not hung_marker_dir(fetcher._repo_path).exists()

    remote.answer()
    sync.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sync
    await _until(lambda: git_cli.background_ops() == 0)
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetcher.make_bundle().hash == remote.head
    assert git_op_failures(emitted) == []
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff


@pytest.mark.asyncio
async def test_a_first_try_that_ends_near_the_timeout_times_no_host_out(
    remote: _Remote, tmp_path: Path, removal: _Removal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop of a long first try runs past the timeout, counted from the first git."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.99)
    remote.answer()
    fetcher = GitPolicyFetcher(tmp_path / "base", "scope-1", git_source(remote.url))
    await fetcher.fetch_and_notify_on_changes()
    remote.head = remote._origin.commit("master", {"big.bin": os.urandom(1024 * 1024)})
    remote.stall()
    clock = LoopClock()

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await remote.stalled()
    remote.answer()
    clock.advance(0.99 * _TIMEOUT)
    await _until(removal.begun.is_set)
    clock.advance(0.01 * _TIMEOUT + 1)
    await asyncio.sleep(0.05)
    assert [host for host, ops in git_fetcher._host_ops.items() if ops.unanswered] == []
    assert not hung_marker_dir(fetcher._repo_path).exists()

    removal.go.set()
    await sync
    assert fetcher.make_bundle().hash == remote.head


@pytest.mark.asyncio
async def test_an_op_whose_first_git_outlives_its_stop_is_marked_as_hung(tmp_path: Path) -> None:
    """Long before its timeout, and until that git is gone."""
    gone: list[Callable[[bool | None], None]] = []

    async def _op(
        *, on_gone: Callable[[bool | None], None], on_started: Callable[[], None]
    ) -> None:
        gone.append(on_gone)
        on_started()
        raise GitCliTimeoutError

    markers = tmp_path / "src.hung"
    with pytest.raises(GitCliTimeoutError):
        await run_git_cli_op(
            _op,
            timeout=_TIMEOUT,
            busy_key=f"hung-{time.monotonic_ns()}",
            marker_dir=markers,
            mark_when_hung=True,
        )
    await _until(lambda: markers.is_dir() and list(markers.iterdir()))
    gone[0](False)  # noqa: FBT003  # as git_cli calls it
    await _until(lambda: not markers.is_dir() or not list(markers.iterdir()))


@pytest.mark.asyncio
async def test_an_op_in_its_second_try_counts_as_stuck_only_past_the_bound_of_both(
    remote: _Remote, git_origin: GitOrigin, tmp_path: Path
) -> None:
    clone = tmp_path / "clones" / "src"
    clone_at(clone, git_origin.url, remote.url)
    clock = LoopClock()
    op = asyncio.ensure_future(
        run_git_cli_op(
            partial(
                cli_fetch,
                clone,
                "origin",
                git_source(remote.url),
                prune=False,
                timeout=_TIMEOUT,
            ),
            timeout=_TIMEOUT,
            busy_key=f"over-{time.monotonic_ns()}",
        )
    )
    await remote.stalled()
    first = time.monotonic()
    clock.advance(_FIRST_TRY)
    await remote.stalled()

    both = cli_op_bound(_TIMEOUT)
    one = _TIMEOUT + (both - _FIRST_TRY - _TIMEOUT) / 2
    assert cli_ops_past_bound(now=first + one) == 0
    assert cli_ops_past_bound(now=first + both) == 1
    op.cancel()
    with pytest.raises(asyncio.CancelledError):
        await op
    await _until(lambda: git_cli.background_ops() == 0)


@pytest.mark.parametrize(
    ("timeout", "share", "seconds"),
    [
        (120.0, 0.25, 30.0),
        (600.0, 0.25, 150.0),
        (120.0, 0.0, None),
        (0.0, 0.25, None),
        (-1.0, 0.25, None),
        (math.inf, 0.25, None),
    ],
)
def test_the_first_try_is_a_share_of_a_timeout_that_is_a_limit(
    timeout: float, share: float, seconds: float | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", share)
    assert first_try_seconds(timeout) == seconds


@pytest.mark.parametrize("share", [-0.1, 1.0, 2.0, math.nan, math.inf])
def test_the_server_does_not_start_with_a_share_that_is_none(
    share: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", share)
    with pytest.raises(ValueError, match="SCOPES_GIT_FIRST_TRY_SHARE"):
        validate_git_cli_settings()


@pytest.mark.parametrize("share", [0.0, 0.25, 0.99])
def test_the_server_starts_with_a_share_below_1(
    share: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", share)
    validate_git_cli_settings()


def test_an_op_may_live_for_both_its_tries_and_both_their_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one_try = _TIMEOUT + 0.5 + 30.0 + git_fetcher._CLI_OP_BOUND_SLACK_SECONDS
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.0)
    assert cli_op_bound(_TIMEOUT) == one_try
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.25)
    assert cli_op_bound(_TIMEOUT) == one_try + _FIRST_TRY + one_try - _TIMEOUT
