"""How long a git command-line op holds its clone, and what is left when it ends otherwise.

Of an op of ``opal_server.git_cli`` that ends some other way than by
returning: the clone lock every process of an op holds, a second op or
process that finds it held, the worker that dies with git running, the
caller that is cancelled (at any point, once or twice), the event loop that
ends mid-stop, and the pre-fork preload's sweep of what earlier processes
left. On asyncio and on uvloop, which the server's workers run.

Real git against local remotes only (see git_cli_test).
"""

import asyncio
import errno
import hashlib
import os
import shlex
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any, Never, TypedDict, cast, override

import opal_common.logger as opal_common_logger
import opal_server.scopes.task as task_module
import pygit2
import pytest
from opal_common.schemas.policy_source import (
    GitPolicyScopeSource,
    SSHAuthData,
)
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliBusyError,
    GitCliError,
    GitCliLocalError,
    GitCliTimeoutError,
    OnGone,
    cli_clone,
    cli_fetch,
    clone_lock_path,
    sweep_clone_leftovers,
)
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    PolicyFetcherCallbacks,
    drain_git_ops,
    git_op_in_flight,
    run_git_cli_op,
)
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import fresh_fetcher_state, git_clone, on_path
from opal_server.tests.git_clone import git_source as _source
from opal_server.tests.git_clone import ignore_sigterm as _ignore_sigterm
from opal_server.tests.git_clone import open_pipes_and_files as _open_pipes_and_files
from opal_server.tests.git_clone import out_of_reach as _out_of_reach
from opal_server.tests.git_clone import remote_refs as _refs
from opal_server.tests.git_clone import run_on_loop as _run
from opal_server.tests.git_clone import sigterm_seen as _sigterm_seen
from opal_server.tests.git_repack_test import _flock_fails_with

# The orphan fixture: starts a process that holds a clone's lock.
type Orphan = Callable[[Path], subprocess.Popen[str]]
# The preload fixture: runs preload_scopes with the given sync_scopes.
type Preload = Callable[[Callable[..., Awaitable[None]]], None]


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_LOOPS = pytest.mark.parametrize("loop", ["asyncio", "uvloop"])


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


class _Recorder(PolicyFetcherCallbacks):
    @override
    async def on_update(self, old_head: str | None, head: str) -> None:
        pass


# How long a test waits for what it acts on to be ready (a git, a shim, a
# survivor started), or for what ends to end: only a fault takes as long.
_READY_SECONDS = 30.0
# A timeout or kill grace that must not end by itself: the test moves the loop's
# clock (LoopClock) on by as much, or proves that nothing waited for it.
_AN_HOUR = 3600.0


async def _until(
    predicate: Callable[[], object], seconds: float = _READY_SECONDS, interval: float = 0.02
) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(interval)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


def _wait_until(predicate: Callable[[], object], timeout: float = _READY_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.02)


def _clone_at(path: Path, origin_url: str, url: str) -> None:
    """A clone of ``origin_url`` at ``path`` whose remote is ``url``."""
    git_clone(origin_url, path)
    _point_at(path, url)


def _point_at(clone: Path, url: str) -> None:
    repo = pygit2.Repository(str(clone))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


def _lock_is_free(clone: Path) -> bool:
    fd = git_cli.take_clone_lock(clone)
    if fd is None:
        return False
    git_cli.drop_clone_lock(fd)
    return True


def _sid(name: str) -> str:
    """A clone's name in git_sources (a source id) made from ``name``."""
    return f"{hashlib.sha256(name.encode()).hexdigest()}-0"


def _plant_leftovers(clone: Path) -> list[Path]:
    """What a git killed mid-fetch leaves: a ref lock, packed-refs.lock and a partial pack."""
    git_dir = clone / ".git"
    left = [
        git_dir / "refs" / "remotes" / "origin" / "master.lock",
        git_dir / "packed-refs.lock",
        git_dir / "objects" / "pack" / "tmp_pack_Ab12Cd",
    ]
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    return left


def _ssh_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """An ``ssh`` first on PATH that runs ``body`` (sh); returns the file it writes once it runs.

    That file is ``started``, where body puts it.
    """
    shims = tmp_path / "bin"
    shims.mkdir(exist_ok=True)
    ssh = shims / "ssh"
    ssh.write_text(f"#!/bin/sh\n{body}\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    return shims / "ssh.started"


@pytest.fixture
def released_keys() -> Iterator[list[str]]:
    """busy_keys a test leaves in flight on purpose, released at its end.

    A test leaves one in flight with an op whose loop ended first.
    """
    keys: list[str] = []
    yield keys
    for key in keys:
        git_fetcher_module._mark_git_op_done(key)


# --- the clone lock -----------------------------------------------------------


@pytest.mark.asyncio
async def test_while_an_op_runs_no_other_op_repack_or_sweep_touches_its_clone(
    git_origin: GitOrigin,
    tmp_path: Path,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    marker = f"held-{uuid.uuid4().hex}"
    clones = tmp_path / "clones"
    clone = clones / _sid("src")
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{marker}.git")
    left = _plant_leftovers(clone)
    first = asyncio.ensure_future(
        cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60)
    )
    await _until(lambda: processes_with(marker) and git_groups)
    for path in left:
        path.write_text("y")  # now the live op's own

    with pytest.raises(GitCliBusyError):
        await cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60)
    with pytest.raises(GitCliBusyError):
        await cli_clone(git_origin.url, clone, _source(git_origin.url), remote="origin", timeout=60)
    with pytest.raises(GitCliBusyError):
        git_fetcher_module._repack_clone(clone, 60)
    sweep_clone_leftovers(clones)
    assert [p for p in left if not p.exists()] == []

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert [p for p in left if p.exists()] == []
    assert git_fetcher_module._repack_clone(clone, 60) is True


_ORPHAN = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from opal_server import git_cli

    fd = git_cli.take_clone_lock(Path(sys.argv[1]))
    assert fd is not None
    git_cli.mark_op_started(fd)
    print("holding", flush=True)
    sys.stdin.read()
    """
)


@pytest.fixture
def orphan() -> Iterator[Orphan]:
    """A function that starts a process holding a clone's lock until it is killed.

    The process records its pid in the lock file, as the git of an op whose
    worker died does.
    """
    started: list[subprocess.Popen[str]] = []

    def _start(clone: Path) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-c", _ORPHAN, str(clone)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(proc)
        assert proc.stdout is not None
        assert proc.stdout.readline() == "holding\n"
        return proc

    yield _start
    for proc in started:
        proc.kill()
        proc.communicate()


@pytest.mark.asyncio
async def test_an_orphaned_git_s_clone_is_skipped_untouched_until_it_exits(
    git_origin: GitOrigin,
    tmp_path: Path,
    orphan: Orphan,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """An orphaned git's clone is skipped and left untouched until that git exits.

    A git still running for a worker that died holds the clone's lock: a
    sync in another process skips that clone (counted, not a failure, no
    backoff) and deletes nothing of what that git is writing, and neither does
    the pre-fork sweep.

    Once it has exited, the next op finds its op unfinished, removes
    what it left, and fetches.
    """
    source = _source(git_origin.url)
    base = tmp_path / "base"
    fetcher = GitPolicyFetcher(base, "scope-1", source, callbacks=_Recorder())
    await fetcher.fetch_and_notify_on_changes()
    clone = GitPolicyFetcher.repo_clone_path(base, source)
    left = _plant_leftovers(clone)
    holder = orphan(clone)
    new = git_origin.commit("master")

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    sweep_clone_leftovers(clone.parent)

    assert ("opal_server.scopes.git_op_skipped", {"reason": "clone_busy"}) in emitted
    assert [m for m, _ in emitted if m == "opal_server.scopes.git_op_failures"] == []
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff
    assert [p for p in left if not p.exists()] == []
    assert _refs(clone)["refs/remotes/origin/master"] != new

    holder.kill()
    holder.communicate()
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert [p for p in left if p.exists()] == []
    assert _refs(clone)["refs/remotes/origin/master"] == new
    assert clone_lock_path(clone).read_bytes() == b""


_WORKER = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
    from opal_server.git_cli import cli_fetch

    source = GitPolicyScopeSource(
        source_type="git", url=sys.argv[3], branch="master",
        auth=NoAuthData(auth_type="none"),
    )
    main = cli_fetch(Path(sys.argv[2]), "origin", source, prune=False, timeout=600)
    if sys.argv[1] == "uvloop":
        import uvloop
        loop = uvloop.new_event_loop()
    else:
        loop = asyncio.new_event_loop()
    loop.run_until_complete(main)
    """
)


