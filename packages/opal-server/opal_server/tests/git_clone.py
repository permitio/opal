"""Clones for tests to start from: one made by git and laid out as the
scopes fetcher lays out its clones (a ``.git`` directory and no worktree
checked out), the layout of the refs of a clone an earlier release made, and
an empty clone where a scope fetcher looks for its source's.

Also the plain helpers that several modules of git tests share, and the event
loop and clock helpers they share with other modules. A fixture that tests ask
for by name is in conftest.py; a module that needs a variant of a helper
defines it next to its tests."""

import asyncio
import errno
import os
import shutil
import stat
import subprocess
import sys
import time
from functools import partial
from pathlib import Path

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server.git_cli import cli_clone, write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

# Taken at import: tests put a git of their own first on PATH, or a stand-in
# in subprocess.Popen's place, for the git ops they test, not for the clone
# they start from.
_GIT = shutil.which("git") or "git"
_POPEN = subprocess.Popen


def git_clone(url: str, dest: Path) -> None:
    """Clone ``url`` to ``dest`` with git.

    The repo-root conftest keeps every git config of the machine out.

    Raises:
        subprocess.CalledProcessError: git failed; its stderr is on the error.
    """
    args = [_GIT, "clone", "--quiet", "--no-checkout", "--", url, str(dest)]
    with _POPEN(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    ) as git:
        _, stderr = git.communicate()
    if git.returncode != 0:
        raise subprocess.CalledProcessError(git.returncode, args, stderr=stderr)


def unpack_refs(git_dir: Path) -> None:
    """Move every ref of ``git_dir``'s packed-refs into a file of its own, and
    remove packed-refs: how an earlier release, which cloned with libgit2,
    left a clone's refs until its first repack."""
    packed = git_dir / "packed-refs"
    for line in packed.read_text().splitlines():
        if line.startswith(("#", "^")):
            continue
        oid, name = line.split(" ", 1)
        loose = git_dir / name
        loose.parent.mkdir(parents=True, exist_ok=True)
        loose.write_text(f"{oid}\n")
    packed.unlink()


def empty_scope_clone(fetcher: GitPolicyFetcher) -> None:
    """A clone with no commit where ``fetcher`` looks for its source's,
    recorded as this server records the clones it made, so that a sync of it
    fetches rather than clones again."""
    path = fetcher._repo_path
    repo = pygit2.init_repository(str(path))
    try:
        repo.remotes.create(fetcher._remote, fetcher._source.url)
        repo.config["opal.cloned"] = True
    finally:
        repo.free()
    write_clone_id_marker(path / ".git", path.name)


def land_git_op(op: partial) -> None:
    """What a scope fetcher's git op (``op``, as run_git_cli_op is given it)
    leaves when it succeeds: for a clone, a clone with no commit of its
    source; for a fetch, nothing new. For tests that stand in for git."""
    if op.func is cli_clone:
        url, path = op.args[0], op.args[1]
        repo = pygit2.init_repository(str(path))
        try:
            repo.remotes.create(op.keywords["remote"], url)
        finally:
            repo.free()


def clone_at(path: Path, origin_url: str, url: str) -> None:
    """A clone of ``origin_url`` at ``path`` whose remote is ``url``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    git_clone(origin_url, path)
    repo = pygit2.Repository(str(path))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


def remote_refs(path: Path) -> dict:
    """The commit of each remote branch of the clone at ``path``, by ref."""
    repo = pygit2.Repository(str(path))
    try:
        return {
            name: str(repo.references[name].resolve().target)
            for name in repo.references
            if name.startswith("refs/remotes/") and not name.endswith("/HEAD")
        }
    finally:
        repo.free()


def run_git(*args, cwd=None):
    """The test's own ``git args``, with an author for a commit it makes."""
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def git_source(url: str) -> GitPolicyScopeSource:
    """A source on ``master`` without credentials."""
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData(auth_type="none")
    )


def git_source_with(url: str, auth=None) -> GitPolicyScopeSource:
    """A source on ``master`` with ``auth``, or without credentials."""
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=auth or NoAuthData(auth_type="none"),
    )


class RecordedUpdates(PolicyFetcherCallbacks):
    """Records each update a fetcher reports, as (old head, head)."""

    def __init__(self) -> None:
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


def git_op_failures(calls):
    """The tags of each git op failure counted in ``calls``, what conftest.py's
    ``emitted`` captured."""
    return [
        tags for metric, tags in calls if metric == "opal_server.scopes.git_op_failures"
    ]


def fresh_fetcher_state(monkeypatch) -> None:
    """No clone open, fetched, locked or backed off in this process, for the
    test. For a module's own autouse fixture to call."""
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})


def cleared_fetcher_caches():
    """No clone open, fetched or locked in this process, before the test and
    after it. For a module's own autouse fixture to ``yield from``."""
    GitPolicyFetcher.repos.clear()
    GitPolicyFetcher.repos_last_fetched.clear()
    GitPolicyFetcher.repo_locks.clear()
    yield
    GitPolicyFetcher.repos.clear()
    GitPolicyFetcher.repos_last_fetched.clear()
    GitPolicyFetcher.repo_locks.clear()


