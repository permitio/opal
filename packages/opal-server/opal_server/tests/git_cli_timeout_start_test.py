"""A scope git op's timeout and its disk watch start with git.

What the watch compares the clone against (the clone's size on disk for
SCOPES_GIT_MAX_CLONE_BYTES, and what its objects directory holds) is read
before git starts, under the clone's lock. A slow read (a large clone, an
executor busy with other work) delays git's start; it never leaves git
running without its timeout or the watch. The op says when git started
(on_started), for what runs it to count the timeout from there too:
run_git_cli_op writes the hung-op marker and counts a timeout against the
source's host only once git has run past it, and counts an op as stuck
(cli_ops_past_bound) past its bound from its start, then from git's.
"""

import asyncio
import selectors
import shutil
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliTimeoutError, OnGone, cli_clone, cli_fetch
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    cli_op_bound,
    cli_ops_past_bound,
    hung_marker_dir,
    run_git_cli_op,
)
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import ManualClock, TimeWith
from opal_server.tests.git_clone import clone_at as _clone_at

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# An op's timeout: it runs out when the test moves the loop's clock (LoopClock).
_TIMEOUT = 3600.0


class _Listener:
    """A TCP endpoint on localhost that takes connections and never answers.

    It notes when the first one came.
    """

    def __init__(self) -> None:
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.0)
        self.port = self._sock.getsockname()[1]
        self.connected = threading.Event()
        self.connected_at = 0.0
        self._conns: list[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(self._sock, selectors.EVENT_READ)
            while not self._stop.is_set():
                if not selector.select(timeout=0.05):
                    continue
                try:
                    conn, _ = self._sock.accept()
                except OSError:
                    continue
                if not self.connected.is_set():
                    self.connected_at = time.monotonic()
                    self.connected.set()
                self._conns.append(conn)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)
        for conn in self._conns:
            conn.close()
        self._sock.close()


@pytest.fixture
def listener() -> Iterator[_Listener]:
    server = _Listener()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 1024**3)


class _SizeRead:
    """The read of a clone's size, held until the test sets ``go``.

    It says whether one has begun, and when each ended.
    """

    def __init__(self) -> None:
        self.begun = threading.Event()
        self.go = threading.Event()
        self.ended: list[float] = []


def _hold_size_reads(monkeypatch: pytest.MonkeyPatch) -> _SizeRead:
    """From now on each read of a clone's size waits for the test."""
    real = git_cli.git_dir_bytes
    read = _SizeRead()

    def _held(git_dir: Path) -> int:
        read.begun.set()
        read.go.wait(30)
        size = real(git_dir)
        read.ended.append(time.monotonic())
        return size

    monkeypatch.setattr(git_cli, "git_dir_bytes", _held)
    return read


@pytest.fixture
def size_read(monkeypatch: pytest.MonkeyPatch) -> Iterator[_SizeRead]:
    """The read of a clone's size waits for the test (_SizeRead)."""
    read = _hold_size_reads(monkeypatch)
    yield read
    read.go.set()


async def _until(predicate: Callable[[], object], seconds: float = 30.0) -> None:
    """Bounded poll for a condition another thread or process sets.

    The bound is on the wall clock: the tests move the loop's clock.
    """
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.01)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


async def _pass(clock: LoopClock, seconds: float) -> None:
    """Let ``seconds`` go by on the loop's clock, and what they were the timeout of run."""
    clock.advance(seconds)
    await asyncio.sleep(0.01)  # a timer that ran out by now runs before this one


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData())


@pytest.mark.asyncio
async def test_git_runs_no_longer_than_its_timeout_however_long_the_size_read_takes(
    git_origin: GitOrigin, tmp_path: Path, listener: _Listener, size_read: _SizeRead
) -> None:
    """Git, started after a size read longer than the timeout, runs its whole timeout.

    The read takes longer than the timeout; git, started after it, runs until
    the timeout has passed once more.

    Mutation: counting the timeout from before the read stops git as it
    starts; not stopping git at it leaves the op running.
    """
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{listener.port}/x.git")
    clock = LoopClock()
    started: list[float] = []

    fetch = asyncio.ensure_future(
        cli_fetch(
            clone,
            "origin",
            _source(git_origin.url),
            prune=False,
            timeout=_TIMEOUT,
            on_started=lambda: started.append(time.monotonic()),
        )
    )
    await _until(size_read.begun.is_set)
    await _pass(clock, 2 * _TIMEOUT)
    assert started == []
    assert not fetch.done()
    size_read.go.set()
    await _until(listener.connected.is_set)
    await _pass(clock, _TIMEOUT - 60)
    assert not fetch.done()
    await _pass(clock, 60)
    with pytest.raises(GitCliTimeoutError):
        async with asyncio.timeout(30):
            await fetch

    # Nothing git downloaded went uncounted: the watch counts from a read that
    # was over before git reached its remote.
    assert size_read.ended
    assert size_read.ended[0] <= listener.connected_at
    # The op said so once git started: after the read, before git's remote.
    assert len(started) == 1
    assert size_read.ended[0] <= started[0] <= listener.connected_at


