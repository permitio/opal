"""A scope git op's timeout and its disk watch start with git.

What the watch compares the clone against (the clone's size on disk for
SCOPES_GIT_MAX_CLONE_BYTES, and what its objects directory holds) is read
before git starts, under the clone's lock. A slow read (a large clone, an
executor busy with other work) delays git's start; it never leaves git
running without its timeout or the watch. The op says when git started
(on_started), for what runs it to count the timeout from there too.
"""

import asyncio
import selectors
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import List

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliTimeoutError, cli_clone, cli_fetch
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


@pytest.fixture
def slow_size_read(monkeypatch) -> List[float]:
    """The read of a clone's size takes _SLOW_READ seconds; when each read
    ended."""
    real = git_cli.git_dir_bytes
    ended: List[float] = []

    def _slow(git_dir: Path) -> int:
        time.sleep(_SLOW_READ)
        size = real(git_dir)
        ended.append(time.monotonic())
        return size

    monkeypatch.setattr(git_cli, "git_dir_bytes", _slow)
    return ended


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
