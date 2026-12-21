"""git run in the policy repository's clone: off the event loop, with a time limit and a stop.

A thread cannot be stopped, so what ends at the limit, or when the server
stops, is git itself, with the children it started (process_group). What a
killed git leaves in the clone, such as an ``index.lock``, is removed before
the next one runs.
"""

import math
import os
import subprocess
import threading
import time
from collections.abc import Callable  # noqa: TC003  # inspect.signature evaluates annotations
from pathlib import Path

from git import Git, GitCommandError, GitError
from opal_common.async_utils import run_to_its_end
from opal_common.git_utils.kill_leftovers import (
    killed_by_signal,
    partial_downloads,
    remove_kill_leftovers,
)
from opal_common.git_utils.process_group import (
    live_members,
    stop_group,
    wait_for_end,
    watched_argv,
)
from opal_common.logger import logger

# A stop has to end within gunicorn's graceful timeout (20 seconds by default):
# the SIGTERM grace, then the wait for the group after SIGKILL.
_TERM_GRACE_SECONDS = 5.0
_KILL_WAIT_SECONDS = 5.0
# How often a running git is checked for its limit and for a stop.
_POLL_SECONDS = 0.1
_GIT_ENV = {
    # GitPython's, for the errors that the log quotes.
    "LANGUAGE": "C",
    "LC_ALL": "C",
    # Nobody is there to answer a prompt.
    "GIT_TERMINAL_PROMPT": "0",
    # The policy is read from the commits, which hold git-lfs's pointers: a
    # checkout has no need of the files they point to, nor of the network.
    "GIT_LFS_SKIP_SMUDGE": "1",
}


class GitTimeoutError(GitError):
    """git ran past its time limit and was stopped."""


class GitStoppedError(GitError):
    """git was stopped, or not started, as CloneGit.stopping is set: the server stops, say."""


class CloneGit:
    """Runs git in one clone, for the only process that writes in it.

    One command runs at a time: the caller holds a lock for as long as it
    uses the clone (the policy source's).
    """

    def __init__(self, clone_path: str | os.PathLike[str]) -> None:
        """Run git in the clone at ``clone_path``, which need not be there yet."""
        self.path = Path(clone_path)
        #: Ends the git that runs, and the waits between tries. Set when the
        #: caller of in_thread is cancelled, and by who needs the clone during
        #: a repack of it.
        self.stopping = threading.Event()
        # The process group of a git that outlived its SIGKILL.
        self._outlived: int | None = None

    async def in_thread[R](self, func: Callable[[], R]) -> R:
        """Run ``func``, which runs git through this, in a thread; what it returns.

        A cancelled caller stops git, and ends only once ``func`` has
        returned: until then the clone is in use.
        """
        self.stopping.clear()
        return await run_to_its_end(func, on_cancel=self.stopping.set)

    def remove_leftovers(self) -> None:
        """Remove what the git of a server that was killed left in the clone.

        For the start of a server, before it runs any git: the watchdog of
        the last server's git ended it with that server.
        """
        remove_kill_leftovers(self.path)

    def run(
        self,
        command: str,
        *args: str,
        config: tuple[str, ...] = (),
        env: dict[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        timeout: float = 0,
        timeout_setting: str = "",
    ) -> None:
        """Run ``git <command> <args>``, and wait for its end.

        Blocking; run it off the event loop (in_thread).

        Args:
            command: The git command, such as ``fetch``.
            args: Its arguments.
            config: The settings of git's config it runs with, each ``key=value``.
            env: Variables to add to the environment of this process, of which
                git gets all but OPAL's settings (``OPAL_*``): they hold its
                secrets, and git, and the helpers and ssh it runs, need none.
            cwd: Where git runs; by default, in the clone.
            timeout: Seconds after which git is stopped; 0 or less sets no limit.
            timeout_setting: The setting that gives ``timeout``, for the error.

        Raises:
            GitTimeoutError: git ran past ``timeout`` and was stopped.
            GitStoppedError: ``stopping`` is set.
            GitCommandError: git failed.
            GitError: a git that outlived an earlier stop still runs in the clone.
        """
        self._refuse_beside_outlived()
        if self.stopping.is_set():
            msg = f"git {command} was not started: it was told to stop"
            raise GitStoppedError(msg)
        settings = [part for setting in config for part in ("-c", setting)]
        argv = [Git.GIT_PYTHON_GIT_EXECUTABLE or "git", *settings, command, *args]
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("OPAL_")}
        # The watchdog's: it ends git when this process, the only one that
        # holds the write end, is gone.
        watched, watching = os.pipe()
        try:
            try:
                proc = subprocess.Popen(  # noqa: S603  # sh's fixed watchdog script, then git's argv
                    watched_argv(argv),
                    stdin=watched,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    cwd=self.path if cwd is None else cwd,
                    env={**inherited, **_GIT_ENV, **(env or {})},
                    start_new_session=True,
                )
            finally:
                os.close(watched)
            stderr = self._wait(proc, timeout)
            if stderr is None:
                stopping = self.stopping.is_set()
                self._stop(proc, command)
                if stopping:
                    msg = f"git {command} was told to stop"
                    raise GitStoppedError(msg)
                msg = (
                    f"git {command} of the policy repository ran for {timeout:g} seconds "
                    f"and was stopped; {timeout_setting} sets this limit (0 for none)"
                )
                raise GitTimeoutError(msg)
        finally:
            os.close(watching)
        if proc.returncode == 0:
            return
        if killed_by_signal(proc.returncode):  # an OOM kill, say
            remove_kill_leftovers(self.path)
        else:
            self._remove_partial_downloads()
        raise GitCommandError(argv, proc.returncode, stderr)

    def _wait(self, proc: subprocess.Popen[bytes], timeout: float) -> bytes | None:
        """The end of git's stderr once it has ended; None once it is to be stopped."""
        deadline = time.monotonic() + (timeout if timeout > 0 else math.inf)
        stderr = bytearray()
        while not wait_for_end(proc, _POLL_SECONDS, stderr):
            if self.stopping.is_set() or time.monotonic() >= deadline:
                return None
        return bytes(stderr)

    def _stop(self, proc: subprocess.Popen[bytes], command: str) -> None:
        what = f"git {command} of the policy repository"
        if stop_group(proc, _TERM_GRACE_SECONDS, kill_wait=_KILL_WAIT_SECONDS, what=what):
            remove_kill_leftovers(self.path)
        else:
            self._outlived = proc.pid

    def _remove_partial_downloads(self) -> None:
        """Remove what a git that failed had not finished: it removes its locks alone."""
        for path in partial_downloads(self.path / ".git" / "objects")[0]:
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                logger.warning(
                    "Could not remove {path}, left by a git that failed: {err!r}",
                    path=str(path),
                    err=e,
                )

    def _refuse_beside_outlived(self) -> None:
        """Clean up after a git that outlived its stop, once it has ended.

        Raises:
            GitError: it still runs, and may still write in the clone.
        """
        if self._outlived is None:
            return
        if live_members(self._outlived):
            msg = (
                f"git was not started: an earlier git (process group {self._outlived}) "
                f"that outlived its SIGKILL still runs in {self.path}"
            )
            raise GitError(msg)
        self._outlived = None
        remove_kill_leftovers(self.path)
