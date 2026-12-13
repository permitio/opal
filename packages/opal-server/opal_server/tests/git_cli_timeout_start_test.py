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
from pathlib import Path
from typing import List, Optional

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliTimeoutError, cli_clone, cli_fetch
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    cli_op_bound,
    cli_ops_past_bound,
    hung_marker_dir,
    run_git_cli_op,
)
from opal_server.tests.git_clone import git_clone

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_TIMEOUT = 1.0
# How long the read of the clone's size takes here.
_SLOW_READ = 2.0
# git's stop once its timeout passes: SIGTERM, which a git waiting for its
# remote's answer exits on (SCOPES_GIT_CLI_KILL_GRACE, 0.5 here, is the most
# it gets), then the clean-up.
_STOP_MARGIN = 1.0


class _Listener:
    """A TCP endpoint on localhost that takes connections, never answers, and
    notes when the first one came."""

    def __init__(self) -> None:
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.setblocking(False)
        self.port = self._sock.getsockname()[1]
        self.connected = threading.Event()
        self.connected_at = 0.0
        self._conns: List[socket.socket] = []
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
def listener():
    server = _Listener()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 1024**3)


def _slow_size_reads(monkeypatch) -> List[float]:
    """From now on the read of a clone's size takes _SLOW_READ seconds; when
    each read ended."""
    real = git_cli.git_dir_bytes
    ended: List[float] = []

    def _slow(git_dir: Path) -> int:
        time.sleep(_SLOW_READ)
        size = real(git_dir)
        ended.append(time.monotonic())
        return size

    monkeypatch.setattr(git_cli, "git_dir_bytes", _slow)
    return ended


@pytest.fixture
def slow_size_read(monkeypatch) -> List[float]:
    """The read of a clone's size takes _SLOW_READ seconds; when each read
    ended."""
    return _slow_size_reads(monkeypatch)


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )


