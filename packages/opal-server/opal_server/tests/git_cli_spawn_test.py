"""Starting a git command-line op's sh costs the event loop next to nothing.

The server's workers run uvloop, whose subprocess_exec forks the whole
worker and runs every at-fork hook of the process on the loop's thread
(an APM tracer's stop and restart of its threads, a metrics client's
flush): 20-50 ms per git op on a worker of 1-2 GiB, with the loop held,
and a sync pass starts one per clone. CPython's subprocess.Popen starts sh
with vfork and runs no at-fork hook (there is no preexec_fn). A hook that
counts its calls stands in for the costly ones: an op that fetches must not
call it.
"""

import asyncio
import contextlib
import errno
import functools
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Never, cast

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliError,
    GitCliLocalError,
    GitCliTimeoutError,
    cli_fetch,
)
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import git_clone
from opal_server.tests.git_clone import git_source as _source
from opal_server.tests.git_clone import run_on_loop as _run

# What the sh_starts fixture gives: each sh git_cli starts, and the names of the
# threads started meanwhile.
type ShStarts = tuple[list[subprocess.Popen[bytes]], list[str]]


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


class _AtForkHook:
    """One before-fork hook for the whole test session: while armed, each call is counted.

    One for the whole session, as os.register_at_fork cannot take one back.
    """

    def __init__(self) -> None:
        self.armed = threading.Event()
        self.calls = 0
        os.register_at_fork(before=self._before)

    def _before(self) -> None:
        if self.armed.is_set():
            self.calls += 1


@functools.cache
def _session_hook() -> _AtForkHook:
    """The session's one _AtForkHook, registered on first use."""
    return _AtForkHook()


@pytest.fixture
def at_fork_hook() -> Iterator[_AtForkHook]:
    hook = _session_hook()
    hook.calls = 0
    hook.armed.set()
    try:
        yield hook
    finally:
        hook.armed.clear()


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_starting_git_runs_no_at_fork_hook(
    loop: str, git_origin: GitOrigin, tmp_path: Path, at_fork_hook: _AtForkHook
) -> None:
    """Starting git for a fetch runs none of the process's at-fork hooks.

    Mutation: starting sh with the event loop's subprocess_exec (as
    asyncio.create_subprocess_exec does) runs the hook on uvloop and fails
    here.
    """
    pytest.importorskip(loop)
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)
    source = GitPolicyScopeSource(
        source_type="git",
        url=git_origin.url,
        branch="master",
        auth=NoAuthData(auth_type="none"),
    )

    _run(
        loop,
        lambda: cli_fetch(Path(clone), "origin", source, prune=False, timeout=60),
    )

    assert at_fork_hook.calls == 0, "starting git ran the process's at-fork hooks"


# --- how sh is reaped ---------------------------------------------------------

needs_pidfd = pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="pidfd_open is Linux's")


# subprocess.Popen itself: the sh_starts fixture puts a function in its place.
_POPEN = subprocess.Popen


class _Interrupted(BaseException):
    """A BaseException that is no OSError, raised once sh runs."""


def _clone(git_origin: GitOrigin, tmp_path: Path, url: str | None = None) -> Path:
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)
    if url is not None:
        repo = pygit2.Repository(str(clone))
        try:
            repo.remotes.set_url("origin", url)
        finally:
            repo.free()
    return clone