@_LOOPS
def test_a_worker_killed_mid_fetch_takes_its_git_with_it(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A worker SIGKILLed mid-fetch takes its git with it, and the next op cleans up.

    Git runs in a session of its own, which no signal to the worker
    reaches: SIGKILLed (a worker timeout, an OOM kill), the worker leaves no
    one to stop it. The group ends itself as the worker's end of sh's stdin
    closes. The next op on the clone finds the dead op unfinished and
    removes what it left.
    """
    pytest.importorskip(loop)
    marker = f"worker-{uuid.uuid4().hex}"
    clone = tmp_path / "clones" / "src"
    url = f"http://127.0.0.1:{blackhole}/{marker}.git"
    _clone_at(clone, git_origin.url, url)
    worker = subprocess.Popen(
        [sys.executable, "-c", _WORKER, loop, str(clone), url],
        stderr=subprocess.PIPE,
    )
    try:
        _wait_until(
            lambda: any("remote-http" in a for _, _, a in processes_with(marker)),
            timeout=30,
        )
        left = _plant_leftovers(clone)

        worker.kill()
        worker.wait()
        # Long before the op's own timeout (600 s) could have ended it.
        _wait_until(lambda: processes_with(marker) == [])
    finally:
        worker.kill()
        worker.communicate()

    assert clone_lock_path(clone).read_text().strip() == str(worker.pid)
    _point_at(clone, git_origin.url)
    new = git_origin.commit("master")
    _run(
        "asyncio",
        lambda: cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60),
    )
    assert [p for p in left if p.exists()] == []
    assert _refs(clone)["refs/remotes/origin/master"] == new


# --- cancelled callers, and the end of the event loop -----------------------------


@_LOOPS
def test_a_second_cancel_while_git_is_stopped_still_kills_it_and_cleans_up(
    *,
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    """A second cancel during git's SIGTERM grace still kills git and cleans the clone up.

    The caller is cancelled, and cancelled again while git is in its
    SIGTERM grace: the stop goes on to SIGKILL, the clone is cleaned up, and
    only then is the op over (busy_key released).
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    started = _ssh_shim(tmp_path, monkeypatch, _ignore_sigterm(tmp_path / "bin" / "ssh.started"))
    marker = f"hung-{uuid.uuid4().hex}"
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, f"ssh://git@127.0.0.1:1/{marker}.git")
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("x")
    key = f"twice-{uuid.uuid4().hex}"

    async def main() -> None:
        clock = LoopClock()
        task = asyncio.ensure_future(
            run_git_cli_op(
                partial(
                    cli_fetch,
                    clone,
                    "origin",
                    _source(git_origin.url),
                    prune=False,
                    timeout=2 * _AN_HOUR,
                ),
                timeout=2 * _AN_HOUR,
                busy_key=key,
            )
        )
        await _until(lambda: started.exists() and git_groups)
        task.cancel()
        await _until(_sigterm_seen(started).exists)  # in its SIGTERM grace
        assert git_op_in_flight(key)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(_READY_SECONDS):  # not the grace, an hour
                await task
        assert git_op_in_flight(key)
        assert stale.exists()
        clock.advance(_AN_HOUR)  # the grace ends
        await _until(lambda: not git_op_in_flight(key))
        assert processes_with(marker) == []
        assert not stale.exists()
        # on_gone comes a step of the loop before the stop's task ends.
        await _until(lambda: git_cli.background_ops() == 0)

    _run(loop, main)


@_LOOPS
def test_a_cancelled_op_whose_git_outlives_sigkill_keeps_its_clone_until_it_exits(
    *,
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    released_keys: list[str],
    git_groups: list[git_cli._Group],
) -> None:
    """A cancelled op whose git outlives SIGKILL keeps its clone until that git exits.

    As at a timeout: a member that SIGKILL does not end keeps busy_key,
    the clone's lock and what it left in the clone until it exits.
    """
    release = tmp_path / "release"
    started = _ssh_shim(
        tmp_path,
        monkeypatch,
        _out_of_reach(tmp_path / "bin" / "ssh.started", release),
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.3)
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, "ssh://git@127.0.0.1:1/survivor.git")
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("x")
    source = _source(git_origin.url)
    key = f"survivor-{uuid.uuid4().hex}"
    released_keys.append(key)

    async def _op(on_gone: OnGone | None, on_started: Callable[[], None] | None) -> None:
        await cli_fetch(
            clone,
            "origin",
            source,
            prune=False,
            timeout=60,
            on_gone=on_gone,
            on_started=on_started,
        )

    async def main() -> None:
        task = asyncio.ensure_future(run_git_cli_op(_op, timeout=60, busy_key=key))
        await _until(lambda: started.exists() and git_groups)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert git_op_in_flight(key)
        assert stale.exists()
        with pytest.raises(GitCliBusyError):
            await cli_fetch(clone, "origin", source, prune=False, timeout=60)
        release.touch()
        await _until(lambda: not git_op_in_flight(key))
        assert not stale.exists()

    try:
        _run(loop, main)
    finally:
        release.touch()


def _no_reaper_once(monkeypatch: pytest.MonkeyPatch, started: Path) -> None:
    """No pidfd to watch sh by, and no thread to reap sh, once git has created ``started``.

    The thread that would reap sh cannot start ("can't start new thread"),
    once git has run as far as creating ``started``: the start is given up
    on with git running.
    """
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    start = threading.Thread.start

    def _start(self: threading.Thread) -> None:
        if self.name.startswith("git-sh-"):
            _wait_until(started.exists)
            msg = "can't start new thread"
            raise RuntimeError(msg)
        return start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)


async def _cancelled_within(
    task: asyncio.Future[None], seconds: float, then: asyncio.Event | None = None
) -> None:
    """Cancel ``task`` and wait up to ``seconds`` for it to end, cancelled.

    An op that never ends fails the test rather than hang it (the event
    loop's end then cancels it again).

    ``then`` is set once the cancel is requested, before the task has
    run again.
    """
    task.cancel()
    if then is not None:
        then.set()
    done, _ = await asyncio.wait({task}, timeout=seconds)
    assert done, f"the op was still running {seconds}s after its cancel"
    assert task.cancelled()


class _SetBlockingFails:
    """git_cli's ``os``, whose ``set_blocking`` fails on its ``nth`` call."""

    def __init__(self, nth: int) -> None:
        self._nth = nth
        self._calls = 0

    def __getattr__(self, name: str) -> object:
        return getattr(os, name)

    def set_blocking(self, fd: int, blocking: bool) -> None:  # noqa: FBT001  # as os.set_blocking
        self._calls += 1
        if self._calls == self._nth:
            raise OSError(errno.ENOMEM, "set_blocking failed")
        os.set_blocking(fd, blocking)


@pytest.mark.parametrize("reader", ["status", "stderr"])
def test_a_start_that_cannot_read_sh_s_pipes_runs_nothing_and_leaves_nothing(
    *,
    git_origin: GitOrigin,
    tmp_path: Path,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    reader: str,
) -> None:
    """A start that cannot read sh's pipes runs no sh, closes every pipe, releases the clone.

    Reading sh's pipes is set up before sh starts, so a failure there (an
    add_reader that fails, as epoll_ctl can) runs no sh: every pipe is closed,
    and the clone released.
    """
    monkeypatch.setattr(git_cli, "os", _SetBlockingFails(1 if reader == "status" else 2))
    marker = f"unread-{uuid.uuid4().hex}"
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{marker}.git")
    gone = []

    async def main() -> None:
        with pytest.raises(GitCliLocalError, match="set_blocking failed"):
            await cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=gone.append,
            )
        await _until(lambda: gone)

    fds = _open_pipes_and_files()
    _run("asyncio", main)

    assert gone == [False]
    assert processes_with(marker) == []
    assert clone_lock_path(clone).read_bytes() == b""
    assert _open_pipes_and_files() <= fds  # sh's pipes and the lock's: all closed


class _StderrCloseFails:
    """git_cli's ``os``, whose ``close`` of sh's stderr pipe closes it, then raises.

    sh's stderr is the read end of the third pipe git_cli makes.
    """

    def __init__(self) -> None:
        self._pipes = 0
        self._stderr = -1

    def __getattr__(self, name: str) -> object:
        return getattr(os, name)

    def pipe(self) -> tuple[int, int]:
        read, write = os.pipe()
        self._pipes += 1
        if self._pipes == 3:
            self._stderr = read
        return read, write

    def close(self, fd: int) -> None:
        os.close(fd)
        if fd == self._stderr:
            self._stderr = -1
            raise OSError(errno.EIO, "close failed")


