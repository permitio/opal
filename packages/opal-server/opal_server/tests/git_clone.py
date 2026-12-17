"""Clones for tests to start from, and the helpers that git tests share.

The clones: one made by git and laid out as the
scopes fetcher lays out its clones (a ``.git`` directory and no worktree
checked out), the layout of the refs of a clone an earlier release made, and
an empty clone where a scope fetcher looks for its source's.

Also the plain helpers that several modules of git tests share, and the event
loop and clock helpers they share with other modules. A fixture that tests ask
for by name is in conftest.py; a module that needs a variant of a helper
defines it next to its tests.
"""

import asyncio
import errno
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import pygit2
import pytest
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_server.git_cli import cli_clone, write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator
    from functools import partial

# Taken at import: tests put a git of their own first on PATH, or a stand-in
# in subprocess.Popen's place, for the git ops they test, not for the clone
# they start from.
_GIT = shutil.which("git") or "git"
_POPEN = subprocess.Popen


def on_path(name: str) -> str:
    """The executable ``name`` on PATH, as a process started now would find it."""
    path = shutil.which(name)
    assert path is not None, f"these tests need {name} on PATH"
    return path


def git_clone(url: str, dest: Path) -> None:
    """Clone ``url`` to ``dest`` with git.

    The repo-root conftest keeps every git config of the machine out.

    Raises:
        subprocess.CalledProcessError: git failed; its stderr is on the error.
    """
    args = [_GIT, "clone", "--quiet", "--no-checkout", "--", url, str(dest)]
    with _POPEN(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as git:
        _, stderr = git.communicate()
    if git.returncode != 0:
        raise subprocess.CalledProcessError(git.returncode, args, stderr=stderr)


def unpack_refs(git_dir: Path) -> None:
    """Move every ref of ``git_dir``'s packed-refs into a file of its own, and remove packed-refs.

    This is how an earlier release, which cloned with libgit2, left a clone's
    refs until its first repack.
    """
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
    """A clone with no commit where ``fetcher`` looks for its source's.

    It is recorded as this server records the clones it made, so that a sync
    of it fetches rather than clones again.
    """
    path = fetcher._repo_path
    repo = pygit2.init_repository(str(path))
    try:
        repo.remotes.create(fetcher._remote, fetcher._source.url)
        repo.config["opal.cloned"] = True
    finally:
        repo.free()
    write_clone_id_marker(path / ".git", path.name)


def land_git_op(op: partial[object]) -> None:
    """Leave what a scope fetcher's git op (``op``, as run_git_cli_op is given it) leaves.

    What it leaves when it succeeds: for a clone, a clone with no commit of
    its source; for a fetch, nothing new. For tests that stand in for git.
    """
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


def remote_refs(path: Path) -> dict[str, str]:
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


def run_git(*args: str | os.PathLike[str], cwd: str | os.PathLike[str] | None = None) -> None:
    """The test's own ``git args``, with an author for a commit it makes."""
    subprocess.run(  # noqa: S603  # the test's own git command
        [on_path("git"), "-c", "user.name=t", "-c", "user.email=t@e", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def git_source(url: str) -> GitPolicyScopeSource:
    """A source on ``master`` without credentials."""
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData(auth_type="none")
    )


def git_source_with(
    url: str,
    auth: NoAuthData | SSHAuthData | GitHubTokenAuthData | UserPassAuthData | None = None,
) -> GitPolicyScopeSource:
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
        self.updates: list[tuple[str | None, str]] = []

    @override
    async def on_update(self, old_head: str | None, head: str) -> None:
        self.updates.append((old_head, head))


def updates_of(fetcher: GitPolicyFetcher) -> list[tuple[str | None, str]]:
    """The updates ``fetcher`` reported to its RecordedUpdates callbacks, as (old head, head)."""
    callbacks = fetcher.callbacks
    assert isinstance(callbacks, RecordedUpdates), callbacks
    return callbacks.updates


def git_op_failures(
    calls: Iterable[tuple[str, dict[str, str] | None]],
) -> list[dict[str, str] | None]:
    """The tags of each git op failure counted in ``calls``.

    ``calls`` is what conftest.py's ``emitted`` captured.
    """
    return [tags for metric, tags in calls if metric == "opal_server.scopes.git_op_failures"]


def fresh_fetcher_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """No clone open, fetched, locked or backed off in this process, for the test.

    For a module's own autouse fixture to call.
    """
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})


def cleared_fetcher_caches() -> Iterator[None]:
    """No clone open, fetched or locked in this process, before the test and after it.

    For a module's own autouse fixture to ``yield from``.
    """
    GitPolicyFetcher.repos.clear()
    GitPolicyFetcher.repos_last_fetched.clear()
    GitPolicyFetcher.repo_locks.clear()
    yield
    GitPolicyFetcher.repos.clear()
    GitPolicyFetcher.repos_last_fetched.clear()
    GitPolicyFetcher.repo_locks.clear()


def run_on_loop[T](loop: str, main: Callable[[], Awaitable[T]]) -> T:
    """Run ``main()`` on a new event loop of this kind, then end the loop as asyncio.run does.

    Ending it: cancel every task left, let them finish, close it.
    """
    if loop == "uvloop":
        uvloop = pytest.importorskip("uvloop")
        new_loop = cast("asyncio.AbstractEventLoop", uvloop.new_event_loop())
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
    """The body (sh) of an ``ssh`` that ignores SIGTERM, then makes ``started``.

    On each SIGTERM it makes sigterm_seen(started), and goes on for an hour.
    """
    return (
        f'exec "{sys.executable}" -c "import signal, sys, time; '
        "signal.signal(signal.SIGTERM, "
        "lambda *_: open(sys.argv[1] + '.term', 'w').close()); "
        f"open(sys.argv[1], 'w').close(); time.sleep(3600)\" '{started}' \"$@\""
    )


def sigterm_seen(started: Path) -> Path:
    """The file an ignore_sigterm ssh makes once it got SIGTERM.

    The op's group is then in its SIGTERM grace.
    """
    return started.with_name(f"{started.name}.term")


def out_of_reach(started: Path, release: Path) -> str:
    """The body (sh) of an ``ssh`` that moves to a session of its own, out of the group's reach.

    Out of the group's reach as a process in uninterruptible I/O is out of
    SIGKILL's. It keeps the op's stderr and lock, then makes ``started``, and
    exits once ``release`` exists (two minutes at most).
    """
    script = (
        "import os, sys, time\n"
        "os.setsid()\n"
        "open(sys.argv[1], 'w').close()\n"
        "deadline = time.monotonic() + 120\n"
        "while not os.path.exists(sys.argv[2]) and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
    )
    return f"exec \"{sys.executable}\" -c \"{script}\" '{started}' '{release}'"


def open_pipes_and_files() -> set[tuple[int, int, int]]:
    """This process's open pipes and files, as (fd, device, inode).

    Sockets are left out, as in-process clients (metrics) open and close
    theirs at any time. Compare with ``<=``: other tests' objects may
    close fds of theirs meanwhile.
    """
    found: set[tuple[int, int, int]] = set()
    for entry in Path("/dev/fd").iterdir():
        name = entry.name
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
    """The ``time`` module with another ``monotonic``.

    For the ``time`` of a module whose waits a test counts itself.
    """

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self.monotonic = monotonic

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)