@pytest.fixture
def sh_starts(monkeypatch: pytest.MonkeyPatch) -> ShStarts:
    """Every sh git_cli starts (subprocess.Popen objects), and the threads started meanwhile.

    The threads are given by their names.
    """
    made: list[subprocess.Popen[bytes]] = []
    threads: list[str] = []
    popen = subprocess.Popen
    start = threading.Thread.start

    def _popen(args: Sequence[str], *rest: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        # In subprocess.Popen's place for every caller: text mode or bytes, as asked.
        proc = cast("subprocess.Popen[Any]", popen(args, *rest, **kwargs))
        if list(args[:3]) == [git_cli.SH, "-c", git_cli._STATUS_SCRIPT]:
            made.append(proc)
        return proc

    def _start(self: threading.Thread) -> None:
        threads.append(self.name)
        return start(self)

    monkeypatch.setattr(git_cli.subprocess, "Popen", _popen)
    monkeypatch.setattr(threading.Thread, "start", _start)
    return made, threads


@pytest.fixture
def thread_errors(monkeypatch: pytest.MonkeyPatch) -> list[threading.ExceptHookArgs]:
    """What any thread raised and did not catch."""
    errors: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    return errors


async def _until(predicate: Callable[[], object], seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.02)


def _reaped(proc: subprocess.Popen[bytes], seconds: float = 30.0) -> bool:
    """Whether ``proc`` is reaped within ``seconds``, by whatever reaps it.

    A poll here would reap it itself: only its returncode is read.
    """
    deadline = time.monotonic() + seconds
    while proc.returncode is None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


@needs_pidfd
@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_on_linux_the_loop_watches_sh_through_a_pidfd_and_starts_no_thread(
    loop: str, git_origin: GitOrigin, tmp_path: Path, sh_starts: ShStarts
) -> None:
    """Mutation: reaping sh on a thread of its own (no pidfd) fails here."""
    pytest.importorskip(loop)
    made, threads = sh_starts
    clone = _clone(git_origin, tmp_path)

    _run(
        loop,
        lambda: cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60),
    )

    assert len(made) == 1
    assert made[0].returncode is not None
    assert [name for name in threads if name.startswith("git-sh-")] == []


@pytest.mark.parametrize("no_pidfd", ["missing", "EPERM"], ids=["missing", "EPERM"])
@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_without_a_pidfd_a_thread_reaps_sh(
    *,
    loop: str,
    no_pidfd: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
) -> None:
    """A thread reaps sh where pidfd_open is missing or the kernel refuses it.

    Where pidfd_open is missing (macOS) or the kernel refuses it (EPERM from
    a seccomp filter; ENOSYS takes the same path).
    """
    pytest.importorskip(loop)
    if no_pidfd == "missing":
        monkeypatch.delattr(os, "pidfd_open", raising=False)
    else:
        code = getattr(errno, no_pidfd)

        def _refused(_pid: int, _flags: int = 0) -> Never:
            raise OSError(code, os.strerror(code))

        monkeypatch.setattr(os, "pidfd_open", _refused, raising=False)
    made, threads = sh_starts
    clone = _clone(git_origin, tmp_path)

    _run(
        loop,
        lambda: cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60),
    )

    assert len(made) == 1
    assert _reaped(made[0])
    assert [name for name in threads if name.startswith("git-sh-")] == [f"git-sh-{made[0].pid}"]


@pytest.mark.parametrize("reaping", ["pidfd", "thread"])
@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_sh_is_reaped_after_the_loop_has_ended_and_no_thread_raises(
    *,
    loop: str,
    reaping: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
    thread_errors: list[threading.ExceptHookArgs],
) -> None:
    """The loop ends while git still runs: sh is reaped once gone, and no thread raises.

    The loop ends while git still runs (its op is cancelled, and the stop
    after it by the loop's end): sh is reaped once it is gone, by a thread,
    whose hand-off of the status to the closed loop raises nothing.

    Mutation: the reaper thread not catching the closed loop's RuntimeError
    reports a thread exception here (thread); the loop's end not handing sh
    to a thread leaves it unreaped (pidfd).
    """
    pytest.importorskip(loop)
    if reaping == "pidfd" and not hasattr(os, "pidfd_open"):
        pytest.skip("pidfd_open is Linux's")
    if reaping == "thread":
        monkeypatch.delattr(os, "pidfd_open", raising=False)
    made, _ = sh_starts
    wait = _POPEN.wait
    loop_closed = threading.Event()
    reapers: set[threading.Thread] = set()

    def _late(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        # Hands sh's status over once the loop has closed.
        if self in made:
            reapers.add(threading.current_thread())
        returncode = wait(self, timeout)
        if self in made:
            loop_closed.wait(30)
        return returncode

    monkeypatch.setattr(_POPEN, "wait", _late)
    clone = _clone(git_origin, tmp_path, f"http://127.0.0.1:{blackhole}/hung.git")

    async def main() -> None:
        op = asyncio.ensure_future(
            cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60)
        )
        await _until(lambda: made)
        op.cancel()
        await asyncio.sleep(0)

    _run(loop, main)
    loop_closed.set()

    assert len(made) == 1
    assert _reaped(made[0])
    for reaper in reapers:
        reaper.join(30)  # the hand-off comes after the reap
        assert not reaper.is_alive()
    assert thread_errors == []