def test_a_pipe_whose_close_fails_still_lets_the_op_end(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipe whose close fails still lets the op end.

    The reader of one of sh's pipes says it is done whatever its close
    raises, so the op's wait for sh's pipes ends all the same.
    """
    monkeypatch.setattr(git_cli, "os", _StderrCloseFails())
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, git_origin.url)
    gone = []

    async def main() -> None:
        await asyncio.wait_for(
            cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=gone.append,
            ),
            30,  # long before the op's own 60 s timeout
        )

    _run("asyncio", main)

    assert gone == [True]


def test_an_op_the_loop_s_end_overtakes_is_still_finished(
    git_origin: GitOrigin,
    tmp_path: Path,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    """An op whose stop the loop's end overtakes is still finished, on the loop's thread.

    asyncio.run shuts the loop's executor down before it closes the loop,
    while what its end set going may still run: the stop of an op it
    cancelled. The op's files are then seen to on the loop's own thread, and
    the op is finished.
    """
    marker = f"overtaken-{uuid.uuid4().hex}"
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{marker}.git")
    gone = []

    async def main() -> None:
        task = asyncio.ensure_future(
            cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=gone.append,
            )
        )
        await _until(lambda: processes_with(marker) and git_groups)
        await asyncio.get_running_loop().shutdown_default_executor()
        await _cancelled_within(task, _READY_SECONDS)
        await _until(lambda: gone)

    fds = _open_pipes_and_files()
    _run("asyncio", main)

    assert gone == [False]
    assert processes_with(marker) == []
    assert clone_lock_path(clone).read_bytes() == b""
    assert _open_pipes_and_files() <= fds  # sh's pipes and the lock's: all closed


@_LOOPS
def test_a_start_given_up_on_leaves_the_clone_held_until_its_last_process_exits(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A start given up on once git runs, as when no thread can be started to reap sh.

    sh's watchdog ends the group as its stdin closes, and a process of
    git's that left the group (beyond the watchdog's reach) holds the
    clone's lock, which on_gone waits for.
    """
    pytest.importorskip(loop)
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, git_origin.url)
    marker = f"escaped-{uuid.uuid4().hex}"
    shims = tmp_path / "bin"
    shims.mkdir()
    started = shims / "escaped.started"
    release = tmp_path / "release"
    (shims / "git").write_text(
        f"#!/bin/sh\n({_out_of_reach(started, release)} {marker}) &\nexec sleep 3600\n"
    )
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    _no_reaper_once(monkeypatch, started)
    seen_at_gone = []

    def _gone(_succeeded: object) -> None:
        seen_at_gone.append((processes_with(marker), _lock_is_free(clone)))

    async def main() -> None:
        with pytest.raises(GitCliLocalError, match="cannot start a thread"):
            await cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=_gone,
            )
        # sh and its watchdog, whose command lines name the clone, are gone.
        await _until(lambda: processes_with(str(clone)) == [])
        assert len(processes_with(marker)) == 1
        assert seen_at_gone == []
        release.touch()
        await _until(lambda: seen_at_gone)

    try:
        _run(loop, main)
    finally:
        release.touch()

    assert seen_at_gone == [([], True)]
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.parametrize("stuck", [False, True], ids=["removable", "stuck"])
@pytest.mark.asyncio
async def test_a_given_up_start_cleans_up_after_an_op_that_held_the_clone_meanwhile(
    *, stuck: bool, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A given-up start cleans up after an op that held the clone meanwhile.

    A start given up on waits for the clone's lock with no fd of its own on
    it, so another process can hold the clone first, record its op, start a
    clone beside it and die.

    Once the start has the lock, what that op left goes too; when some
    of it cannot, its record stays, for the next op to try again.
    """
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, git_origin.url)
    lock = clone_lock_path(clone)
    partial = clone.parent / f".{clone.name}.clone-0123456789abcdef"
    shims = tmp_path / "bin"
    shims.mkdir()
    started = shims / "other.started"
    # Holds the clone's lock from git's start (it inherits git's fd) until it
    # exits, out of the group's reach: the other process's op, recorded with
    # a pid no process has, which dies with a clone half made.
    other = shims / "other.py"
    other.write_text(
        textwrap.dedent(
            """\
            import os, sys
            os.setsid()
            lock, partial, started = sys.argv[1:]
            with open(lock, "r+b") as f:
                f.write(b"4194303\\n")
                f.truncate()
            os.makedirs(os.path.join(partial, ".git"))
            open(started, "w").close()
            """
        )
    )
    (shims / "git").write_text(
        "#!/bin/sh\n"
        f"\"{sys.executable}\" '{other}' '{lock}' '{partial}' '{started}' &\n"
        "exec sleep 3600\n"
    )
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    if stuck:
        # In shutil.rmtree's place for every caller, whatever it passes.
        rmtree = cast(Callable[..., None], shutil.rmtree)

        def _busy(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
            if Path(path) == partial:
                raise OSError(errno.EBUSY, "Device or resource busy", str(path))
            rmtree(path, *args, **kwargs)

        monkeypatch.setattr(git_cli.shutil, "rmtree", _busy)
    _no_reaper_once(monkeypatch, started)
    gone = []

    with pytest.raises(GitCliLocalError):
        await cli_fetch(
            clone,
            "origin",
            _source(git_origin.url),
            prune=False,
            timeout=60,
            on_gone=gone.append,
        )
    await _until(lambda: gone)

    assert gone == [False]
    assert partial.exists() is stuck
    assert lock.read_bytes() == (b"4194303\n" if stuck else b"")
    # The given-up start's sh is reaped on a task of its own, once its group is gone.
    assert await git_cli.wait_for_background_ops(_READY_SECONDS)


@pytest.mark.parametrize(
    "error",
    [OSError(errno.EMFILE, "Too many open files"), RuntimeError("lock broke")],
    ids=["EMFILE", "other"],
)
@pytest.mark.asyncio
async def test_a_given_up_start_whose_lock_cannot_be_taken_again_still_ends(
    error: Exception, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clean-up after a start given up on is the only thing left that ends the op.

    When it cannot take the clone's lock again (EMFILE comes in
    clusters, so the spawn's failure is likely to be followed by the
    lock's; or anything else goes wrong there), the op still ends:
    on_gone is told it failed, no fd is left, and the op stays recorded
    in the lock file for the next op on the clone to clean up after.
    """
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, git_origin.url)

    def _lock_fails(_repo_path: Path) -> Never:
        raise error

    def _given_up_on(*_args: Any, **_kwargs: Any) -> Never:
        monkeypatch.setattr(git_cli, "take_clone_lock", _lock_fails)
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(git_cli.subprocess, "Popen", _given_up_on)
    gone = []
    errors = []
    sink = opal_common_logger.logger.add(
        lambda m: errors.append(m.record["message"]), level="ERROR"
    )
    try:
        with pytest.raises(GitCliLocalError):
            await cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=gone.append,
            )
        await _until(lambda: gone)
        await _until(lambda: git_cli.background_ops() == 0)
    finally:
        opal_common_logger.logger.remove(sink)

    assert gone == [False]
    assert git_cli._lock_fds == {}
    assert clone_lock_path(clone).read_text() == f"{os.getpid()}\n"
    assert [m for m in errors if "Could not lock" in m and repr(error) in m]


@pytest.mark.parametrize("ending", ["success", "failure", "timeout"])
@pytest.mark.asyncio
async def test_an_on_gone_that_raises_still_lets_the_op_release_its_clone(
    ending: str, git_origin: GitOrigin, tmp_path: Path, blackhole: int
) -> None:
    """What on_gone raises is logged; the op still releases its clone.

    It releases its clone's lock and clears its record.
    """
    clone = tmp_path / "cli"
    url = git_origin.url
    if ending == "failure":
        url = str(tmp_path / "missing.git")
    elif ending == "timeout":
        url = f"http://127.0.0.1:{blackhole}/hung.git"
    _clone_at(clone, git_origin.url, url)
    calls = []

    def _gone(succeeded: object) -> Never:
        calls.append(succeeded)
        msg = "on_gone broke"
        raise RuntimeError(msg)

    errors = []
    sink = opal_common_logger.logger.add(
        lambda m: errors.append(m.record["message"]), level="ERROR"
    )
    try:
        fetch = cli_fetch(
            clone,
            "origin",
            _source(url),
            prune=False,
            timeout=0.5 if ending == "timeout" else 60,
            on_gone=_gone,
        )
        if ending == "success":
            await fetch
        else:
            with pytest.raises((GitCliError, GitCliTimeoutError)):
                await fetch
        await _until(lambda: calls)
        await _until(lambda: git_cli.background_ops() == 0)
    finally:
        opal_common_logger.logger.remove(sink)

    assert calls == [ending == "success"]
    logged = f"on_gone of git fetch of {clone} raised: RuntimeError('on_gone broke')"
    assert logged in errors
    assert _lock_is_free(clone)
    assert clone_lock_path(clone).read_bytes() == b""