@pytest.mark.asyncio
async def test_a_clone_says_once_when_git_starts_after_the_size_read(
    git_origin: GitOrigin, tmp_path: Path, size_read: _SizeRead
) -> None:
    """A clone says, once, when git starts: after the read of the clone's size.

    What runs the op counts its timeout from git's start, as git's own
    timeout counts: a slow read never makes an op git ran within its timeout
    look hung there. A fetch says so in
    test_git_runs_no_longer_than_its_timeout_however_long_the_size_read_takes.

    Mutation: saying it as the op starts, before the read, fails it.
    """
    started: list[float] = []
    clone = tmp_path / "clones" / "src"
    clone.parent.mkdir(parents=True)

    cloning = asyncio.ensure_future(
        cli_clone(
            git_origin.url,
            clone,
            _source(git_origin.url),
            remote="origin",
            timeout=60,
            on_started=lambda: started.append(time.monotonic()),
        )
    )
    await _until(size_read.begun.is_set)
    assert started == []
    size_read.go.set()
    async with asyncio.timeout(30):
        await cloning

    assert len(started) == 1
    assert size_read.ended
    assert size_read.ended[0] <= started[0]


@pytest.mark.asyncio
async def test_an_op_cancelled_while_the_size_is_read_never_starts_git(
    git_origin: GitOrigin,
    tmp_path: Path,
    listener: _Listener,
    size_read: _SizeRead,
    git_groups: list[git_cli._Group],
) -> None:
    """The op lets go of the clone's lock, and no git was ever started.

    Mutation: going on to start git after the read, though cancelled, makes
    its process group.
    """
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{listener.port}/x.git")
    started: list[float] = []
    fetch = asyncio.ensure_future(
        cli_fetch(
            clone,
            "origin",
            _source(git_origin.url),
            prune=False,
            timeout=_TIMEOUT,
            on_started=lambda: started.append(time.monotonic()),
        )
    )
    await _until(size_read.begun.is_set)

    fetch.cancel()
    size_read.go.set()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(30):
            await fetch

    assert started == []
    assert git_groups == []
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None, "the op kept the clone's lock"
    git_cli.drop_clone_lock(fd)


@pytest.mark.asyncio
async def test_an_on_started_that_raises_stops_git_and_lets_go_of_the_clone(
    git_origin: GitOrigin, tmp_path: Path, listener: _Listener
) -> None:
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{listener.port}/x.git")

    def _broken() -> None:
        msg = "the caller broke"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="the caller broke"):
        await cli_fetch(
            clone,
            "origin",
            _source(git_origin.url),
            prune=False,
            timeout=60,
            on_started=_broken,
        )

    fd = git_cli.take_clone_lock(clone)
    assert fd is not None, "git still holds the clone's lock"
    git_cli.drop_clone_lock(fd)


# --- run_git_cli_op: the op's timeout counts from git's start ------------------


def _markers(marker_dir: Path) -> list[str]:
    """The hung-op markers in ``marker_dir``, once each one being written is."""
    for thread in threading.enumerate():
        if thread.name == "opal-git-hung-marker":
            thread.join(30)
    return [p.name for p in marker_dir.iterdir()] if marker_dir.is_dir() else []