def run_on_loop(loop: str, main):
    """Run ``main()`` on a new event loop of this kind, then end the loop as
    asyncio.run does: cancel every task left, let them finish, close it."""
    if loop == "uvloop":
        new_loop = pytest.importorskip("uvloop").new_event_loop()
    else:
        new_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(new_loop)
    try:
        return new_loop.run_until_complete(main())
    finally:
        try:
            left = asyncio.all_tasks(new_loop)
            for task in left:
                task.cancel()
            new_loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
            new_loop.run_until_complete(new_loop.shutdown_default_executor())
        finally:
            asyncio.set_event_loop(None)
            new_loop.close()


def ignore_sigterm(started: Path) -> str:
    """The body (sh) of an ``ssh`` that ignores SIGTERM, then makes ``started``;
    on each SIGTERM it makes sigterm_seen(started), and goes on for an hour."""
    return (
        f'exec "{sys.executable}" -c "import signal, sys, time; '
        "signal.signal(signal.SIGTERM, "
        "lambda *_: open(sys.argv[1] + '.term', 'w').close()); "
        f"open(sys.argv[1], 'w').close(); time.sleep(3600)\" '{started}' \"$@\""
    )


def sigterm_seen(started: Path) -> Path:
    """The file an ignore_sigterm ssh makes once it got SIGTERM: the op's group
    is then in its SIGTERM grace."""
    return started.with_name(f"{started.name}.term")


def out_of_reach(started: Path, release: Path) -> str:
    """The body (sh) of an ``ssh`` that moves to a session of its own (out of
    the group's reach, as a process in uninterruptible I/O is out of SIGKILL's),
    keeps the op's stderr and lock, then makes ``started``, and exits once
    ``release`` exists (two minutes at most)."""
    script = (
        "import os, sys, time\n"
        "os.setsid()\n"
        "open(sys.argv[1], 'w').close()\n"
        "deadline = time.monotonic() + 120\n"
        "while not os.path.exists(sys.argv[2]) and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
    )
    return f"exec \"{sys.executable}\" -c \"{script}\" '{started}' '{release}'"


def open_pipes_and_files() -> set:
    """This process's open pipes and files, as (fd, device, inode).

    Sockets are left out, as in-process clients (metrics) open and close
    theirs at any time. Compare with ``<=``: other tests' objects may
    close fds of theirs meanwhile.
    """
    found = set()
    for name in os.listdir("/dev/fd"):
        try:
            st = os.fstat(int(name))
        except OSError as e:
            if e.errno != errno.EBADF:
                raise
            continue  # closed since the listing: the listing's own
        if stat.S_ISFIFO(st.st_mode) or stat.S_ISREG(st.st_mode):
            found.add((int(name), st.st_dev, st.st_ino))
    return found


class ManualClock:
    """A clock that stands still until the test sets ``now``."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TimeWith:
    """The ``time`` module with another ``monotonic``: for the ``time`` of a
    module whose waits a test counts itself."""

    def __init__(self, monotonic) -> None:
        self.monotonic = monotonic

    def __getattr__(self, name: str):
        return getattr(time, name)


class LoopClock:
    """The running event loop's clock, which the test moves on: a timeout an
    hour away ends when the test calls ``advance``, after what it waited for
    has happened, and never because the machine was slow. On asyncio's loop
    and on uvloop.

    Real time goes on underneath, so what polls the loop still polls. A guard
    (asyncio.timeout) set before ``advance`` runs out with it: set it after.
    """

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self._real, self.real_call_later = loop.time, loop.call_later
        self._ahead = 0.0
        loop.time = self.time
        if not isinstance(loop, asyncio.BaseEventLoop):
            # uvloop's timers do not read loop.time.
            loop.call_later = self._call_later
            loop.call_at = partial(_PolledTimer, self)

    def time(self) -> float:
        return self._real() + self._ahead

    def advance(self, seconds: float) -> None:
        self._ahead += seconds

    def _call_later(self, delay, callback, *args, context=None):
        return _PolledTimer(self, self.time() + delay, callback, *args, context=context)


class _PolledTimer:
    """A timer that looks at a LoopClock every 20 ms."""

    def __init__(self, clock, when, callback, *args, context=None) -> None:
        self._clock, self._when = clock, when
        self._callback = partial(callback, *args)
        self._context = context
        self._wait()

    def _wait(self) -> None:
        left = min(max(self._when - self._clock.time(), 0.0), 0.02)
        self._handle = self._clock.real_call_later(
            left, self._look, context=self._context
        )

    def _look(self) -> None:
        if self._clock.time() < self._when:
            self._wait()
        else:
            self._callback()

    def cancel(self) -> None:
        self._handle.cancel()