@_LOOPS
def test_the_event_loop_ending_mid_stop_kills_git_and_leaves_the_clone_to_the_next_op(
    *,
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    released_keys: list[str],
    git_groups: list[git_cli._Group],
) -> None:
    """The event loop ending mid-stop kills git there and then, and leaves the clone to the next op.

    asyncio.run (and uvicorn) cancel every task left as the loop ends,
    the stop of a cancelled op included: git gets SIGKILL there and then,
    not once its SIGTERM grace, an hour here, is over. Nothing says the group is gone, so
    its clone is not cleaned up: the op stays recorded in the clone's lock,
    and the next op on the clone cleans it up. It leaves flight (on_gone is
    told None), so the preload's drain does not wait for it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    started = _ssh_shim(tmp_path, monkeypatch, _ignore_sigterm(tmp_path / "bin" / "ssh.started"))
    marker = f"loopend-{uuid.uuid4().hex}"
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, f"ssh://git@127.0.0.1:1/{marker}.git")
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("x")
    key = f"loopend-{marker}"
    released_keys.append(key)

    async def main() -> None:
        task = asyncio.ensure_future(
            run_git_cli_op(
                partial(
                    cli_fetch,
                    clone,
                    "origin",
                    _source(git_origin.url),
                    prune=False,
                    timeout=60,
                ),
                timeout=60,
                busy_key=key,
            )
        )
        await _until(lambda: started.exists() and git_groups)
        task.cancel()
        await _until(_sigterm_seen(started).exists)  # in its SIGTERM grace

    fds = _open_pipes_and_files()
    _run(loop, main)
    _wait_until(lambda: processes_with(marker) == [])

    if loop == "asyncio":  # uvloop keeps pipes of its own past its close
        assert _open_pipes_and_files() <= fds  # sh's pipes and the lock's: all closed
    assert not git_op_in_flight(key)
    assert drain_git_ops(0) is True
    assert stale.exists()
    assert clone_lock_path(clone).read_text().strip() == str(os.getpid())
    _point_at(clone, git_origin.url)
    _run(
        loop,
        lambda: cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60),
    )
    assert not stale.exists()


def test_the_event_loop_ending_mid_stop_keeps_the_op_s_hung_marker(
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    released_keys: list[str],
) -> None:
    """An op past its timeout has written its hung-op marker.

    The loop ending while it is stopped says nothing of whether its git
    ever ended, so the marker stays.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    started = _ssh_shim(tmp_path, monkeypatch, _ignore_sigterm(tmp_path / "bin" / "ssh.started"))
    marker = f"hungmark-{uuid.uuid4().hex}"
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, f"ssh://git@127.0.0.1:1/{marker}.git")
    markers = tmp_path / "markers"
    markers.mkdir()
    key = f"hungmark-{marker}"
    released_keys.append(key)

    async def main() -> None:
        clock = LoopClock()
        op = asyncio.ensure_future(
            run_git_cli_op(
                partial(
                    cli_fetch,
                    clone,
                    "origin",
                    _source(git_origin.url),
                    prune=False,
                    timeout=_AN_HOUR,
                ),
                timeout=_AN_HOUR,
                busy_key=key,
                marker_dir=markers,
                mark_when_hung=True,
            )
        )
        await _until(started.exists)
        assert list(markers.iterdir()) == []
        clock.advance(_AN_HOUR)  # the op's timeout
        await _until(lambda: list(markers.iterdir()))
        await _until(_sigterm_seen(started).exists)  # in its SIGTERM grace
        assert not op.done()  # still being stopped as the loop ends

    _run("asyncio", main)
    _wait_until(lambda: processes_with(marker) == [])

    assert not git_op_in_flight(key)
    assert list(markers.iterdir()) != []


@_LOOPS
def test_the_event_loop_ending_while_a_member_outlives_sigkill_leaves_it_the_clone(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    released_keys: list[str],
) -> None:
    """The preload's shape: a timeout whose group outlives SIGKILL, then asyncio.run ends.

    The op leaves flight, but the survivor keeps the clone (a next op is
    busy) until it exits; then the next op cleans up. The survivor holds
    sh's stderr, so it is the loop's end that closes this process's ends
    of sh's pipes, and its lock.
    """
    release = tmp_path / "release"
    started = _ssh_shim(
        tmp_path,
        monkeypatch,
        _out_of_reach(tmp_path / "bin" / "ssh.started", release),
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.3)
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, "ssh://git@127.0.0.1:1/survivor.git")
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("x")
    source = _source(git_origin.url)
    key = f"preload-{uuid.uuid4().hex}"
    released_keys.append(key)

    async def main() -> None:
        clock = LoopClock()
        op = asyncio.ensure_future(
            run_git_cli_op(
                partial(
                    cli_fetch,
                    clone,
                    "origin",
                    source,
                    prune=False,
                    timeout=_AN_HOUR,
                ),
                timeout=_AN_HOUR,
                busy_key=key,
            )
        )
        await _until(started.exists)
        clock.advance(_AN_HOUR)
        with pytest.raises(GitCliTimeoutError):
            async with asyncio.timeout(_READY_SECONDS):
                await op

    fds = _open_pipes_and_files()
    try:
        _run(loop, main)

        if loop == "asyncio":  # uvloop keeps pipes of its own past its close
            assert _open_pipes_and_files() <= fds  # sh's pipes and the lock's: closed
        assert not git_op_in_flight(key)
        assert drain_git_ops(0) is True
        with pytest.raises(GitCliBusyError):
            _run(
                loop,
                lambda: cli_fetch(clone, "origin", source, prune=False, timeout=60),
            )
        assert stale.exists()
    finally:
        release.touch()
    _wait_until(lambda: _lock_is_free(clone))
    _point_at(clone, git_origin.url)
    _run(loop, lambda: cli_fetch(clone, "origin", source, prune=False, timeout=60))
    assert not stale.exists()


# --- the pre-fork sweep -----------------------------------------------------------


def _dead_pid() -> int:
    proc = subprocess.Popen([on_path("true")])
    proc.wait()
    return proc.pid


def test_the_pre_fork_sweep_removes_what_dead_ops_left_and_skips_held_clones(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orphan: Orphan
) -> None:
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(shm))
    disk = tmp_path / "tmp"
    disk.mkdir()
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(disk))
    clones = tmp_path / "git_sources"
    free, held = clones / _sid("free"), clones / _sid("held")
    for clone in (free, held):
        _clone_at(clone, git_origin.url, git_origin.url)
    free_left = [*_plant_leftovers(free), clones / f".{free.name}.clone-0123456789abcdef"]
    held_left = [*_plant_leftovers(held), clones / f".{held.name}.clone-0123456789abcdef"]
    for directory in (free_left[-1], held_left[-1]):
        directory.mkdir()
    gone_clone = clones / f".{_sid('deleted')}.clone-fedcba9876543210"
    (gone_clone / ".git").mkdir(parents=True)
    hung_markers = clones / f"{free.name}.hung"
    hung_markers.mkdir()
    dead_keys = [d / f"opal-git-ssh-{_dead_pid()}-x1" for d in (shm, disk)]
    other = [shm / "opal-git-ssh-x3", shm / "something-else"]
    for directory in (*dead_keys, *other):
        directory.mkdir()
        (directory / "id").write_text("key")
    live_key, live_lock = git_cli._make_key_dir()
    orphan(held)

    try:
        sweep_clone_leftovers(clones)
    finally:
        os.close(live_lock)

    assert [p for p in free_left if p.exists()] == []
    assert not gone_clone.exists()
    assert [p for p in held_left if not p.exists()] == []
    assert hung_markers.exists()
    assert [d for d in dead_keys if d.exists()] == []
    assert all(Path(d).exists() for d in (live_key, *other))
    assert "refs/remotes/origin/master" in _refs(free)


def test_the_pre_fork_sweep_of_no_clones_at_all_does_nothing(tmp_path: Path) -> None:
    sweep_clone_leftovers(tmp_path / "none")