@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_a_reaper_thread_that_cannot_start_is_a_local_failure_and_sh_is_reaped(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
) -> None:
    """No pidfd and no thread to wait for sh: the op fails as a local failure, sh still reaped.

    The op fails as a local failure, ends, and sh is still reaped once its
    watchdog has ended it.

    Mutation: Thread.start's RuntimeError not turned into an OSError fails
    the op with a RuntimeError; sh not reaped after it leaves a zombie.
    """
    pytest.importorskip(loop)
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    made, _ = sh_starts
    start = threading.Thread.start

    def _start(self: threading.Thread) -> None:
        if self.name.startswith("git-sh-"):
            msg = "can't start new thread"
            raise RuntimeError(msg)
        return start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    clone = _clone(git_origin, tmp_path)
    gone: list[bool | None] = []

    async def main() -> None:
        with pytest.raises(GitCliLocalError, match="cannot start a thread to reap sh"):
            await cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=gone.append,
            )
        await _until(lambda: gone and made[0].returncode is not None)

    _run(loop, main)

    assert gone == [False]
    assert made[0].returncode is not None


@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_a_start_that_raises_no_oserror_once_sh_runs_raises_it_and_ends(
    loop: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
) -> None:
    """Anything but an OSError raised once sh runs goes to the caller; the op ends, sh reaped.

    Anything else raised once sh runs goes to the caller as it is; the op
    still ends, and sh is reaped.
    """
    pytest.importorskip(loop)
    made, _ = sh_starts

    def _interrupted(_proc: subprocess.Popen[bytes]) -> Never:
        raise _Interrupted

    monkeypatch.setattr(git_cli, "_Reaper", _interrupted)
    clone = _clone(git_origin, tmp_path)
    gone: list[bool | None] = []

    async def main() -> None:
        with pytest.raises(_Interrupted):
            await cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_gone=gone.append,
            )
        await _until(lambda: gone and made[0].returncode is not None)

    _run(loop, main)

    assert gone == [False]
    assert made[0].returncode is not None


# --- a wait for sh that fails ---------------------------------------------------

# How the op fails, whatever git did, once the reaper's wait for sh failed.
_WAIT_FAILED = "could not wait for the sh git ran under"


def _until_on_this_thread(predicate: Callable[[], object], seconds: float = 30.0) -> None:
    """Block until ``predicate()`` holds (for a reaper's thread, or the loop's while sh starts)."""
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            msg = "the condition never held"
            raise AssertionError(msg)
        time.sleep(0.01)


def _exited(proc: subprocess.Popen[bytes]) -> None:
    """Block until ``proc`` has exited, leaving it to be reaped."""
    os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)


@pytest.fixture
def held_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[int | None], SimpleNamespace]]:
    """A function that puts a git in git_cli's way which a SIGTERM no longer ends.

    The git makes ``started`` once a SIGTERM no longer ends it (one makes
    ``termed``), then exits with ``status``, or, with None, runs on until
    ``gate`` exists, which the test's end makes.
    """
    made: list[SimpleNamespace] = []
    which = shutil.which

    def _make(status: int | None) -> SimpleNamespace:
        held = SimpleNamespace(
            git=tmp_path / "held" / "git",
            started=tmp_path / "held" / "started",
            termed=tmp_path / "held" / "termed",
            gate=tmp_path / "held" / "gate",
        )
        held.git.parent.mkdir()
        ends = (
            f"exit {status}"
            if status is not None
            else f'while [ ! -e "{held.gate}" ]; do /bin/sleep 0.05; done; exit 1'
        )
        held.git.write_text(
            f'#!/bin/sh\ntrap \': > "{held.termed}"\' TERM\n: > "{held.started}"\n{ends}\n'
        )
        held.git.chmod(0o755)
        monkeypatch.setattr(
            git_cli.shutil,
            "which",
            lambda name, path=None: str(held.git) if name == "git" else which(name, path=path),
        )
        made.append(held)
        return held

    yield _make
    for held in made:
        held.gate.touch()