def _clone_at(path: Path, origin_url: str, url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    git_clone(origin_url, path)
    repo = pygit2.Repository(str(path))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_git_runs_no_longer_than_its_timeout_however_long_the_size_read_takes(
    git_origin, tmp_path, listener, slow_size_read
):
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{listener.port}/x.git")

    started: List[float] = []

    with pytest.raises(GitCliTimeoutError):
        await cli_fetch(
            clone,
            "origin",
            _source(git_origin.url),
            prune=False,
            timeout=_TIMEOUT,
            on_started=lambda: started.append(time.monotonic()),
        )
    stopped_at = time.monotonic()

    assert listener.connected.is_set(), "git never reached its remote"
    ran = stopped_at - listener.connected_at
    assert ran < _TIMEOUT + _STOP_MARGIN, (
        f"git ran {ran:.2f}s against a {_TIMEOUT}s timeout"
    )
    # Nothing git downloaded went uncounted: the watch counts from a read that
    # was over before git reached its remote.
    assert slow_size_read and slow_size_read[0] <= listener.connected_at
    # The op said so once git started: after the read, before git's remote.
    assert len(started) == 1
    assert slow_size_read[0] <= started[0] <= listener.connected_at


@pytest.mark.parametrize("op", ["fetch", "clone"])
@pytest.mark.asyncio
async def test_an_op_says_once_when_git_starts_after_the_size_read(
    op, git_origin, tmp_path, slow_size_read
):
    """What runs the op counts its timeout from git's start, as git's own
    timeout counts: a slow read never makes an op git ran within its timeout
    look hung there.

    Mutation: saying it as the op starts, before the read, fails it.
    """
    started: List[float] = []
    clone = tmp_path / "clones" / "src"
    source = _source(git_origin.url)
    if op == "fetch":
        _clone_at(clone, git_origin.url, git_origin.url)
        run = cli_fetch(
            clone,
            "origin",
            source,
            prune=False,
            timeout=60,
            on_started=lambda: started.append(time.monotonic()),
        )
    else:
        clone.parent.mkdir(parents=True)
        run = cli_clone(
            git_origin.url,
            clone,
            source,
            remote="origin",
            timeout=60,
            on_started=lambda: started.append(time.monotonic()),
        )

    await run

    assert len(started) == 1
    assert slow_size_read and slow_size_read[0] <= started[0]


@pytest.mark.asyncio
async def test_an_op_cancelled_while_the_size_is_read_never_starts_git(
    git_origin, tmp_path, listener, slow_size_read
):
    """The op lets go of the clone's lock, and git never reaches its remote."""
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{listener.port}/x.git")
    started: List[float] = []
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
    await asyncio.sleep(_SLOW_READ / 4)

    fetch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fetch

    assert not await asyncio.to_thread(listener.connected.wait, _TIMEOUT), "git ran"
    assert started == []
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None, "the op kept the clone's lock"
    git_cli.drop_clone_lock(fd)


@pytest.mark.asyncio
async def test_an_on_started_that_raises_stops_git_and_lets_go_of_the_clone(
    git_origin, tmp_path, listener
):
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{listener.port}/x.git")

    def _broken() -> None:
        raise RuntimeError("the caller broke")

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


class _MarkerWatch:
    """The names of the hung-op markers seen in a directory while it watches."""

    def __init__(self, marker_dir: Path) -> None:
        self._dir = marker_dir
        self.seen: List[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop.wait(0.01):
            try:
                names = [p.name for p in self._dir.iterdir()]
            except FileNotFoundError:
                continue
            self.seen.extend(name for name in names if name not in self.seen)

    def stop(self) -> List[str]:
        self._stop.set()
        self._thread.join(5)
        return self.seen


def _remote_head(clone: Path) -> str:
    repo = pygit2.Repository(str(clone))
    try:
        return str(repo.references["refs/remotes/origin/master"].target)
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_scope_fetch_whose_git_ran_within_its_timeout_is_no_hang(
    git_http, make_origin, tmp_path, monkeypatch
):
    """The fetch's timeout counts from git's start (on_started), as git's own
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
    reads = _slow_size_reads(monkeypatch)
    watch = _MarkerWatch(hung_marker_dir(clone))
    try:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        seen = watch.stop()

    assert reads, "the fetch never read the clone's size"
    assert _remote_head(clone) == head
    unanswered = sorted(
        host for host, ops in git_fetcher_module._host_ops.items() if ops.unanswered
    )
    assert (seen, unanswered) == ([], []), "markers seen, hosts with a timeout"


class _GitOp:
    """A fake git op for run_git_cli_op: what it does before git (until
    ``start_git``) takes as long as the test wants, and its git runs until
    ``end`` (on_gone False, as a stopped git's, after ``raises``).
    ``started_at`` is when it said git started."""

    def __init__(self, raises: Optional[BaseException] = None) -> None:
        self.start_git = asyncio.Event()
        self.started = asyncio.Event()
        self.started_at = 0.0
        self._end = asyncio.Event()
        self._raises = raises

    async def __call__(self, *, on_gone, on_started) -> None:
        try:
            await self.start_git.wait()
            on_started()
            self.started_at = time.monotonic()
            self.started.set()
            await self._end.wait()
            if self._raises is not None:
                raise self._raises
        finally:
            on_gone(self._raises is None)

    def end(self) -> None:
        self.start_git.set()
        self._end.set()


async def _until(predicate, timeout: float = 5.0) -> None:
    """Bounded poll for a condition another thread sets."""

    async def _wait() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait(), timeout)


@pytest.mark.asyncio
async def test_a_git_past_its_timeout_counted_from_its_start_is_marked_and_timed_out(
    tmp_path,
):
    """What runs before git took longer than the timeout; git then runs past
    it too. The marker is written, and the op counts as timed out for its
    host, a timeout after git started, not before.

    Mutation: arming the timer as the op starts writes the marker before git
    started.
    """
    timeout, host = 0.2, "slow.example.test"
    markers = tmp_path / "src.hung"
    op = _GitOp(raises=GitCliTimeoutError(f"git ran past its timeout of {timeout}s"))
    running = asyncio.ensure_future(
        run_git_cli_op(
            op,
            timeout=timeout,
            busy_key=f"late-{time.monotonic_ns()}",
            marker_dir=markers,
            mark_when_hung=True,
            hosts=(host,),
        )
    )
    try:
        await asyncio.sleep(timeout * 1.5)
        op.start_git.set()
        await op.started.wait()
        await _until(lambda: markers.is_dir() and any(markers.iterdir()))
        marked_after = time.monotonic() - op.started_at
        assert git_fetcher_module._host_ops[host].unanswered == 1
    finally:
        op.end()
        with pytest.raises(TimeoutError):
            await running
    assert marked_after >= timeout * 0.9, f"marked {marked_after:.2f}s after git"


@pytest.mark.asyncio
async def test_an_op_hung_before_git_starts_counts_as_stuck_past_its_bound():
    op = _GitOp()
    running = asyncio.ensure_future(
        run_git_cli_op(op, timeout=_TIMEOUT, busy_key=f"pre-{time.monotonic_ns()}")
    )
    try:
        await asyncio.sleep(0.01)
        past = time.monotonic() + cli_op_bound(_TIMEOUT) + 0.5
        assert cli_ops_past_bound(now=past) == 1
    finally:
        op.end()
        await running
    assert cli_ops_past_bound(now=time.monotonic() + 10**6) == 0


@pytest.mark.asyncio
async def test_once_git_starts_an_op_counts_as_stuck_only_past_its_bound_from_there():
    """Mutation: leaving the op's deadline at its start counts a git that
    started late as stuck within its bound."""
    op = _GitOp()
    began = time.monotonic()
    running = asyncio.ensure_future(
        run_git_cli_op(op, timeout=_TIMEOUT, busy_key=f"post-{time.monotonic_ns()}")
    )
    try:
        await asyncio.sleep(0.3)
        op.start_git.set()
        await op.started.wait()
        bound = cli_op_bound(_TIMEOUT)
        assert cli_ops_past_bound(now=began + bound + 0.1) == 0
        assert cli_ops_past_bound(now=op.started_at + bound + 0.1) == 1
    finally:
        op.end()
        await running