def test_the_pre_fork_sweep_sweeps_only_real_directories_named_as_clones(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A clone is a real directory named by its source id.

    The sweep does not follow a symlink named like one out of the clones directory, and leaves every
    other name alone: lost+found, where git_sources is a volume's root, and a repository someone put
    there. It makes no lock file for any of them.

    Mutation: following the symlink removes the outside repository's
    leftovers; taking every name without a dot for a clone's removes the
    other repository's and makes .lost+found.lock.
    """
    clones = tmp_path / "git_sources"
    outside = tmp_path / "outside"
    _clone_at(outside, git_origin.url, git_origin.url)
    linked = clones / _sid("linked")
    clones.mkdir()
    linked.symlink_to(outside)
    other = clones / "a-repository"
    _clone_at(other, git_origin.url, git_origin.url)
    left = _plant_leftovers(outside) + _plant_leftovers(other)
    (clones / "lost+found").mkdir()

    sweep_clone_leftovers(clones)

    assert [p for p in left if not p.exists()] == []
    assert sorted(p.name for p in clones.iterdir()) == sorted(
        [linked.name, clone_lock_path(linked).name, "a-repository", "lost+found"]
    )


def test_the_sweep_knows_a_clone_by_the_fetcher_s_source_id_pattern() -> None:
    assert git_cli._SOURCE_ID_RE.pattern == git_fetcher_module.SOURCE_ID_RE.pattern


@pytest.mark.parametrize("stuck", [True, False], ids=["stuck", "removable"])
def test_the_pre_fork_sweep_clears_a_dead_op_s_record_once_all_it_left_is_gone(
    *, stuck: bool, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """The pre-fork sweep clears a dead op's record only once all it left is gone.

    A leftover the sweep cannot remove (a directory where packed-refs.new
    would be) keeps the dead op recorded, for the next op on the clone to try
    again; the rest of what it left goes either way.
    """
    clones = tmp_path / "git_sources"
    clone = clones / _sid("src")
    _clone_at(clone, git_origin.url, git_origin.url)
    lock = clone / ".git" / "packed-refs.lock"
    lock.write_text("")
    new_packed_refs = clone / ".git" / "packed-refs.new"
    if stuck:
        (new_packed_refs / "x").mkdir(parents=True)
    else:
        new_packed_refs.write_text("")
    clone_lock_path(clone).write_text("4194303\n")

    sweep_clone_leftovers(clones)

    assert not lock.exists()
    assert new_packed_refs.exists() is stuck
    assert (clone_lock_path(clone).read_bytes() != b"") is stuck


@pytest.mark.parametrize("by", ["pre-fork sweep", "next op"])
def test_a_fetch_keep_goes_under_the_clone_s_lock_whatever_pid_and_host_it_names(
    by: str, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A fetch's .keep goes under the clone's lock, whatever pid and host it names.

    Only a git command-line fetch writes a fetch's .keep, and it holds the
    clone's lock for as long as any of its processes lives: under that lock,
    the .keep is a dead fetch's, whatever pid (a restart in the same pod hands
    the old ones out again, this one's included) or host (a volume of clones
    mounted by a new pod) it names.

    Left, the pack it keeps would never be merged, and every repack of
    the clone would end with two packs. A .keep that is not a fetch's
    stays.
    """
    clones = tmp_path / "git_sources"
    clone = clones / _sid("src")
    _clone_at(clone, git_origin.url, git_origin.url)
    for _ in range(2):
        git_origin.commit("master")
        # Without --no-auto-maintenance, git 2.56's fetch starts a detached
        # `git maintenance run --auto`, whose repack of these packs races
        # the one below.
        subprocess.run(
            [
                on_path("git"),
                "-C",
                str(clone),
                "-c",
                "fetch.unpackLimit=1",
                "fetch",
                "--no-auto-maintenance",
                "-q",
            ],
            check=True,
        )
    pack_dir = clone / ".git" / "objects" / "pack"
    packs = sorted(pack_dir.glob("pack-*.pack"))
    assert len(packs) >= 2
    host = socket.gethostname()
    fetch_keeps = [p.with_suffix(".keep") for p in packs[:2]]
    fetch_keeps[0].write_text(f"fetch-pack {os.getpid()} on {host}\n")
    fetch_keeps[1].write_text(f"fetch-pack 4242 on not-{host}\n")
    kept = pack_dir / "pack-3333.keep"
    kept.write_text("keep this one\n")

    if by == "pre-fork sweep":
        sweep_clone_leftovers(clones)
    else:
        clone_lock_path(clone).write_text("4194303\n")
        asyncio.run(cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60))

    assert [k for k in fetch_keeps if k.exists()] == []
    assert kept.exists()
    assert clone_lock_path(clone).read_bytes() == b""
    git_fetcher_module._repack_clone(clone, timeout=60)
    assert git_fetcher_module._count_pack_files(clone) == 1


def test_the_sweep_removes_a_key_dir_no_process_holds_whatever_pid_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep removes a key directory no process holds, whatever pid it names.

    After a restart in the same pod, /dev/shm is still there and the new
    container's processes have the old ones' pids, this one's included: the key
    directory of a process that died goes even when the pid in its name is a
    live process's now.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    left = [tmp_path / f"opal-git-ssh-{pid}-x1" for pid in (os.getpid(), 1)]
    for directory in left:
        directory.mkdir()
        (directory / "id").write_text("key")

    git_cli.remove_dead_key_dirs()

    assert [d for d in left if d.exists()] == []


def test_the_sweep_leaves_the_key_dir_of_an_op_under_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    url = "ssh://git@127.0.0.1:22/repo.git"
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=SSHAuthData(username="git", private_key="key"),
    )

    with git_cli._git_env(source, git_cli._remote_for_git(url, source), tmp_path / "clone") as (
        env,
        _,
    ):
        ssh = shlex.split(env["GIT_SSH_COMMAND"])
        key = Path(ssh[ssh.index("-i") + 1])
        git_cli.remove_dead_key_dirs()
        assert key.read_text() == "key\n"

    assert not key.parent.exists()


def test_a_sweep_between_an_op_s_mkdtemp_and_its_lock_leaves_the_key_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep between an op's mkdtemp and its lock leaves the key directory.

    A worker that starts while another one's SSH op has made its key
    directory and not yet locked it: the starting worker's sweep must not take
    the lock first and remove the directory, which would fail the op.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    url = "ssh://git@127.0.0.1:22/repo.git"
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=SSHAuthData(username="git", private_key="key"),
    )
    lock = git_cli._lock_key_dir
    swept: list[str] = []

    def _swept_first(path: str) -> int:
        if not swept:
            swept.append(path)
            git_cli.remove_dead_key_dirs()
        return lock(path)

    monkeypatch.setattr(git_cli, "_lock_key_dir", _swept_first)

    with git_cli._git_env(source, git_cli._remote_for_git(url, source), tmp_path / "clone") as (
        env,
        _,
    ):
        ssh = shlex.split(env["GIT_SSH_COMMAND"])
        key = Path(ssh[ssh.index("-i") + 1])
        assert key.read_text() == "key\n"

    assert len(swept) == 1
    assert not key.parent.exists()


def test_a_key_dir_with_no_key_is_left_alone_for_one_minute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key directory with no key and no held lock is left alone for one minute.

    The setup grace is one minute: a key directory with no key and no
    held lock stays at just under a minute old and goes at just over it.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    now = time.time()
    monkeypatch.setattr(git_cli.time, "time", lambda: now)
    young, aged = (tmp_path / f"opal-git-ssh-{_dead_pid()}-{n}" for n in ("y1", "a1"))
    young.mkdir()
    aged.mkdir()
    os.utime(young, (now - 59.5, now - 59.5))
    os.utime(aged, (now - 60.5, now - 60.5))

    git_cli.remove_dead_key_dirs()

    assert young.exists()
    assert not aged.exists()


def test_a_key_dir_with_no_key_goes_once_it_is_a_minute_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key directory with no key and no held lock goes once it is a minute old.

    The setup grace ends at one minute: a key directory with no key and no
    held lock that is a minute old to the second goes.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    made = int(time.time()) - 3600
    monkeypatch.setattr(git_cli.time, "time", lambda: made + 60.0)
    aged = tmp_path / f"opal-git-ssh-{_dead_pid()}-m1"
    aged.mkdir()
    os.utime(aged, (made, made))
    assert os.lstat(aged).st_mtime == made

    git_cli.remove_dead_key_dirs()

    assert not aged.exists()


def test_a_key_dir_made_while_the_clock_read_the_epoch_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key directory made while the clock read the epoch goes, with no key and no held lock.

    A key directory made while the clock still read the epoch (a host with
    no clock battery, before NTP set it) is long past the setup grace once the
    clock is right: with no key and no held lock, it goes.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    dirs = [tmp_path / f"opal-git-ssh-{_dead_pid()}-e{made}" for made in (0, 1)]
    for made, path in enumerate(dirs):
        path.mkdir()
        os.utime(path, (made, made))

    git_cli.remove_dead_key_dirs()

    assert [path.exists() for path in dirs] == [False, False]


def test_a_key_dir_whose_age_cannot_be_read_is_judged_by_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key directory whose age the sweep cannot read is judged by its lock.

    A new key directory with no key, whose age the sweep cannot read (it
    went meanwhile, or the lstat fails): it is not taken for one being set up,
    so its lock decides, and a dead process's directory goes.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    new = tmp_path / f"opal-git-ssh-{_dead_pid()}-x1"
    new.mkdir()
    real_lstat = os.lstat
    failed: list[str | os.PathLike[str]] = []

    def _lstat_fails_once(
        path: str | os.PathLike[str], *args: Any, **kwargs: Any
    ) -> os.stat_result:
        if os.fspath(path) == os.fspath(new) and not failed:
            failed.append(path)
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(git_cli.os, "lstat", _lstat_fails_once)

    git_cli.remove_dead_key_dirs()

    assert failed
    assert not new.exists()


def test_a_key_dir_the_sweep_cannot_lock_is_logged_and_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key directory the sweep cannot lock is logged and left.

    Where the filesystem refuses an flock (ENOLCK), the sweep cannot tell
    whether a live process uses a key directory: it leaves it, and says so.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    left = tmp_path / f"opal-git-ssh-{_dead_pid()}-x1"
    left.mkdir()
    (left / "id").write_text("key")
    _flock_fails_with(monkeypatch, errno.ENOLCK)
    warnings = []
    sink = opal_common_logger.logger.add(
        lambda m: warnings.append(m.record["message"]), level="WARNING"
    )
    try:
        git_cli.remove_dead_key_dirs()
    finally:
        opal_common_logger.logger.remove(sink)

    assert (left / "id").exists()
    assert [m for m in warnings if str(left) in m and "leaving it" in m]


