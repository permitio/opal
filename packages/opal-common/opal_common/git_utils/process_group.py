"""A git process group: git under a watchdog that ends it with its server, and its stop.

git starts children (ssh, git-remote-https, index-pack) that a signal to git
alone leaves running. Each git here runs under sh in a process group of its
own, so that a stop reaches all of them, and a watchdog in the group kills it
once the process that started it is gone.
"""

import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from opal_common.logger import logger

SH = "/bin/sh"
# sh's stdin is a pipe from this process that nothing writes to. A watchdog in
# sh's group reads it (on fd 3, as an asynchronous list's stdin is /dev/null)
# and SIGKILLs the whole group at its end of file: when this process dies, or
# closes the pipe. sh closes fd 3 before git starts, and SIGKILLs the watchdog
# once git is done, and reaps it: left to pid 1 (sh's orphan once sh exits) it
# would be a zombie in the group for as long as pid 1 takes, or for good under
# a pid 1 that reaps nothing; wait's 2>/dev/null keeps the shell's "Killed"
# out of git's stderr. The SIGTERM of a stop ends neither: the watchdog ignores
# it, so a process that dies during the kill grace still takes git with it,
# and sh traps it (a handler, which git does not inherit as it would an
# ignored signal), so sh waits for git and reports its status, and is reaped
# only once git is done. On macOS a kill(0) from a member of a group reaches
# only that member and the members newer than it: there the watchdog's kill
# takes git and what git started, but not sh, nor a git that sh starts after
# it.
#
# WATCHDOG_SCRIPT is that start: $w is the watchdog's pid, for sh to SIGKILL and
# reap once its command is done. What follows it says how sh reports git's
# status: by exiting with it (watched_argv), or on its stdout (opal_server's
# git_cli).
WATCHDOG_SCRIPT = (
    "exec 3<&0 </dev/null; "
    "{ trap '' TERM; read -r _ <&3; kill -KILL 0; } >/dev/null 2>&1 & w=$!; "
    "exec 3<&-; trap : TERM; "
)
_GROUP_POLL_SECONDS = 0.01
# What is kept of git's stderr: its end, where git's own error is. git passes on
# there what the remote writes, however much that is.
_STDERR_TAIL_BYTES = 8000


def watched_argv(argv: list[str], *, prelude: str = "") -> list[str]:
    """``argv`` under sh and its watchdog (WATCHDOG_SCRIPT); sh exits with its status.

    The status is over 128 when a signal killed the command. The caller gives
    sh the read end of a pipe as its stdin, keeps the write end until the
    command is done, and starts it in a session of its own.

    Args:
        argv: The command.
        prelude: A script that sh runs first.
    """
    script = (
        prelude
        + WATCHDOG_SCRIPT
        + '"$@"; s=$?; kill -KILL "$w" 2>/dev/null; wait "$w" 2>/dev/null; exit "$s"'
    )
    return [SH, "-c", script, "sh", *argv]


# kill() of a process group whose members have all exited but are not reaped
# yet (zombies) fails with EPERM on macOS, where Linux signals them without
# error. An op's group holds git's processes only, all of this user, so on
# macOS EPERM says that no member of it is alive. (macOS is for development
# and CI; elsewhere EPERM is a member this process may not signal.)
EPERM_MEANS_NO_LIVE_MEMBER = sys.platform == "darwin"


def live_members(pgid: int) -> bool:
    """Whether process group ``pgid`` has a member that is not a zombie.

    A zombie is dead, and whether it is ever reaped is up to its parent
    (pid 1, once git that started it is gone), not to this op. Without
    /proc, or when it cannot be listed or a process in it cannot be read
    for another reason than being gone (EMFILE, say), any member counts,
    but on macOS kill() tells zombies apart.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not EPERM_MEANS_NO_LIVE_MEMBER
    if not _proc_mounted():
        return True
    return _live_member_in_proc(pgid)


def _proc_mounted() -> bool:
    """Whether /proc lists this system's processes, as on Linux."""
    return Path("/proc/self").is_dir()


def _proc_names() -> list[str]:
    """The names /proc lists: a pid each for the processes, and its own files.

    Raises:
        OSError: /proc cannot be listed.
    """
    return [entry.name for entry in Path("/proc").iterdir()]


def _read_proc_stat(name: str) -> str:
    """The text of /proc/<name>/stat.

    Raises:
        OSError: it cannot be read; FileNotFoundError or ProcessLookupError
            once the process is gone.
    """
    with Path(f"/proc/{name}/stat").open(encoding="utf-8", errors="replace") as f:
        return f.read()


# Where a process's group is among the fields of /proc/<pid>/stat after its
# command: state, ppid, pgrp, ...
_STAT_PGRP = 2


def _live_member_in_proc(pgid: int) -> bool:
    """Whether /proc lists a member of ``pgid`` that is not a zombie (live_members).

    True when /proc cannot be listed, or a process in it cannot be read
    for another reason than being gone.
    """
    try:
        names = _proc_names()
    except OSError:
        return True
    for name in names:
        if not name.isdigit():
            continue
        try:
            fields = _read_proc_stat(name).rpartition(")")[2].split()
        except FileNotFoundError, ProcessLookupError:
            continue  # gone meanwhile
        except PermissionError:
            continue  # another user's (/proc's hidepid=1); git's are this one's
        except OSError:
            return True  # it may be the group's
        if len(fields) > _STAT_PGRP and fields[_STAT_PGRP] == str(pgid) and fields[0] not in "ZX":
            return True
    return False