def _remote_head(clone: Path) -> str:
    repo = pygit2.Repository(str(clone))
    try:
        return str(repo.references["refs/remotes/origin/master"].target)
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_scope_fetch_whose_git_ran_within_its_timeout_is_no_hang(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A size read longer than the fetch's timeout neither marks a hang nor times the host out.

    The fetch's timeout counts from git's start (on_started), as git's own
    does: a read of the clone's size longer than the timeout neither marks
    the clone hung nor counts a timeout against its host.

    Mutation: arming run_git_cli_op's timer as the op starts, before the
    read, writes the marker and leaves the host one timeout unanswered.
    """
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    origin = make_origin(git_http.root / "repo.git")
    source = _source(git_http.url("repo.git"))
    base = tmp_path / "base"
    fetcher = GitPolicyFetcher(base, "scope-a", source)
    await fetcher.fetch_and_notify_on_changes()  # clones, reading at full speed
    clone = GitPolicyFetcher.repo_clone_path(base, source)
    head = origin.commit("master")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", True)
    # As in a server that did not fetch this clone before: its size has to be read.
    git_cli.forget_clone_size(clone)
    size_read = _hold_size_reads(monkeypatch)
    clock = LoopClock()

    def _hangs() -> tuple[list[str], list[str]]:
        unanswered = sorted(
            host for host, ops in git_fetcher_module._host_ops.items() if ops.unanswered
        )
        return _markers(hung_marker_dir(clone)), unanswered

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    try:
        await _until(size_read.begun.is_set)
        await _pass(clock, 2 * _TIMEOUT)
        during_the_read = _hangs()
    finally:
        size_read.go.set()
    async with asyncio.timeout(30):
        await sync

    assert _remote_head(clone) == head
    assert during_the_read == ([], []), "markers, hosts with a timeout"
    assert _hangs() == ([], []), "markers, hosts with a timeout"


class _GitOp:
    """A fake git op for run_git_cli_op, whose steps the test holds and releases.

    What it does before git (until
    ``start_git``) takes as long as the test wants, and its git runs until
    ``end`` (on_gone False, as a stopped git's, after ``raises``).
    ``begun`` is set once it runs.
    """

    def __init__(self, raises: BaseException | None = None) -> None:
        self.begun = asyncio.Event()
        self.start_git = asyncio.Event()
        self.started = asyncio.Event()
        self._end = asyncio.Event()
        self._raises = raises

    async def __call__(self, *, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        try:
            self.begun.set()
            await self.start_git.wait()
            on_started()
            self.started.set()
            await self._end.wait()
            if self._raises is not None:
                raise self._raises
        finally:
            on_gone(self._raises is None)

    def end(self) -> None:
        self.start_git.set()
        self._end.set()


@pytest.mark.asyncio
async def test_a_git_past_its_timeout_counted_from_its_start_is_marked_and_timed_out(
    tmp_path: Path,
) -> None:
    """What runs before git took longer than the timeout; git then runs past it too.

    The marker is written, and the op counts as timed out for its host, a timeout after git started,
    not before.

    Mutation: arming the timer as the op starts writes the marker before git
    started.
    """
    host = "slow.example.test"
    markers = tmp_path / "src.hung"
    clock = LoopClock()
    op = _GitOp(raises=GitCliTimeoutError(f"git ran past its timeout of {_TIMEOUT}s"))
    running = asyncio.ensure_future(
        run_git_cli_op(
            op,
            timeout=_TIMEOUT,
            busy_key=f"late-{time.monotonic_ns()}",
            marker_dir=markers,
            mark_when_hung=True,
            hosts=(host,),
        )
    )
    try:
        await op.begun.wait()
        await _pass(clock, 2 * _TIMEOUT)
        assert _markers(markers) == [], "marked before git started"
        op.start_git.set()
        await op.started.wait()
        await _pass(clock, _TIMEOUT - 60)
        assert _markers(markers) == [], "marked before git's timeout"
        assert git_fetcher_module._host_ops[host].unanswered == 0
        await _pass(clock, 60)
        assert len(_markers(markers)) == 1
        assert git_fetcher_module._host_ops[host].unanswered == 1
    finally:
        op.end()
        with pytest.raises(GitCliTimeoutError):
            await running


@pytest.mark.asyncio
async def test_an_op_hung_before_git_starts_counts_as_stuck_past_its_bound() -> None:
    op = _GitOp()
    running = asyncio.ensure_future(
        run_git_cli_op(op, timeout=_TIMEOUT, busy_key=f"pre-{time.monotonic_ns()}")
    )
    try:
        await op.begun.wait()
        past = time.monotonic() + cli_op_bound(_TIMEOUT) + 0.5
        assert cli_ops_past_bound(now=past) == 1
    finally:
        op.end()
        await running
    assert cli_ops_past_bound(now=time.monotonic() + 10**6) == 0


@pytest.mark.asyncio
async def test_once_git_starts_an_op_counts_as_stuck_only_past_its_bound_from_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An op whose git started late counts as stuck only past its bound from git's start.

    Mutation: leaving the op's deadline at its start counts a git that
    started late as stuck within its bound.
    """
    op = _GitOp()
    clock = ManualClock()
    monkeypatch.setattr(git_fetcher_module, "time", TimeWith(clock))
    running = asyncio.ensure_future(
        run_git_cli_op(op, timeout=_TIMEOUT, busy_key=f"post-{time.monotonic_ns()}")
    )
    try:
        await op.begun.wait()
        stuck_at = clock.now + cli_op_bound(_TIMEOUT)
        clock.now += 60
        op.start_git.set()
        await op.started.wait()
        assert cli_ops_past_bound(now=stuck_at + 1) == 0
        assert cli_ops_past_bound(now=stuck_at + 60 + 1) == 1
    finally:
        op.end()
        await running