def test_a_key_dir_that_cannot_be_removed_logs_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An op of an SSH source removes its key directory: one that stays logs no traceback."""
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path))
    monkeypatch.setattr(git_cli.tempfile, "tempdir", str(tmp_path))
    left = tmp_path / f"opal-git-ssh-{_dead_pid()}-x1"
    left.mkdir()
    (left / "id").write_text("key")

    def _refused(path: Path) -> Never:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(git_cli.shutil, "rmtree", _refused)

    with capture_records() as records:
        git_cli.remove_dead_key_dirs()

    [record] = starting_with(records.deployed, f"Could not remove {left}")
    assert (record["level"].name, record["exception"]) == ("ERROR", None)
    assert "Permission denied" in record["message"]


@pytest.fixture
def preload(
    monkeypatch: pytest.MonkeyPatch,
    preload_sandbox: None,
    no_redis: None,
) -> Preload:
    """preload_scopes with SCOPES on and the given sync_scopes, as when_ready runs it.

    Redis and logging set up are stubbed, as when_ready runs it in the
    gunicorn master.
    """
    del preload_sandbox, no_redis  # asked for for their setup; usefixtures skips fixtures

    def _preload(sync_scopes: Callable[..., Awaitable[None]]) -> None:
        class _Service:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def sync_scopes(self, **kwargs: Any) -> None:
                await sync_scopes(**kwargs)

        monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
        monkeypatch.setattr(task_module, "ScopesService", _Service)
        monkeypatch.setattr(opal_server_config, "SCOPES", True)
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    return _preload


def test_the_preload_sweeps_before_its_sync(
    git_origin: GitOrigin, tmp_path: Path, preload: Preload
) -> None:
    clone = GitPolicyFetcher.base_dir(tmp_path) / _sid("0123abcd")
    _clone_at(clone, git_origin.url, git_origin.url)
    left = _plant_leftovers(clone)
    seen = []

    async def _sync(**_kwargs: Any) -> None:
        seen.append([p for p in left if p.exists()])

    preload(_sync)

    assert seen == [[]]


def test_the_preload_waits_for_ops_still_being_stopped_before_its_loop_ends(
    *,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preload: Preload,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    """The preload's loop does not end until the ops still being stopped are over.

    A sync that leaves an op being stopped (a fetch cancelled twice, whose
    ssh sits out its SIGTERM grace): the preload's loop does not end, which
    would cut the stop short, until the op is over and its clone cleaned up.
    """
    grace = _AN_HOUR
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", grace)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT", 2 * grace)
    started = _ssh_shim(tmp_path, monkeypatch, _ignore_sigterm(tmp_path / "bin" / "ssh.started"))
    marker = f"preload-{uuid.uuid4().hex}"
    clone = GitPolicyFetcher.base_dir(tmp_path) / "0123abcd-0"
    _clone_at(clone, git_origin.url, f"ssh://git@127.0.0.1:1/{marker}.git")
    stale = clone / ".git" / "packed-refs.lock"
    wait_for_background_ops = task_module.wait_for_background_ops
    clocks: list[LoopClock] = []

    async def _wait(seconds: float) -> bool:
        # The grace ends once the preload waits for the op.
        waiting = asyncio.ensure_future(wait_for_background_ops(seconds))
        await asyncio.sleep(0)
        assert git_cli.background_ops() == 1
        clocks[0].advance(grace)
        return await waiting

    monkeypatch.setattr(task_module, "wait_for_background_ops", _wait)

    async def _sync(**_kwargs: Any) -> None:
        clocks.append(LoopClock())
        task = asyncio.ensure_future(
            cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=0)
        )
        await _until(lambda: started.exists() and git_groups)
        stale.write_text("x")
        task.cancel()
        await _until(_sigterm_seen(started).exists)  # in its SIGTERM grace
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert git_cli.background_ops() == 1
        assert drain_git_ops(0) is False

    preload(_sync)

    assert processes_with(marker) == []
    assert not stale.exists()
    assert clone_lock_path(clone).read_bytes() == b""


def test_the_preload_waits_for_ops_being_stopped_no_longer_than_its_drain_timeout(
    *,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preload: Preload,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    """The preload waits for ops being stopped no longer than its drain timeout, and warns.

    The same with a kill grace longer than SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT:
    the preload, which holds up the gunicorn master, waits for the drain
    timeout, not the grace, and warns. Its loop's end then SIGKILLs the op's
    group, and the op stays recorded in the clone's lock file, for the next
    op on the clone to clean up after.
    """
    # Within the test's own time limit: a preload that waits for the grace fails
    # this test, not the whole run.
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 40.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT", 1.0)
    started = _ssh_shim(tmp_path, monkeypatch, _ignore_sigterm(tmp_path / "bin" / "ssh.started"))
    marker = f"preload-{uuid.uuid4().hex}"
    clone = GitPolicyFetcher.base_dir(tmp_path) / "0123abcd-0"
    _clone_at(clone, git_origin.url, f"ssh://git@127.0.0.1:1/{marker}.git")

    async def _sync(**_kwargs: Any) -> None:
        task = asyncio.ensure_future(
            cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60)
        )
        await _until(lambda: started.exists() and git_groups)
        task.cancel()
        await _until(_sigterm_seen(started).exists)  # in its SIGTERM grace
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert git_cli.background_ops() == 1

    records = []
    sink = opal_common_logger.logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        preload(_sync)  # returns with the stop not over, which the warning says
    finally:
        opal_common_logger.logger.remove(sink)

    assert any("still being stopped after 1.0s" in r["message"] for r in records)
    _wait_until(lambda: processes_with(marker) == [])
    assert clone_lock_path(clone).read_bytes() != b""


def test_the_preload_closes_a_clone_lock_left_open_before_the_workers_are_forked(
    git_origin: GitOrigin, tmp_path: Path, preload: Preload
) -> None:
    """The preload closes a clone's lock fd left open before the workers are forked.

    A clone's lock fd still open in the gunicorn master would be held in
    every worker forked from it, for as long as each lives.
    """
    clone = GitPolicyFetcher.base_dir(tmp_path) / "0123abcd-0"
    _clone_at(clone, git_origin.url, git_origin.url)
    left = []

    async def _sync(**_kwargs: Any) -> None:
        left.append(git_cli.take_clone_lock(clone))

    records = []
    sink = opal_common_logger.logger.add(lambda m: records.append(m.record), level="ERROR")
    try:
        preload(_sync)
    finally:
        opal_common_logger.logger.remove(sink)

    assert left[0] is not None
    assert git_cli._lock_fds == {}
    assert _lock_is_free(clone)
    assert any(str(clone_lock_path(clone)) in r["message"] for r in records)


def test_a_clone_the_sweep_cannot_read_neither_stops_the_preload_nor_the_sweep(
    git_origin: GitOrigin, tmp_path: Path, preload: Preload
) -> None:
    clones = GitPolicyFetcher.base_dir(tmp_path)
    good = clones / f"{'f' * 64}-0"
    _clone_at(good, git_origin.url, git_origin.url)
    left = _plant_leftovers(good)
    bad = clones / f"{'0' * 64}-0"  # swept first
    (bad / ".git").mkdir(parents=True)
    bad.chmod(0)
    synced = []

    async def _sync(**_kwargs: Any) -> None:
        synced.append(True)

    records = []
    sink = opal_common_logger.logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        if os.access(bad, os.R_OK):
            pytest.skip("this user reads every directory (root)")
        preload(_sync)
    finally:
        bad.chmod(0o700)
        opal_common_logger.logger.remove(sink)

    assert synced == [True]
    assert [p for p in left if p.exists()] == []
    assert any(str(bad) in r["message"] for r in records)


def test_a_clones_directory_the_sweep_cannot_list_is_logged_and_left(tmp_path: Path) -> None:
    clones = tmp_path / "git_sources"
    clones.mkdir()
    clones.chmod(0)
    records = []
    sink = opal_common_logger.logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        if os.access(clones, os.R_OK):
            pytest.skip("this user reads every directory (root)")
        sweep_clone_leftovers(clones)
    finally:
        clones.chmod(0o700)
        opal_common_logger.logger.remove(sink)

    assert [r["message"] for r in records if str(clones) in r["message"]] == [
        f"Not sweeping {clones}: PermissionError(13, 'Permission denied')"
    ]


def test_a_sweep_that_fails_as_a_whole_does_not_stop_the_preload(
    monkeypatch: pytest.MonkeyPatch, preload: Preload
) -> None:
    def _broken(_base_dir: Path) -> Never:
        msg = "the sweep broke"
        raise RuntimeError(msg)

    monkeypatch.setattr(task_module, "sweep_scope_clone_leftovers", _broken)
    synced = []

    async def _sync(**_kwargs: Any) -> None:
        synced.append(True)

    preload(_sync)

    assert synced == [True]


# --- sh, its watchdog and the kill grace -------------------------------------------


def _git_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """A ``git`` first on PATH that runs ``body`` (sh), never exec'ing.

    Its command line (with the clone's path in it) so stays in the process
    table.
    """
    shims = tmp_path / "gitbin"
    shims.mkdir(exist_ok=True)
    (shims / "git").write_text(f"#!/bin/sh\n{body}\n")
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("timeout", [_AN_HOUR, 0], ids=["timeout", "no-timeout"])
@_LOOPS
def test_a_git_that_kills_its_own_sh_fails_at_once(
    *,
    loop: str,
    timeout: float,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """Git kills the sh it runs under, and runs on.

    sh's watchdog outlives sh, and under uvloop every member of the
    group holds copies of sh's pipes: the op ends once sh is reaped (-1:
    no status came back), the watchdog taking git with it; not at its
    timeout, nor never without one.
    """
    pytest.importorskip(loop)
    marker = f"killsh-{uuid.uuid4().hex}"
    clone = tmp_path / marker
    _clone_at(clone, git_origin.url, git_origin.url)
    _git_shim(tmp_path, monkeypatch, "kill -9 $PPID\nwhile :; do sleep 1; done")

    async def main() -> int:
        with pytest.raises(GitCliError) as info:
            async with asyncio.timeout(_READY_SECONDS):
                await cli_fetch(
                    clone,
                    "origin",
                    _source(git_origin.url),
                    prune=False,
                    timeout=timeout,
                )
        return info.value.returncode

    assert _run(loop, main) == -1
    _wait_until(lambda: processes_with(marker) == [])


@_LOOPS
def test_the_kill_grace_holds_for_a_git_that_ignores_sigterm(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """At the timeout the group gets SIGTERM.

    sh traps it and waits for git, and the watchdog ignores it, so git
    gets its whole grace before SIGKILL: sh's end does not cut it short.
    """
    pytest.importorskip(loop)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    marker = f"grace-{uuid.uuid4().hex}"
    clone = tmp_path / marker
    _clone_at(clone, git_origin.url, git_origin.url)
    trapped, outlived = tmp_path / "trapped", tmp_path / "outlived"
    _git_shim(
        tmp_path,
        monkeypatch,
        "trap 'termed=1' TERM\n"
        f": > '{trapped}'\n"
        f"while :; do sleep 1; [ -z \"$termed\" ] || : > '{outlived}'; done",
    )

    async def main() -> None:
        clock = LoopClock()
        op = asyncio.ensure_future(
            cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=_AN_HOUR)
        )
        await _until(trapped.exists)
        clock.advance(_AN_HOUR)  # the timeout
        await _until(outlived.exists)  # git ran on after the SIGTERM
        assert processes_with(marker)
        assert not op.done()
        clock.advance(_AN_HOUR)  # the grace
        with pytest.raises(GitCliTimeoutError):
            async with asyncio.timeout(_READY_SECONDS):
                await op

    with capture_records() as logs:
        _run(loop, main)

    killed = f"still running {_AN_HOUR}s after SIGTERM; sending SIGKILL"
    assert len([r for r in logs.emitted if killed in r["message"]]) == 1
    _wait_until(lambda: processes_with(marker) == [])


_GRACE_WORKER = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
    from opal_server.config import opal_server_config
    from opal_server.git_cli import cli_fetch
    from opal_common.tests.loop_clock import LoopClock

    opal_server_config.SCOPES_GIT_CLI_KILL_GRACE = 3600.0
    source = GitPolicyScopeSource(
        source_type="git", url=sys.argv[3], branch="master",
        auth=NoAuthData(auth_type="none"),
    )

    async def main():
        clock = LoopClock()
        op = asyncio.ensure_future(
            cli_fetch(Path(sys.argv[2]), "origin", source, prune=False, timeout=3600.0)
        )
        while not Path(sys.argv[4]).exists():
            await asyncio.sleep(0.02)
        await asyncio.sleep(0)  # the wait for git sets its limit
        clock.advance(3600.0)  # the op's timeout
        await op

    if sys.argv[1] == "uvloop":
        import uvloop
        loop = uvloop.new_event_loop()
    else:
        loop = asyncio.new_event_loop()
    loop.run_until_complete(main())
    """
)