def _sh_wait_fails(
    monkeypatch: pytest.MonkeyPatch,
    made: list[subprocess.Popen[bytes]],
    after: Callable[[subprocess.Popen[bytes]], None],
) -> Callable[[], None]:
    """Make the reaper's wait for each sh git_cli starts raise MemoryError.

    It raises once ``after(sh)`` has returned (a thread's wait), or as sh's
    exit is seen (a pidfd's poll); returns a function that takes both back.
    """
    wait, poll = _POPEN.wait, _POPEN.poll

    def _wait(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        if self in made:
            after(self)
            msg = "no memory to wait"
            raise MemoryError(msg)
        return wait(self, timeout)

    def _poll(self: subprocess.Popen[bytes]) -> int | None:
        if self in made:
            msg = "no memory to wait"
            raise MemoryError(msg)
        return poll(self)

    monkeypatch.setattr(_POPEN, "wait", _wait)
    monkeypatch.setattr(_POPEN, "poll", _poll)

    def _undo() -> None:
        monkeypatch.setattr(_POPEN, "wait", wait)
        monkeypatch.setattr(_POPEN, "poll", poll)

    return _undo


@pytest.mark.parametrize(
    ("reaping", "git_ends"),
    [
        ("thread", None),
        ("thread", 0),
        ("thread", 1),
        ("pidfd", 0),
        ("pidfd", 1),
    ],
    ids=[
        "thread-git-running",
        "thread-git-exited-0",
        "thread-git-exited-1",
        "pidfd-git-exited-0",
        "pidfd-git-exited-1",
    ],
)
def test_a_failed_wait_for_sh_fails_the_op_the_same_way_whatever_git_did(
    *,
    reaping: str,
    git_ends: int | None,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
    held_git: Callable[[int | None], SimpleNamespace],
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A failed wait for sh fails the op as a local failure, whatever git did meanwhile.

    The reaper's wait for sh fails while git still runs (None), or once git
    has ended by itself and sh has reported its status (0, 1): every time, the
    op stops what is left of sh's group, git included, and fails as a local
    failure whatever sh reported, with its clone's lock released.

    Mutation: going by sh's status after a failed wait makes a git that
    ended by itself the op's outcome (a success, or git's own error), and
    a running one the error of a sh killed before it reported (or, on
    macOS, of a git killed by a signal: there the watchdog's kill(0) does
    not reach sh, which is older than the watchdog).
    """
    if reaping == "pidfd" and not hasattr(os, "pidfd_open"):
        pytest.skip("pidfd_open is Linux's")
    if reaping == "thread":
        monkeypatch.delattr(os, "pidfd_open", raising=False)
    held = held_git(git_ends)
    made, _ = sh_starts
    if git_ends is None:
        undo = _sh_wait_fails(
            monkeypatch,
            made,
            after=lambda _sh: _until_on_this_thread(held.started.exists),
        )
    else:
        undo = _sh_wait_fails(monkeypatch, made, after=_exited)
    clone = _clone(git_origin, tmp_path)
    gone: list[bool | None] = []

    async def main() -> int:
        with pytest.raises(GitCliLocalError, match=_WAIT_FAILED) as info:
            await asyncio.wait_for(
                cli_fetch(
                    clone,
                    "origin",
                    _source(git_origin.url),
                    prune=False,
                    timeout=60,
                    on_gone=gone.append,
                ),
                30,
            )
        await _until(lambda: gone)
        return info.value.returncode

    with capture_records() as logs:
        returncode = _run("asyncio", main)

    assert returncode == -1
    assert gone == [False]
    assert held.started.exists()
    assert not held.gate.exists()  # a running git did not end by itself
    assert processes_with(str(held.git)) == []
    logged = "Could not wait for" if reaping == "thread" else "Could not reap"
    [error] = starting_with(logs.emitted, f"{logged} the sh of git")
    assert error["level"].name == "ERROR"
    assert git_cli.clone_lock_path(clone).read_bytes() == b""
    undo()
    assert made[0].wait(30) is not None


def test_a_wait_for_sh_that_fails_before_sh_starts_git_still_ends_the_op(
    *,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
    held_git: Callable[[int | None], SimpleNamespace],
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A wait for sh that fails before sh starts anything still ends the op.

    The reaper's wait fails before sh has started anything, its watchdog
    included (sh is held at its start here, until it is killed): the op
    kills the group itself, and fails as in every other order.

    Mutation: leaving the group's stop to sh's watchdog leaves the op
    waiting for sh's pipes until the test gives up. On macOS a watchdog
    started after the wait failed would not do either: its kill(0) ends
    itself and what is newer, so neither sh nor a git sh starts after it.
    """
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    held = held_git(None)
    held_sh = tmp_path / "held" / "sh"
    held_sh.write_text(
        "#!/bin/sh\n"
        f'while [ ! -e "{held.gate}" ]; do /bin/sleep 0.05; done\n'
        f'exec {git_cli.SH} "$@"\n'
    )
    held_sh.chmod(0o755)
    monkeypatch.setattr(git_cli, "SH", str(held_sh))
    made, _ = sh_starts
    undo = _sh_wait_fails(monkeypatch, made, after=lambda _sh: None)
    clone = _clone(git_origin, tmp_path)
    gone: list[bool | None] = []

    async def main() -> int:
        with pytest.raises(GitCliLocalError, match=_WAIT_FAILED) as info:
            await asyncio.wait_for(
                cli_fetch(
                    clone,
                    "origin",
                    _source(git_origin.url),
                    prune=False,
                    timeout=60,
                    on_gone=gone.append,
                ),
                30,
            )
        await _until(lambda: gone)
        return info.value.returncode

    with capture_records() as logs:
        returncode = _run("asyncio", main)

    assert returncode == -1
    assert gone == [False]
    assert not held.started.exists()
    assert processes_with(str(held_sh)) == []
    [error] = starting_with(logs.emitted, "Could not wait for the sh of git")
    assert error["level"].name == "ERROR"
    assert git_cli.clone_lock_path(clone).read_bytes() == b""
    undo()
    assert made[0].wait(30) is not None


def test_a_wait_for_sh_that_fails_while_a_stop_runs_still_ends_the_op(
    *,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sh_starts: ShStarts,
    held_git: Callable[[int | None], SimpleNamespace],
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A wait for sh that fails while a stop runs still ends the op, before the kill grace.

    The op ran past its timeout, and its stop's SIGTERM, which the held git
    outlives, is under way when the reaper's wait for sh fails: the caller
    has the timeout, and the stop ends then, the op finished and its clone's
    lock released, rather than at the end of the kill grace, an hour here.

    The timeout counts from once sh has started: sh's start returns here
    only once the held git has said that a SIGTERM no longer ends it. It runs
    out as the test moves the loop's clock on.
    """
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 3600.0)
    held = held_git(None)
    made, _ = sh_starts
    popen = git_cli.subprocess.Popen

    def _once_git_started(args: Sequence[str], *rest: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = popen(args, *rest, **kwargs)
        if proc in made:
            _until_on_this_thread(held.started.exists)
        return proc

    monkeypatch.setattr(git_cli.subprocess, "Popen", _once_git_started)
    undo = _sh_wait_fails(
        monkeypatch, made, after=lambda _sh: _until_on_this_thread(held.termed.exists)
    )
    clone = _clone(git_origin, tmp_path)
    gone: list[bool | None] = []

    async def main() -> None:
        clock = LoopClock()
        started = asyncio.Event()
        fetching = asyncio.create_task(
            cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=3600,
                on_gone=gone.append,
                on_started=started.set,
            )
        )
        async with asyncio.timeout(30):
            await started.wait()
        await loop_turns()  # to the wait for git's group, which counts the timeout
        clock.advance(3600)
        with pytest.raises(GitCliTimeoutError):
            async with asyncio.timeout(30):
                await fetching
        await _until(lambda: gone)

    with capture_records() as logs:
        _run("asyncio", main)

    assert gone == [False]
    assert held.termed.exists()
    assert processes_with(str(held.git)) == []
    [error] = starting_with(logs.emitted, "Could not wait for the sh of git")
    assert error["level"].name == "ERROR"
    assert git_cli.clone_lock_path(clone).read_bytes() == b""
    undo()
    assert made[0].wait(30) is not None


# --- what sh and git get ---------------------------------------------------------

# Stands in for git: what it was given and what it runs with, one item per
# line, as the process it starts sees it (its own fds and signal state are
# what it inherited from git's).
_PROBE = """#!/bin/sh
{{
for a in "$@"; do printf 'arg=%s\\n' "$a"; done
env | LC_ALL=C sort | sed 's/^/env=/'
printf 'cwd=%s\\n' "$(pwd -P)"
printf 'umask=%s\\n' "$(umask)"
{python} -I -S -c '
import os
print("fds=" + ",".join(sorted(os.listdir("/dev/fd"), key=int)))
print("own session=" + str(os.getsid(0) == os.getpgid(0) != {sid}))
'
if [ -r /proc/self/status ]; then
  grep -E "^Sig(Blk|Ign):" /proc/self/status
fi
}} > "$(dirname "$0")/probe.out"
"""


def _probe(tmp_path: Path) -> Path:
    git = tmp_path / "probe" / "git"
    git.parent.mkdir()
    git.write_text(_PROBE.format(python=shutil.which("python3") or "python3", sid=os.getsid(0)))
    git.chmod(0o755)
    return git


async def _start_as_the_loop_does(args: list[str], kwargs: dict[str, Any]) -> None:
    """Run sh as the event loop's own process start ran it, as subprocess.Popen was given it.

    As asyncio's create_subprocess_exec, or uvloop's subprocess_exec on
    uvloop, ran it, with the same command, environment, session and passed
    fd number as subprocess.Popen was given.
    """
    (lock_fd,) = kwargs["pass_fds"]
    held = os.open(os.devnull, os.O_RDONLY)
    os.dup2(held, lock_fd)
    os.close(held)
    stdin_read, stdin_write = os.pipe()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=stdin_read,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=kwargs["env"],
            start_new_session=True,
            pass_fds=(lock_fd,),
        )
        os.close(stdin_read)
        await proc.wait()
    finally:
        os.close(stdin_write)
        os.close(lock_fd)


@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_sh_and_git_get_what_the_event_loop_s_process_start_gave_them(
    loop: str, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sh and git get what the event loop's own process start gave them, fds aside.

    The command, environment, session, working directory, umask and (on
    Linux) blocked and ignored signals that git gets are those the event loop's
    own process start, which 0.10.0-rc.7 used, gave it: on uvloop libuv resets every
    signal to its default and unblocks them all, which subprocess.Popen matches
    here (no signal is blocked, and Popen restores the ones Python ignores). Of
    the fds, git gets the standard streams and the clone's lock only, as it did
    on asyncio's loop; uvloop's start passed every fd not marked close-on-exec
    as well.

    Mutation: keeping the server's environment (env not passed), or not
    passing the clone's lock, fails here.
    """
    pytest.importorskip(loop)
    probe = _probe(tmp_path)
    which = shutil.which
    monkeypatch.setattr(
        git_cli.shutil,
        "which",
        lambda name, path=None: str(probe) if name == "git" else which(name, path=path),
    )
    calls: list[tuple[list[str], dict[str, Any]]] = []
    popen = subprocess.Popen

    def _popen(args: Sequence[str], *rest: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        if list(args[:3]) == [git_cli.SH, "-c", git_cli._STATUS_SCRIPT]:
            calls.append((list(args), dict(kwargs)))
        return popen(args, *rest, **kwargs)

    monkeypatch.setattr(git_cli.subprocess, "Popen", _popen)
    clone = _clone(git_origin, tmp_path)

    async def main() -> tuple[str, str]:
        # The probe fetches nothing: what follows may fail.
        with contextlib.suppress(GitCliError, GitCliLocalError, OSError):
            await cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60)
        assert len(calls) == 1, calls
        started = (probe.parent / "probe.out").read_text()
        (probe.parent / "probe.out").unlink()
        await _start_as_the_loop_does(*calls[0])
        return started, (probe.parent / "probe.out").read_text()

    started, reference = _run(loop, main)

    def _split(dump: str) -> tuple[set[str], list[str]]:
        fds = [line for line in dump.splitlines() if line.startswith("fds=")]
        rest = [line for line in dump.splitlines() if not line.startswith("fds=")]
        assert len(fds) == 1, dump
        return set(fds[0][len("fds=") :].split(",")), rest

    started_fds, started_rest = _split(started)
    reference_fds, reference_rest = _split(reference)
    assert started_rest == reference_rest
    # git holds the standard streams and the clone's lock, and the probe's
    # listing its own fd: nothing else. uvloop's process start closes only
    # the fds marked close-on-exec, so it can pass more.
    (lock_fd,) = calls[0][1]["pass_fds"]
    assert started_fds == {"0", "1", "2", "3", str(lock_fd)}, started
    assert started_fds <= reference_fds
    assert "own session=True" in started_rest
    assert not [line for line in started_rest if line.startswith("env=PYTEST_")]
    if sys.platform.startswith("linux"):
        assert "SigBlk:\t0000000000000000" in started_rest, started
        assert "SigIgn:\t0000000000000000" in started_rest, started