def wait_for_end(proc: subprocess.Popen[bytes], timeout: float, stderr: bytearray) -> bool:
    """Wait up to ``timeout`` seconds for git's end, and read its stderr; whether it has ended.

    It has once every process that holds its stderr has closed it, git's
    children included, and sh is reaped. Blocking. Call it again after a
    False, with the same ``stderr``, to wait on.

    Args:
        proc: The sh of watched_argv, with its stderr a pipe.
        timeout: The seconds to wait.
        stderr: Gets the last _STDERR_TAIL_BYTES of what git writes, and
            once it has ended the whole lines of them alone.
    """
    deadline = time.monotonic() + timeout
    pipe = proc.stderr
    if pipe is not None and not pipe.closed:
        poller = select.poll()
        poller.register(pipe, select.POLLIN)
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not poller.poll(left * 1000):
                return False
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk:
                pipe.close()
                if len(stderr) == _STDERR_TAIL_BYTES:
                    # From the start of a line: a part of one can hold a part of a
                    # secret, which no redaction finds.
                    stderr[:] = stderr.partition(b"\n")[2]
                break
            stderr += chunk
            del stderr[:-_STDERR_TAIL_BYTES]
    try:
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return False
    return True


def _group_ended(proc: subprocess.Popen[bytes], timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for git's whole group to be gone; whether it is.

    git can end before a process it started, which need not hold git's stderr.
    """
    deadline = time.monotonic() + timeout
    if not wait_for_end(proc, timeout, bytearray()):
        return False
    while live_members(proc.pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_GROUP_POLL_SECONDS)
    return True


def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    # The group id is sh's pid (start_new_session made it a session leader). Once
    # sh is reaped that id is given out again, but not while the group has a member.
    if proc.returncode is not None and not live_members(proc.pid):
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass  # the whole group has already exited
    except PermissionError as e:
        if EPERM_MEANS_NO_LIVE_MEMBER:
            return  # macOS: every member has exited, none is reaped yet
        # A member this process may not signal: the stop's wait for the group
        # then runs out, and its caller counts git as outliving the stop.
        logger.warning(
            "Could not signal the process group {pgid} of git: {err!r}",
            pgid=proc.pid,
            err=e,
        )


def stop_group(proc: subprocess.Popen[bytes], grace: float, *, kill_wait: float, what: str) -> bool:
    """Stop git's process group: SIGTERM, then SIGKILL after ``grace`` seconds.

    Blocking; run it off the event loop.

    Each wait drains stderr (a child blocked writing to a full pipe could
    not exit), and is for every member of the group: a process that git
    started can ignore the SIGTERM that ended git. After a SIGKILL that is
    the watchdog too, which the SIGKILL keeps sh from reaping, and which
    holds sh's copies of any lock git was given until it is gone (on macOS,
    whose kill() answers for a member still exiting as for a zombie, the
    wait can end a moment before it has closed them).

    Args:
        proc: The sh of watched_argv, the leader of a session of its own, with
            its stderr a pipe.
        grace: Seconds the group gets to end on SIGTERM; 0 or less kills at once.
        kill_wait: Seconds to wait for the group after the SIGKILL.
        what: The git command, for the log lines.

    Returns:
        Whether the whole group has exited: False when a member outlived the
        SIGKILL wait (stuck in uninterruptible I/O), and so may still write.
    """
    if grace > 0:
        _signal_group(proc, signal.SIGTERM)
        if _group_ended(proc, grace):
            logger.info(
                "Stopped {what} (pid {pid}): SIGTERM was enough",
                what=what,
                pid=proc.pid,
            )
            return True
        logger.warning(
            "{what} (pid {pid}) still running {grace}s after SIGTERM; sending SIGKILL",
            what=what,
            pid=proc.pid,
            grace=grace,
        )
    _signal_group(proc, signal.SIGKILL)
    if not _group_ended(proc, kill_wait):
        return _outlived_sigkill(proc, kill_wait, what)
    logger.info("Stopped {what} (pid {pid}) with SIGKILL", what=what, pid=proc.pid)
    return True


def _outlived_sigkill(proc: subprocess.Popen[bytes], kill_wait: float, what: str) -> bool:
    """Log the git that outlived its SIGKILL, and close the server's end of its stderr.

    Nothing reads that stderr after a stop, and the SIGKILLed members die
    before they write again. Left open, the pipe lasts until the Popen is
    freed, which subprocess puts off while sh still runs.
    """
    logger.error(
        "{what} (pid {pid}) still running {secs}s after SIGKILL (stuck in "
        "uninterruptible I/O?); a later git operation removes what it leaves in "
        "the clone",
        what=what,
        pid=proc.pid,
        secs=kill_wait,
    )
    if proc.stderr is not None:
        proc.stderr.close()
    return False