@_LOOPS
def test_a_worker_killed_during_the_kill_grace_takes_git_with_it(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A worker SIGKILLed during git's kill grace leaves no member of the group behind.

    The SIGTERM of a stop does not end the watchdog, so a worker SIGKILLed
    while git sits out its grace still leaves no member of the group behind.

    The stop is the op's timeout's, which starts once git's start is
    over: a cancel could come while asyncio still starts sh, whose stop
    is SIGKILL.
    """
    pytest.importorskip(loop)
    marker = f"midgrace-{uuid.uuid4().hex}"
    clone = tmp_path / marker
    _clone_at(clone, git_origin.url, git_origin.url)
    trapped, termed = tmp_path / "trapped", tmp_path / "termed"
    _git_shim(
        tmp_path,
        monkeypatch,
        # GitPython asks for git's version as the worker imports it.
        f"[ \"$1\" != version ] || exec '{shutil.which('git')}' version\n"
        f"trap ': > \"{termed}\"' TERM\n: > '{trapped}'\nwhile :; do sleep 1; done",
    )
    worker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _GRACE_WORKER,
            loop,
            str(clone),
            git_origin.url,
            str(trapped),
        ],
        stderr=subprocess.PIPE,
    )
    try:
        _wait_until(termed.exists)
        assert processes_with(marker), "git did not sit out its grace"
        worker.kill()
        worker.wait()
        # Nothing else would end the grace for an hour.
        _wait_until(lambda: processes_with(marker) == [])
    finally:
        worker.kill()
        worker.communicate()


_REPACK_WORKER = textwrap.dedent(
    """
    import sys
    from opal_server import git_fetcher

    git_fetcher._repack_clone(sys.argv[1], 600)
    """
)


def test_a_worker_killed_mid_repack_takes_the_repack_with_it(
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A worker killed mid-repack takes the repack, which holds the clone's lock, with it.

    Git repack holds the clone's lock too: left to run, an orphaned repack
    would keep the clone from every sync for as long as it runs.
    """
    marker = f"repack-{uuid.uuid4().hex}"
    clone = tmp_path / "clones" / marker
    _clone_at(clone, git_origin.url, git_origin.url)
    repacking = tmp_path / "repacking"
    _git_shim(
        tmp_path,
        monkeypatch,
        # The worker's other git commands, GitPython's "version" first, run.
        f'case " $* " in *" repack "*) : > \'{repacking}\';; '
        f"*) exec '{shutil.which('git')}' \"$@\";; esac\n"
        "while :; do sleep 1; done",
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", _REPACK_WORKER, str(clone)], stderr=subprocess.PIPE
    )
    try:
        _wait_until(repacking.exists)
        assert not _lock_is_free(clone)
        worker.kill()
        worker.wait()
        # The repack would have run on for its whole timeout, 600 s.
        _wait_until(lambda: processes_with(marker) == [])
    finally:
        worker.kill()
        worker.communicate()

    # git's sleep, which holds the lock too and names no clone, dies with the
    # group a moment later.
    _wait_until(lambda: _lock_is_free(clone))


# --- the lock's own I/O, and the deletes of a clone -------------------------------


@pytest.mark.asyncio
async def test_a_cancel_while_the_clone_lock_is_taken_leaves_it_free_and_clear(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel while the clone lock is taken leaves the lock free and clear.

    The lock is taken, and the op recorded in it, on an executor thread; a
    caller cancelled meanwhile leaves no fd and no record behind, and the op is
    over (on_gone) only once that thread's work is.
    """
    real = git_cli._take_and_record
    events = []
    taking, release = threading.Event(), threading.Event()

    def _held(repo_path: Path) -> tuple[int | None, bool]:
        taking.set()
        release.wait(_READY_SECONDS)
        try:
            return real(repo_path)
        finally:
            events.append("lock taken")

    monkeypatch.setattr(git_cli, "_take_and_record", _held)
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, git_origin.url)
    task = asyncio.ensure_future(
        cli_fetch(
            clone,
            "origin",
            _source(git_origin.url),
            prune=False,
            timeout=60,
            on_gone=events.append,
        )
    )
    loop = asyncio.get_running_loop()
    assert await loop.run_in_executor(None, taking.wait, _READY_SECONDS)

    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _until(lambda: len(events) == 2)

    assert events == ["lock taken", False]
    assert git_cli._lock_fds == {}
    assert _lock_is_free(clone)
    assert clone_lock_path(clone).read_bytes() == b""


def test_the_loop_ending_while_a_given_up_start_takes_the_lock_leaves_no_fd(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start given up on finishes its op under a lock of its own, polled for on a thread.

    The lock is polled for on an executor thread.

    The loop ending while that thread takes it leaves no fd open once
    the thread is done.
    """
    clone = tmp_path / "cli"
    _clone_at(clone, git_origin.url, git_origin.url)
    real = git_cli.take_clone_lock
    calls = []
    taking, release = threading.Event(), threading.Event()

    def _held_after_the_first(repo_path: Path) -> int | None:
        calls.append(repo_path)
        if len(calls) > 1:  # not start's own, the finish's
            taking.set()
            release.wait(_READY_SECONDS)
        return real(repo_path)

    def _refused(*_args: Any, **_kwargs: Any) -> Never:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(git_cli, "take_clone_lock", _held_after_the_first)
    monkeypatch.setattr(git_cli.subprocess, "Popen", _refused)

    async def main() -> None:
        with pytest.raises(GitCliLocalError):
            await cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60)
        loop = asyncio.get_running_loop()
        assert await loop.run_in_executor(None, taking.wait, _READY_SECONDS)
        # The finish's thread is taking the lock: it may go on once the loop's
        # end has cancelled the finish.
        (finish,) = [t for t in git_cli._background if t.get_loop() is loop]
        finish.add_done_callback(lambda _: release.set())

    _run("asyncio", main)

    assert len(calls) == 2
    assert git_cli._lock_fds == {}
    assert _lock_is_free(clone)


@pytest.mark.asyncio
async def test_a_deleted_scope_s_clone_another_process_s_git_holds_is_kept(
    git_origin: GitOrigin, tmp_path: Path, orphan: Orphan
) -> None:
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, git_origin.url)
    orphan(clone)

    assert await git_fetcher_module.remove_clone_dir_exclusive(str(clone)) is False
    assert clone.exists()


# The paths _lock_files_of_clones_that_are_gone made, by role.
_GoneLocks = TypedDict("_GoneLocks", {"removed": list[Path], "kept": list[Path], "half made": Path})


def _lock_files_of_clones_that_are_gone(clones: Path, orphan: Orphan) -> _GoneLocks:
    """Make lock files of clones that are gone, and others, in ``clones``; the paths by role.

    In ``clones``: a clone with its lock file, lock files whose clone never
    existed or was removed (one recording a dead op), one beside a directory a
    clone was being made in, one another process holds, and other dotted names.
    """
    live = clones / _sid("live")
    url = str(clones.parent / "origin-not-used")
    clones.mkdir(parents=True, exist_ok=True)
    live.mkdir()
    pygit2.init_repository(str(live))
    pygit2.Repository(str(live)).remotes.create("origin", url)
    for name, record in (("live", ""), ("gone", ""), ("dead", "4194303\n")):
        clone_lock_path(clones / _sid(name)).write_text(record)
    clone_lock_path(clones / _sid("half")).write_text("")
    half_made = clones / f".{_sid('half')}.clone-0123456789abcdef"
    (half_made / ".git").mkdir(parents=True)
    orphan(clones / _sid("held"))
    others = [
        clones / f".{_sid('gone')}.known_hosts.lock",
        clones / ".libgit2-home",
        clones / ".x.y.lock",
        clones / f"{_sid('gone')}.hung",
    ]
    for path in others:
        path.write_text("")
    return {
        "removed": [clone_lock_path(clones / _sid(n)) for n in ("gone", "dead", "half")],
        "kept": [clone_lock_path(clones / _sid(n)) for n in ("live", "held")] + others,
        "half made": half_made,
    }


def test_the_pre_fork_sweep_removes_the_lock_files_of_clones_that_are_gone(
    tmp_path: Path, orphan: Orphan
) -> None:
    """The pre-fork sweep removes the lock files of clones that are gone, and logs how many.

    Every op on a clone, and every delete of one, takes its lock file, a
    delete of a scope that was never cloned included; nothing else removes a
    lock file whose clone is gone. The pre-fork sweep removes each one it
    can lock whose clone is not there and has no
    directory being made, once what a dead op left is gone, and logs how many;
    a lock another process holds, the lock of a clone and other dotted names
    stay.

    Mutation: dropping the check for the clone's directory removes the
    live clone's lock; skipping the lock-only names keeps every one.
    """
    base = tmp_path / "base"
    clones = GitPolicyFetcher.base_dir(base)
    paths = _lock_files_of_clones_that_are_gone(clones, orphan)

    with capture_records() as logs:
        git_fetcher_module.sweep_scope_clone_leftovers(base)

    assert [p for p in paths["removed"] if p.exists()] == []
    assert not paths["half made"].exists()
    assert [p for p in paths["kept"] if not p.exists()] == []
    assert [r["message"] for r in logs.emitted if "lock file" in r["message"]] == [
        f"Removed 3 lock files of clones no longer in {clones}"
    ]


def test_a_lock_file_that_cannot_be_removed_is_logged_and_the_sweep_goes_on(
    tmp_path: Path, orphan: Orphan, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base"
    clones = GitPolicyFetcher.base_dir(base)
    paths = _lock_files_of_clones_that_are_gone(clones, orphan)
    stuck = clone_lock_path(clones / _sid("gone"))
    unlink = os.unlink

    def _unlink(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        if Path(path) == stuck:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(git_cli.os, "unlink", _unlink)

    with capture_records() as logs:
        git_fetcher_module.sweep_scope_clone_leftovers(base)

    assert stuck.exists()
    assert [p for p in paths["removed"] if p != stuck and p.exists()] == []
    assert [
        (r["level"].name, r["message"]) for r in logs.emitted if "lock file" in r["message"]
    ] == [
        (
            "WARNING",
            (
                f"Could not remove the lock file {stuck} of a clone that is gone: "
                "PermissionError(13, 'Permission denied')"
            ),
        ),
        ("INFO", f"Removed 2 lock files of clones no longer in {clones}"),
    ]


def test_the_lock_of_a_clone_whose_leftovers_stay_is_kept(
    tmp_path: Path, orphan: Orphan, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock file of a clone whose leftovers stay is kept, and not counted as removed.

    A directory a clone was being made in that cannot be removed keeps the
    dead op recorded in the lock file, for the next op to try again: the lock
    file stays with it, and is not counted among those removed.

    Mutation: removing the lock file whatever the leftovers' removal says.
    """
    base = tmp_path / "base"
    clones = GitPolicyFetcher.base_dir(base)
    paths = _lock_files_of_clones_that_are_gone(clones, orphan)
    remove_tree = git_cli.remove_tree

    def _remove_tree(path: Path) -> bool:
        if Path(path) == paths["half made"]:
            return False
        return remove_tree(path)

    monkeypatch.setattr(git_cli, "remove_tree", _remove_tree)

    with capture_records() as logs:
        git_fetcher_module.sweep_scope_clone_leftovers(base)

    assert paths["half made"].exists()
    assert clone_lock_path(clones / _sid("half")).exists()
    assert not clone_lock_path(clones / _sid("gone")).exists()
    assert [r["message"] for r in logs.emitted if "lock file" in r["message"]] == [
        f"Removed 2 lock files of clones no longer in {clones}"
    ]


@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EBADF], ids=["ENOLCK", "EBADF"])
def test_lock_files_stay_where_the_sweep_cannot_lock_them(
    tmp_path: Path, orphan: Orphan, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """Lock files stay where the sweep cannot lock them, and the sweep does not raise.

    With flock failing (a clones directory on NFS without local_lock=flock),
    a lock file that cannot be locked is never removed, and the sweep does not
    raise.
    """
    base = tmp_path / "base"
    clones = GitPolicyFetcher.base_dir(base)
    paths = _lock_files_of_clones_that_are_gone(clones, orphan)
    _flock_fails_with(monkeypatch, code)

    git_fetcher_module.sweep_scope_clone_leftovers(base)

    assert [p for p in paths["removed"] + paths["kept"] if not p.exists()] == []


@pytest.mark.parametrize("stray", [".lock", "..dotted.lock", "..clone-0123456789abcdef"])
def test_a_stray_name_with_no_source_id_is_not_swept_as_a_clone(tmp_path: Path, stray: str) -> None:
    """A stray name with no source id is not swept as a clone.

    A file named ``.lock``, or ``..dotted.lock`` (the lock name of an id
    with a dot, which no source id has), or a directory named like a clone
    being made for an empty source id, names no clone: the sweep leaves it, and
    never takes the clones directory itself for one (no ``.git_sources.lock``
    beside it).

    Mutation: accepting an empty source id sweeps git_sources as a clone.
    """
    base = tmp_path / "base"
    clones = GitPolicyFetcher.base_dir(base)
    clones.mkdir(parents=True)
    path = clones / stray
    if stray.endswith(".lock"):
        path.write_text("")
    else:
        path.mkdir()

    git_fetcher_module.sweep_scope_clone_leftovers(base)

    assert path.exists()
    assert sorted(p.name for p in clones.parent.iterdir()) == ["git_sources"]
