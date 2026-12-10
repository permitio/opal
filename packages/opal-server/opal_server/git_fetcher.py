import asyncio
import base64
import binascii
import datetime
import errno
import fcntl
import hashlib
import hmac
import inspect
import ipaddress
import itertools
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import thread as cf_thread
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from pathlib import Path
from typing import (
    AbstractSet,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    cast,
)
from urllib.parse import urlsplit

import pygit2
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
from ddtrace import tracer
from git import Commit as GitCommit
from git import Repo
from git.exc import GitCommandError
from opal_common.async_utils import run_sync
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.http_utils import redact_sensitive_text, redact_url
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    SSHAuthData,
    UserPassAuthData,
)
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    CLONE_ID_MARKER,
    GitCliBusyError,
    GitCliError,
    GitCliHostKeyError,
    GitCliLocalError,
    GitCliRefusedSourceError,
    LowDiskSpaceError,
    cli_clone,
    cli_fetch,
    clone_id_problem,
    clone_timeout,
    clones_total,
    host_key_record,
    known_hosts_file,
    known_hosts_problem,
    low_disk_problem,
    max_total_clone_bytes,
    note_clone_size,
    refuse_low_disk,
    routes_through_git,
    source_auth_problem,
    ssh_host_port,
    stored_remote_url,
    total_problem,
    write_clone_id_marker,
)
from opal_server.scopes.source_url import (
    HOST_PATTERN_PROBLEM,
    ResolvedHosts,
    ScopeSourceRefusedError,
    check_stored_source,
    checks_redirects,
    follow_no_redirects,
    holds_host_pattern,
    is_policy_repo_url,
    source_host,
)
from pygit2 import (
    KeypairFromMemory,
    RemoteCallbacks,
    Repository,
    Username,
    UserPass,
    clone_repository,
    discover_repository,
    reference_is_valid_name,
)
from pygit2.enums import CredentialType, FetchPrune
from pygit2.ffi import C as libgit2

# Source ids whose scope git op (clone/fetch) is still running on a pool thread
# — including one that already exceeded its timeout but whose blocking pygit2
# call has not yet returned. Guarded by a lock because it is cleared from the
# pool thread (see ``run_in_git_executor``) and read/written from the event
# loop. Used to guarantee at most one live git op per repository, since pygit2
# ``Repository`` objects are not thread-safe.
_git_busy: set = set()
_git_busy_lock = threading.Lock()
# A wait for an op to be gone: the waiting event loop, and the future it awaits.
_OpGoneWaiter = Tuple[asyncio.AbstractEventLoop, asyncio.Future]
# What waits for a source's git op to leave flight (wait_for_git_op_gone):
# source id -> its waiters. Guarded by _git_busy_lock: a libgit2 op leaves
# flight on its own thread.
_op_gone_waiters: Dict[str, List[_OpGoneWaiter]] = {}
# The timeout each op in flight was started with (busy key -> seconds; 0 or
# less, or not finite: none), which a sync waiting for it waits up to
# (fetch_and_notify_on_changes). Guarded by _git_busy_lock.
_git_op_timeouts: Dict[str, float] = {}


class GitConcurrencyLimitExceeded(RuntimeError):
    """Raised when in-flight (live + zombie) git ops reach
    SCOPES_GIT_MAX_ZOMBIES."""


class GitHostShareExceeded(GitConcurrencyLimitExceeded):
    """Raised for a clone or fetch of a source whose host has taken its
    SCOPES_GIT_HOST_SHARE of timed-out ops while another of its ops is in
    flight."""


class GitScopeOpInFlight(GitConcurrencyLimitExceeded):
    """Raised for a clone or fetch of a scope that has one alive already, past
    its timeout or not, whatever its source: a scope never has more than
    one."""


class SourceLookupTimeoutError(TimeoutError):
    """The check of a source's URL before its clone or fetch, the lookup of its
    host name included, ran past SCOPES_GIT_FETCH_TIMEOUT; nothing ran.

    A TimeoutError, so the op counts, logs and backs off as one.
    """


class CredentialsNotGivenError(pygit2.GitError):
    """libgit2 asked GitCallback for credentials it does not give: for a URL
    that is not the source's own server, or of a kind the source has none
    of.

    Raised from the callback, kept by pygit2 and raised again from the
    clone or fetch, where it counts as a git error.
    """


class CloneTooLargeError(pygit2.GitError):
    """A scope clone's download, or the clone once a clone or fetch ended, is
    past SCOPES_GIT_MAX_CLONE_BYTES.

    Raised from GitCallback.transfer_progress (libgit2 stops the op), or
    by the fetcher once an op ended.
    """


def max_clone_bytes() -> int:
    """SCOPES_GIT_MAX_CLONE_BYTES when it is a positive number; 0 (no limit)
    otherwise."""
    try:
        limit = int(opal_server_config.SCOPES_GIT_MAX_CLONE_BYTES)
    except TypeError, ValueError:
        return 0
    return max(limit, 0)


class HostKeyRefusedError(pygit2.GitError):
    """The git host's SSH key, refused by libgit2: not the one recorded for the
    host, or, with SCOPES_GIT_SSH_KNOWN_HOSTS set, not in that file.

    Raised from GitCallback.certificate_check, kept by pygit2 and raised
    again from the clone or fetch.
    """


class CloneNotPopulatedError(ValueError):
    """This clone has not been populated yet: the remote-tracking namespace
    is EMPTY (no refs/remotes/<remote>/* at all), or its first clone or fetch
    has not finished (clone_landed).

    Distinct from BranchHeadNotFoundError, which means a populated clone
    lacks the configured branch: a misconfiguration, or a branch pushed after
    the clone's last fetch (see that class). This is transient by
    construction: _clone() rmtree's the destination and libgit2 clones INTO
    the final path, so for the whole duration of a recovery re-clone the dir
    exists with no remote refs, and then with some of them, written one at a
    time, until the clone ends. With SCOPES_GIT_FETCH_WITH_CLI on, git clones
    into a ``.<source id>.clone-*`` directory beside the final path and
    renames it into place once complete, so the final path does not exist
    meanwhile: the bundle route raises this for a missing final path while
    such a directory sits beside it (git_cli.clone_under_way).

    Deliberately derived from DISK, not from the in-flight marker: that marker
    is a per-process module global, written only by the leader's sync, while
    GET /scopes/{id}/policy is served by any worker. Keying the 503/409 split
    on it made every NON-leader worker answer 409 "not retryable" throughout a
    recovery — the exact inversion the split exists to prevent, on N-1 of N
    workers. Disk truth is identical on every worker.

    Subclasses ValueError so broad handlers still catch it.

    ``waited_seconds`` is how long a request was held waiting for this clone
    before the error was surfaced, and ``client_disconnected`` says the caller
    hung up while it was held, so the answer about to be shaped goes nowhere.
    Both are declared here with defaults rather than read with a getattr
    default at each handler: a raise path that forgets to set one then shows
    up as an explicit default in one place, instead of being
    indistinguishable from "did not wait" at every reader.
    """

    waited_seconds: float = 0.0
    client_disconnected: bool = False


class _InvalidClone(Exception):
    """The clone is not a repository, or is corrupt beyond use: delete it and
    clone again.

    ``reason`` tags opal_server.scopes.clone_deletions.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _check_object_dirs_readable(git_dir: Path, oid: str) -> None:
    """Raise PermissionError when this process cannot list a directory libgit2
    reads ``oid`` from: objects/, its loose fan-out directory, objects/pack.

    libgit2 reads an object in a directory it cannot list as not found, which
    says nothing about the clone. A fan-out or pack directory that is not
    there is no fault: the object lives elsewhere.
    """
    objects = git_dir / "objects"
    for directory in (objects, objects / oid[:2], objects / "pack"):
        try:
            is_dir = stat.S_ISDIR(os.stat(directory).st_mode)
        except FileNotFoundError:
            continue
        if is_dir and not os.access(directory, os.R_OK | os.X_OK):
            raise PermissionError(
                errno.EACCES, os.strerror(errno.EACCES), str(directory)
            )


class BranchHeadNotFoundError(ValueError):
    """The clone has remote-tracking refs, but not the configured branch's.

    Permanent when the branch really does not exist (a misconfiguration);
    transient when it was pushed after this clone's last fetch, which the
    bundle route waits out (see SCOPES_POLICY_BRANCH_REFRESH_INTERVAL). Not a
    clone gap: that is CloneNotPopulatedError.

    Subclasses ValueError so broad handlers still catch it.

    ``waited_seconds`` and ``client_disconnected`` mean what they mean on
    CloneNotPopulatedError: how long the request was held for the branch, and
    that the caller hung up meanwhile.
    """

    waited_seconds: float = 0.0
    client_disconnected: bool = False


class BranchHeadObjectMissingError(pygit2.GitError):
    """The clone has the branch's remote-tracking ref but not the commit it
    names: an object store gutted under it (a crash mid-gc, a corrupt disk).

    A pygit2.GitError, so the bundle route answers the retryable 503. A sync
    of the scope finds the commit gone, deletes the clone and clones it
    again, which the route asks for (scopes/api.py).
    """


class GitRepackError(RuntimeError):
    """``git repack`` on a scope clone exited non-zero, or ``command``, the git
    pack-refs or git config of a run of the ref steps alone, failed: exited
    non-zero, or for git pack-refs exited 0 and left refs in files of their own
    (``returncode`` 0).

    ``stderr_tail`` is the end of what git wrote to stderr (the ``fatal:``
    line comes last), capped so a chatty failure cannot flood the log line
    that reports it.
    """

    def __init__(
        self, returncode: int, stderr_tail: str, *, command: str = "git repack"
    ) -> None:
        message = f"{command} exited with status {returncode}"
        super().__init__(f"{message}: {stderr_tail}" if stderr_tail else message)
        self.returncode = returncode
        self.stderr_tail = stderr_tail


class GitRepackIncompleteError(RuntimeError):
    """``git repack -a -d`` exited 0, yet more than one of the packs the clone
    held before it started is still there.

    Git replaces every pack it started with by one, so the exit status is
    not to be believed: a ``waitpid(-1)`` elsewhere in this process (a
    SIGCHLD reaper) reaps git first, and subprocess then reads exit 0 for
    whatever git really did. Treated as a failed repack. Only packs that
    were there when git started count, by name: a fetch in another process
    (the preload's lingering one in the gunicorn master, a worker that just
    lost the leadership) can land a pack while git runs, and the next
    repack merges it. One of those names may remain, when the merged pack
    hashes to the name of a pack git started with and renames over it. Only
    packs with an index count: a ``.pack`` without its ``.idx`` is no pack
    to git or libgit2.

    That fetch can also land its pack BEFORE git lists the packs, and move
    its ref only after pack-objects has read the refs. Its objects are then
    in a pack git replaces, reachable from no ref git saw, while the ref
    update succeeds because they are still on disk. Without ``-k`` git
    deletes that pack and with it the only copy of the commit the ref now
    names: the clone is left with a dangling ref, ``_get_valid_repo`` finds
    the head object missing, and the whole clone is deleted and cloned
    again. With ``-k`` such objects are copied into the new pack, so a
    repack never deletes an object, and git still leaves a single pack.
    """

    def __init__(self, packs: int) -> None:
        super().__init__(f"git repack exited 0 but {packs} packs remain")
        self.packs = packs


class GitNotFoundError(FileNotFoundError):
    """There is no ``git`` on PATH to repack a scope clone with.

    Its own class because the sync reads it as "git is not installed" and
    stops repacking for the life of the process: any other
    FileNotFoundError out of a repack (a clone or clones dir that vanished)
    says nothing about the image and must not do that.
    """


_zombie_cap_logged = False
_non_daemon_workers_logged = False


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """A ``ThreadPoolExecutor`` whose worker threads are daemon threads.

    A scope git op can stay blocked in a libgit2 network call well past our
    soft timeout. With the stdlib's non-daemon workers, ``concurrent.futures``'
    atexit handler would ``join()`` such a thread and hang interpreter shutdown
    (the pinned libgit2 enforces no network read timeout, so a black-holed
    remote never unblocks it). Daemon workers let the process exit
    promptly; abandoning an in-flight fetch at exit is safe (libgit2 stages
    objects in a temp pack and swaps refs atomically under lockfiles, and a
    half-written clone dir is detected as invalid and re-cloned on next boot).

    Only thread creation is customised, mirroring CPython 3.14's
    ``_adjust_thread_count``. If a future CPython changes the internals we rely
    on, we fall back to the stdlib (non-daemon) behaviour, and say so once.
    """

    def _adjust_thread_count(self) -> None:  # pragma: no cover - thread mgmt
        worker = getattr(cf_thread, "_worker", None)
        # Fall back to the stdlib if any internal we mirror has moved or changed
        # shape: _worker must exist and take exactly the 3 positional args we
        # pass, _threads_queues must exist, and so must every private of this
        # executor that the code below touches. A CPython that drops one would
        # rewrite its own _adjust_thread_count accordingly, so the stdlib
        # fallback still works, while ours would raise AttributeError out of
        # submit() and fail every scope git op.
        if (
            worker is None
            or not hasattr(cf_thread, "_threads_queues")
            or not all(
                hasattr(self, name)
                for name in (
                    "_create_worker_context",
                    "_idle_semaphore",
                    "_max_workers",
                    "_thread_name_prefix",
                    "_threads",
                    "_work_queue",
                )
            )
        ):
            return self._stdlib_adjust_thread_count()
        try:
            if len(inspect.signature(worker).parameters) != 3:
                return self._stdlib_adjust_thread_count()
        except TypeError, ValueError:
            return self._stdlib_adjust_thread_count()
        # If idle threads are available, don't spin up new ones.
        if self._idle_semaphore.acquire(timeout=0):
            return

        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = "%s_%d" % (self._thread_name_prefix or self, num_threads)
            t = threading.Thread(
                name=thread_name,
                target=cf_thread._worker,
                args=(
                    weakref.ref(self, weakref_cb),
                    self._create_worker_context(),
                    self._work_queue,
                ),
                daemon=True,
            )
            t.start()
            self._threads.add(t)
            # Deliberately NOT registered in ``cf_thread._threads_queues``:
            # the stdlib's ``_python_exit`` atexit handler iterates that global
            # and ``join()``s every thread in it regardless of ``daemon=True``,
            # which would block interpreter shutdown on a lingering (timed-out)
            # git call — the exact "stuck on an offline repo" hang this class
            # exists to avoid, relocated to shutdown/restart. Normal shutdown
            # uses ``self._threads`` + queue sentinels and is unaffected.

    def _stdlib_adjust_thread_count(self) -> None:
        global _non_daemon_workers_logged
        if not _non_daemon_workers_logged:
            _non_daemon_workers_logged = True
            logger.warning(
                "git executor workers are not daemon threads on this Python: "
                "a hung git op can hold up shutdown"
            )
        super()._adjust_thread_count()


def shutdown_git_executor() -> None:
    """Drop loop-bound live-op accounting before fork.

    Only the loop-bound semaphores are cleared (meaningless post-fork).
    _git_busy markers are LEFT in place so reset_caches (next) can skip
    freeing a handle a lingering git op still holds; the forked child
    clears the stale markers in _reset_git_executor_after_fork.
    """
    _live_ops_semaphores.clear()


def _reset_git_executor_after_fork() -> None:
    """after_in_child fork handler: _git_busy_lock is held on entry (the paired
    'before' handler acquired it and the child inherits it LOCKED). Reinit it in
    place FIRST (dropping it without a matching acquire — re-acquiring would
    deadlock), then mutate _git_busy directly (child is single-threaded here)."""
    global _git_busy_lock, _repack_lock, _sync_passes_in_flight
    global _host_ops_generation, _source_lookups
    reinit = getattr(_git_busy_lock, "_at_fork_reinit", None)
    if callable(reinit):
        reinit()
    else:  # pragma: no cover
        _git_busy_lock = threading.Lock()
    _live_ops_semaphores.clear()
    _git_busy.clear()
    _source_lookups = None
    _host_ops_generation += 1
    for host, ops in list(_host_ops.items()):
        ops.in_flight = ops.timed_out = 0
        ops.logged = False
        if not ops.unanswered:
            del _host_ops[host]
    _scope_ops.clear()
    _scope_op_timeouts.clear()
    _git_op_timeouts.clear()
    # Their loops are the parent's.
    _op_gone_waiters.clear()
    _scope_op_gone_waiters.clear()
    # A repack running in the parent has no thread here to release it.
    _repack_lock = threading.Lock()
    # Nor does a pass the parent was running continue here.
    _sync_passes_in_flight = 0
    # Nor to close this child's copies of the repack lock fds it held at
    # fork. Kept open they would hold the lock for as long as this child
    # lives, so closed, and never LOCK_UN'd: an flock belongs to the open
    # file, which this copy shares with the parent and its git, and an
    # unlock through any copy releases it for all of them.
    for fd in _repack_lock_fds:
        try:
            os.close(fd)
        except OSError:
            pass
    _repack_lock_fds.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_git_busy_lock.acquire,
        after_in_parent=_git_busy_lock.release,
        after_in_child=_reset_git_executor_after_fork,
    )


def _emit_git_ops_in_flight(count: int) -> None:
    # Continuous gauge so Datadog can watch the in-flight (incl. timed-out
    # zombie) git-op count rise and fall — not just the one-shot error log at
    # the SCOPES_GIT_MAX_ZOMBIES cap. datadog.statsd is fail-silent and
    # thread-safe, so this is safe to call from the git-op daemon threads even
    # when metrics are unconfigured.
    # Tagged by pid: every worker in the gunicorn pool emits this same series,
    # so untagged it is last-write-wins per flush and reads as one arbitrary
    # worker's count rather than anything about the pod.
    metrics.gauge(
        "opal_server.scopes.git_ops_in_flight",
        count,
        tags={"pid": str(os.getpid())},
    )


def _mark_git_op_started(key: str, timeout: Optional[float] = None) -> None:
    with _git_busy_lock:
        _git_busy.add(key)
        if timeout is not None:
            _git_op_timeouts[key] = timeout
        count = len(_git_busy)
    _emit_git_ops_in_flight(count)


def _mark_git_op_done(key: str) -> None:
    global _zombie_cap_logged
    with _git_busy_lock:
        _git_busy.discard(key)
        _git_op_timeouts.pop(key, None)
        count = len(_git_busy)
        waiters = _op_gone_waiters.pop(key, [])
        if (
            _zombie_cap_logged
            and len(_git_busy) < opal_server_config.SCOPES_GIT_MAX_ZOMBIES
        ):
            _zombie_cap_logged = False
    _emit_git_ops_in_flight(count)
    if waiters:
        _wake_op_gone_waiters(waiters, f"the git op on {key}")


def _wake_op_gone_waiters(waiters: List[_OpGoneWaiter], what: str) -> None:
    """Resolve, each on its own loop, the waiters of an op that is gone (taken
    out of their dict under _git_busy_lock); ``what`` names the op for the
    log."""
    for loop, gone in waiters:
        try:
            loop.call_soon_threadsafe(_resolve_op_gone, gone)
        except RuntimeError:
            # The waiter's loop has closed, and nothing awaits the future.
            logger.debug("A waiter for {what} outlived its loop", what=what)


def _resolve_op_gone(gone: asyncio.Future) -> None:
    if not gone.done():
        gone.set_result(None)


async def _wait_until_op_gone(
    waiters: Dict[str, List[_OpGoneWaiter]],
    key: str,
    alive: Callable[[], bool],
    timeout: float,
) -> bool:
    """Wait up to ``timeout`` seconds for the op that ``alive`` (read under
    _git_busy_lock) says is alive, whose end resolves the waiters of ``key``
    in ``waiters``. The waiter is taken out again however the wait ends.

    Returns:
        True at once when the op is not alive, True once it is gone, False
        after ``timeout`` seconds with it still alive.
    """
    loop = asyncio.get_running_loop()
    gone = loop.create_future()
    with _git_busy_lock:
        if not alive():
            return True
        waiters.setdefault(key, []).append((loop, gone))
    try:
        await asyncio.wait({gone}, timeout=timeout)
        return gone.done()
    finally:
        with _git_busy_lock:
            left = waiters.get(key)
            if left is not None:
                left[:] = [w for w in left if w[1] is not gone]
                if not left:
                    del waiters[key]
        gone.cancel()


async def wait_for_git_op_gone(key: str, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for the git op of ``key`` in flight in
    this process to leave flight (git_op_in_flight).

    A libgit2 op leaves flight once its call returns on its thread, past
    its timeout included; a git command-line op once git has been stopped
    and its clone cleaned up.

    Returns:
        True at once when no op of ``key`` is in flight, True once it leaves
        flight, False after ``timeout`` seconds with it still in flight.
    """
    return await _wait_until_op_gone(
        _op_gone_waiters, key, lambda: key in _git_busy, timeout
    )


async def wait_for_scope_op_gone(scope: str, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for the clone or fetch of ``scope`` alive
    in this process (see _HostOp: one at most) to be gone.

    It is gone when wait_for_git_op_gone's op would leave flight: a libgit2 op
    once its call returns on its thread, past its timeout included; a git
    command-line op once git has been stopped and its clone cleaned up.

    Returns:
        True at once when the scope has no op alive, True once it is gone,
        False after ``timeout`` seconds with it still alive.
    """
    return await _wait_until_op_gone(
        _scope_op_gone_waiters,
        scope,
        lambda: _scope_ops.get(scope, 0) > 0,
        timeout,
    )


# Written to a scope clone's config once its clone call returned, on either
# backend: whatever the clone holds (no branch at all, from an empty remote),
# it has landed.
_CLONED_KEY = "opal.cloned"


def clone_says_it_landed(git_dir: Path) -> bool:
    """Whether a scope clone's config records that its clone finished
    (_CLONED_KEY).

    A config that cannot be read records nothing.
    """
    try:
        config = pygit2.Config(str(git_dir / "config"))
        return _CLONED_KEY in config and config.get_bool(_CLONED_KEY)
    except OSError, pygit2.GitError:
        return False


def clone_landed(git_dir: Path) -> bool:
    """Whether a scope clone's first clone or fetch has finished, read from
    disk, so every worker reads the same.

    A clone this server made records it in its config once the clone call
    returned (clone_says_it_landed). For a clone made before that, what it
    holds tells: a git clone is put in place complete, with its refs
    packed; libgit2 clones in place, creating an empty FETCH_HEAD before it
    writes the first remote-tracking ref, then writing them one at a time,
    and checks out the branch (writing the index) only once every ref is
    written; a libgit2 fetch fills FETCH_HEAD once its refs are written.
    So such a clone has landed once it has an index, a packed-refs file (a
    git clone, or any clone since its refs were packed) or a FETCH_HEAD
    with content. A FETCH_HEAD that cannot be read reads as empty.

    Args:
        git_dir: The clone's git directory (``<clone>/.git``).
    """
    if clone_says_it_landed(git_dir):
        return True
    try:
        fetch_head = os.stat(git_dir / "FETCH_HEAD")
    except OSError:
        fetched = False
    else:
        fetched = stat.S_ISREG(fetch_head.st_mode) and fetch_head.st_size > 0
    return (
        fetched
        or os.path.isfile(git_dir / "index")
        or os.path.isfile(git_dir / "packed-refs")
    )


def git_op_timeout(key: str) -> Optional[float]:
    """The timeout the git op of ``key`` in flight in this process was started
    with; None when none is in flight or it was started without one."""
    with _git_busy_lock:
        return _git_op_timeouts.get(key)


def scope_op_timeout(scope: str) -> Optional[float]:
    """The timeout the clone or fetch of ``scope`` alive in this process was
    started with; None when it has none alive or it was started without
    one."""
    with _git_busy_lock:
        return _scope_op_timeouts.get(scope)


def git_op_in_flight(key: str) -> bool:
    """True while a git op for ``key`` is still running on a pool thread.

    Stays True during the "lingering" window after a timeout, until the
    blocking pygit2 call actually returns.
    """
    with _git_busy_lock:
        return key in _git_busy


def drain_git_ops(timeout: float) -> bool:
    """Block up to `timeout`s for all in-flight git ops to finish.

    Returns True if drained, False if the timeout elapsed with ops still
    lingering. Lets a clone/fetch that finished at the end of the sync
    pass clear its marker before reset_caches runs; ops still lingering
    (unreachable remote) are left running and protected by
    reset_caches's in-flight guard. timeout<=0 = don't wait. A git
    command-line op still being stopped counts as in flight.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        with _git_busy_lock:
            if not _git_busy and not git_cli.background_ops():
                return True
        if time.monotonic() >= deadline:
            with _git_busy_lock:
                return not _git_busy and not git_cli.background_ops()
        time.sleep(0.05)


def source_busy(source_id: str) -> bool:
    """Whether a task of this process holds or waits for the source's
    lock_source, or a git op of it is still running on a pool thread."""
    lock = GitPolicyFetcher.repo_locks.get(source_id)
    return git_op_in_flight(source_id) or (lock is not None and _lock_is_busy(lock))


def git_busy_count() -> int:
    """Number of scope git ops holding a pool thread (incl.

    timed-out zombies).
    """
    with _git_busy_lock:
        return len(_git_busy)


@dataclass
class SourceBackoff:
    """How long a repeatedly-failing source is skipped by the periodic pass.

    ``next_attempt_at`` is a ``time.monotonic()`` reading, not wall clock: the
    schedule must survive an NTP step or a container clock jump, and it is only
    ever compared against another monotonic reading in this process.
    """

    consecutive_failures: int
    next_attempt_at: float
    last_error: str


# The exponent is clamped here rather than left to grow with the failure count.
# `2.0 ** (n-1)` raises OverflowError once the exponent passes ~1023 — from
# inside the except clause that is handling the git failure. With a 10s base,
# 2**64 * 10s is ~5.8e12 years: the clamp changes no reachable outcome, it
# only keeps a very old dead source from raising instead of being skipped.
_MAX_BACKOFF_DOUBLINGS = 64

# Past this delay a source is, for practical purposes, abandoned until an
# explicit refresh/PUT or a process restart — worth one WARNING when crossed.
_BACKOFF_ABANDONED_SECONDS = 24 * 3600.0


def _finite_positive_or_zero(value) -> float:
    """Read a config number as a positive finite float, else 0.0.

    Confi parses the environment at import, so a non-numeric value fails the
    process at startup and never reaches this; what this covers is a value
    assigned to the config object at runtime, plus `nan`/`inf`, which parse
    cleanly, start the process, and are not durations anyone meant to set.
    """
    try:
        f = float(value)
    except TypeError, ValueError:
        return 0.0
    if not math.isfinite(f) or f <= 0:
        return 0.0
    return f


def _backoff_base_seconds() -> float:
    """SCOPES_GIT_BACKOFF_BASE_SECONDS, validated. 0.0 means "disabled".

    The first delay after a source's first failure; each further
    consecutive failure doubles it. Deliberately short (10s by default):
    a delay shorter than the gap to the next pass simply does not skip
    that pass, so the first few doublings cost one attempt per pass
    exactly as before, and the schedule bites from roughly the fourth
    consecutive failure — minutes, then hours, then days. Duplicates of
    a source in the SAME pass are collapsed regardless of the delay by
    the re-check under lock_source.
    """
    return _finite_positive_or_zero(opal_server_config.SCOPES_GIT_BACKOFF_BASE_SECONDS)


def _backoff_max_seconds() -> float:
    """SCOPES_GIT_BACKOFF_MAX_SECONDS, validated. 0.0 means "no cap".

    Uncapped by default on purpose: a repository that has been unreachable
    for a day is, in all likelihood, dead — check it again in two days, then
    four, and before long "at the next restart or explicit refresh". A cap
    is available for operators who would rather bound the staleness of a
    repository that comes back on its own without anyone touching the scope.
    """
    return _finite_positive_or_zero(opal_server_config.SCOPES_GIT_BACKOFF_MAX_SECONDS)


def _backoff_delay(n: int) -> float:
    """The delay armed after the n-th consecutive failure (n >= 1)."""
    base = _backoff_base_seconds()
    raw = base * 2.0 ** min(n - 1, _MAX_BACKOFF_DOUBLINGS)
    cap = _backoff_max_seconds()
    if cap > 0:
        # A cap below the base would make the feature silently inert (every
        # delay shorter than one pass, nothing ever skipped): the base is the
        # floor, so a low cap means "one pass at a time", never "off".
        raw = min(raw, max(cap, base))
    return raw


# SCOPES_GIT_REPACK_TIMEOUT's declared default; a test pins the two together.
_REPACK_DEFAULT_TIMEOUT_SECONDS = 120.0
# The longest repack timeout honoured. subprocess waits on git in a C int of
# milliseconds, so communicate() raises OverflowError for anything over about
# 24.8 days, and every repack would fail; a day is far past any real repack.
_REPACK_MAX_TIMEOUT_SECONDS = 24 * 3600.0
# Latched once the cap has been logged, so a capped value warns once per
# process, not on every repack.
_repack_timeout_cap_logged = False


def _repack_timeout_or_default(value) -> float:
    """``value`` as a positive finite number of seconds, else the default.

    Unlike run_in_git_executor's timeout, 0 does NOT mean "no limit": a
    repack holds the clone's sync lock, so an unbounded one would stall
    every scope on that clone behind a stuck git process. 0, negative,
    nan and inf all fall back to the default, and a value over a day is
    capped at a day (logged once).
    """
    global _repack_timeout_cap_logged
    seconds = _finite_positive_or_zero(value) or _REPACK_DEFAULT_TIMEOUT_SECONDS
    if seconds <= _REPACK_MAX_TIMEOUT_SECONDS:
        return seconds
    if not _repack_timeout_cap_logged:
        _repack_timeout_cap_logged = True
        logger.warning(
            "Scope clone repack timeout {value}s (SCOPES_GIT_REPACK_TIMEOUT) is "
            "over the cap of {cap:.0f}s; using {cap:.0f}s",
            value=value,
            cap=_REPACK_MAX_TIMEOUT_SECONDS,
        )
    return _REPACK_MAX_TIMEOUT_SECONDS


def _repack_timeout_seconds() -> float:
    """SCOPES_GIT_REPACK_TIMEOUT, validated; never 0 or "no limit"."""
    return _repack_timeout_or_default(opal_server_config.SCOPES_GIT_REPACK_TIMEOUT)


def _emit_sources_in_backoff() -> None:
    # Gauge of how many sources the periodic pass is currently
    # skipping — the one number that says "this pod is not syncing N of your
    # repos" without reading logs. Tagged by pid for the same reason as
    # _emit_git_ops_in_flight: every worker emits this series, so untagged it
    # is last-write-wins per flush. Never tagged by scope or source — that
    # would make the cardinality proportional to the customer count.
    # LIVE entries only: an entry whose delay has expired is kept so the
    # consecutive-failure count survives until the next attempt, but the pass
    # is not skipping it any more, and the gauge answers "how many sources is
    # this pod not syncing right now". Emitted on every transition AND once
    # per pass (sync_scopes), because DogStatsD gauges report nothing between
    # sends and the steady state this feature creates has few transitions.
    now = time.monotonic()
    # With the kill switch on nothing is skipped regardless of the entries
    # still recorded, so the gauge must read 0 — otherwise the dashboard says
    # "N sources in backoff" every pass while the feature is off.
    if _backoff_base_seconds() <= 0:
        live = 0
    else:
        live = sum(
            1
            for e in GitPolicyFetcher.source_backoff.values()
            if e.next_attempt_at > now
        )
    metrics.gauge(
        "opal_server.scopes.sources_in_backoff",
        live,
        tags={"pid": str(os.getpid())},
    )


# Public name for callers outside this module (the per-pass emission in
# scopes/service.py); the underscore-prefixed one stays for in-module use.
emit_sources_in_backoff = _emit_sources_in_backoff


# --- hung scope git ops across a restart ----------------------------------------
#
# A fetch or clone that runs past SCOPES_GIT_FETCH_TIMEOUT keeps running on its
# daemon thread, and every later sync of the clone is skipped while it lasts,
# so the clone stops fetching. If a probe then restarts the container, the
# clones survive the restart (they live on a volume) and the restarted server
# goes straight back to that clone. A new pod starts with an empty volume,
# clones fresh and recovers.
#
# With SCOPES_GIT_RECLONE_HUNG_ON_START, such an op writes a marker file of its
# own in a directory beside the clone (git_sources/<source id>.hung/) for as
# long as it lingers, and a later fetch or clone of that source that succeeds
# within its timeout removes the directory. A marker found at start therefore
# means a git op on that clone never finished: the preload deletes the clone
# before its sync, which clones it fresh, as on a new pod.

# GitPolicyFetcher.source_id(): a sha256 hex digest, "-", the shard index.
# \A and \Z, not ^ and $: in Python `$` also matches just before a final "\n",
# so "<64hex>-0\n" would wrongly pass. [0-9], not \d: for a `str` pattern \d is
# Unicode and also matches e.g. Arabic-Indic digits. Shared with
# scopes/purge.py, which validates the ids a purge names.
SOURCE_ID_RE = re.compile(r"\A[0-9a-f]{64}-[0-9]+\Z")
# A full commit hash, as a bundle's ``hash`` gives it, and the only form of a
# client's base_hash a policy bundle is diffed from (see diff_base_commit).
_COMMIT_HASH_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_HUNG_MARKER_SUFFIX = ".hung"
# Part of a marker's name, with the pid, a per-process sequence and a random
# part. The random part is what keeps names apart across a container restarted
# in place: it keeps its hostname, its fresh pid namespace usually hands out
# the same pids again, and the sequence starts over, so a new op could
# otherwise take the name of a marker the previous run left.
_HUNG_MARKER_HOST = socket.gethostname().replace(os.sep, "_") or "host"
_hung_marker_seq = itertools.count()


def reclone_hung_enabled() -> bool:
    return bool(opal_server_config.SCOPES_GIT_RECLONE_HUNG_ON_START)


def hung_marker_dir(repo_path: Path) -> Path:
    """The directory of hung-op markers beside a clone, never inside it: a
    clone that hangs may not have a .git yet, and deleting the clone must not
    delete its markers.

    Each hung op writes its own file in it, so one op that returns never
    clears another's.
    """
    return repo_path.parent / f"{repo_path.name}{_HUNG_MARKER_SUFFIX}"


def _hung_marker_name() -> str:
    """This op's own marker file name: host, pid, a per-process sequence and a
    random part."""
    return (
        f"{_HUNG_MARKER_HOST}-{os.getpid()}-{next(_hung_marker_seq)}"
        f"-{secrets.token_hex(4)}"
    )


def _remove_hung_marker(marker: Path) -> None:
    """Remove one op's own marker once the op returned.

    Never raises.
    """
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(
            "Could not remove hung-op marker {path}: {err}",
            path=marker,
            err=repr(e),
        )


def _start_marker_thread(target, *args, what: str, path: Path) -> None:
    """Run marker housekeeping on a daemon thread of its own.

    Never raises: at the process's thread limit (most likely while many
    timed-out git threads linger) the start fails, and that must not
    replace the git op's own outcome. The markers then stay as they
    are until a later op's housekeeping. what and path say, in the
    warning, which clone lost what.
    """
    try:
        threading.Thread(
            target=target, args=args, name="opal-git-hung-marker", daemon=True
        ).start()
    except RuntimeError as e:
        logger.warning(
            "Could not start a thread to {what} {path}: {err}",
            what=what,
            path=path,
            err=repr(e),
        )


def clear_hung_markers(markers: Path) -> None:
    """After a successful fetch or clone of this source, by any process: the
    clone works, so whatever hang the markers recorded no longer calls for a
    fresh clone.

    Not tied to the setting, so markers left while it was on cannot
    outlive a later good fetch. Blocking: run_in_git_executor calls it
    on the op's own thread. Never raises.

    Another process's op returning removes its own marker, maybe while this
    walks them: rmtree passes over an entry gone before it gets there, and
    raises FileNotFoundError only for ``markers`` itself.
    """
    try:
        shutil.rmtree(markers)
    except FileNotFoundError:
        return  # gone: nothing hung, or another process removed it
    except OSError as e:
        logger.warning(
            "Could not remove hung-op markers {path}: {err}",
            path=markers,
            err=repr(e),
        )


# When the hung clones of the current scopes' sources span at least this many
# of their repositories, and at least _HUNG_RECLONE_MAX_REPO_SHARE of them
# (counted from their clones on disk), the hang is most likely
# the git provider's rather than one repository's: deleting every clone would
# turn stale-but-served policy into no policy for every scope while the remote
# is still down, so the sweep deletes nothing.
_HUNG_RECLONE_MIN_REPOS_FOR_OUTAGE = 2
_HUNG_RECLONE_MAX_REPO_SHARE = 0.5


def _repo_of(source_id: str) -> str:
    """The repository part of a source id: its shards share it."""
    return source_id.rsplit("-", 1)[0]


def sweep_scope_clone_leftovers(base_dir: Path) -> None:
    """git_cli.sweep_clone_leftovers for the scope clones under BASE_DIR: for
    the pre-fork preload, with the git command-line fetch on or off.

    Not the reflogs a repack set aside and did not remove before its
    process ended (see _set_reflogs_aside): tens of thousands of files
    per clone, removed here, would hold up the start of every worker.
    The scopes leader's start removes them
    (remove_reflogs_left_set_aside), as does the clone's next repack.
    """
    git_cli.sweep_clone_leftovers(GitPolicyFetcher.base_dir(base_dir))


def reclone_hung_scope_clones(
    base_dir: Path,
    live_source_ids: Optional[AbstractSet[str]],
    required_source_ids: AbstractSet[str] = frozenset(),
) -> int:
    """Delete every scope clone with a hung-op marker, left by a git op that
    never finished before its server process ended; return how many were
    deleted.

    For the pre-fork preload, before its sync, which clones each deleted one
    fresh: nothing else uses the clones then, since running servers never
    share BASE_DIR (see OPAL_BASE_DIR). Only a real
    directory named like a source id is deleted, never a symlink. Markers of a
    clone that is gone (a deleted scope) are removed. When the hung clones span
    many repositories (see _HUNG_RECLONE_MAX_REPO_SHARE) nothing is deleted.
    live_source_ids, the source ids the current scopes use, bounds that count
    to them: clone dirs that no scope uses any more (a repointed scope's old
    one, say) stay on disk and would otherwise dilute the share. None counts
    every clone dir; the setting off ignores it. When no clone on disk is
    one the scopes use (the scope list came back empty, say), nothing is
    deleted: nothing serves from those clones, so keeping them costs
    nothing, while a scope that comes back during an outage still has one.
    A landed clone of a repository in SCOPES_READY_REQUIRED_REPOS is kept:
    readiness would wait for a fresh clone of it. Those are the clones of
    ``required_source_ids`` (the stored scopes' on those repositories, with
    or without credentials) and the clones of their URLs that sources without
    credentials use (GitPolicyFetcher.repo_source_ids).
    Runs under the repack lock and does nothing while a repack holds it. With
    the setting off it only removes markers, which mean nothing then. Never
    raises: a clone it cannot fully delete keeps its markers for the next start.
    """
    root = GitPolicyFetcher.base_dir(base_dir)
    if not reclone_hung_enabled():
        _remove_hung_marker_dirs(root)
        return 0
    if _finite_positive_or_zero(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT) <= 0:
        logger.warning(
            "SCOPES_GIT_RECLONE_HUNG_ON_START is on but SCOPES_GIT_FETCH_TIMEOUT "
            "is not positive: with no timeout no git op is ever marked hung, so "
            "this setting does nothing"
        )
    try:
        lock = _take_repack_lock(root)
    except FileNotFoundError:
        return 0  # nothing cloned yet: a new pod
    except OSError as e:
        logger.warning(
            "Not checking scope clones for hung git ops: cannot lock {root}: {err}",
            root=root,
            err=repr(e),
        )
        return 0
    if lock is None:
        logger.warning(
            "Not checking scope clones for hung git ops: a repack holds the lock "
            "on {root}",
            root=root,
        )
        return 0
    try:
        return _reclone_hung_under_lock(root, live_source_ids, required_source_ids)
    finally:
        _drop_repack_lock(lock)


def _remove_hung_marker_dirs(root: Path) -> None:
    """Remove every hung-op marker directory under root.

    Never raises.
    """
    try:
        with os.scandir(root) as it:
            names = [e.name for e in it]
    except OSError:
        return  # no clones (a new pod), or nothing this can do
    for name in names:
        if name.endswith(_HUNG_MARKER_SUFFIX) and SOURCE_ID_RE.match(
            name[: -len(_HUNG_MARKER_SUFFIX)]
        ):
            clear_hung_markers(root / name)


def _reclone_hung_under_lock(
    root: Path,
    live_source_ids: Optional[AbstractSet[str]],
    required_source_ids: AbstractSet[str],
) -> int:
    try:
        with os.scandir(root) as it:
            names = [e.name for e in it]
    except OSError as e:
        logger.warning(
            "Not checking scope clones for hung git ops: cannot list {root}: {err}",
            root=root,
            err=repr(e),
        )
        return 0
    clones = {n for n in names if SOURCE_ID_RE.match(n)}
    hung: list[str] = []  # source ids with at least one marker
    for name in names:
        source_id = name[: -len(_HUNG_MARKER_SUFFIX)]
        if not name.endswith(_HUNG_MARKER_SUFFIX) or not SOURCE_ID_RE.match(source_id):
            continue
        markers = root / name
        try:
            if markers.is_symlink() or not markers.is_dir():
                continue
            if source_id not in clones:
                # The scope was deleted: no clone to protect, whoever wrote it.
                shutil.rmtree(markers)
                continue
            if any(markers.iterdir()):
                hung.append(source_id)
            else:
                markers.rmdir()  # every op returned
        except OSError as e:
            logger.warning(
                "Could not read hung-op markers {path}: {err}",
                path=markers,
                err=repr(e),
            )
    if not hung:
        return 0
    # A hung clone no scope uses is deleted along with the others (nothing
    # serves from it) unless the guard keeps everything, but only the live
    # ones count towards an outage.
    live = clones if live_source_ids is None else clones & live_source_ids
    if not live:
        logger.warning(
            "{hung} scope clones had a git op still hung when its server "
            "process ended, but none is a clone of a current scope's source: "
            "keeping them all",
            hung=len(hung),
        )
        return 0
    hung_repos = {_repo_of(s) for s in hung if s in live}
    all_repos = {_repo_of(s) for s in live}
    if len(hung_repos) >= _HUNG_RECLONE_MIN_REPOS_FOR_OUTAGE and len(
        hung_repos
    ) >= _HUNG_RECLONE_MAX_REPO_SHARE * len(all_repos):
        logger.warning(
            "Clones of {hung} of {total} repositories had a git op still hung when "
            "the previous server process ended: most likely the git provider, "
            "not the clones. Keeping them all, so their scopes keep their last "
            "fetched policy.",
            hung=len(hung_repos),
            total=len(all_repos),
        )
        return 0
    # Readiness waits for these repositories' clones: a fresh clone of one
    # that had landed would keep the server from Ready until it lands again.
    required = {
        GitPolicyFetcher.repo_hash(url)
        for url in opal_server_config.SCOPES_READY_REQUIRED_REPOS
    }
    deleted = 0
    for source_id in hung:
        clone = root / source_id
        is_required = (
            source_id in required_source_ids or _repo_of(source_id) in required
        )
        if is_required and clone_landed(clone / ".git"):
            metrics.increment("opal_server.scopes.hung_clone_kept")
            logger.warning(
                "Scope clone {source_id} had a git op still hung when the previous "
                "server process ended: kept, since its repository is in "
                "SCOPES_READY_REQUIRED_REPOS and readiness would wait for a fresh "
                "clone",
                source_id=source_id,
            )
            continue
        deleted += _reclone_one(clone)
    return deleted


def _reclone_one(clone: Path) -> bool:
    """Delete one hung clone, then its markers; True when it deleted it.

    Never raises: a raise here would stop the server from starting.
    """
    try:
        if clone.is_symlink():
            logger.warning(
                "Not deleting hung scope clone {source_id}: it is a symlink",
                source_id=clone.name,
            )
            return False
        try:
            shutil.rmtree(clone)
        except FileNotFoundError:
            if clone.exists():
                raise
    except OSError as e:
        logger.warning(
            "Could not delete hung scope clone {source_id}; the preload syncs "
            "it as it is, and the next start tries again: {err}",
            source_id=clone.name,
            err=repr(e),
        )
        return False
    metrics.increment("opal_server.scopes.hung_clone_recloned")
    logger.warning(
        "Scope clone {source_id} had a git op still hung when the previous server "
        "process ended: deleted it, the preload clones it again",
        source_id=clone.name,
    )
    clear_hung_markers(hung_marker_dir(clone))
    return True


def _consume_future_result(fut) -> None:
    # A future left running after its awaiter timed out is never awaited again;
    # retrieve its outcome so asyncio doesn't log "exception never retrieved".
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


# Bounds LIVE (non-timed-out) git ops. asyncio primitives are loop-bound, so
# the semaphore is minted per running loop (WeakKeyDictionary: a dead loop's
# entry vanishes with it). A timed-out op releases its slot while its zombie
# thread lingers — capacity is never consumed by zombies (a fixed pool
# starves once zombies exceed its size; see the offline-repo bed gate).
_live_ops_semaphores: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _get_live_ops_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _live_ops_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(max(1, opal_server_config.SCOPES_GIT_MAX_WORKERS))
        _live_ops_semaphores[loop] = sem
    return sem


async def run_in_git_executor(
    func,
    *args,
    timeout: float,
    busy_key=None,
    marker_dir: Optional[Path] = None,
    mark_when_hung: bool = False,
    hosts: Sequence[str] = (),
    scope: Optional[str] = None,
    **kwargs,
):
    """Run a blocking git call on its own daemon thread with a hard timeout.

    ``SCOPES_GIT_MAX_WORKERS`` bounds LIVE (non-timed-out) ops via an asyncio
    semaphore; each op still gets its own single-use daemon-thread executor,
    so a lingering ("zombie") op after a timeout never occupies a shared pool
    slot — it keeps running on its private thread but no longer counts
    against the concurrency bound.

    Raises the builtin ``TimeoutError`` when the call exceeds ``timeout``
    seconds (``timeout <= 0`` means no limit). NOTE: the timeout unblocks the
    event loop and the awaiting coroutine, but the underlying pygit2 call keeps
    running on its own daemon thread. Nothing forces it to stop — the pinned
    libgit2 sets no socket/server read timeout — so against a black-holed remote
    that thread (and this key's in-flight marker) can stay alive for the life of
    the process. ``SCOPES_GIT_MAX_ZOMBIES`` is the real bound on how many such
    threads accumulate.

    When ``busy_key`` is given it is marked in-flight for the *entire real
    duration* of the call — including any lingering time after a timeout — and
    cleared only when the blocking call actually returns (on its own thread).
    Callers use ``git_op_in_flight`` to avoid starting a second git op against
    the same repository while a timed-out one is still running.

    When ``marker_dir`` is given, an op that succeeds within its timeout has
    that directory removed (the clone works, so no earlier hang calls for a
    fresh clone). With ``mark_when_hung`` too, an op that outlives its timeout
    writes a marker file of its own in it and removes only that file once it
    actually returns, so a marker that survives the process (a container
    restart) says the op never finished. See reclone_hung_scope_clones.

    ``hosts`` are what a clone or fetch counts for in SCOPES_GIT_HOST_SHARE
    (its source's host name and the addresses it was checked at), and
    ``scope`` the scope it runs for, which has no other op alive; neither for
    an op that reaches no remote.

    Raises GitConcurrencyLimitExceeded at the SCOPES_GIT_MAX_ZOMBIES ceiling,
    GitHostShareExceeded once one of ``hosts`` has taken its share, and
    GitScopeOpInFlight while ``scope`` has another op alive.
    """
    _refuse_at_zombie_cap()
    host_op = _HostOp(hosts, scope, timeout)
    host_op.admit()

    loop = asyncio.get_running_loop()
    hung = _HungOpMarker(marker_dir, mark_when_hung)

    def _runner():
        succeeded = False
        try:
            result = func(*args, **kwargs)
            succeeded = True
            return result
        finally:
            host_op.gone()
            if busy_key is not None:
                _mark_git_op_done(busy_key)
            hung.returned(succeeded)

    sem = _get_live_ops_semaphore()
    try:
        await sem.acquire()
    except BaseException:
        host_op.gone()
        raise
    released = False

    def _release_once():
        nonlocal released
        if not released:
            released = True
            sem.release()

    try:
        host_op.start()
        # Single-use executor: the op gets a private daemon thread, so a zombie
        # never blocks the next op the way a fixed shared pool does. shutdown
        # with wait=False just drops bookkeeping; the daemon thread dies with
        # the pygit2 call (or the process).
        executor = _DaemonThreadPoolExecutor(
            max_workers=1, thread_name_prefix="opal-git"
        )
        if busy_key is not None:
            _mark_git_op_started(busy_key, timeout)
        try:
            fut = loop.run_in_executor(executor, _runner)
        except BaseException:
            host_op.gone()
            if busy_key is not None:
                _mark_git_op_done(busy_key)
            executor.shutdown(wait=False)
            raise
        fut.add_done_callback(lambda f: executor.shutdown(wait=False))

        if not (timeout and timeout > 0):
            try:
                return await fut
            finally:
                if fut.done() and not fut.cancelled():
                    host_op.answered()

        # asyncio.wait (not wait_for) so a timeout does NOT cancel the future:
        # the thread runs to completion and clears busy_key; the done-callback
        # retrieves the eventual result to avoid "exception never retrieved".
        fut.add_done_callback(_consume_future_result)
        done, _pending = await asyncio.wait({fut}, timeout=timeout)
        if not done:
            # Zombie: free the capacity slot; the private daemon thread lingers
            # until the OS gives up, tracked only by busy_key.
            _release_once()
            hung.timed_out()
            host_op.timed_out()
            raise TimeoutError(f"git operation exceeded {timeout}s")
        host_op.answered()
        return fut.result()
    finally:
        _release_once()


def _refuse_at_zombie_cap() -> None:
    """Raise GitConcurrencyLimitExceeded once the in-flight git ops (live and
    timed-out) reach SCOPES_GIT_MAX_ZOMBIES."""
    global _zombie_cap_logged
    # Clamped like every sibling knob in this subsystem: unclamped, a negative
    # value is truthy AND `count >= cap` holds with nothing in flight, so the
    # very first git op would be refused and no scope would ever sync. Negative
    # reads as "no cap" (0), matching the intent of anyone typing -1 to disable.
    max_zombies = max(0, opal_server_config.SCOPES_GIT_MAX_ZOMBIES)
    if max_zombies and git_busy_count() >= max_zombies:
        if not _zombie_cap_logged:
            _zombie_cap_logged = True
            logger.error(
                "Refusing new scope git op: {count} in-flight at/over "
                "SCOPES_GIT_MAX_ZOMBIES={cap}; remotes appear stuck.",
                count=git_busy_count(),
                cap=max_zombies,
            )
        # Counted on EVERY refusal, unlike the log above which latches once per
        # episode: the log answers "did we hit the cap", the counter answers
        # "how hard and for how long" — the part an operator needs mid-outage.
        metrics.increment(
            "opal_server.scopes.git_ops_refused", tags={"pid": str(os.getpid())}
        )
        raise GitConcurrencyLimitExceeded(
            f"in-flight git ops ({git_busy_count()}) reached "
            f"SCOPES_GIT_MAX_ZOMBIES ({max_zombies})"
        )


@dataclass
class _HostOps:
    """One source host's clones and fetches, for SCOPES_GIT_HOST_SHARE.

    ``in_flight``: ops admitted and not gone (waiting for a slot, running,
    or past their timeout and still running); ``timed_out``: those past
    their timeout, or past SCOPES_GIT_FETCH_TIMEOUT for an op with a longer
    one (_HostOp.overdue); ``unanswered``: timeouts since an op of the host last
    finished within its timeout. ``logged``: the refusal of this episode
    was logged.
    """

    in_flight: int = 0
    timed_out: int = 0
    unanswered: int = 0
    logged: bool = False

    def limited(self, share: int) -> bool:
        return self.timed_out >= share or self.unanswered >= share


# Guarded by _git_busy_lock: an op's end is counted on its own thread. Kept
# across a fork, as the source backoff is, with no op in flight: the master's
# threads are not the child's. An op admitted before a fork is of an older
# generation, and counts no more.
_host_ops: Dict[str, _HostOps] = {}
_host_ops_generation = 0
# Per scope id, its clones and fetches alive (admitted and not gone, a
# timed-out one included): never more than one. Guarded by _git_busy_lock.
_scope_ops: Dict[str, int] = {}
# Per scope id with an op alive, the timeout that op was started with (seconds;
# 0 or less, or not finite: none), which a sync refused for it waits up to
# (fetch_and_notify_on_changes). Guarded by _git_busy_lock.
_scope_op_timeouts: Dict[str, float] = {}
# What waits for a scope's op alive to be gone (wait_for_scope_op_gone): scope
# id -> its waiters. Guarded by _git_busy_lock: an op is gone on its own thread.
_scope_op_gone_waiters: Dict[str, List[_OpGoneWaiter]] = {}


def _host_share() -> Optional[int]:
    """How many timed-out ops one host may take (SCOPES_GIT_HOST_SHARE of
    SCOPES_GIT_MAX_ZOMBIES, rounded up); None for no limit per host."""
    share = opal_server_config.SCOPES_GIT_HOST_SHARE
    ceiling = opal_server_config.SCOPES_GIT_MAX_ZOMBIES
    if ceiling <= 0 or not 0 < share < 1:
        return None
    return math.ceil(share * ceiling)


def _settle_host(host: str, ops: _HostOps, share: Optional[int]) -> None:
    """Under _git_busy_lock: end the episode of a host no longer limited, and
    drop the record of one with nothing left to count."""
    if share is None or not ops.limited(share):
        ops.logged = False
    if not (ops.in_flight or ops.timed_out or ops.unanswered):
        _host_ops.pop(host, None)


def refuse_if_limited(hosts: Sequence[str], scope: Optional[str]) -> None:
    """Raise what _HostOp.admit raises for a new op of ``hosts`` and ``scope``,
    counting nothing: so that such an op does no work, a name lookup
    included, before its executor refuses it."""
    _HostOp(hosts, scope).admit(count=False)


class _HostOp:
    """One clone or fetch's place in the _HostOps of its hosts (the host name
    of its source, and the addresses that name was checked at) and in its
    scope's count of ops alive.

    ``admit`` before the op waits for a git slot, ``start`` once it has
    one, ``overdue`` when an op with a longer timeout of its own (a git
    command-line clone) passes SCOPES_GIT_FETCH_TIMEOUT, ``timed_out`` when
    it passes its timeout, ``answered`` when it finishes within it, and
    ``gone`` once nothing of it is left or it never ran: exactly once, from
    any thread. With no hosts and no scope it counts nowhere. ``timeout``
    is the one the op runs with, which a sync refused for its scope waits
    up to (scope_op_timeout).
    """

    def __init__(
        self,
        hosts: Sequence[str],
        scope: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        self._hosts = tuple(dict.fromkeys(hosts))
        self._scope = scope
        self._timeout = timeout
        self._generation: Optional[int] = None
        self._overdue = False
        self._timed_out = False
        self._gone = False

    def _counted(self) -> bool:
        """Under _git_busy_lock: whether this op counts (admitted, and not
        before a fork)."""
        return self._generation == _host_ops_generation

    def _refusal(
        self, share: Optional[int], others: int
    ) -> Optional[Tuple[str, bool, int, int]]:
        """Under _git_busy_lock: for an op to refuse, one of its hosts limited
        with more than ``others`` of its ops in flight: that host, whether
        this is the first refusal of its episode and its two counts; None
        otherwise."""
        if share is None:
            return None
        for host in self._hosts:
            ops = _host_ops.get(host)
            if ops is None or not ops.limited(share) or ops.in_flight <= others:
                continue
            first = not ops.logged
            ops.logged = True
            return host, first, ops.timed_out, ops.unanswered
        return None

    def admit(self, *, count: bool = True) -> None:
        """Count the op for its hosts and its scope (only check, without
        ``count``).

        Raises:
            GitScopeOpInFlight: another op of the scope is alive.
            GitHostShareExceeded: one of its hosts is limited and another of
                that host's ops is in flight.
        """
        if not self._hosts and self._scope is None:
            return
        share = _host_share()
        with _git_busy_lock:
            busy = self._scope is not None and _scope_ops.get(self._scope, 0) > 0
            refusal = None if busy else self._refusal(share, 0)
            if not busy and refusal is None and count:
                for host in self._hosts:
                    _host_ops.setdefault(host, _HostOps()).in_flight += 1
                if self._scope is not None:
                    _scope_ops[self._scope] = _scope_ops.get(self._scope, 0) + 1
                    if self._timeout is not None:
                        _scope_op_timeouts[self._scope] = self._timeout
                self._generation = _host_ops_generation
        if busy:
            self._refuse_scope()
        if refusal is not None:
            self._refuse(cast(int, share), *refusal)

    def start(self) -> None:
        """Once the op has its git slot: refuse it if one of its hosts was
        limited while it waited and another of that host's ops is in flight.

        Raises:
            GitHostShareExceeded: as for admit; the op is gone.
        """
        share = _host_share()
        with _git_busy_lock:
            refusal = self._refusal(share, 1) if self._counted() else None
        if refusal is not None:
            self.gone()
            self._refuse(cast(int, share), *refusal)

    def overdue(self) -> None:
        """The op ran past SCOPES_GIT_FETCH_TIMEOUT and runs on within its own
        longer timeout: from now it counts among its hosts' ops past their
        timeout (``_HostOps.timed_out``), as every op past that timeout does,
        and as a timeout (``unanswered``) only once it passes its own."""
        with _git_busy_lock:
            if not self._counted() or self._overdue or self._timed_out or self._gone:
                return
            self._overdue = True
            for host in self._hosts:
                ops = _host_ops.get(host)
                if ops is not None:
                    ops.timed_out += 1

    def timed_out(self) -> None:
        with _git_busy_lock:
            if not self._counted() or self._timed_out:
                return
            self._timed_out = True
            for host in self._hosts:
                ops = _host_ops.get(host)
                if ops is None:
                    continue
                ops.unanswered += 1
                if not self._gone and not self._overdue:
                    ops.timed_out += 1

    def answered(self) -> None:
        share = _host_share()
        with _git_busy_lock:
            if not self._counted() or self._timed_out:
                return
            for host in self._hosts:
                ops = _host_ops.get(host)
                if ops is not None:
                    ops.unanswered = 0
                    _settle_host(host, ops, share)

    def gone(self) -> None:
        share = _host_share()
        waiters: List[_OpGoneWaiter] = []
        with _git_busy_lock:
            if not self._counted() or self._gone:
                return
            self._gone = True
            for host in self._hosts:
                ops = _host_ops.get(host)
                if ops is None:
                    continue
                ops.in_flight -= 1
                if self._timed_out or self._overdue:
                    ops.timed_out -= 1
                _settle_host(host, ops, share)
            if self._scope is not None:
                left = _scope_ops.get(self._scope, 1) - 1
                if left > 0:
                    _scope_ops[self._scope] = left
                else:
                    _scope_ops.pop(self._scope, None)
                    _scope_op_timeouts.pop(self._scope, None)
                    waiters = _scope_op_gone_waiters.pop(self._scope, [])
        if waiters:
            _wake_op_gone_waiters(waiters, f"the git op of scope {self._scope}")

    def _refuse_scope(self) -> None:
        metrics.increment(
            "opal_server.scopes.git_ops_refused",
            tags={"pid": str(os.getpid()), "reason": "scope_busy"},
        )
        raise GitScopeOpInFlight(
            f"scope {self._scope} has a git op still running, past its timeout "
            "or not; it is tried again once that op is gone"
        )

    def _refuse(
        self, share: int, host: str, first: bool, timed_out: int, unanswered: int
    ) -> None:
        if first:
            logger.error(
                "Refusing new scope git ops of host {host} while one is in "
                "flight: {timed_out} of its ops are past their timeout and "
                "{unanswered} timed out since one last finished within it, "
                "against its share of {share} (SCOPES_GIT_HOST_SHARE of "
                "SCOPES_GIT_MAX_ZOMBIES). The first that finishes within its "
                "timeout ends this.",
                host=host,
                timed_out=timed_out,
                unanswered=unanswered,
                share=share,
            )
        metrics.increment(
            "opal_server.scopes.git_ops_refused",
            tags={"pid": str(os.getpid()), "reason": "host_share"},
        )
        raise GitHostShareExceeded(
            f"host {host} has taken its share ({share}) of timed-out git ops "
            "(SCOPES_GIT_HOST_SHARE) and has an op in flight"
        )


# The threads that check a source's URL before each clone and fetch, the
# lookup of its host name included (see check_source_off_loop). Made on first
# use, and again in a forked child, whose copy of the parent's has no threads.
_source_lookups: Optional[ThreadPoolExecutor] = None


def _source_lookup_threads() -> ThreadPoolExecutor:
    """As many threads as SCOPES_GIT_MAX_WORKERS, so that the lookups of a sync
    pass's ops wait for none but each other's hung ones; not the event loop's
    default executor, whose threads build policy bundles.

    They are daemon threads, so that a lookup that never returns does
    not hold up the process's exit.
    """
    global _source_lookups
    if _source_lookups is None:
        _source_lookups = _DaemonThreadPoolExecutor(
            max_workers=max(1, opal_server_config.SCOPES_GIT_MAX_WORKERS),
            thread_name_prefix="opal-git-lookup",
        )
    return _source_lookups


def _check_before_op(
    url: str, libgit2_clone: bool, clones_dir: Optional[Path]
) -> ResolvedHosts:
    if clones_dir is not None:
        refuse_low_disk(clones_dir)
    return check_stored_source(url, libgit2_clone=libgit2_clone)


async def check_source_off_loop(
    url: str,
    *,
    libgit2_clone: bool,
    timeout: float,
    clones_dir: Optional[Path] = None,
) -> Tuple[ResolvedHosts, float]:
    """On the lookup threads, within ``timeout`` (none when it is 0 or less, or
    not finite): refuse_low_disk for ``clones_dir``, then check_stored_source.
    What it resolved, and what is left of ``timeout`` for the op itself.

    Raises:
        LowDiskSpaceError: the clones' filesystem is below
            SCOPES_GIT_MIN_FREE_BYTES.
        ScopeSourceRefusedError: the source's URL is refused.
        SourceLookupTimeoutError: the check ran past ``timeout``; a check
            still queued for a thread never runs.
    """
    started = time.monotonic()
    check = asyncio.get_running_loop().run_in_executor(
        _source_lookup_threads(),
        partial(_check_before_op, url, libgit2_clone, clones_dir),
    )
    if not (timeout > 0 and math.isfinite(timeout)):
        return await check, timeout
    ran_out = SourceLookupTimeoutError(
        "checking the source's URL, resolving its host name included, took "
        f"longer than SCOPES_GIT_FETCH_TIMEOUT ({timeout}s), so nothing was "
        "fetched; check the server's DNS resolver"
    )
    try:
        resolved = await asyncio.wait_for(check, timeout)
    except TimeoutError:
        raise ran_out from None
    left = timeout - (time.monotonic() - started)
    if left <= 0:
        raise ran_out
    return resolved, left


def _time_left(timeout: float, started: float) -> float:
    """What is left now of ``timeout`` seconds counted from ``started`` (a
    time.monotonic()); ``timeout`` itself when it is no limit (0 or less, or
    not finite)."""
    if not (timeout > 0 and math.isfinite(timeout)):
        return timeout
    return timeout - (time.monotonic() - started)


class _HungOpMarker:
    """One git op's hung-op marker (see run_in_git_executor).

    ``timed_out`` is called on the event loop when the op passes its
    timeout, ``returned`` once the op has actually returned, from any
    thread. The lock guards only the flags, never file I/O, so no thread
    ever waits on another's disk access.
    """

    def __init__(self, marker_dir: Optional[Path], mark_when_hung: bool) -> None:
        self._dir = marker_dir
        self._marker = (
            marker_dir / _hung_marker_name()
            if marker_dir is not None and mark_when_hung
            else None
        )
        self._lock = threading.Lock()
        self._returned = False
        self._timed_out = False
        self._marked = False

    def timed_out(self) -> None:
        with self._lock:
            self._timed_out = True
        if self._marker is not None:
            # On a thread of its own, never awaited: the marker sits on the
            # clones' volume, whose slowness may be what made the op hang,
            # and neither the caller nor the live-op slot may wait for it.
            # Lost, the hang goes unrecorded: a restart won't re-clone.
            _start_marker_thread(
                self._mark, what="record the hang of this op in", path=self._marker
            )

    def _mark(self) -> None:
        marker = cast(Path, self._marker)
        with self._lock:
            if self._returned:
                return
        try:
            # A first clone can hang before git_sources exists.
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        except OSError as e:
            logger.warning(
                "Could not write hung-op marker {path}: {err}",
                path=marker,
                err=repr(e),
            )
            return
        with self._lock:
            returned = self._returned
            self._marked = not returned
        if returned:
            # The op returned while the marker was being written.
            _remove_hung_marker(marker)

    def returned(self, succeeded: bool, *, on_loop: bool = False) -> None:
        """The op returned: remove its own marker when it wrote one, or look
        for stale ones after a success within its timeout.

        ``on_loop``: called on the event loop (a git command-line op's
        on_gone), where the file I/O, on the clones' volume, goes to a
        thread of its own; the flags are set here all the same.
        """
        if self._dir is None:
            return
        with self._lock:
            self._returned = True
            timed_out, marked = self._timed_out, self._marked
        if not marked and (timed_out or not succeeded):
            return
        if on_loop:
            _start_marker_thread(
                self._after_return,
                marked,
                what="tidy the hung-op markers in",
                path=self._dir,
            )
        else:
            self._after_return(marked)

    def _after_return(self, marked: bool) -> None:
        if marked:
            # Only this op's own marker: another process's op on the same
            # clone may still be hung.
            _remove_hung_marker(cast(Path, self._marker))
        elif os.path.isdir(cast(Path, self._dir)):
            # Finished within its timeout: the clone works, so no earlier hang
            # calls for a fresh clone. Only a stat on the common path; the rare
            # removal runs on a thread of its own, so it never adds to this
            # op's time.
            _start_marker_thread(
                clear_hung_markers,
                self._dir,
                what="clear the stale hung-op markers in",
                path=self._dir,
            )


def git_cli_enabled() -> bool:
    return bool(opal_server_config.SCOPES_GIT_FETCH_WITH_CLI)


# How far past the point where a git command-line op should have stopped git
# (its timeout, SCOPES_GIT_CLI_KILL_GRACE and git_cli.KILL_WAIT_SECONDS) the
# op may still be awaited before cli_ops_past_bound counts it: its clean-up.
_CLI_OP_BOUND_SLACK_SECONDS = 30.0
# Each git command-line op this process awaits that has a timeout -> the
# monotonic time past which it counts as stuck (see cli_ops_past_bound).
_cli_ops_awaited: Dict[int, float] = {}
_cli_op_tokens = itertools.count()


def cli_ops_past_bound(now: Optional[float] = None) -> int:
    """How many git command-line ops this process still awaits past their
    bound: their timeout, plus SCOPES_GIT_CLI_KILL_GRACE, git_cli's wait
    for the group after SIGKILL and 30 seconds of clean-up.

    An op stops git itself well within that, so one past it is stuck in this
    process (the scopes leader's heartbeat stops for it). An op with no
    timeout has no bound.

    Args:
        now: The monotonic time to compare with; the current one when None.
    """
    if now is None:
        now = time.monotonic()
    return sum(1 for deadline in _cli_ops_awaited.values() if deadline < now)


def clone_shards() -> int:
    """How many clones one repository has: 1 with the git command-line fetch,
    which ignores SCOPES_REPO_CLONES_SHARDS, else that setting."""
    if git_cli_enabled():
        return 1
    return opal_server_config.SCOPES_REPO_CLONES_SHARDS


async def run_git_cli_op(
    op: Callable[..., Awaitable[None]],
    *,
    timeout: float,
    busy_key: str,
    marker_dir: Optional[Path] = None,
    mark_when_hung: bool = False,
    hosts: Sequence[str] = (),
    scope: Optional[str] = None,
    slot_timeout: Optional[float] = None,
) -> None:
    """Run a git command-line op (``git_cli.cli_fetch`` or ``cli_clone``, given
    every argument but ``on_gone``) under the bookkeeping
    ``run_in_git_executor`` gives a libgit2 one.

    The op stops git itself at ``timeout``, which must be the timeout it
    was given. From its start until its ``on_gone`` (its process group
    gone and its clone cleaned up, which for a stop or a git that outlives
    SIGKILL can be after the op returned) it counts as in flight
    (``busy_key``, SCOPES_GIT_MAX_ZOMBIES); it holds a
    SCOPES_GIT_MAX_WORKERS slot until it returns or, with a positive and
    finite ``slot_timeout``, until it has run that long, and then runs on
    outside the limit, as a libgit2 op past its timeout does, counted for
    its ``hosts`` as past its timeout (_HostOp.overdue). It writes a
    hung-op marker at ``timeout`` when ``mark_when_hung`` says so and removes it
    at its on_gone; an op that succeeds within its timeout removes every
    marker in ``marker_dir``. An op the end of the event loop cut short
    (on_gone told None: SIGKILLed, its clean-up left to the next op on the
    clone) leaves flight but keeps its marker, as a libgit2 op still
    running when its process ended does. ``hosts`` and ``scope`` count the op
    as run_in_git_executor's do, past its timeout until its on_gone; a local
    failure (GitCliLocalError) is no answer of the host's. Awaited past its
    bound, it counts in cli_ops_past_bound.

    Raises what the op raises, GitConcurrencyLimitExceeded at the cap,
    GitHostShareExceeded once one of ``hosts`` has taken its share, and
    GitScopeOpInFlight while ``scope`` has another op alive.
    """
    _refuse_at_zombie_cap()
    host_op = _HostOp(hosts, scope, timeout)
    host_op.admit()
    hung = _HungOpMarker(marker_dir, mark_when_hung)
    loop = asyncio.get_running_loop()
    sem = _get_live_ops_semaphore()
    try:
        await sem.acquire()
    except BaseException:
        host_op.gone()
        raise
    holds_slot = True

    def _give_slot_back() -> None:
        nonlocal holds_slot
        if holds_slot:
            holds_slot = False
            sem.release()

    def _past_slot_timeout() -> None:
        host_op.overdue()
        _give_slot_back()

    slot_timer = None
    try:
        if slot_timeout and math.isfinite(slot_timeout) and slot_timeout > 0:
            slot_timer = loop.call_later(slot_timeout, _past_slot_timeout)
        host_op.start()
        _mark_git_op_started(busy_key, timeout)

        def _timed_out() -> None:
            host_op.timed_out()
            hung.timed_out()

        timer = (
            loop.call_later(timeout, _timed_out)
            if timeout and math.isfinite(timeout) and timeout > 0
            else None
        )

        def _gone(how: Optional[bool]) -> None:
            if timer is not None:
                timer.cancel()
            host_op.gone()
            _mark_git_op_done(busy_key)
            if how is not None:
                hung.returned(how, on_loop=True)

        token = next(_cli_op_tokens)
        if timeout and math.isfinite(timeout) and timeout > 0:
            _cli_ops_awaited[token] = (
                time.monotonic()
                + timeout
                + max(0.0, opal_server_config.SCOPES_GIT_CLI_KILL_GRACE)
                + git_cli.KILL_WAIT_SECONDS
                + _CLI_OP_BOUND_SLACK_SECONDS
            )
        try:
            await op(on_gone=_gone)
        except TimeoutError:
            host_op.timed_out()
            raise
        except GitCliLocalError:
            raise
        except Exception:
            host_op.answered()
            raise
        finally:
            _cli_ops_awaited.pop(token, None)
        host_op.answered()
    finally:
        if slot_timer is not None:
            slot_timer.cancel()
        _give_slot_back()


# --- scope clone repack -------------------------------------------------------
#
# libgit2 writes one pack per fetch and never merges them, so a scope clone's
# pack dir grows without bound; ``_repack_clone`` merges them with the git CLI.
# Everything here is plain blocking code; the caller runs it on a git-executor
# daemon thread. The one piece of module-level state is the set of repack lock
# fds this process holds, kept for the fork handler.

# How long git gets to exit on SIGTERM before SIGKILL. On TERM, repack removes
# its own ``.tmp-<pid>-pack-*`` files; pack-objects just dies (see the sweep).
# How often libgit2's progress callback reads the free space of the clones'
# filesystem (SCOPES_GIT_MIN_FREE_BYTES), as the git command line's watcher does.
_DISK_READ_SECONDS = 0.5
_REPACK_TERM_GRACE_SECONDS = 10.0
# How long to wait for the group to be reaped after SIGKILL. Only a process
# stuck in uninterruptible I/O outlives it. The worst case for one call is
# therefore timeout + grace + this; the caller's outer timeout must allow it.
_REPACK_KILL_WAIT_SECONDS = 10.0
_REPACK_STDERR_TAIL_CHARS = 2000
# The only variables git inherits. An allowlist, not os.environ minus a few:
# an inherited GIT_DIR / GIT_OBJECT_DIRECTORY / GIT_INDEX_FILE / GIT_WORK_TREE
# overrides ``-C`` and would repack some other repository, and OPAL's own
# secrets (OPAL_AUTH_MASTER_TOKEN, keys, BROADCAST_URI) have no business in
# git's environment. HOME / XDG_CONFIG_HOME keep the operator's global git
# config (safe.directory, for one) in effect.
_REPACK_ENV_ALLOWLIST = ("PATH", "HOME", "XDG_CONFIG_HOME")
# What git and its pack-objects get as oom_score_adj on Linux. The repack runs
# in the opal-server container's memory cgroup and can transiently take about
# 0.5 KB per object; when that pushes the cgroup over its limit, the kernel
# should kill the repack (the cooldown handles it) rather than a server worker
# and every client connected to it. Raising one's own score needs no privilege.
_REPACK_OOM_SCORE_ADJ = 1000
# How long an .idx must stay without its .pack, across a repack's sweeps, before
# one removes it. git deletes an old pack's .pack before its .idx, so a repack
# killed while it deletes leaves the .idx alone; libgit2's own install leaves
# one only for the milliseconds between committing the .idx and renaming the
# .pack in.
_ORPHAN_INDEX_MIN_AGE_SECONDS = 60.0
# A file in a scope clone's .git dir whose mtime is the start of its last repack
# that did not finish (it is removed when one does), so the failure cooldown
# outlives the process that recorded it: a new leader, a restarted worker, or a
# container OOM-killed mid-repack. git ignores files it does not know in .git.
_REPACK_FAILED_MARKER = "opal-repack-failed"
# Git's temporary names in objects/pack. Measured on git 2.39 (the image's)
# and 2.54: a signalled or failed pack-objects leaves its in-progress
# ``tmp_pack_XXXXXX`` (also tmp_idx_/tmp_rev_/...) behind; git never removes
# it. Repack stages the finished pack as ``.tmp-<pid>-pack-<hash>.*`` before
# renaming it into place. libgit2's indexer names its temp ``pack_git2_*``,
# which neither prefix matches.
_GIT_TEMP_PACK_PREFIXES = ("tmp_", ".tmp-")
# Reflogs are off in every scope clone: nothing in OPAL reads one, and libgit2
# and git keep a file per ref for them. Set in a clone's own config when it is
# made (_init_scope_clone; git_cli's clone), and by every repack for clones made
# before.
_REFLOGS_SETTING = "core.logAllRefUpdates"
# The share of SCOPES_GIT_REPACK_TIMEOUT the ref steps get when git repack
# follows them: past it they are stopped, and git repack gets the rest, since
# its packs matter more than the refs.
_REF_STEPS_TIMEOUT_SHARE = 0.5

# The repack lock: an flock on the directory that holds the clones
# (git_sources) itself, so ONE lock for every clone there, and no file of its
# own in that directory: a lock file could be deleted by anything that sweeps
# the directory, and the next repack would lock a new file and run beside the
# one still holding the old. The directory cannot be replaced while clones
# live in it. _repack_clone takes the lock without blocking before git starts
# and hands its fd to git (pass_fds). An flock belongs to the open file and
# lasts until the last fd on it is closed, so it is held for as long as any of
# git and the children that inherit the fd (pack-objects does) still runs,
# whatever happens to the thread or the process that started them: measured on
# git 2.39 (overlay, ext4, tmpfs) and 2.54 (APFS). That makes "at most one
# repack per pod" hold across processes: a leader worker SIGKILLed mid-repack
# leaves git running in its own session, and without the lock the next
# leader's first sync would start a second full repack beside it, another
# transient copy of the objects. It also means that while the lock is held no
# other repack is alive, so every git temp file in a pack dir, and every pack
# without its index, was left by one that died.

# fds of the repack lock this process holds open right now. Added and removed
# under _git_busy_lock, which the fork handler holds across os.fork(), so a
# forked child (a gunicorn worker forked while the master's preload repack
# still runs) finds every such fd here and closes its copy; see
# _reset_git_executor_after_fork. O_CLOEXEC keeps them out of every other
# program this process execs; only git gets one, through pass_fds.
_repack_lock_fds: set[int] = set()


def _clone_pack_dir(repo_path: str | os.PathLike[str]) -> Path:
    # Scope clones are non-bare (clone_repository with bare=False).
    return Path(repo_path) / ".git" / "objects" / "pack"


def _packing_refs() -> bool:
    """Whether the repack's ref steps pack a clone's refs (git pack-refs).

    Not with the libgit2 fetch pruning (SCOPES_GIT_FETCH_WITH_CLI off,
    SCOPES_GIT_FETCH_PRUNE on): libgit2 removes a pruned ref's own file,
    but rewrites the whole packed-refs file for each ref it prunes from
    it. A fetch that pruned 3,000 refs from a clone of a repository with
    25,000 branches took 16 s with them packed and 0.5 s with them
    loose, and one that pruned 6,000 from a clone of a repository with
    63,000 branches 79 s against 2.4 s, about 13 ms per ref;
    SCOPES_GIT_FETCH_TIMEOUT cannot stop a libgit2 fetch.
    """
    return git_cli_enabled() or not opal_server_config.SCOPES_GIT_FETCH_PRUNE


def _ref_steps_due(repo_path: str | os.PathLike[str]) -> bool:
    """Whether a scope clone has something for the repack's ref steps
    (_tidy_refs) to do: refs to pack while they pack them (no packed-refs file,
    so each ref is in a file of its own: a libgit2 clone until its first
    repack, while a git command-line clone writes packed-refs), or reflogs
    while they do not (_packing_refs; new scope clones are made without).

    False without a clone, and for one that cannot be read. Never raises:
    its callers never fail the sync (_mark_repack_due) or the pass's other
    repacks (_repack_due_clone).
    """
    git_dir = Path(repo_path) / ".git"
    if not os.path.isdir(git_dir):
        return False
    if _packing_refs():
        return not os.path.lexists(git_dir / "packed-refs")
    return os.path.lexists(git_dir / "logs")


def _count_pack_files(repo_path: str | os.PathLike[str]) -> int:
    """Number of packs in a scope clone, 0 without a pack dir.

    A pack is a ``pack-*.pack`` with its ``.idx`` (``_indexed_pack_count``):
    the one definition behind the repack trigger, the pack count the repack
    logs and the repack's own success check.
    """
    try:
        with os.scandir(_clone_pack_dir(repo_path)) as entries:
            names = frozenset(e.name for e in entries)
    except FileNotFoundError:
        return 0
    return _indexed_pack_count(names)


def _pack_dir_names(pack_dir: Path) -> Optional[frozenset[str]]:
    """Every name in ``pack_dir``: empty without the dir, None (logged) when it
    cannot be listed.

    Never raises: its callers clean up after a repack, and must not
    replace the error the repack raised with one of their own.
    """
    try:
        with os.scandir(pack_dir) as entries:
            return frozenset(e.name for e in entries)
    except FileNotFoundError:
        return frozenset()
    except OSError as e:
        logger.warning("Could not list {path}: {err!r}", path=pack_dir, err=e)
        return None


def _is_pack(name: str) -> bool:
    return name.startswith("pack-") and name.endswith(".pack")


def _index_name(pack: str) -> str:
    return pack[: -len(".pack")] + ".idx"


def _unindexed_packs(names: frozenset[str]) -> frozenset[str]:
    # A pack is a .pack AND its .idx: git and libgit2 find packs by index.
    return frozenset(n for n in names if _is_pack(n) and _index_name(n) not in names)


# The files git installs next to a new pack after its .pack and before its
# .idx, which comes last (git 2.41 and later write a .rev by default).
_PACK_COMPANION_SUFFIXES = (".rev", ".mtimes", ".bitmap", ".promisor")


def _pack_companions(pack: str) -> frozenset[str]:
    stem = pack[: -len(".pack")]
    return frozenset(stem + suffix for suffix in _PACK_COMPANION_SUFFIXES)


def _indexed_pack_count(names: frozenset[str]) -> int:
    return sum(1 for n in names if _is_pack(n)) - len(_unindexed_packs(names))


def _index_may_exist(pack_dir: Path, pack: str) -> bool:
    """Whether ``pack``'s ``.idx`` is on disk now, or cannot be ruled out.

    A directory listing is no snapshot: one taken while libgit2 installs a
    pack can hold its ``.pack`` and miss the ``.idx`` renamed in just
    before it.
    """
    try:
        os.lstat(pack_dir / _index_name(pack))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _pack_name(index: str) -> str:
    return index[: -len(".idx")] + ".pack"


def _orphan_indexes(pack_dir: Path, names: frozenset[str]) -> frozenset[str]:
    """The ``pack-*.idx`` in ``names`` that this process has now seen without
    their ``.pack`` (and without a ``.keep``) in sweeps at least
    ``_ORPHAN_INDEX_MIN_AGE_SECONDS`` apart.

    Timed on this process's monotonic clock, not by file mtimes, which on
    a network filesystem come from another clock. Anything that cannot be
    checked counts as not orphaned: it stays.
    """
    now = time.monotonic()
    candidates = set()
    for name in names:
        if not (name.startswith("pack-") and name.endswith(".idx")):
            continue
        pack = _pack_name(name)
        keep = name[: -len(".idx")] + ".keep"
        if pack in names or keep in names:
            continue
        try:
            os.lstat(pack_dir / pack)
        except FileNotFoundError:
            candidates.add(os.fspath(pack_dir / name))
        except OSError:
            pass
    # Forget what is no longer a candidate in this dir (a .pack came in, the
    # .idx went), so the dict never outgrows the orphans on disk.
    prefix = os.fspath(pack_dir) + os.sep
    for path in [p for p in _orphan_index_first_seen if p.startswith(prefix)]:
        if path not in candidates:
            del _orphan_index_first_seen[path]
    orphans = set()
    for path in candidates:
        first_seen = _orphan_index_first_seen.setdefault(path, now)
        if now - first_seen >= _ORPHAN_INDEX_MIN_AGE_SECONDS or _older_than_a_day(path):
            orphans.add(os.path.basename(path))
            # About to be removed; one that survives the unlink is seen anew.
            del _orphan_index_first_seen[path]
    return frozenset(orphans)


def _older_than_a_day(path: str) -> bool:
    """Whether ``path``'s mtime is a day old: no clock skew stretches that far,
    so it settles an orphan a process change kept from being seen twice."""
    try:
        return time.time() - os.lstat(path).st_mtime >= 86400.0
    except OSError:
        return False


# Full path of an .idx seen without its .pack -> time.monotonic() when a sweep
# first saw it so; see _orphan_indexes. Touched only by sweeps, which run under
# the repack lock, one at a time per pod.
_orphan_index_first_seen: Dict[str, float] = {}


def _remove_repack_leftovers(pack_dir: Path, why: str) -> None:
    """Delete what dead or failed repacks left in ``pack_dir``.

    Called with the repack lock held and git's process group gone, so no
    repack that could still be writing here is alive, and every git temp
    file (``tmp_*`` from a pack-objects, ``.tmp-<pid>-pack-*`` staged by a
    repack) is garbage, whichever repack left it.

    So is every ``pack-*.pack`` without its ``.idx``, with the files git
    installs beside it before the ``.idx`` (``_pack_companions``). Git
    installs a new pack ``.pack`` first and ``.idx`` last, so a repack
    stopped in between leaves a full-size pack that no reader and no later
    repack will ever see. A git fetch (SCOPES_GIT_FETCH_WITH_CLI) installs
    its pack in the same order, but holds the clone's lock, which the
    repack holds too, so none is under way here; libgit2 commits a fetched
    pack's ``.idx`` before its ``.pack`` (its in-flight ``pack_git2_*``
    names match nothing here), and the repack lock keeps out any other
    repack. A pack whose ``.idx`` turns out to be there after all (see
    ``_index_may_exist``) stays too, with its companions.

    An ``.idx`` without its ``.pack`` is usually that libgit2 install,
    caught in the milliseconds between its two renames, and stays. One
    seen so for ``_ORPHAN_INDEX_MIN_AGE_SECONDS`` is not: git deletes an
    old pack's ``.pack`` before its ``.idx``, so a repack killed while it
    deletes leaves the ``.idx`` (the size of the pack's index) for good.
    That one goes, with its companions, unless a ``.keep`` asks to keep
    the pack.

    The checks run while the delete set is built, not right before each
    unlink; with libgit2's install order nothing can turn a file found
    doomed here into a live one before it is removed.

    Never raises; a file left behind is a disk cost, not a reason to mask
    the error the caller is about to see.
    """
    names = _pack_dir_names(pack_dir)
    if names is None:
        return
    doomed = {n for n in names if n.startswith(_GIT_TEMP_PACK_PREFIXES)}
    for pack in _unindexed_packs(names):
        if not _index_may_exist(pack_dir, pack):
            doomed.add(pack)
            doomed |= _pack_companions(pack) & names
    for index in _orphan_indexes(pack_dir, names):
        doomed.add(index)
        doomed |= _pack_companions(_pack_name(index)) & names
    for name in sorted(doomed):
        try:
            os.unlink(pack_dir / name)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(
                "Could not remove {path} {why}: {err!r}",
                path=pack_dir / name,
                why=why,
                err=e,
            )
        else:
            logger.info("Removed {path} {why}", path=pack_dir / name, why=why)


def _repack_lock_dir(repo_path: str | os.PathLike[str]) -> Path:
    """The directory whose flock is the repack lock: the one holding the
    clone (git_sources, see GitPolicyFetcher.repo_clone_path)."""
    return Path(repo_path).parent


def _take_repack_lock(path: Path) -> Optional[int]:
    """An fd on the directory ``path``, holding the repack lock, or None while
    another repack holds it.

    Never blocks. Raises OSError when the lock cannot be taken at all
    (FileNotFoundError included: the clones' directory is gone).
    """
    with _git_busy_lock:  # so that no fork lands between open and add
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        _repack_lock_fds.add(fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _drop_repack_lock(fd)
        return None
    except BaseException:
        _drop_repack_lock(fd)
        raise
    return fd


def _drop_repack_lock(fd: int) -> None:
    """Close this process's fd on the repack lock; never raises.

    Closed, never LOCK_UN'd: a git child that outlived the rest of its
    group (stuck past the SIGKILL wait) still holds the lock through its
    own copy, and keeps it until it exits.
    """
    err: Optional[OSError] = None
    with _git_busy_lock:
        _repack_lock_fds.discard(fd)
        try:
            os.close(fd)
        except OSError as e:
            err = e
    if err is not None:
        logger.warning("Could not close repack lock fd {fd}: {err!r}", fd=fd, err=err)


async def remove_clone_dir_exclusive(path: str) -> bool:
    """``shutil.rmtree(path)`` of a scope clone, under the repack lock.

    For a process that deletes a clone without holding the lock_source
    of the process that repacks it (the DELETE floor runs on whichever
    worker served the request, the repack on the leader): an rmtree
    beside a running git repack can fail half-way (ENOTEMPTY) or fail
    the repack. Waits for a running repack, polling the lock on the
    event loop (no executor thread held), for at most as long as one can
    hold it (the repack timeout plus its stop and sweep), and returns
    False without removing anything if it is still held then, or while a
    git op holds the clone's own lock (_rmtree_unless_locked): a git
    command-line op, or, with the git command-line fetch off, a libgit2
    fetch looking for an op that never finished, for a moment before it
    starts. Where the lock cannot be taken at all, removes the clone
    without it only as _removes_without_lock allows.

    Raises what rmtree raises, FileNotFoundError when the clones'
    directory is gone, and otherwise what taking the lock raises.
    """
    deadline = time.monotonic() + _repack_timeout_seconds() + _REPACK_STOP_SECONDS
    while True:
        try:
            fd = _take_repack_lock(_repack_lock_dir(path))
        except OSError as e:
            if not _removes_without_lock(path, e):
                raise
            await run_sync(shutil.rmtree, path)
            return True
        if fd is not None:
            break
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_REMOVE_CLONE_POLL_SECONDS)
    # The rmtree and the release run on one thread, with nothing awaited
    # between taking the lock and handing it over, so the lock is released
    # only once the rmtree is done, whatever happens to the caller.
    # Shielded: cancelled while still queued for an executor thread, the
    # work item would be dropped and the lock fd never closed.
    return await asyncio.shield(run_sync(_rmtree_then_drop_lock, path, fd))


def _rmtree_then_drop_lock(path: str, fd: int) -> bool:
    try:
        return _rmtree_unless_locked(path)
    finally:
        _drop_repack_lock(fd)


def _rmtree_unless_locked(path: str) -> bool:
    """``shutil.rmtree(path)`` of a scope clone under the clone's own lock
    (git_cli.take_clone_lock): whether it ran. False, having removed nothing,
    while a git op holds that lock (a git command-line op of another process,
    one whose worker died included, a repack, or a libgit2 fetch looking for an
    op that never finished before it starts). Blocking. Where the lock cannot
    be taken at all, runs without it only as _removes_without_lock allows.

    Raises what rmtree raises, FileNotFoundError when the clone is gone
    included (the clones' directory with it, for the lock file), and
    otherwise what taking the lock raises.
    """
    try:
        fd = git_cli.take_clone_lock(Path(path))
    except OSError as e:
        if not _removes_without_lock(path, e):
            raise
        shutil.rmtree(path)
        return True
    if fd is None:
        return False
    try:
        shutil.rmtree(path)
    finally:
        git_cli.drop_clone_lock(fd)
    return True


def _removes_without_lock(path: str, err: OSError) -> bool:
    """Whether the scope clone ``path``, whose lock cannot be taken (``err``,
    not FileNotFoundError: flock failing on NFS mounted without
    local_lock=flock, say), is removed without it.

    Only with SCOPES_GIT_FETCH_WITH_CLI off, logged. A libgit2 clone takes
    no lock then; a libgit2 fetch takes the clone's lock only to look,
    before it starts, for an op that never finished
    (git_cli.clean_up_unfinished_op), and skips the look where the lock
    cannot be taken; and a repack, which takes both locks, cannot run
    there. Removing the clone is what invalid-repo recovery and a DELETE
    did before the lock existed. With it on every git fetch and clone takes
    the lock and fails without it, so a clone removed could not be cloned
    again, and where the failure passes (a lock table that was full) a git
    op of another process may hold the lock and still be writing in the
    clone.
    """
    if isinstance(err, FileNotFoundError):
        return False
    if opal_server_config.SCOPES_GIT_FETCH_WITH_CLI:
        return False
    logger.warning(
        "Removing {path} without its lock, which cannot be taken: {err!r}",
        path=path,
        err=err,
    )
    return True


def reclaim_clone_dir_unless_busy(path: str) -> Optional[bool]:
    """Remove a scope clone no scope uses, and what lies beside it, for the
    orphan sweep (scopes/orphans.py): True once removed, False, having removed
    nothing, while a repack or a git op holds it, None when it is gone already.

    Under the repack lock and the clone's own lock (git_cli.take_clone_lock),
    each taken without waiting, and never without them, with the git
    command-line fetch on or off (unlike _removes_without_lock): a clone
    whose lock cannot be taken at all stays. ``path`` is removed only as a
    real directory, never through a symlink. Then what lies beside it goes:
    the directories a clone of it was being made in, its hung-op markers,
    and last its lock file, removed while held (take_clone_lock then opens
    a new one). The SSH host-key record is its host's
    (git_cli.host_key_record), which every clone of that host shares, and
    stays. What of those cannot be removed is logged and left. Blocking.

    Raises:
        OSError: a lock cannot be taken at all, ``path`` is not a real
            directory, or removing it failed (part of it may be gone).
    """
    repo_path = Path(path)
    if not os.path.lexists(repo_path):
        return None
    try:
        repack_fd = _take_repack_lock(_repack_lock_dir(repo_path))
    except FileNotFoundError:
        return None
    if repack_fd is None:
        return False
    try:
        clone_fd = git_cli.take_clone_lock(repo_path)
        if clone_fd is None:
            return False
        try:
            try:
                mode = os.lstat(repo_path).st_mode
            except FileNotFoundError:
                return None
            if not stat.S_ISDIR(mode):
                raise NotADirectoryError(
                    errno.ENOTDIR, "not a real directory (a symlink?)", path
                )
            try:
                shutil.rmtree(repo_path)
            except FileNotFoundError:
                return None
            _remove_beside_reclaimed_clone(repo_path)
        finally:
            git_cli.drop_clone_lock(clone_fd)
    finally:
        _drop_repack_lock(repack_fd)
    return True


def _remove_beside_reclaimed_clone(repo_path: Path) -> None:
    """What lies beside a clone reclaim_clone_dir_unless_busy just removed,
    under its locks; the lock file last.

    Logged, never raised.
    """
    git_cli.remove_dead_op_leftovers(repo_path)
    clear_hung_markers(hung_marker_dir(repo_path))
    lock_file = git_cli.clone_lock_path(repo_path)
    try:
        lock_file.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(
            "Could not remove {path} beside the removed scope clone "
            "{source_id}: {err!r}",
            path=str(lock_file),
            source_id=repo_path.name,
            err=e,
        )


# How long a repack can hold the repack lock past its timeout: the SIGTERM
# grace, the SIGKILL wait and a sweep of the pack dir.
_REPACK_STOP_SECONDS = _REPACK_TERM_GRACE_SECONDS + _REPACK_KILL_WAIT_SECONDS + 10.0
_REMOVE_CLONE_POLL_SECONDS = 0.25
_REPACK_GROUP_POLL_SECONDS = 0.01


def _signal_repack_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    # The group id is sh's pid (start_new_session made it a session leader).
    # Signalled only while that pid is unreaped (returncode None): a reaped
    # leader's pid, and so its group id, could have been reused.
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass  # the whole group has already exited
    except PermissionError as e:
        if git_cli.EPERM_MEANS_NO_LIVE_MEMBER:
            return  # macOS: every member has exited, none is reaped yet
        # A member this process may not signal: the stop's wait for the group
        # then runs out, and the repack counts its git as outliving the stop.
        logger.warning(
            "Could not signal the process group {pgid} of a scope clone repack: "
            "{err!r}",
            pgid=proc.pid,
            err=e,
        )


def _stop_repack(
    proc: subprocess.Popen[bytes], grace: float, what: str = "git of a scope repack"
) -> bool:
    """SIGTERM git's process group, then SIGKILL it if still running after
    ``grace`` seconds (``grace`` <= 0 kills at once). ``what`` names the git in
    the INFO line of the stop.

    Waits with communicate(), not wait(): it drains stderr (a child
    blocked writing to a full pipe could not exit) and returns only once
    every process holding the pipe has exited, pack-objects included.
    After a SIGKILL it also waits for the watchdog, which holds no stderr:
    the SIGKILL ends sh before sh can reap it, and until it is gone it
    holds sh's copies of the repack's and the clone's lock (on macOS,
    whose kill() answers for a member still exiting as for a zombie, the
    wait can end a moment before it has closed them). Returns whether
    they have all exited: False when one outlived the SIGKILL wait (stuck in
    uninterruptible I/O), and so may still be renaming files.
    """
    if grace > 0:
        _signal_repack_group(proc, signal.SIGTERM)
        try:
            proc.communicate(timeout=grace)
            logger.info(
                "Stopped {what} (pid {pid}): SIGTERM was enough",
                what=what,
                pid=proc.pid,
            )
            return True
        except subprocess.TimeoutExpired:
            logger.warning(
                "git (pid {pid}) of a scope clone repack still running {grace}s "
                "after SIGTERM; sending SIGKILL",
                pid=proc.pid,
                grace=grace,
            )
    _signal_repack_group(proc, signal.SIGKILL)
    deadline = time.monotonic() + _REPACK_KILL_WAIT_SECONDS
    try:
        proc.communicate(timeout=_REPACK_KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        return _outlived_sigkill(proc)
    while git_cli.live_members(proc.pid):
        if time.monotonic() >= deadline:
            return _outlived_sigkill(proc)
        time.sleep(_REPACK_GROUP_POLL_SECONDS)
    logger.info("Stopped {what} (pid {pid}) with SIGKILL", what=what, pid=proc.pid)
    return True


def _outlived_sigkill(proc: subprocess.Popen[bytes]) -> bool:
    logger.error(
        "git (pid {pid}) of a scope clone repack still running {secs}s after "
        "SIGKILL (stuck in uninterruptible I/O?); leaving its files for the "
        "next repack to sweep",
        pid=proc.pid,
        secs=_REPACK_KILL_WAIT_SECONDS,
    )
    return False


def _repack_clone(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    term_grace: float = _REPACK_TERM_GRACE_SECONDS,
) -> bool:
    """Merge every pack of a scope clone into one: ``git repack -a -d -k``,
    after packing its refs and removing its reflogs (``_tidy_refs``).

    Blocking; run it off the event loop. ``-a -d -k`` writes one pack
    holding every object of the clone, reachable from a ref or reflog or
    not (``-k``, see ``GitRepackIncompleteError``), deletes the packs it
    replaced, and (via prune-packed) the loose objects now in it. Readers
    are safe meanwhile: git and libgit2 both treat an object missing from
    the packs they loaded as a miss, re-scan the pack dir and retry, so even
    a pygit2 handle opened before the repack keeps finding everything.
    ``pack.threads=1`` caps the CPU and memory it takes from a pod that is
    also serving requests.

    Runs under the repack lock (an flock on the clones' directory, see
    ``_repack_lock_dir``), and returns False, having run nothing, while
    another repack holds it: in this process or any other, a previous
    leader's orphaned git included. It holds the clone's own lock
    (git_cli.take_clone_lock) as well, and raises GitCliBusyError, having
    run nothing, while another git op holds that (a git command-line fetch
    or clone, say).
    Returns True once the clone is repacked. What repacks that died left
    in the pack dir (git temp files, packs without their index) is removed
    first, and so is what a git op that never finished left in the clone
    (git_cli.remove_dead_op_leftovers), when the clone's lock file records
    one.

    ``timeout`` is hard, and covers the ref steps and the repack together;
    the ref steps get a share of it (_REF_STEPS_TIMEOUT_SHARE), past which
    the one running is stopped and git repack goes on with the rest.
    When it expires the running git gets SIGTERM, then SIGKILL after
    ``term_grace`` seconds, the temp files or locks it left are removed,
    and ``TimeoutError`` is raised; the clone keeps the packs it had,
    because git deletes the old packs only after the new one is in place. A
    ``timeout`` that is not a positive finite number falls back to the
    default, and one over a day is capped at a day: this never runs
    unbounded.

    Raises:
        GitCliBusyError: a git op holds the clone's lock; nothing ran.
        TimeoutError: the repack ran past ``timeout``.
        GitRepackError: git exited non-zero; carries the tail of its stderr.
        GitRepackIncompleteError: git exited 0 but more than one pack is left.
        GitNotFoundError: there is no ``git`` on PATH.
        OSError: the repack lock could not be taken (its directory is gone).
    """
    return _repack_under_locks(
        repo_path, timeout, term_grace=term_grace, refs_only=False
    )


def _pack_clone_refs(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    term_grace: float = _REPACK_TERM_GRACE_SECONDS,
) -> bool:
    """The repack's ref steps alone (``_tidy_refs``), with no git repack: for a
    clone they have something to do on (``_ref_steps_due``: a fresh libgit2
    clone, whose refs are all in files of their own) while it holds fewer packs
    than the repack limit.

    Everything else is as for ``_repack_clone``: the locks, the record, the
    timeout, the cleanup and what it raises, a failed git pack-refs
    included (git config when the refs are not packed; GitRepackError).
    """
    return _repack_under_locks(
        repo_path, timeout, term_grace=term_grace, refs_only=True
    )


def _repack_under_locks(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    term_grace: float,
    refs_only: bool,
) -> bool:
    """``_repack_clone`` and ``_pack_clone_refs``: their locks, then
    ``_run_repack``."""
    timeout = _repack_timeout_or_default(timeout)
    env = {k: os.environ[k] for k in _REPACK_ENV_ALLOWLIST if k in os.environ}
    # repack never contacts a remote, but it must never be able to block on
    # a credential prompt either (and with its own session it has no tty).
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Resolved here rather than by exec: when no PATH entry has git, exec
    # reports the FIRST non-ENOENT error, so a PATH entry the server's user
    # cannot search (another user's home, say) would surface a missing git
    # as PermissionError. Callers rely on GitNotFoundError.
    git = shutil.which("git", path=env.get("PATH"))
    if git is None:
        raise GitNotFoundError(errno.ENOENT, "git not found on PATH", "git")
    lock_fd = _take_repack_lock(_repack_lock_dir(repo_path))
    if lock_fd is None:
        return False
    try:
        # The clone's own lock too, which git command-line fetches and clones
        # hold (git_cli): no fetch writes into the pack dir while the repack
        # sweeps it, and none starts while git repack runs. Held by another
        # op, the clone is left to it.
        clone_fd = git_cli.take_clone_lock(Path(repo_path))
        if clone_fd is None:
            raise GitCliBusyError(
                128, f"fatal: a git op holds the lock of {os.fspath(repo_path)}"
            )
        watched: Optional[int] = None
        watching: Optional[int] = None
        try:
            # Stamped before git starts and removed only once the repack is
            # done, so a repack that never reports back counts as failed: on
            # Kubernetes with cgroup v2 an OOM kill takes the whole container,
            # git and every opal-server process with it, and nothing would be
            # left to record the failure. The restarted server then waits out
            # the cooldown instead of repacking the same clone straight into
            # the same OOM.
            _record_repack_failure(repo_path)
            # The watchdog's pipe (see _watched_argv): this process holds its
            # write end until every git of the repack is done, so a worker
            # that dies (SIGKILL, an OOM kill) takes its git with it, rather
            # than leave git holding both locks with no timeout.
            watched, watching = os.pipe()
            _run_repack(
                git=git,
                env=env,
                repo_path=repo_path,
                timeout=timeout,
                term_grace=term_grace,
                repack_lock_fd=lock_fd,
                clone_lock_fd=clone_fd,
                stdin=watched,
                refs_only=refs_only,
            )
            _clear_repack_failure(repo_path)
        finally:
            for fd in (watched, watching):
                if fd is not None:
                    os.close(fd)
            git_cli.drop_clone_lock(clone_fd)
            # Outside the timeout and the clone's lock: tens of thousands of
            # files on a slow volume.
            _remove_reflogs_set_aside(Path(repo_path) / ".git")
    finally:
        _drop_repack_lock(lock_fd)
    return True


def _run_repack(
    *,
    git: str,
    env: Dict[str, str],
    repo_path: str | os.PathLike[str],
    timeout: float,
    term_grace: float,
    repack_lock_fd: int,
    clone_lock_fd: int,
    stdin: int,
    refs_only: bool,
) -> None:
    """``_repack_clone``'s body, or ``_pack_clone_refs``'s (``refs_only``), run
    while this process holds the repack lock and the clone's, whose fds git
    inherits, with ``stdin`` the read end of the watchdog's pipe (see
    _watched_argv).

    The repack is recorded in the clone's lock file as git_cli's ops record
    themselves, and the record is cleared only once nothing of its git is
    left, and nothing it or a dead op before it left could not be removed:
    otherwise the next op on the clone tries again. A repack whose process
    dies first (with its container, while pack-refs runs, say) leaves it
    there, and the next op on the clone, a fetch included, removes what the
    repack left before it starts. Without a preload sweep nothing else
    would: a fetch that has to rewrite packed-refs keeps failing on the
    lock, and a repack runs only after a fetch that succeeded.

    The ref steps get a share of ``timeout`` (_REF_STEPS_TIMEOUT_SHARE) when
    git repack follows, the whole of it otherwise.
    """
    unfinished = git_cli.mark_op_started(clone_lock_fd)
    started = time.monotonic()
    refs_timeout = timeout if refs_only else timeout * _REF_STEPS_TIMEOUT_SHARE
    step = _RepackStep(
        env=env,
        deadline=started + timeout,
        timeout=timeout,
        refs_deadline=started + refs_timeout,
        refs_timeout=refs_timeout,
        term_grace=term_grace,
        lock_fds=(repack_lock_fd, clone_lock_fd),
        stdin=stdin,
    )
    try:
        _repack_steps(git, repo_path, step, refs_only=refs_only, unfinished=unfinished)
    finally:
        if step.left_behind:
            logger.warning(
                "Leaving the repack of {path} recorded in its lock file: what was "
                "left in the clone could not all be removed, and the next op on it "
                "tries again",
                path=os.fspath(repo_path),
            )
        elif not step.outlived:
            git_cli.mark_op_finished(clone_lock_fd)


def _repack_steps(
    git: str,
    repo_path: str | os.PathLike[str],
    step: "_RepackStep",
    *,
    refs_only: bool,
    unfinished: bool,
) -> None:
    """The ref steps and git repack (only the ref steps when ``refs_only``),
    after removing what dead ones left: in the pack dir always, and in the
    rest of the clone when the op before this one never finished
    (``unfinished``)."""
    pack_dir = _clone_pack_dir(repo_path)
    _remove_repack_leftovers(pack_dir, "left by a repack that died")
    if unfinished:
        # The op the record names died with its git running (a pack-refs
        # killed with its container, say): the locks it left are removed,
        # whatever their age, as a git command-line op does before it starts.
        # A pack-refs that left packed-refs.lock behind fails every later
        # pack-refs, and every fetch that rewrites packed-refs, while it is
        # there. Only then: with no such record, a lock in the clone may be
        # a live op's. A libgit2 op does not hold the clone's lock while it
        # runs, and one the pre-fork preload started can still be running in
        # the gunicorn master after it forks the workers.
        logger.warning(
            "The last git op on {path} never finished (its process died): "
            "removing what it left",
            path=os.fspath(repo_path),
        )
        step.removed(git_cli.remove_dead_op_leftovers(Path(repo_path)))

    # First, so that git repack reads one packed-refs file instead of a file
    # per ref and per reflog: on a clone of a repository with 63,207 branches
    # it took 1.7 s instead of 2.2 s on ext4, 0.5 s instead of 14 s on APFS.
    _tidy_refs(git, repo_path, step, refs_only=refs_only)
    if refs_only:
        return

    def _clean_up() -> None:
        _remove_repack_leftovers(pack_dir, "after a failed repack")

    # -k: objects of the old packs that no ref reaches go into the new pack
    # instead of being deleted with it, so a repack never removes an object
    # (see GitRepackIncompleteError for the fetch that needs it).
    # -n: no update-server-info. Nothing serves a scope clone over dumb HTTP,
    # and on a repository with many branches .git/info/refs is large (7 MB
    # per clone of a 61k-branch one), rewritten on every repack.
    # The success check below counts only the packs that are here now.
    before = _indexed_packs(_pack_dir_names(pack_dir) or frozenset())
    # A git that outlived its SIGKILL may still be renaming files in the pack
    # dir: a sweep then could delete a .pack whose .idx lands after it, so
    # _clean_up runs only once the group is gone. The next repack sweeps,
    # once the lock says git is gone.
    returncode, stderr = step.run(
        _repack_argv(git, repo_path),
        what=f"git repack of {os.fspath(repo_path)}",
        after_stop=_clean_up,
    )
    if returncode != 0:
        # A pack-objects that died (ENOSPC, OOM kill) leaves its partial
        # tmp_pack_* behind, on the disk this repack was meant to free.
        _clean_up()
        raise GitRepackError(returncode, _stderr_tail(stderr))
    names = _pack_dir_names(pack_dir)
    packs = len(_indexed_packs(names) & before) if names is not None else 0
    if packs > 1:
        _clean_up()
        raise GitRepackIncompleteError(packs)


@dataclass
class _RepackStep:
    """How each git command of one repack runs: under the repack lock and the
    clone's, whose fds (``lock_fds``) git inherits, and under the watchdog
    whose pipe's read end is ``stdin`` (see _watched_argv), until the
    repack's one deadline (``time.monotonic()``), or for a ref step the ref
    steps' own, earlier one. ``outlived`` says whether one of them is still
    running after its stop (stuck in uninterruptible I/O), and so may still
    write into the clone; ``left_behind``, whether something a git left
    could not be removed."""

    env: Dict[str, str]
    deadline: float
    timeout: float  # the repack's, for the TimeoutError, which names the step
    refs_deadline: float
    refs_timeout: float  # the ref steps' share of it
    term_grace: float
    lock_fds: Tuple[int, ...]
    stdin: int
    outlived: bool = False
    left_behind: bool = False

    def removed(self, complete: bool) -> None:
        """Note a clean-up's outcome: whether all of what it was for is
        gone."""
        if not complete:
            self.left_behind = True

    def run(
        self,
        argv: list[str],
        *,
        what: str,
        after_stop: Callable[[], None],
        refs_step: bool = False,
    ) -> Tuple[int, bytes]:
        """Run ``argv`` (an ``sh`` under the watchdog, from _watched_argv)
        until the repack's deadline, or the ref steps' when ``refs_step``;
        return its exit status and stderr.

        start_new_session: sh, git and its children run in a process group
        of their own, so one killpg() reaches a child that does the actual
        work (pack-objects under repack). Signalling only git's pid orphans
        pack-objects (measured): it keeps running, then renames its output
        to .tmp-<pid>-pack-* after the sweep is done. (Same pattern as
        opal-client's engine runner.) Unlike preexec_fn it is safe to use
        from a thread. The cost: a Ctrl-C or a signal sent to OPAL's own
        group no longer reaches git; the handler below covers anything that
        unwinds through here, and the watchdog a worker SIGKILLed mid-repack
        (gunicorn signals the worker's pid, not its group).

        At the deadline the group gets SIGTERM, then SIGKILL after
        ``term_grace`` (``_stop_repack``), ``after_stop`` runs once the group
        is gone, and TimeoutError is raised. Anything else unwinding through
        here (a KeyboardInterrupt in a foreground run) stops the group with
        no grace, and is re-raised.
        """
        proc = subprocess.Popen(
            argv,
            stdin=self.stdin,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=self.env,
            start_new_session=True,
            pass_fds=self.lock_fds,
        )
        deadline = self.refs_deadline if refs_step else self.deadline
        try:
            _, stderr = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self._stop(proc, self.term_grace, after_stop, what)
            if refs_step and self.refs_timeout < self.timeout:
                limit = (
                    f"the ref steps' {self.refs_timeout:g}s of the repack's "
                    f"{self.timeout:g}s timeout"
                )
            else:
                limit = f"the repack's {self.timeout:g}s timeout"
            raise TimeoutError(f"{limit} ran out during {what}") from None
        except BaseException:
            self._stop(proc, 0.0, after_stop, what)
            raise
        return proc.returncode, stderr

    def _stop(
        self,
        proc: subprocess.Popen[bytes],
        grace: float,
        after_stop: Callable[[], None],
        what: str,
    ) -> None:
        if _stop_repack(proc, grace, what):
            after_stop()
        else:
            self.outlived = True


def _stderr_tail(stderr: bytes) -> str:
    return stderr.decode("utf-8", "replace").strip()[-_REPACK_STDERR_TAIL_CHARS:]


def _tidy_refs(
    git: str,
    repo_path: str | os.PathLike[str],
    step: _RepackStep,
    *,
    refs_only: bool,
) -> None:
    """Turn the clone's reflogs off, set them aside for removal, and pack its
    refs, unless the libgit2 fetch prunes (_packing_refs).

    A libgit2 clone keeps every ref in a file of its own, and a reflog file
    beside each: on a clone of a repository with 63,207 branches 250 MB of
    ref files and 250 MB of reflogs on 4 KB blocks, against 33 MB of
    objects, in 126,000 files. ``git pack-refs --all`` writes every ref
    into the one packed-refs file (6.7 MB there) and removes the ref files
    (1.5 s there on ext4). The reflogs go with their directory, moved
    aside here in one rename and removed once the clone's lock is released
    (``_remove_reflogs_set_aside``; ``git reflog expire --all`` took 2.4 s
    and leaves a file per ref, which git keeps appending to). Only once
    reflogs are off in the clone's config: git appends to a reflog that
    exists whatever the setting, and creates one only while it is on;
    libgit2 1.9.7 writes none while it is off (both measured). Nothing in
    OPAL reads a reflog. The setting is replaced, not set: a clone made by
    ``git clone -c core.logAllRefUpdates=false``, with no -c for it before
    ``clone``, has it twice, clone's own true and then false, and git config
    refuses to set a key that has more than one value (status 5).

    Every step whose git runs and fails, or leaves the refs loose, is a
    WARNING, counted as git_ref_step_failures, and the repack runs all the
    same: its packs matter more than its refs. That includes the ref steps
    running past their share of the repack's timeout: the running one is
    stopped, and git repack gets the rest. With ``refs_only`` there is
    nothing after them, so pack-refs failing or leaving the refs loose (git
    config failing, when the refs are not packed) raises GitRepackError
    instead, and running out of time TimeoutError, counted all the same, as
    is a step whose git outlives its stop, which raises
    TimeoutError too: the run then waits out the repack's cooldown rather
    than running again on every pass. A step whose git cannot be started
    at all (Popen raising OSError: a fork short of memory, too many open
    files) is not counted as a ref step: the OSError ends the run before
    git repack, and the run is counted and cooled down as a failed repack
    (git_repack, or git_pack_refs for a run of the ref steps alone).

    The locks a git left are removed only when it was stopped or killed by
    a signal (git_cli.killed_by_signal): git removes its own when it exits
    with a status of its own, and a lock there then is another op's (a
    pack-refs exits 128 on a packed-refs.lock it finds, git config 255 on a
    config.lock). What cannot be removed keeps the repack recorded in the
    clone's lock file, for the next op on the clone to try again.

    That removal takes only the locks made since the step started, to the
    second (git_cli.remove_kill_leftovers). A libgit2 fetch holds no clone
    lock, and one the pre-fork preload started can still be running in the
    gunicorn master after its drain gave up on it: a lock it took before
    the step started stays, but should it take one while the step runs and
    that lock be removed with the step's, one of its ref updates can be
    lost. The clone's next fetch writes that ref again.
    """
    path = os.fspath(repo_path)
    git_dir = Path(repo_path) / ".git"
    packing = _packing_refs()
    # The step whose failure fails a run of the ref steps alone.
    last = "pack-refs" if packing else "config"

    def _clean_up(step_started: float) -> None:
        step.removed(
            git_cli.remove_kill_leftovers(Path(repo_path), made_since=step_started)
        )

    def _run(name: str, args: list[str]) -> Optional[int]:
        """``git <args>`` in the clone; its exit status, None once it ran past
        the ref steps' share of the timeout and was stopped (TimeoutError when
        that share is all of it, or when its git outlived the stop)."""
        what = f"git {name} in {path}"
        step_started = time.time()
        try:
            returncode, stderr = step.run(
                _watched_argv([git, "-C", path, *args]),
                what=what,
                after_stop=partial(_clean_up, step_started),
                refs_step=True,
            )
        except TimeoutError as e:
            _emit_ref_step_failed(name.replace("-", "_"))
            if refs_only or step.outlived:
                raise
            logger.warning(
                "{err}: stopped it, and git repack goes on without the rest",
                err=e,
            )
            return None
        err = _stderr_tail(stderr)
        if git_cli.killed_by_signal(returncode):
            _clean_up(step_started)  # an OOM kill, say
        if returncode != 0:
            _emit_ref_step_failed(name.replace("-", "_"))
            if refs_only and name == last:
                raise GitRepackError(returncode, err, command=f"git {name}")
            logger.warning(
                "{what} exited with status {code}: {err}",
                what=what,
                code=returncode,
                err=err,
            )
        elif err:
            # pack-refs exits 0 when it cannot remove a ref's own file, or
            # read one: what it says is the only trace of it.
            logger.warning("{what} succeeded, and said: {err}", what=what, err=err)
        return returncode

    returncode = _run("config", ["config", "--replace-all", _REFLOGS_SETTING, "false"])
    if returncode is None:
        return
    if returncode == 0:
        _set_reflogs_aside(git_dir)
    if not packing:
        return
    returncode = _run("pack-refs", ["pack-refs", "--all"])
    if returncode != 0:
        return
    # --all leaves no ref in a file of its own but a symbolic one.
    loose = _loose_ref_count(git_dir)
    if loose:
        _emit_ref_step_failed("pack_refs")
        message = (
            f"git pack-refs in {path} exited 0 but left {loose} refs in files "
            "of their own"
        )
        if refs_only:
            raise GitRepackError(0, message, command="git pack-refs")
        logger.warning("{message}", message=message)


def _loose_ref_count(git_dir: Path) -> int:
    """The refs in files of their own under ``git_dir``/refs: every file but a
    lock and a ``HEAD`` (refs/remotes/<remote>/HEAD, a symbolic ref, which
    pack-refs never packs).

    Never raises: what cannot be listed is not
    counted.
    """
    count = 0
    directories = [git_dir / "refs"]
    while directories:
        try:
            with os.scandir(directories.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
                    elif not entry.name.endswith(".lock") and entry.name != "HEAD":
                        count += 1
        except OSError:
            continue
    return count


def _set_reflogs_aside(git_dir: Path) -> None:
    """Move a clone's reflogs, the whole ``logs`` dir, out of git's way in one
    rename, to a name of its own that starts with git_cli.REFLOGS_SET_ASIDE:

    removing tens of thousands of files takes seconds on a slow volume,
    and minutes for a thread short of the GIL, too long to spend inside
    the repack's timeout and the clone's lock. Never raises.
    """
    logs = git_dir / "logs"
    try:
        os.rename(logs, git_dir / f"{git_cli.REFLOGS_SET_ASIDE}{secrets.token_hex(4)}")
    except FileNotFoundError:
        pass
    except OSError as e:
        _emit_ref_step_failed("reflogs")
        logger.warning(
            "Could not move {path} aside to remove it, so the clone's reflogs "
            "stay until a later repack: {err!r}",
            path=logs,
            err=e,
        )


def _emit_ref_step_failed(step: str) -> None:
    # A ref step that fails is only a WARNING, and the repack it is part of
    # still counts as ok: a clone whose pack-refs fails on every repack keeps
    # its refs and reflogs in files of their own (500 MB at 63,000 branches),
    # and this counter is what shows it. Tagged by step only (config,
    # reflogs, pack_refs), to keep the cardinality fixed.
    metrics.increment("opal_server.scopes.git_ref_step_failures", tags={"step": step})


def _reflogs_set_aside(git_dir: Path) -> List[Path]:
    """Every reflog dir ``_set_reflogs_aside`` moved in ``git_dir``, those of a
    process that died before it removed them included."""
    try:
        with os.scandir(git_dir) as entries:
            return [
                Path(e.path)
                for e in entries
                if e.name.startswith(git_cli.REFLOGS_SET_ASIDE)
            ]
    except OSError:
        return []


def _remove_reflogs(asides: List[Path]) -> None:
    """Remove ``asides`` (see ``_remove_reflogs_set_aside``): a failure is
    logged by git_cli.remove_tree, and counted here."""
    for aside in asides:
        if not git_cli.remove_tree(aside):
            _emit_ref_step_failed("reflogs")


def _remove_reflogs_set_aside(git_dir: Path) -> bool:
    """Remove the reflogs ``_set_reflogs_aside`` moved, on a daemon thread of
    its own, so that it delays neither the clone's next op nor the repack's
    caller; whether there were any.

    Those of a process that died first are removed with them, here and
    at a scopes leader's start (remove_reflogs_left_set_aside); the
    preload before the fork leaves them (sweep_scope_clone_leftovers).
    Never raises.
    """
    asides = _reflogs_set_aside(git_dir)
    if not asides:
        return False
    try:
        threading.Thread(
            target=_remove_reflogs,
            args=(asides,),
            name="opal-git-reflogs",
            daemon=True,
        ).start()
    except RuntimeError as e:
        logger.warning(
            "Could not start a thread to remove {paths}; the next repack of the "
            "clone removes them: {err!r}",
            paths=asides,
            err=e,
        )
    return True


def remove_reflogs_left_set_aside(base_dir: Path) -> int:
    """For a scopes leader's start: remove the reflogs that a repack set aside
    and a process that died left (see _set_reflogs_aside), in every scope clone
    under ``base_dir``, each clone's on a thread of its own; how many clones
    had some.

    A quiet clone, whose packs stay under the repack's limit, has no
    next repack to remove them. Not in the pre-fork preload: a removal
    thread there would hold directory fds at fork in every worker. Only
    real directories named like a source id are looked into. Never
    raises.
    """
    clones_dir = GitPolicyFetcher.base_dir(base_dir)
    try:
        with os.scandir(clones_dir) as entries:
            clones = [
                Path(e.path)
                for e in entries
                if SOURCE_ID_RE.match(e.name) and e.is_dir(follow_symlinks=False)
            ]
    except FileNotFoundError:
        return 0
    except OSError as e:
        logger.warning(
            "Could not look for reflogs set aside in {path}: {err!r}",
            path=clones_dir,
            err=e,
        )
        return 0
    return sum(_remove_reflogs_set_aside(clone / ".git") for clone in sorted(clones))


def _init_scope_clone(path: str | bytes, bare: bool) -> Repository:
    """``clone_repository``'s repository callback: the new clone's repository,
    with reflogs off before its fetch writes the first ref, and its
    CLONE_ID_MARKER.

    Raises what writing the clone's config raises (pygit2.GitError, also
    for a marker that cannot be written), which
    fails the clone as any clone failure does: the clone writes its remote
    into that same config next, so it could not go ahead anyway. The
    repository is removed first. libgit2 removes a failed clone's directory
    only when it made the repository itself, and one left with no remote
    would fail every later sync of its source (_get_valid_repo raises on a
    remote that does not match), where a missing one is cloned again.
    """
    repo = pygit2.init_repository(path, bare)
    try:
        repo.config[_REFLOGS_SETTING] = False
        clone = Path(os.fsdecode(path))
        try:
            write_clone_id_marker(clone / ".git", clone.name)
        except OSError as e:
            raise pygit2.GitError(f"cannot write the clone's {CLONE_ID_MARKER}: {e}")
    except pygit2.GitError:
        repo.free()
        try:
            shutil.rmtree(path)
        except OSError as e:
            logger.warning(
                "Could not remove the scope clone {path} whose config could not "
                "be written: {err!r}",
                path=os.fsdecode(path),
                err=e,
            )
        raise
    return repo


def _watched_argv(argv: list[str]) -> list[str]:
    """``argv`` under ``sh``, which starts the watchdog the git command-line
    fetch uses (git_cli.WATCHDOG_SCRIPT: the group ends itself when the process
    that started it dies, its stdin a pipe from that process), and exits with
    the command's status (over 128 when a signal killed it).

    Every git of a repack runs this way, its ref steps included. On
    Linux sh first raises its own oom_score_adj, which git and pack-
    objects inherit. Once its command is done, sh SIGKILLs the watchdog and
    reaps it before it exits: the watchdog, a fork of sh, holds sh's copies
    of the repack's and the clone's lock, which a dying watchdog would still
    hold for a moment after the repack had returned.
    """
    oom = (
        f"{{ echo {_REPACK_OOM_SCORE_ADJ} > {_OOM_SCORE_ADJ_PATH}; }} 2>/dev/null; "
        if os.path.exists(_OOM_SCORE_ADJ_PATH)
        else ""
    )
    script = (
        oom
        + git_cli.WATCHDOG_SCRIPT
        + '"$@"; s=$?; kill -KILL "$w" 2>/dev/null; wait "$w" 2>/dev/null; exit "$s"'
    )
    return [_SH, "-c", script, "sh", *argv]


def _repack_argv(git: str, repo_path: str | os.PathLike[str]) -> list[str]:
    """The command ``_run_repack`` runs: git repack under the watchdog
    (_watched_argv).

    ``pack.packSizeLimit=0``: an operator's global git config must not
    split the merged pack, which would read as an incomplete repack every
    time.
    """
    argv = [
        git,
        "-C",
        os.fspath(repo_path),
        "-c",
        "pack.threads=1",
        "-c",
        "pack.packSizeLimit=0",
        "repack",
        "-a",
        "-d",
        "-k",
        "-n",
        "-q",
    ]
    return _watched_argv(argv)


_OOM_SCORE_ADJ_PATH = "/proc/self/oom_score_adj"
_SH = "/bin/sh"


def _indexed_packs(names: frozenset[str]) -> frozenset[str]:
    """The ``pack-*.pack`` names in ``names`` that have their ``.idx``."""
    return frozenset(n for n in names if _is_pack(n) and _index_name(n) in names)


# --- scope clone repack: when the sync runs it --------------------------------
#
# A fetch that leaves a clone at SCOPES_GIT_REPACK_PACK_LIMIT only marks it due
# (GitPolicyFetcher._mark_repack_due); the sync pass repacks the due clones
# last, after every notification it sends (GitPolicyFetcher.run_due_repacks),
# and a refresh of one scope right after its sync (run_due_repack).
# Their per-process, in-memory state follows. Nothing here holds a handle, an
# fd or a loop-bound object, so reset_caches leaves it all alone; only the
# single-flight lock is reset in a forked child. (The repack lock's fds belong
# to _repack_clone; see _repack_lock_fds.)

# After a repack fails or times out, the sync leaves that clone alone for this
# long. A repack holds the clone's lock_source for up to the repack timeout, so
# retrying one that keeps failing on every fetch would stall that clone's scopes
# on every pass.
_REPACK_FAILURE_COOLDOWN_SECONDS = 3600.0
# run_in_git_executor's timeout on top of the repack's own hard one:
# _repack_clone returns at most grace + kill wait after its timeout, plus a
# directory sweep. Past this its thread is stuck where no signal reaches, and
# the sync stops waiting for it. The walks of the clone's refs and reflogs for
# the log line run outside it (_repack_due_clone).
_REPACK_EXECUTOR_SLACK_SECONDS = (
    _REPACK_TERM_GRACE_SECONDS + _REPACK_KILL_WAIT_SECONDS + 10.0
)

# Single-flight: at most one repack per process, because each one needs room
# for another full copy of its clone's objects until it deletes the old packs.
# The repack lock (_repack_lock_dir) is what extends that to the pod, across
# processes and past the thread's own life; this lock is the cheap in-process
# half, which the event loop can peek at so that a skip costs no git-executor
# slot or thread.
# A threading.Lock, not an asyncio primitive or a flag the event loop owns,
# because what it guards is the git process, and that lives as long as the
# git-executor THREAD, not the awaiter: _repack_clone_exclusive takes and
# releases it on that thread, so a repack whose awaiter gave up (the executor
# timeout, a cancelled pass) holds it until git has actually exited, and one
# that never reached a thread (refused at the zombie cap, cancelled while
# queued for a slot) never took it. Only ever acquired without blocking: a
# pass that finds it held skips that repack rather than wait while holding
# the clone's lock_source. A forked child has no thread to release a lock it
# inherited held, so _reset_git_executor_after_fork replaces it.
_repack_lock = threading.Lock()

# source_id -> time.monotonic() of its last failed or timed-out repack, as in
# SourceBackoff. Mutated only on the event loop, so no lock (same reasoning as
# GitPolicyFetcher.source_backoff). The preload never repacks, so a forked
# worker inherits it empty. The clone's _REPACK_FAILED_MARKER carries the same
# fact across processes: a new leader, or a restarted worker, starts with this
# dict empty, and without the marker would retry a repack that keeps failing
# (a timeout, an OOM kill) at its first pass instead of an hour later.
_repack_failed_at: Dict[str, float] = {}

# Latched the first time git turns out not to be installed: one ERROR, then
# every later repack in this process is skipped. Also inherited across fork:
# the child runs from the same image. Per process on purpose: a missing git
# fails at once, so a new process finding out again costs nothing.
_repack_git_missing = False

# Sync passes running in this process right now (phases 1 and 2; a pass leaves
# the count before it repacks). The leader runs one at a time (the watcher's
# pass queue). A repack does not start while one runs: the pass's syncs of a
# clone being repacked would wait for the repack under that clone's
# lock_source, and phase 2 starts only once phase 1 has synced every clone, so
# a repack during phase 1 would hold up the whole pass, every other clone's
# scopes included, until it ended. The mark stays, and the pass repacks it at
# its end. Mutated only on the event loop; a forked child starts from 0.
_sync_passes_in_flight = 0


@dataclass
class _SyncPass:
    """The sync pass a task runs in: see GitPolicyFetcher.sync_pass."""

    started: datetime.datetime
    # (source id, branch) of every "Did not find target branch" this pass
    # logged, so that the scopes sharing a missing branch log it once.
    missing_branches_logged: set[tuple[str, str]] = field(default_factory=set)
    # Sources a sync of this pass already fetched, or tried to, whatever came
    # of it: the pass's other syncs of them do not fetch them again. A
    # clone's scopes whose branch it lacks would each fetch it once more
    # (with the backoff off, a refresh-all pass's, every one to its timeout).
    fetched_sources: set[str] = field(default_factory=set)
    # Sources a sync of this pass already cloned, or tried to (the delete
    # before the clone included): the pass's other syncs of them neither
    # fetch nor clone them again. With no clone on disk each of the source's
    # scopes would clone it. Kept apart from the fetches: a scope whose branch
    # head cannot be read finds the clone invalid after a phase-1 fetch whose
    # own scope read its branch fine, and must still delete and clone it.
    cloned_sources: set[str] = field(default_factory=set)
    # Source id -> every branch the scopes the pass listed track on that clone,
    # those it does not poll included: what a git command-line fetch of the
    # pass asks for (GitPolicyFetcher._requested_branches).
    tracked_branches: Dict[str, FrozenSet[str]] = field(default_factory=dict)
    # Source URL (redacted) -> how many of the pass's syncs skipped that clone
    # because a git op of this process was still running on it: logged in one
    # WARNING as the pass ends (_log_in_flight_skips).
    in_flight_skips: Dict[str, int] = field(default_factory=dict)
    # Set when sync_pass() exits. A task the pass started can outlive it with
    # the pass still in its context; an ended pass counts as none.
    ended: bool = False


# Per task, not per process: asyncio copies the context into every task it
# starts, so the syncs a pass runs see that pass, while a sync a bundle request
# or a refresh asked for, running beside the pass in a task of its own, sees
# none.
_current_sync_pass: ContextVar[Optional[_SyncPass]] = ContextVar(
    "_current_sync_pass", default=None
)


def _running_sync_pass() -> Optional[_SyncPass]:
    """The pass the calling task runs in, or None outside one or once that pass
    has ended."""
    sync_pass = _current_sync_pass.get()
    if sync_pass is None or sync_pass.ended:
        return None
    return sync_pass


def _log_in_flight_skips(sync_pass: _SyncPass) -> None:
    """The pass's one WARNING for its syncs that skipped a clone because a git
    op of this process was still running on it (each logged at DEBUG and
    counted as it was skipped), naming each clone once."""
    if not sync_pass.in_flight_skips:
        return
    logger.warning(
        "Skipping sync for {urls} in this sync pass ({scopes} scopes): a previous "
        "git operation is still running after its timeout.",
        urls=", ".join(sorted(sync_pass.in_flight_skips)),
        scopes=sum(sync_pass.in_flight_skips.values()),
    )


class _FetchOutcome(Enum):
    """How a git command-line fetch ended, for _record_fetch."""

    SUCCEEDED = "succeeded"
    # It reached the remote and failed there: a timeout, a git error, a
    # refused host key.
    FAILED = "failed"
    # It never reached the remote: the clone busy, a local failure, the
    # zombie cap, a cancel.
    NOT_REACHED = "not_reached"


class _SyncAgain(Enum):
    """Why a sync (GitPolicyFetcher._sync_once) did not fetch and asks to run
    once more, besides a git op still running on its clone."""

    # The fetch that stood in for this sync's own (it asked for the branch and
    # started after this sync was asked for) reached the remote and failed.
    AFTER_FAILED_STAND_IN = "after_failed_stand_in"


# The longest a sync whose stand-in fetch failed waits for the source's backoff
# before it fetches once more: past it, the backoff governs (the next pass, or
# the scope's next refresh).
_FAILED_STAND_IN_MAX_WAIT_SECONDS = 300.0

# libgit2 refuses a ref name of this many bytes or more (ValueError), where git
# check-ref-format takes it.
_REF_NAME_MAX_BYTES = 1024


def _can_be_a_branch(name: str, remote: str) -> bool:
    """Whether a fetch can ask for the branch ``name``: one that cannot be a
    ref (``x~1``, an empty name) no fetch brings, nor one whose remote-tracking
    ref libgit2 cannot look up (_REF_NAME_MAX_BYTES)."""
    tracking = f"refs/remotes/{remote}/{name}"
    return (
        reference_is_valid_name(f"refs/heads/{name}")
        and len(tracking.encode("utf-8")) < _REF_NAME_MAX_BYTES
    )


# The fetch marks of a clone, written by the git command-line fetch, in this
# directory of its .git: for each branch a fetch asked for, a file when it
# succeeded (named by _fetch_mark_name) and one when it reached the remote and
# failed (_fetch_failed_mark_name); ALL for a clone or a fetch of every branch
# that succeeded; FAILED for a fetch of every branch that failed, or a sync
# that gave up on fetching the clone. A mark's mtime is the start of the last
# such fetch, so that any process can tell whether a fetch that started after
# a given moment brought a branch.
_FETCH_MARKS_DIR = "opal-fetched"
_FETCH_MARK_ALL = "ALL"
_FETCH_MARK_FAILED = "FAILED"
# A temp file of the mark writer this old (by its ctime: the writer dates the
# file) was left by a process that died before it renamed the file into place.
_FETCH_MARK_TEMP_SECONDS = 60.0
# The clones whose marks this process could not write: a WARNING once each.
_fetch_marks_warned: Set[str] = set()
# (source id, branch) of each branch _narrow_fetch_args left out of a fetch: a
# WARNING once each.
_unfetchable_branches_warned: Set[Tuple[str, str]] = set()


def _fetch_mark_name(branch: str) -> str:
    return hashlib.sha256(branch.encode("utf-8")).hexdigest()[:32]


def _fetch_failed_mark_name(branch: str) -> str:
    return f"{_fetch_mark_name(branch)}.failed"


def _write_fetch_marks(marks: Path, names: Iterable[str], started: float) -> None:
    """Date each mark ``started``.

    A new mark is dated before it is renamed into place, so that no
    reader sees it with the time it was made. With ALL, which answers
    for every branch from ``started`` on, the marks dated before it go,
    and so do the temp files of a writer that died (_tidy_fetch_marks).
    """
    marks.mkdir(exist_ok=True)
    names = list(names)
    for name in names:
        path = marks / name
        try:
            os.utime(path, (started, started))
            continue
        except FileNotFoundError:
            pass
        new = marks / f".{name}.{secrets.token_hex(4)}"
        os.close(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        try:
            os.utime(new, (started, started))
            os.replace(new, path)
        except BaseException:
            new.unlink(missing_ok=True)
            raise
    if _FETCH_MARK_ALL in names:
        _tidy_fetch_marks(marks, started)


def _tidy_fetch_marks(marks: Path, all_at: float) -> None:
    """Remove every mark dated before ``all_at``, when ALL is dated then: none
    of them can tell anything ALL does not (fetch_mark_after).

    And the temp files of a writer that died.
    """
    stale_temp = time.time() - _FETCH_MARK_TEMP_SECONDS
    with os.scandir(marks) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if entry.name.startswith("."):
                stale = info.st_ctime < stale_temp
            else:
                stale = entry.name != _FETCH_MARK_ALL and info.st_mtime < all_at
            if stale:
                Path(entry.path).unlink(missing_ok=True)


# The longest fresh_within a sync takes (the bundle route's wait ceiling).
_FRESH_WITHIN_MAX_SECONDS = 55.0


def _bounded_fresh_within(seconds: object) -> Optional[float]:
    """A published fresh_within as a number of seconds in (0, 55], or None (not
    the sync of a client with no policy)."""
    try:
        value = float(seconds)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(value, _FRESH_WITHIN_MAX_SECONDS)


def fetch_mark_after(repo_path: Path, branch: str, t: float) -> Optional[bool]:
    """Whether a git command-line fetch of the clone at ``repo_path`` that
    started after ``t`` (epoch seconds) brought ``branch``, as its fetch marks
    say: any process can read them.

    Returns:
        True when the branch's mark or ALL (a clone, or a fetch of every
        branch) is dated after ``t``; else False when the branch's failed
        mark is (a fetch that asked for it failed at the remote), or FAILED
        (a fetch of every branch failed, or a sync gave up on fetching the
        clone); else None. A mark that cannot be read counts as none.
    """
    marks = repo_path / ".git" / _FETCH_MARKS_DIR

    def dated_after(name: str) -> bool:
        try:
            return os.stat(marks / name).st_mtime > t
        except OSError:
            return False

    if dated_after(_fetch_mark_name(branch)) or dated_after(_FETCH_MARK_ALL):
        return True
    if dated_after(_fetch_failed_mark_name(branch)) or dated_after(_FETCH_MARK_FAILED):
        return False
    return None


# A branch's fetch mark name, as _fetch_mark_name and _fetch_failed_mark_name
# write it: the branch's hash in group 1.
_FETCH_MARK_NAME_RE = re.compile(r"\A([0-9a-f]{32})(?:\.failed)?\Z")
# A temp file of the mark writer (_write_fetch_marks), of any mark.
_FETCH_MARK_TEMP_RE = re.compile(
    r"\A\.(?:[0-9a-f]{32}(?:\.failed)?|ALL|FAILED)\.[0-9a-f]{8}\Z"
)


def _stale_fetch_mark(
    entry: os.DirEntry, tracked: AbstractSet[str], before: float
) -> bool:
    """Whether remove_stale_fetch_marks removes ``entry``."""
    if not entry.is_file(follow_symlinks=False):
        return False
    info = entry.stat(follow_symlinks=False)
    if _FETCH_MARK_TEMP_RE.match(entry.name):
        return info.st_ctime < before - _FETCH_MARK_TEMP_SECONDS
    named = _FETCH_MARK_NAME_RE.match(entry.name)
    return (
        named is not None and named.group(1) not in tracked and info.st_mtime < before
    )


def remove_stale_fetch_marks(
    repo_path: Path, branches: AbstractSet[str], before: float
) -> int:
    """Remove the branch fetch marks of the clone at ``repo_path``, of success
    and of failure, that name none of ``branches`` and are dated before
    ``before`` (epoch seconds), and the mark writer's temp files made a minute
    or more before it (a writer that died left them), for the orphan sweep; how
    many it removed.

    ALL, FAILED and any other name are kept, and so are marks dated from
    ``before`` on: a fetch that started then may be for a branch the sweep's
    read of the scopes missed. Nothing is removed through a symlink. For the
    holder of the clone's lock_source, which every fetch that writes marks
    holds. Blocking.

    Raises:
        OSError: the marks directory cannot be read.
    """
    marks = repo_path / ".git" / _FETCH_MARKS_DIR
    for directory in (marks.parent, marks):
        try:
            if not stat.S_ISDIR(os.lstat(directory).st_mode):
                return 0
        except FileNotFoundError, NotADirectoryError:
            return 0
    tracked = {_fetch_mark_name(branch) for branch in branches}
    with os.scandir(marks) as entries:
        stale = [
            entry.name for entry in entries if _stale_fetch_mark(entry, tracked, before)
        ]
    removed = 0
    for name in stale:
        try:
            os.unlink(marks / name)
        except FileNotFoundError:
            continue
        removed += 1
    return removed


# source_id -> time.monotonic() when _log_cooldown_once last logged it.
_repack_cooldown_logged_at: Dict[str, float] = {}

# Logged once per process, the first time SCOPES_GIT_REPACK_PACK_LIMIT is 1.
_repack_limit_clamp_logged = False


def _repack_pack_limit() -> int:
    """SCOPES_GIT_REPACK_PACK_LIMIT as the repack uses it: 0 when off, and
    never 1. A clone holds at least one pack after any fetch, so at 1 every
    fetch would mark it and every repack would rewrite it whole."""
    global _repack_limit_clamp_logged
    limit = opal_server_config.SCOPES_GIT_REPACK_PACK_LIMIT
    if limit <= 0:
        return 0
    if limit == 1:
        if not _repack_limit_clamp_logged:
            _repack_limit_clamp_logged = True
            logger.warning(
                "SCOPES_GIT_REPACK_PACK_LIMIT=1 would repack a scope clone after "
                "every fetch; using 2"
            )
        return 2
    return limit


def _repack_failed_marker(repo_path: str | os.PathLike[str]) -> Path:
    return Path(repo_path) / ".git" / _REPACK_FAILED_MARKER


def _record_repack_failure(repo_path: str | os.PathLike[str]) -> None:
    """Stamp the clone's failure marker with now; never raises."""
    marker = _repack_failed_marker(repo_path)
    try:
        marker.touch()
    except OSError as e:
        logger.debug("Could not write {path}: {err!r}", path=marker, err=e)


def _clear_repack_failure(repo_path: str | os.PathLike[str]) -> None:
    """Remove the clone's failure marker; never raises."""
    marker = _repack_failed_marker(repo_path)
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.debug("Could not remove {path}: {err!r}", path=marker, err=e)


def _repack_failed_recently(repo_path: str | os.PathLike[str]) -> bool:
    """Whether the clone's failure marker is recent enough to skip it.

    The marker is stamped when a repack starts, so it counts for the
    cooldown plus as long as that repack could have run: a container
    OOM-killed at the end of a long repack still restarts into a full
    cooldown. Blocking (a stat). A marker that cannot be read counts as
    none, and so does one dated more than a cooldown in the future (a
    wall clock stepped back, or a filesystem server's clock far ahead),
    which would otherwise block repacks for longer than intended.
    """
    try:
        mtime = _repack_failed_marker(repo_path).stat().st_mtime
    except OSError:
        return False
    age = time.time() - mtime
    window = (
        _REPACK_FAILURE_COOLDOWN_SECONDS
        + _repack_timeout_seconds()
        + _REPACK_STOP_SECONDS
    )
    return -_REPACK_FAILURE_COOLDOWN_SECONDS <= age < window


def _repack_lock_held(repo_path: str | os.PathLike[str]) -> bool:
    """Whether a repack holds the pod-wide repack lock right now (probed
    without blocking); False when it cannot be told.

    Blocking.
    """
    try:
        fd = _take_repack_lock(_repack_lock_dir(repo_path))
    except OSError:
        return False
    if fd is None:
        return True
    _drop_repack_lock(fd)
    return False


class _DueRepack(NamedTuple):
    """A clone a fetch left at the pack limit: what its repack logs and
    tags, and no handle, fd or credential."""

    source_id: str
    repo_path: str
    scope_id: str  # of the sync whose fetch marked it: the span's resource
    url: str  # redacted


# source_id -> its clone, marked due by a fetch and repacked at the end of the
# next sync pass, or by the refresh that marked it. Mutated only on the event
# loop, so no lock. Inherited across fork on purpose: the preload in the
# gunicorn master marks but never repacks, and the forked leader's first pass
# runs what it marked.
_repacks_due: Dict[str, _DueRepack] = {}


def _repack_cooling_down(source_id: str) -> bool:
    failed_at = _repack_failed_at.get(source_id)
    return (
        failed_at is not None
        and time.monotonic() - failed_at < _REPACK_FAILURE_COOLDOWN_SECONDS
    )


class _RepackSizes(NamedTuple):
    bytes_before: int
    packs_after: int
    bytes_after: int


def _tree_disk_bytes(path: Path) -> int:
    """Bytes the files and directories under ``path`` take on disk (allocated
    blocks, which for a ref file of 41 bytes is a whole block).

    For the log line only, so it never raises: what cannot be read
    counts as 0.
    """
    total = 0
    directories = [path]
    while directories:
        try:
            with os.scandir(directories.pop()) as entries:
                for entry in entries:
                    try:
                        total += entry.stat(follow_symlinks=False).st_blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            directories.append(Path(entry.path))
                    except OSError:
                        pass  # vanished between the listing and the stat
        except OSError:
            continue
    return total


def _ref_disk_bytes(repo_path: str | os.PathLike[str]) -> Tuple[int, int]:
    """What a scope clone's refs (refs/ and packed-refs) and its reflogs
    (logs/) take on disk (allocated blocks), for the log line: what the ref
    steps are for."""
    git_dir = Path(repo_path) / ".git"
    refs = _tree_disk_bytes(git_dir / "refs")
    try:
        refs += os.lstat(git_dir / "packed-refs").st_blocks * 512
    except OSError:
        pass
    return refs, _tree_disk_bytes(git_dir / "logs")


def _pack_dir_bytes(repo_path: str | os.PathLike[str]) -> int:
    """Total size of the files in a scope clone's pack dir.

    For the log line only, so it never raises: what cannot be read
    counts as 0.
    """
    total = 0
    try:
        with os.scandir(_clone_pack_dir(repo_path)) as entries:
            for entry in entries:
                try:
                    total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    pass  # vanished between the listing and the stat
    except OSError:
        pass
    return total


def _repack_clone_exclusive(
    repo_path: str | os.PathLike[str], timeout: float, refs_only: bool = False
) -> Optional[_RepackSizes]:
    """``_repack_clone``, or ``_pack_clone_refs`` when ``refs_only``, under the
    process-wide single-flight lock.

    Blocking; runs on the git-executor thread. Returns None, having done
    nothing, when another repack is running: in this process (the
    single-flight lock) or anywhere else in the pod (the repack lock,
    which ``_repack_clone`` takes). Otherwise the pack dir's size before
    and its pack count and size after. Raises what ``_repack_clone``
    raises.
    """
    lock = _repack_lock  # release the lock taken, whatever the global is by then
    if not lock.acquire(blocking=False):
        return None
    try:
        bytes_before = _pack_dir_bytes(repo_path)
        run = _pack_clone_refs if refs_only else _repack_clone
        if not run(repo_path, timeout):
            return None
        return _RepackSizes(
            bytes_before=bytes_before,
            packs_after=_count_pack_files(repo_path),
            bytes_after=_pack_dir_bytes(repo_path),
        )
    finally:
        lock.release()


def _emit_repack_attempt(
    outcome: str, seconds: Optional[float] = None, *, refs_only: bool = False
) -> None:
    # The counter is per attempt, never per skip: a skip happens on every
    # fetch of a clone below the limit. Tagged by outcome only, never by
    # scope or source, to keep the cardinality fixed. The duration is a
    # distribution, not a gauge: a gauge keeps only the last value of each
    # flush interval, and every repack's duration matters. A run of the ref
    # steps alone has metrics of its own, git_pack_refs, so that git_repack's
    # counts and durations stay those of repacks.
    metric = "opal_server.scopes." + ("git_pack_refs" if refs_only else "git_repack")
    metrics.increment(metric, tags={"outcome": outcome})
    if seconds is not None:
        metrics.distribution(f"{metric}_seconds", seconds, tags={"outcome": outcome})


def _emit_repack_skipped() -> None:
    # A clone at or over the limit whose repack did not start because another
    # repack is running, in this process or anywhere in the pod. Counted,
    # unlike the skips below the limit, so that a repack lock nobody
    # releases (a holder stuck in uninterruptible I/O) shows up: skips
    # climbing while git_repack stays flat. Tagged like the backoff skip,
    # by reason only.
    metrics.increment(
        "opal_server.scopes.git_op_skipped", tags={"reason": "repack_running"}
    )


def _lock_is_busy(lock: asyncio.Lock) -> bool:
    """Whether acquiring ``lock`` now would wait: it is held, or a task is
    queued for it.

    locked() alone is not enough: between a release and the queued task
    it wakes taking the lock, locked() is False, and an acquire then
    queues behind that task's whole hold. asyncio.Lock has no public way
    to ask, nor a non-blocking acquire. Its queue is ``_waiters`` on every
    CPython this package supports (3.14); without one this falls
    back to locked() alone. A cancelled waiter does not count, as it does
    not for the lock's own acquire.
    """
    waiters = getattr(lock, "_waiters", None) or ()
    return lock.locked() or any(not w.cancelled() for w in waiters)


class PolicyFetcherCallbacks:
    async def on_update(self, old_head: Optional[str], head: str):
        pass


class PolicyFetcher:
    def __init__(self, callbacks):
        self.callbacks = callbacks

    def fetch(self, hinted_hash: Optional[str] = None):
        raise NotImplementedError()


def remote_branch_commit(repo: Repository, remote: str, branch: str) -> pygit2.Commit:
    """The commit ``branch`` of ``remote`` is at in the clone: what
    refs/remotes/<remote>/<branch> names, exactly.

    Not ``<remote>/<branch>`` as git reads a name, which takes a tag of
    that name (refs/tags/<remote>/<branch>) first, and a branch written as
    a revision expression (``x~1``) as the commit it names.

    Raises:
        KeyError: there is no such ref, or the branch cannot name one.
        pygit2.GitError: the ref's object cannot be read.
    """
    try:
        ref = repo.lookup_reference(f"refs/remotes/{remote}/{branch}")
    except pygit2.InvalidSpecError:
        raise KeyError(f"{branch!r} names no ref") from None
    return ref.peel(pygit2.Commit)


class RepoInterface:
    """Manages a git repo with pygit2."""

    @staticmethod
    def create_local_branch_ref(
        repo: Repository,
        branch_name: str,
        remote_name: str,
        base_branch: str,
    ) -> pygit2.Reference:
        if branch_name not in repo.branches.local:
            try:
                commit = remote_branch_commit(repo, remote_name, base_branch)
            except KeyError:
                raise RuntimeError("Base branch was not found on remote") from None
            logger.debug(
                f"Created local branch '{branch_name}', pointing to: {commit.id}"
            )
            return repo.create_reference(f"refs/heads/{branch_name}", commit.id)
        else:
            logger.debug(
                f"No need to create local branch '{branch_name}': already exists!"
            )
            return repo.references[f"refs/heads/{branch_name}"]

    @staticmethod
    def has_remote_branch(repo: Repository, branch: str, remote: str) -> bool:
        try:
            repo.lookup_reference(f"refs/remotes/{remote}/{branch}")
            return True
        except KeyError, pygit2.InvalidSpecError, ValueError:
            # Nor one that cannot be a ref (an empty name, ``x~1``, a name
            # too long for libgit2: ValueError): no fetch brings it, so its
            # scope reports a missing branch.
            return False

    @staticmethod
    def get_local_branch(repo: Repository, branch: str) -> Optional[pygit2.Reference]:
        try:
            return repo.lookup_reference(f"refs/heads/{branch}")
        except KeyError:
            return None

    @staticmethod
    def get_commit_hash(repo: Repository, branch: str, remote: str) -> Optional[str]:
        try:
            return str(remote_branch_commit(repo, remote, branch).id)
        except pygit2.GitError, KeyError, ValueError:
            # ValueError: a name too long for libgit2 (one that cannot be a
            # ref is a KeyError, from remote_branch_commit).
            return None

    @staticmethod
    def verify_found_repo_matches_remote(
        repo: Repository,
        expected_remote_url: str,
    ) -> Repository:
        """Verifies that the repo we found in the directory matches the repo we
        are wishing to clone: a remote's URL is the source's, or the source's
        without its credentials (stored_remote_url)."""
        expected = {expected_remote_url, stored_remote_url(expected_remote_url)}
        for remote in repo.remotes:
            if remote.url in expected:
                logger.debug(
                    f"found target repo url is referred by remote: {remote.name}, url={redact_url(remote.url)}"
                )
                return
        error: str = f"Repo mismatch! No remote matches target url: {redact_url(expected_remote_url)}, found urls: {[redact_url(remote.url) for remote in repo.remotes]}"
        logger.error(error)
        raise ValueError(error)


def diff_base_commit(
    repo: Repo, base_hash: Optional[str], head: GitCommit
) -> Optional[GitCommit]:
    """The commit a client's ``base_hash`` names, when a policy bundle may be
    diffed from it to ``head``; else None, for the full bundle.

    A clone holds every branch of its repository (a scope's clone is shared
    by every scope of the repository), so a diff is made only from the full
    hash of a commit in the history of ``head``, the head of the bundle's
    branch: a diff from any other commit would name that commit and the files
    of its tree. A short hash, a branch or tag name, a revision
    expression, a tag object or a commit of another branch is never looked
    up. opal-client sends the ``hash`` of the last bundle it loaded, the full
    hash of that head then; after a force-push took that commit off the
    branch, it gets the full bundle once.
    """
    if not base_hash or not _COMMIT_HASH_RE.match(base_hash):
        return None
    try:
        base_commit = repo.commit(base_hash)
        in_history = base_commit.hexsha == base_hash and repo.is_ancestor(
            base_commit, head
        )
    except ValueError, GitCommandError:
        return None
    return base_commit if in_history else None


# PBKDF2 rounds for a userpass source's password in its clone id: the id is
# in directory names, purge messages and logs, and a guessable password hashed
# once could be found from it by trying candidates. Salted with the URL, so
# that no table of hashes serves two URLs. A token or a private key, which
# nobody picks by hand, is hashed once.
_PASSWORD_HASH_ROUNDS = 100_000


# (password, URL) -> _stretched_password's hash, per process.
_stretched_passwords: Dict[Tuple[str, str], str] = {}
# How many threads compute clone ids at once (compute_clone_ids): they are the
# default executor's, which serves the policy route's bundles too.
_CLONE_ID_THREADS = 4


def _stretched_password(password: str, url: str) -> str:
    """Once per password and URL in a process (7 to 50 ms each), whatever the
    number of scopes, syncs and requests that read the id; compute_clone_ids
    computes it off the event loop."""
    key = (password, url)
    stretched = _stretched_passwords.get(key)
    if stretched is None:
        stretched = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            f"opal-scope-clone:{url}".encode("utf-8"),
            _PASSWORD_HASH_ROUNDS,
        ).hex()
        _stretched_passwords[key] = stretched
    return stretched


async def compute_clone_ids(sources: Iterable[object]) -> None:
    """Compute, on threads, the slow part of the clone ids of the scope
    ``sources`` this process has not computed yet (a userpass password's
    PBKDF2, an SSH key's parse), so that GitPolicyFetcher.source_id, which runs
    on the event loop, finds it cached. Nothing with
    SCOPES_GIT_CLONE_PER_CREDENTIALS off. Never raises: what fails here is
    computed by source_id when it is read.

    pbkdf2_hmac lets go of the GIL, so a few run at once.
    """
    if not opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS:
        return
    work: Dict[object, Callable[[], str]] = {}
    for source in sources:
        if not isinstance(source, GitPolicyScopeSource):
            continue
        auth = source.auth
        if isinstance(auth, UserPassAuthData):
            key = (auth.password, source.url)
            if key not in _stretched_passwords:
                work[key] = partial(_stretched_password, *key)
        elif isinstance(auth, SSHAuthData):
            if auth.private_key not in _ssh_key_fingerprints:
                work[auth.private_key] = partial(_ssh_key_fingerprint, auth.private_key)
    if not work:
        return
    limit = asyncio.Semaphore(_CLONE_ID_THREADS)

    async def _one(compute: Callable[[], str]) -> None:
        async with limit:
            await run_sync(compute)

    try:
        await asyncio.gather(*(_one(compute) for compute in work.values()))
    except Exception as e:
        logger.warning(
            "Could not compute {count} clone ids off the event loop; they are "
            "computed when read: {err!r}",
            count=len(work),
            err=e,
        )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _private_numbers(text: str) -> Optional[list]:
    """The numbers that make the private key ``text`` parses to (OpenSSH or PEM
    form, not encrypted), the same however the key is written: an RSA key's
    exponent and primes, in order, an EC key's curve and private value, an
    EdDSA key's seed, a DSA key's parameters and private value; None for text
    that is no such key.

    An RSA key is not checked for consistency (that takes tens of
    milliseconds): a key whose modulus is another key's, with primes of
    its own, gives its own primes.
    """
    data = (text + "\n").encode("utf-8")
    try:
        if b"-----BEGIN OPENSSH PRIVATE KEY-----" in data:
            key = serialization.load_ssh_private_key(
                data, password=None, unsafe_skip_rsa_key_validation=True
            )
        else:
            key = serialization.load_pem_private_key(
                data, password=None, unsafe_skip_rsa_key_validation=True
            )
    except ValueError, TypeError, UnsupportedAlgorithm:
        return None
    if isinstance(key, rsa.RSAPrivateKey):
        rsa_numbers = key.private_numbers()
        primes = sorted((rsa_numbers.p, rsa_numbers.q))
        return ["rsa", rsa_numbers.public_numbers.e, *primes]
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return ["ec", key.curve.name, key.private_numbers().private_value]
    if isinstance(key, (ed25519.Ed25519PrivateKey, ed448.Ed448PrivateKey)):
        seed = key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        return [type(key).__name__, seed.hex()]
    if isinstance(key, dsa.DSAPrivateKey):
        dsa_numbers = key.private_numbers()
        group = dsa_numbers.public_numbers.parameter_numbers
        return ["dsa", group.p, group.q, group.g, dsa_numbers.x]
    return None


# private key text -> _ssh_key_fingerprint's hash of it, per process.
_ssh_key_fingerprints: Dict[str, str] = {}


def _ssh_key_fingerprint(private_key: str) -> str:
    """A hash of the SSH private key ``private_key`` holds, the same for every
    spelling of one key: with or without a final newline, with CRLF line ends
    or spaces at their ends, in OpenSSH or PEM form (_private_numbers). Text
    that is no key is hashed with its lines stripped, tagged apart, so that it
    never gets a key's hash.

    Of the private numbers, not the public key: a key may hold another
    key's public half beside private numbers of its own, and must not
    share that key's clone. Cached per process: a parse takes up to a
    millisecond.
    """
    fingerprint = _ssh_key_fingerprints.get(private_key)
    if fingerprint is not None:
        return fingerprint
    text = "\n".join(line.strip() for line in private_key.strip().splitlines())
    numbers = _private_numbers(text)
    if numbers is None:
        fingerprint = f"text:{_sha256(text)}"
    else:
        fingerprint = f"key:{_sha256(json.dumps(numbers))}"
    _ssh_key_fingerprints[private_key] = fingerprint
    return fingerprint


def _credentials_fingerprint(url: str, auth: object) -> Optional[str]:
    """What sets apart the clones of ``url`` fetched with ``auth``: its type,
    its user and a hash of its secret; None for no credentials, and with
    SCOPES_GIT_CLONE_PER_CREDENTIALS off.

    An SSH key is hashed as the key it parses to (_ssh_key_fingerprint),
    so one key written two ways is one clone; its public key is left
    out: the private key decides what the server may read.
    """
    if not opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS:
        return None
    if isinstance(auth, GitHubTokenAuthData):
        parts = ["github_token", _sha256(auth.token)]
    elif isinstance(auth, UserPassAuthData):
        parts = ["userpass", auth.username, _stretched_password(auth.password, url)]
    elif isinstance(auth, SSHAuthData):
        parts = ["ssh", auth.username, _ssh_key_fingerprint(auth.private_key)]
    else:
        return None
    return json.dumps(parts)


class GitPolicyFetcher(PolicyFetcher):
    repo_locks = {}
    repos = {}
    repos_last_fetched = {}
    # source_id -> how long the periodic pass keeps skipping this source after
    # consecutive clone/fetch failures. Per process and in memory only.
    #
    # Mutated ONLY on the event loop: the awaited outcome of a git op is what
    # counts, so a daemon thread that finally returns long after its awaiter
    # timed out never touches this (that late result is unobserved by
    # construction — see run_in_git_executor). No lock is therefore needed, and
    # the read in fetch_and_notify_on_changes deliberately happens before
    # lock_source so a skipped source costs nothing.
    source_backoff: Dict[str, SourceBackoff] = {}
    # With the git command line: source id -> branch -> how many syncs that
    # wait for the clone want it (each adds its own before lock_source, and
    # takes it out when it ends with it still there); the clone's next fetch
    # takes them all, replacing the dict, so a sync tells its own entry by the
    # dict it added it to.
    pending_branches: Dict[str, Dict[str, int]] = {}
    # With the git command line: source id -> branch -> (start, succeeded) of
    # the last fetch that asked for that branch (see _fetched_after).
    branch_attempts: Dict[str, Dict[str, Tuple[datetime.datetime, bool]]] = {}
    # source id -> the clones and fetches of it that failed in a row, for the
    # leader's opal_server.scopes.repo_fetch_failures; counted whatever the
    # backoff, and dropped by its next success.
    fetch_failures: Dict[str, int] = {}

    def __init__(
        self,
        base_dir: Path,
        scope_id: str,
        source: GitPolicyScopeSource,
        callbacks=PolicyFetcherCallbacks(),
        remote_name: str = "origin",
        liveness_probe: Optional[Callable[[], Awaitable[bool]]] = None,
    ):
        super().__init__(callbacks)
        self._base_dir = GitPolicyFetcher.base_dir(base_dir)
        self._source = source
        self._source_id = GitPolicyFetcher.source_id(self._source)
        self._auth_callbacks = GitCallback(self._source, self._base_dir)
        self._repo_path = self._base_dir / self._source_id
        self._remote = remote_name
        self._scope_id = scope_id
        self._liveness_probe = liveness_probe
        # The start of the failed fetch that stood in for this sync's own, as
        # _should_fetch last found it (_stood_in).
        self._failed_stand_in_at: Optional[datetime.datetime] = None
        logger.debug(
            f"Initializing git fetcher: scope_id={scope_id}, url={redact_url(source.url)}, branch={self._source.branch}, source_id={self._source_id}"
        )

    @staticmethod
    @asynccontextmanager
    async def lock_source(source_id: str):
        """Serialize all mutation of a source's clone dir and cached handles.

        Locks are minted on demand into ``repo_locks`` (asyncio.Lock: process-
        local but fair, unlike the previous file-based lock). A scope delete
        pops the dict entry while holding the lock, so after acquiring we must
        re-check that ``repo_locks`` still maps ``source_id`` to the lock we
        acquired — a waiter woken after a delete would otherwise proceed under
        the stale lock, unserialized against holders of the freshly-minted one.
        run_due_repack takes the same lock the same way, but gives up instead
        of retrying when it finds it unmapped.
        """
        while True:
            lock = GitPolicyFetcher.repo_locks.setdefault(source_id, asyncio.Lock())
            async with lock:
                if GitPolicyFetcher.repo_locks.get(source_id) is lock:
                    yield
                    return

    def _backoff_entry(self) -> Optional[SourceBackoff]:
        """This source's live backoff entry, or None if it may be attempted.

        Returns None while the feature is disabled even when an entry exists:
        an operator who sets SCOPES_GIT_BACKOFF_BASE_SECONDS=0 during an
        incident must get the old behaviour back on the next pass, not have to
        wait out the delays already recorded.
        """
        if _backoff_base_seconds() <= 0:
            return None
        entry = GitPolicyFetcher.source_backoff.get(self._source_id)
        if entry is None or time.monotonic() >= entry.next_attempt_at:
            return None
        return entry

    def _record_source_failure(self, err: BaseException) -> None:
        """Count one failed clone/fetch against this source and re-arm the
        delay.

        Called only for failures that say something about the REMOTE (a
        GitError or a timeout). Backpressure from the global zombie cap is
        deliberately not recorded: at that ceiling every scope is refused,
        healthy ones included, so recording it would put the whole fleet into
        backoff because of one bad repo.
        """
        GitPolicyFetcher.fetch_failures[self._source_id] = (
            GitPolicyFetcher.fetch_failures.get(self._source_id, 0) + 1
        )
        if _backoff_base_seconds() <= 0:
            return  # kill switch: record nothing, so nothing is ever skipped
        previous = GitPolicyFetcher.source_backoff.get(self._source_id)
        n = (previous.consecutive_failures if previous is not None else 0) + 1
        delay = _backoff_delay(n)
        GitPolicyFetcher.source_backoff[self._source_id] = SourceBackoff(
            consecutive_failures=n,
            next_attempt_at=time.monotonic() + delay,
            last_error=repr(err),
        )
        # WARNING only when something changes for the operator: the source
        # ENTERS backoff, its delay first exceeds a day (from here on it is
        # effectively abandoned until a restart or an explicit refresh), or —
        # if a cap is configured — its delay first reaches the cap. Every other
        # recorded failure is DEBUG: the timer's own attempts already get rarer
        # as the delay grows, but an explicit refresh that keeps failing
        # (policy-sync re-issues them constantly for a broken repo) bypasses
        # the backoff and would otherwise WARN on every call, on top of the
        # ERROR the failing op already logged.
        previous_delay = (
            _backoff_delay(previous.consecutive_failures)
            if previous is not None
            else None
        )
        entering = previous is None
        crossed_abandoned = delay >= _BACKOFF_ABANDONED_SECONDS and (
            previous_delay is None or previous_delay < _BACKOFF_ABANDONED_SECONDS
        )
        cap = _backoff_max_seconds()
        reached_cap = (
            cap > 0
            and delay >= max(cap, _backoff_base_seconds())
            and (
                previous_delay is None
                or previous_delay < max(cap, _backoff_base_seconds())
            )
        )
        log = (
            logger.warning
            if (entering or crossed_abandoned or reached_cap)
            else logger.debug
        )
        log(
            "Backing off {url} for {delay:.0f}s after {n} consecutive failures: {err}",
            url=redact_url(self._source.url),
            delay=delay,
            n=n,
            err=repr(err),
        )
        _emit_sources_in_backoff()

    def _skip_busy(self, err: GitCliBusyError) -> None:
        """Another process's git op holds this clone (git_cli): skip the git
        op, as for an op of this process still in flight.

        Not a failure.
        """
        metrics.increment(
            "opal_server.scopes.git_op_skipped", tags={"reason": "clone_busy"}
        )
        logger.warning(
            "Not syncing {url} with the remote for scope {scope}: {err}",
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=err.stderr_tail,
        )

    def _count_local_failure(self, op: str, err: GitCliLocalError) -> None:
        """A git command-line op failed on this machine (git missing, a clone
        directory that cannot be set up, an unreadable known_hosts): counted
        and logged, but no backoff, which is for a remote that fails.

        A source
        whose URL or credentials git cannot be given (GitCliRefusedSourceError)
        is backed off: only a change of the source fixes it, and a PUT, which
        is one, syncs regardless.
        """
        metrics.increment(
            "opal_server.scopes.git_op_failures", tags={"op": op, "reason": "local"}
        )
        logger.error(
            "Could not {op} {url} for scope {scope} (a problem on this server, "
            "not the remote's): {err}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=repr(err),
        )
        if isinstance(err, GitCliRefusedSourceError):
            self._record_source_failure(err)

    def _tried_earlier_in_pass(self, op: str) -> bool:
        """Whether a sync of the sync pass this sync runs in already did ``op``
        ("fetch" or "clone") on this source, or tried to: the pass tries each
        clone once.

        A clone counts as a fetch too, since it brings every branch; a
        fetch is no clone, since it leaves an invalid clone as it was.
        """
        sync_pass = _running_sync_pass()
        if sync_pass is None:
            return False
        if self._source_id not in sync_pass.cloned_sources and (
            op != "fetch" or self._source_id not in sync_pass.fetched_sources
        ):
            return False
        logger.debug(
            "Not trying to {op} {url} for scope {scope}: a sync earlier in this "
            "sync pass already did",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
        )
        return True

    def _tried_in_this_pass(self, op: str) -> None:
        """Record that this sync of the running sync pass is about to do ``op``
        ("fetch" or "clone") on this source.

        Recorded before the op runs, so the pass tries each clone once
        whatever the outcome: a fetch that fails at once on this server
        (the clone busy, GitCliBusyError; another local error,
        GitCliLocalError) is not tried again by a later sync of the same
        pass. The next pass tries it again.
        """
        sync_pass = _running_sync_pass()
        if sync_pass is None:
            return
        if op == "fetch":
            sync_pass.fetched_sources.add(self._source_id)
        else:
            sync_pass.cloned_sources.add(self._source_id)

    def _clear_source_backoff(self) -> None:
        """A git op against this source succeeded — drop its failure
        history."""
        GitPolicyFetcher.fetch_failures.pop(self._source_id, None)
        previous = GitPolicyFetcher.source_backoff.pop(self._source_id, None)
        if previous is None:
            return
        logger.info(
            "Source {url} recovered after {n} failures",
            url=redact_url(self._source.url),
            n=previous.consecutive_failures,
        )
        _emit_sources_in_backoff()

    @staticmethod
    def forget_source_backoff(source_id: str) -> None:
        """Drop a source's backoff entry when the source itself goes away.

        Called from the purge paths (delete/repoint), never from ``forget_repo``
        — that one is keyed by clone PATH and is also reached mid-sync from the
        invalid-repo recovery branch, where the source is very much still ours
        and its failure history must survive.
        """
        GitPolicyFetcher.fetch_failures.pop(source_id, None)
        if GitPolicyFetcher.source_backoff.pop(source_id, None) is not None:
            _emit_sources_in_backoff()

    def _fetched_after(self, branch: str, t: datetime.datetime) -> Optional[bool]:
        """Whether a fetch that started after ``t`` brought ``branch``.

        Returns:
            True when a clone or a fetch of every branch (repos_last_fetched),
            or a fetch that asked for ``branch``, started after ``t`` and
            succeeded; False when the last fetch that asked for it started
            after ``t`` and failed; None when no such fetch started after
            ``t``.
        """
        attempt = self._attempt_after(branch, t)
        return None if attempt is None else attempt[1]

    def _attempt_after(
        self, branch: str, t: datetime.datetime
    ) -> Optional[Tuple[datetime.datetime, bool]]:
        """The fetch _fetched_after reads, as (start, succeeded), or None."""
        last_fetched = GitPolicyFetcher.repos_last_fetched.get(self._source_id)
        if last_fetched is not None and last_fetched > t:
            return last_fetched, True
        attempt = GitPolicyFetcher.branch_attempts.get(self._source_id, {}).get(branch)
        if attempt is None or attempt[0] <= t:
            return None
        return attempt

    def _requested_branches(self) -> Optional[FrozenSet[str]]:
        """The branches the next git command-line fetch of the clone asks for;
        None for every branch (the clone's whole refspec).

        This scope's branch and those of the syncs waiting for the clone
        (pending_branches), and in a sync pass every branch the pass's
        scopes track on the clone. A name that cannot be a branch is
        left out. None with libgit2, with
        SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES at 0 or below the
        number of branches, and in a pass with no name left; an empty
        set, nothing to fetch, outside a pass with none left.
        """
        if not git_cli_enabled():
            return None
        most = opal_server_config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES
        if most <= 0:
            return None
        names = set(GitPolicyFetcher.pending_branches.get(self._source_id, {}))
        names.add(self._source.branch)
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            names.update(sync_pass.tracked_branches.get(self._source_id, ()))
        branches = frozenset(
            name for name in names if _can_be_a_branch(name, self._remote)
        )
        if len(branches) > most or (not branches and sync_pass is not None):
            return None
        return branches

    def _join_batch(self) -> Optional[Dict[str, int]]:
        """Add this sync's branch to the clone's batch (pending_branches), so
        that a fetch that starts meanwhile asks for it; the batch it was added
        to, for _leave_batch.

        Only outside a pass, with the git command line, for a branch a
        fetch can ask for.
        """
        if (
            not git_cli_enabled()
            or _running_sync_pass() is not None
            or not _can_be_a_branch(self._source.branch, self._remote)
        ):
            return None
        batch = GitPolicyFetcher.pending_branches.setdefault(self._source_id, {})
        batch[self._source.branch] = batch.get(self._source.branch, 0) + 1
        return batch

    def _leave_batch(self, batch: Optional[Dict[str, int]]) -> None:
        """Take this sync's branch out of the batch it joined, unless a fetch
        took that batch: a sync that did not fetch leaves nothing for the
        clone's next fetch to ask for."""
        if (
            batch is None
            or GitPolicyFetcher.pending_branches.get(self._source_id) is not batch
        ):
            return
        branch = self._source.branch
        wanted = batch.get(branch, 0) - 1
        if wanted > 0:
            batch[branch] = wanted
        else:
            batch.pop(branch, None)
        if not batch:
            GitPolicyFetcher.pending_branches.pop(self._source_id, None)

    def _take_batch(self) -> Tuple[Optional[FrozenSet[str]], FrozenSet[str]]:
        """What the fetch about to start asks for (_requested_branches), and
        the waiting syncs' branches it takes, emptying the clone's batch: in
        one step, so that no sync adds a branch in between."""
        requested = self._requested_branches()
        taken = GitPolicyFetcher.pending_branches.pop(self._source_id, {})
        return requested, frozenset(taken)

    async def _record_fetch(
        self,
        requested: Optional[FrozenSet[str]],
        taken: FrozenSet[str],
        started: datetime.datetime,
        outcome: "_FetchOutcome",
    ) -> None:
        """Record how a git command-line fetch that started at ``started`` and
        asked for ``requested`` (None: every branch) ended.

        A fetch that did not reach the remote (the clone busy, a local
        failure, the zombie cap, a cancel) records nothing: it stands in
        for no other sync, each of which fetches for itself. One that
        reached it gives each branch it asked for its attempt, for
        _fetched_after (for a fetch of every branch that failed, the
        branches of its own sync and of the syncs it took from the
        batch). A fetch of every branch that succeeded answers for every
        branch through repos_last_fetched, and no earlier attempt can
        tell anything after it, so the source's attempts go. Then the
        clone's fetch marks.
        """
        if not git_cli_enabled() or outcome is _FetchOutcome.NOT_REACHED:
            return
        succeeded = outcome is _FetchOutcome.SUCCEEDED
        if succeeded and requested is None:
            GitPolicyFetcher.branch_attempts.pop(self._source_id, None)
            await self._write_fetch_marks([_FETCH_MARK_ALL], started)
            return
        asked = requested
        if asked is None:
            asked = frozenset(
                name
                for name in taken | {self._source.branch}
                if _can_be_a_branch(name, self._remote)
            )
        attempts = GitPolicyFetcher.branch_attempts.setdefault(self._source_id, {})
        for branch in asked:
            attempts[branch] = (started, succeeded)
        if succeeded:
            marks = [_fetch_mark_name(branch) for branch in sorted(asked)]
        elif requested is None:
            marks = [_FETCH_MARK_FAILED]
        else:
            marks = [_fetch_failed_mark_name(branch) for branch in sorted(asked)]
        await self._write_fetch_marks(marks, started)

    async def _write_fetch_marks(
        self, marks: List[str], started: datetime.datetime
    ) -> None:
        """Write the clone's fetch marks off the event loop; one that cannot be
        written is a WARNING, once per clone."""
        path = self._repo_path / ".git" / _FETCH_MARKS_DIR
        try:
            await run_sync(_write_fetch_marks, path, marks, started.timestamp())
        except OSError as e:
            if self._source_id in _fetch_marks_warned:
                return
            _fetch_marks_warned.add(self._source_id)
            logger.warning(
                "Could not record when {url} was fetched in {path}: {err}",
                url=redact_url(self._source.url),
                path=path,
                err=repr(e),
            )

    async def _mark_sync_skipped(self) -> None:
        """A sync outside a pass that will not fetch the clone (the source in
        backoff, a git op still running on it) writes the FAILED mark, git
        command line only: a bundle request waiting for this server's fetch
        of the branch (SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS) stops waiting
        at once. Not on a clone that is not there."""
        if not git_cli_enabled() or _running_sync_pass() is not None:
            return
        if not await run_sync(os.path.isdir, self._repo_path / ".git"):
            return
        await self._write_fetch_marks([_FETCH_MARK_FAILED], datetime.datetime.now())

    @staticmethod
    def forget_fetches(source_id: str) -> None:
        """Forget what this process knows of a source's fetches: when it was
        last fetched or cloned whole, the branches waiting for its next fetch,
        and each branch's last attempt."""
        GitPolicyFetcher.repos_last_fetched.pop(source_id, None)
        GitPolicyFetcher.pending_branches.pop(source_id, None)
        GitPolicyFetcher.branch_attempts.pop(source_id, None)

    async def fetch_and_notify_on_changes(
        self,
        hinted_hash: Optional[str] = None,
        force_fetch: bool = False,
        req_time: datetime.datetime = None,
        *,
        honor_backoff: bool = False,
        fresh_within: Optional[float] = None,
    ):
        """Makes sure the repo is already fetched and is up to date.

        - if no repo is found, the repo will be cloned.
        - if the repo is found and it is deemed out-of-date, the configured remote will be fetched.
        - if after a fetch new commits are detected, a callback will be triggered.
        - if the hinted commit hash is provided and is already found in the local clone
        we use this hint to avoid an necessary fetch.

        ``honor_backoff`` says this call is pass-originated (the periodic sync
        and the boot preload), or is the sync a bundle request asked for
        because the scope's branch was missing from its clone, and may be
        skipped while the source is serving out a failure backoff. It defaults to False so every explicit path —
        POST /scopes/{id}/refresh, POST /scopes/refresh, PUT /scopes — attempts
        the source immediately: those are someone asking for this repo, now,
        and the most likely reason they are asking is that they just fixed it.

        A sync that finds a git op of this process still running on the
        clone (a libgit2 op past its timeout, a git command-line op being
        stopped) skips it. Outside a sync pass, where nothing else would
        sync the clone again for this request, it then waits up to that op's
        own timeout for it to end (a git command-line clone's is
        SCOPES_GIT_CLONE_TIMEOUT, a fetch's SCOPES_GIT_FETCH_TIMEOUT; with no
        timeout, it does not wait) and syncs once more. A pass's sync does not
        wait: the pass would hold every other clone's scopes for it, and the
        next pass syncs the clone.

        A scope has one clone or fetch alive at a time, whatever its source,
        so a sync whose op is refused because another op of the scope is
        alive (GitScopeOpInFlight: a PUT moved the scope to this source while
        an op of its old one runs) waits for that op the same way outside a
        pass (_sync_once_after_scope_op), and a pass's sync is refused.

        With the git command line, a sync outside a pass whose fetch another
        sync's fetch stood in for, which reached the remote and failed,
        fetches once more when the source's backoff allows
        (_sync_after_failed_stand_in).

        With the git command line, a sync outside a pass that skips its
        source for the backoff, or gives up on a git op still running on
        the clone, writes the clone's FAILED fetch mark (_mark_sync_skipped).

        ``fresh_within`` (seconds, the wait of the policy bundle request with
        no base_hash that asked for this sync) marks such a sync. It fetches
        as any forced sync does: only a fetch that started after
        ``req_time`` stands in for its own, for a fetch from before the
        request may predate a branch or a commit pushed since.

        Raises:
            GitScopeOpInFlight: another op of the scope is alive, and this is
                a pass's sync, or that op has no timeout to wait for.
        """
        skipped = await self._sync_once_after_scope_op(
            hinted_hash,
            force_fetch,
            req_time,
            honor_backoff=honor_backoff,
            fresh_within=_bounded_fresh_within(fresh_within),
        )
        if not skipped or _running_sync_pass() is not None:
            return
        if skipped is _SyncAgain.AFTER_FAILED_STAND_IN:
            await self._sync_after_failed_stand_in(
                hinted_hash, force_fetch, honor_backoff=honor_backoff
            )
            return
        timeout = git_op_timeout(self._source_id)
        if timeout is None:
            timeout = opal_server_config.SCOPES_GIT_FETCH_TIMEOUT
        if not (math.isfinite(timeout) and timeout > 0):
            await self._mark_sync_skipped()
            return
        if not await wait_for_git_op_gone(self._source_id, timeout):
            logger.warning(
                "Not syncing {url} for scope {scope}: its previous git operation "
                "is still running {timeout:.0f}s later",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                timeout=timeout,
            )
            await self._mark_sync_skipped()
            return
        logger.info(
            "The previous git operation on {url} ended; syncing scope {scope} now",
            url=redact_url(self._source.url),
            scope=self._scope_id,
        )
        await self._sync_once(
            hinted_hash, force_fetch, req_time, honor_backoff=honor_backoff
        )

    async def _sync_once_after_scope_op(
        self,
        hinted_hash: Optional[str],
        force_fetch: bool,
        req_time: Optional[datetime.datetime],
        *,
        honor_backoff: bool,
        fresh_within: Optional[float],
    ) -> Union[bool, _SyncAgain]:
        """_sync_once; outside a pass, once more after the scope's other op.

        A clone or fetch refused because another op of the scope is alive
        (GitScopeOpInFlight) leaves the scope unsynced, and outside a pass
        nothing else syncs it for this request: with POLICY_REFRESH_INTERVAL
        0 no timed pass runs, and a timed one syncs only scopes that poll
        (poll_updates). So the sync
        waits up to that op's own timeout for it to be gone (with
        SCOPES_GIT_FETCH_TIMEOUT when it has none recorded) and runs once
        more, still carrying the request's notify-all: a repoint's clients
        are told of the new source. When the op outlives the wait the scope
        is not synced (a WARNING) and the clone gets its FAILED fetch mark
        (_mark_sync_skipped).

        Returns:
            What the last _sync_once returned; False when the wait gave up.

        Raises:
            GitScopeOpInFlight: in a pass, whose next pass syncs the scope;
                when the op has no timeout (it is not waited for); or when
                the scope has another op again by the time it syncs once
                more.
        """
        try:
            return await self._sync_once(
                hinted_hash,
                force_fetch,
                req_time,
                honor_backoff=honor_backoff,
                fresh_within=fresh_within,
            )
        except GitScopeOpInFlight:
            if _running_sync_pass() is not None:
                raise
            timeout = scope_op_timeout(self._scope_id)
            if timeout is None:
                timeout = opal_server_config.SCOPES_GIT_FETCH_TIMEOUT
            if not (math.isfinite(timeout) and timeout > 0):
                raise
        if not await wait_for_scope_op_gone(self._scope_id, timeout):
            logger.warning(
                "Not syncing {url} for scope {scope}: a git operation the scope "
                "started earlier is still running {timeout:.0f}s later",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                timeout=timeout,
            )
            await self._mark_sync_skipped()
            return False
        logger.info(
            "The scope's earlier git operation ended; syncing {url} for scope "
            "{scope} now",
            url=redact_url(self._source.url),
            scope=self._scope_id,
        )
        return await self._sync_once(
            hinted_hash, force_fetch, req_time, honor_backoff=honor_backoff
        )

    async def _sync_after_failed_stand_in(
        self, hinted_hash: Optional[str], force_fetch: bool, *, honor_backoff: bool
    ) -> None:
        """The fetch that stood in for this sync's own reached the remote and
        failed: sync once more, fetching unless a fetch that asked for the
        branch started after that failure, once the source's backoff allows.

        Its own sync is the only one a failed fetch counts for: without this
        the scope of every other sync it carried would not see its commit
        until its next refresh. The sync joins the clone's batch before it
        waits, so the first one of those behind the same failure to fetch
        asks for all of their branches, and each asks from the failed
        fetch's start: the others ride that fetch, whatever comes of it, and
        none fetches a third time. Past _FAILED_STAND_IN_MAX_WAIT_SECONDS of
        backoff it does not wait: the backoff governs then.
        """
        failed_at = self._failed_stand_in_at
        if failed_at is None:  # set by _should_fetch with the skip
            return
        entry = GitPolicyFetcher.source_backoff.get(self._source_id)
        delay = 0.0 if entry is None else entry.next_attempt_at - time.monotonic()
        if delay > _FAILED_STAND_IN_MAX_WAIT_SECONDS:
            logger.info(
                "Not fetching {url} again for scope {scope}: the fetch it waited "
                "for failed, and the source is backed off for {delay:.0f}s more",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                delay=delay,
            )
            return
        logger.info(
            "The fetch of {url} that scope {scope} waited for failed; fetching "
            "it again in {delay:.1f}s",
            url=redact_url(self._source.url),
            scope=self._scope_id,
            delay=max(0.0, delay),
        )
        batch = self._join_batch()
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self._sync_under_lock(
                hinted_hash, force_fetch, failed_at, honor_backoff=honor_backoff
            )
        finally:
            self._leave_batch(batch)

    async def _sync_once(
        self,
        hinted_hash: Optional[str],
        force_fetch: bool,
        req_time: Optional[datetime.datetime],
        *,
        honor_backoff: bool,
        fresh_within: Optional[float] = None,
    ) -> Union[bool, _SyncAgain]:
        """One sync of the clone: see fetch_and_notify_on_changes.

        Returns:
            True when it skipped the clone because a git op of this process
            is still running on it; _SyncAgain.AFTER_FAILED_STAND_IN when it
            did not fetch because another's fetch stood in for its own and
            failed at the remote (never in a pass, whose syncs carry no
            request time); else False.
        """
        # Checked before lock_source on purpose (and again under it, below).
        # A hung source holds that lock for the whole clone, so a check ONLY
        # inside it would make every skipped duplicate queue behind the very
        # operation the skip exists to avoid; and a skipped source must
        # consume no git-executor slot, so it can never be refused by (or
        # contribute to) the SCOPES_GIT_MAX_ZOMBIES cap.
        if honor_backoff:
            entry = self._backoff_entry()
            if entry is not None:
                metrics.increment(
                    "opal_server.scopes.git_op_skipped",
                    tags={"reason": "backoff"},
                )
                # DEBUG, not INFO: this fires once per backed-off source per
                # pass, on every pass, for as long as the repo stays broken.
                logger.debug(
                    "Skipping sync for {url}: in backoff for another {left:.0f}s "
                    "after {n} consecutive failures ({err})",
                    url=redact_url(self._source.url),
                    left=max(0.0, entry.next_attempt_at - time.monotonic()),
                    n=entry.consecutive_failures,
                    err=entry.last_error,
                )
                await self._mark_sync_skipped()
                return False
        # Into the clone's batch before waiting for its lock: a fetch that
        # starts meanwhile, this sync's own or another's, asks for it.
        batch = self._join_batch()
        try:
            return await self._sync_under_lock(
                hinted_hash,
                force_fetch,
                req_time,
                honor_backoff=honor_backoff,
                fresh_within=fresh_within,
            )
        finally:
            self._leave_batch(batch)

    async def _sync_under_lock(
        self,
        hinted_hash: Optional[str],
        force_fetch: bool,
        req_time: Optional[datetime.datetime],
        *,
        honor_backoff: bool,
        fresh_within: Optional[float] = None,
    ) -> Union[bool, _SyncAgain]:
        """_sync_once's part under the clone's lock_source."""
        async with GitPolicyFetcher.lock_source(self._source_id):
            # Re-checked under the lock: N syncs of one source that honour the
            # backoff and arrive together — phase 2 syncs a few of a clone's
            # scopes at once, and bundle requests ask for syncs — all pass the
            # cheap pre-lock check before the first has failed and recorded,
            # then serialise here; without this second look each would perform
            # its own full clone attempt against the dead remote.
            if honor_backoff:
                entry = self._backoff_entry()
                if entry is not None:
                    metrics.increment(
                        "opal_server.scopes.git_op_skipped",
                        tags={"reason": "backoff"},
                    )
                    logger.debug(
                        "Skipping sync for {url}: in backoff for another "
                        "{left:.0f}s after {n} consecutive failures ({err})",
                        url=redact_url(self._source.url),
                        left=max(0.0, entry.next_attempt_at - time.monotonic()),
                        n=entry.consecutive_failures,
                        err=entry.last_error,
                    )
                    await self._mark_sync_skipped()
                    return False
            if git_op_in_flight(self._source_id):
                # A previous git op for this repo exceeded its timeout and is
                # still running on a pool thread. pygit2 Repository objects are
                # not thread-safe, so skip this cycle rather than touch the same
                # repo concurrently. Outside a pass fetch_and_notify_on_changes
                # waits for it and syncs again; a pass leaves it to the next,
                # and logs its skips in one WARNING as it ends.
                url = redact_url(self._source.url)
                metrics.increment(
                    "opal_server.scopes.git_op_skipped",
                    tags={"reason": "in_flight_after_timeout"},
                )
                logger.debug(
                    "Skipping sync for {url} (scope {scope}): a previous git "
                    "operation is still running after its timeout.",
                    url=url,
                    scope=self._scope_id,
                )
                sync_pass = _running_sync_pass()
                if sync_pass is not None:
                    skips = sync_pass.in_flight_skips
                    skips[url] = skips.get(url, 0) + 1
                return True
            with tracer.trace(
                "git_policy_fetcher.fetch_and_notify_on_changes",
                resource=self._scope_id,
            ):
                if self._discover_repository(self._repo_path):
                    logger.debug("Repo found at {path}", path=self._repo_path)
                    # The probe opens/parses a fresh Repository handle from
                    # disk — off the event loop so a slow disk can't stall
                    # every other request being served on this worker.
                    invalid_reason: Optional[str] = None
                    try:
                        repo = await run_sync(self._get_valid_repo)
                    except _InvalidClone as invalid:
                        repo, invalid_reason = None, invalid.reason
                    except OSError as e:
                        # The server's side, not the clone's: a re-clone
                        # would cost minutes and fix none of it.
                        metrics.increment(
                            "opal_server.scopes.git_op_skipped",
                            tags={"reason": "clone_unreadable"},
                        )
                        logger.warning(
                            "Could not open scope clone {path}, keeping it for "
                            "the next sync: {err}",
                            path=self._repo_path,
                            err=repr(e),
                        )
                        return False
                    if repo is not None:
                        pass_started = GitPolicyFetcher.current_pass_started()
                        should_fetch = await self._should_fetch(
                            repo,
                            hinted_hash=hinted_hash,
                            force_fetch=force_fetch,
                            req_time=req_time,
                            pass_started=pass_started,
                        )
                        if should_fetch and self._requested_branches() == frozenset():
                            # A git command-line fetch would ask for nothing:
                            # no fetch brings a branch that cannot be a ref,
                            # and no other sync waits. The change check below
                            # reads what the clone holds.
                            should_fetch = False
                        fetched = False
                        if should_fetch and not self._tried_earlier_in_pass("fetch"):
                            self._tried_in_this_pass("fetch")
                            logger.debug(
                                f"Fetching remote (force_fetch={force_fetch}): {self._remote} ({redact_url(self._source.url)})"
                            )
                            # The START time (not completion) is what req_time
                            # comparisons need: a fetch that STARTED after
                            # the request already satisfies it. It goes in
                            # repos_last_fetched only on success, and for a
                            # fetch of every branch: a failed fetch must not
                            # look like a fresh one of every branch to
                            # _fetched_after(). A git command-line fetch also
                            # records each branch it asked for, once it reached
                            # the remote (_record_fetch). Taken with the batch,
                            # with no await between.
                            joined = _syncs_in_batch(self._source_id)
                            requested, taken = self._take_batch()
                            if pass_started is not None or fresh_within is not None:
                                _log_rollout_fetch(
                                    self,
                                    requested,
                                    taken,
                                    joined=joined,
                                    cold_start=pass_started is None,
                                )
                            fetch_started = datetime.datetime.now()
                            outcome = _FetchOutcome.NOT_REACHED
                            try:
                                await self._fetch(repo, requested)
                            except ScopeSourceRefusedError as exc:
                                self._count_refused_source("fetch", exc)
                            except GitCliBusyError as exc:
                                # Not this sync's to fetch; the change check
                                # below still reads what the clone holds.
                                self._skip_busy(exc)
                            except GitCliLocalError as exc:
                                self._count_local_failure("fetch", exc)
                            except (GitCliHostKeyError, HostKeyRefusedError) as exc:
                                outcome = _FetchOutcome.FAILED
                                self._count_host_key_refusal("fetch", exc)
                                return False
                            except CloneTooLargeError as exc:
                                await self._refuse_too_large("fetch", exc)
                                return False
                            except TimeoutError as exc:
                                outcome = _FetchOutcome.FAILED
                                # Expected when a repo is unreachable: log cleanly
                                # (no traceback) and skip, matching the clone path.
                                # repos_last_fetched stays stale so the next cycle
                                # retries and force_fetch is not wrongly suppressed.
                                metrics.increment(
                                    "opal_server.scopes.git_op_failures",
                                    tags={"op": "fetch", "reason": "timeout"},
                                )
                                self._record_source_failure(exc)
                                logger.error(
                                    "Timed out fetching {url}, skipping: {err}",
                                    url=redact_url(self._source.url),
                                    err=repr(exc),
                                )
                                return False
                            except (pygit2.GitError, GitCliError) as exc:
                                outcome = _FetchOutcome.FAILED
                                # The fast-fail half of the same problem, on a
                                # source that already has a local copy: revoked
                                # credentials or a deleted remote fail here in
                                # ~1s, every pass, forever. Counted as well as
                                # backed off — git_op_failures previously
                                # covered only the CLONE side of git_error, so
                                # a fleet whose fetches were all failing read
                                # as zero failures on the dashboard.
                                metrics.increment(
                                    "opal_server.scopes.git_op_failures",
                                    tags={"op": "fetch", "reason": "git_error"},
                                )
                                self._record_source_failure(exc)
                                # Re-raised, not swallowed: sync_scope's
                                # per-scope handler logs it with a traceback
                                # today, and that is left exactly as it was.
                                raise
                            else:
                                too_large = await self._past_size_limit()
                                if too_large is not None:
                                    await self._refuse_too_large("fetch", too_large)
                                    return False
                                await run_sync(self._forget_url_credentials)
                                fetched = True
                                outcome = _FetchOutcome.SUCCEEDED
                                if requested is None:
                                    GitPolicyFetcher.repos_last_fetched[
                                        self._source_id
                                    ] = fetch_started
                                self._clear_source_backoff()
                                logger.debug(
                                    f"Fetch completed: {redact_url(self._source.url)}"
                                )
                            finally:
                                await self._record_fetch(
                                    requested, taken, fetch_started, outcome
                                )

                        # New commits might be present because of a previous fetch made by another scope.
                        # Skipped when the sync a bundle request asked for rode
                        # another's fetch for a branch the clone lacks
                        # (_should_fetch): nothing can have changed for it, and
                        # an ERROR on every server per request is noise. Other
                        # syncs (PUT /scopes, the refresh routes) keep the line,
                        # and a pass's syncs log it once per branch per pass
                        # (_report_missing_branch), once a fetch in the pass
                        # reached the remote.
                        try:
                            if (
                                should_fetch
                                or not honor_backoff
                                or pass_started is not None
                                or RepoInterface.has_remote_branch(
                                    repo, self._source.branch, self._remote
                                )
                            ):
                                await self._notify_on_changes(repo)
                        finally:
                            if fetched:
                                # Housekeeping for the pack that fetch just
                                # wrote: marked here, repacked at the end of
                                # the pass. Only here and after a clone: a sync
                                # that did not fetch added no pack, and a failed
                                # fetch added none either. Also when this
                                # scope's change check failed: the pack is the
                                # clone's, and in a pass this may be the one
                                # sync that fetched it.
                                await self._mark_repack_due()
                        if not should_fetch and self._failed_stand_in_at is not None:
                            return _SyncAgain.AFTER_FAILED_STAND_IN
                        return False
                    else:
                        if self._tried_earlier_in_pass("clone"):
                            return False
                        # repo dir exists but invalid -> drop the cached handle
                        # FIRST (it is the thing judging the dir invalid; kept,
                        # it would re-invalidate the fresh clone on every sync
                        # -> infinite re-clone loop), then delete the directory.
                        logger.warning(
                            "Deleting invalid repo: {path}", path=self._repo_path
                        )
                        GitPolicyFetcher.forget_repo(str(self._repo_path))
                        try:
                            removed = await run_sync(
                                _rmtree_unless_locked, str(self._repo_path)
                            )
                            if removed:
                                metrics.increment(
                                    "opal_server.scopes.clone_deletions",
                                    tags={"reason": invalid_reason},
                                )
                        except FileNotFoundError:
                            removed = True  # already gone — the intended end state
                        except OSError as e:
                            # A partial dir left by an abandoned (timed-out)
                            # clone may still be written to; a failed delete
                            # self-heals via the clone below (or next cycle).
                            removed = True
                            logger.warning(
                                f"Failed to remove clone dir {self._repo_path}: {e!r}"
                            )
                        if not removed:
                            self._tried_in_this_pass("clone")
                            self._skip_locked_delete()
                            return False
                else:
                    logger.info("Repo not found at {path}", path=self._repo_path)

                # fallthrough to clean clone
                # Liveness check before clone (the resurrection point): a
                # DELETE that landed during this sync already broadcast its
                # purge; cloning now would resurrect the dead scope's repo
                # and re-populate the caches. Runs under lock_source, so it
                # is serialized against any purge on THIS process. Fails open:
                # a store hiccup must not block the sync.
                if self._liveness_probe is not None:
                    try:
                        alive = await self._liveness_probe()
                    except Exception as e:
                        logger.warning(
                            "Liveness probe for scope {scope} failed, "
                            "proceeding with clone: {err}",
                            scope=self._scope_id,
                            err=repr(e),
                        )
                        alive = True
                    if not alive:
                        logger.info(
                            "Scope {scope} was deleted mid-sync, skipping clone",
                            scope=self._scope_id,
                        )
                        return False
                await self._clone()
                return False

    async def _mark_repack_due(self) -> None:
        """Mark this clone due for a repack once its fetch packs pile up, or
        for the repack's ref steps alone while they have something to do.

        libgit2 writes one pack per fetch and never merges them (see
        SCOPES_GIT_REPACK_PACK_LIMIT), and a libgit2 clone keeps every ref
        in a file of its own, a reflog beside each when it was made with
        reflogs on: a fresh clone of a repository with 63,000 branches
        holds 259 MB of ref files on 4 KB blocks, which would wait for the
        clone's first repack, as many fetches later as the limit. A clone
        with no packed-refs file (with reflogs, when the libgit2 fetch
        prunes: _ref_steps_due) is therefore marked too, below the limit,
        and the due repack runs only the ref steps on it
        (_pack_clone_refs). Called only once a fetch or a clone made by this
        sync succeeded, after its change check and the notification of PDPs,
        whether or not those succeeded (what a fetch wrote is the clone's,
        not the scope's), under lock_source. It only marks: the sync pass
        repacks the due clones last, after every notification it sends
        (run_due_repacks). Run here instead, a repack
        would hold up the change check and notification of every scope the
        pass handles after this one, and in the boot preload the start of
        every worker. A sync outside a pass (a refresh, a PUT) marks too,
        and the watcher's trigger repacks right after it (run_due_repack).

        Never fails the sync, and marks nothing when the limit is 0 or
        negative, when git was found missing, while this source waits out
        a failed repack in this process, or when the clone holds fewer
        packs than the limit and nothing for the ref steps. A failure in
        another process (_REPACK_FAILED_MARKER) is the due repack's to read.
        """
        limit = _repack_pack_limit()
        if limit <= 0 or _repack_git_missing or _repack_cooling_down(self._source_id):
            return
        path = str(self._repo_path)
        try:
            packs = await run_sync(_count_pack_files, path)
        except OSError as e:
            logger.warning(
                "Could not count the packs of scope clone {path}, not repacking "
                "it: {err!r}",
                path=path,
                err=e,
            )
            return
        # A clone whose repack failed in another process (its marker) is marked
        # all the same: the due repack reads the marker, names the clone once
        # per cooldown and tells a dead repack from one still running.
        if packs >= limit or await run_sync(_ref_steps_due, path):
            _repacks_due[self._source_id] = _DueRepack(
                source_id=self._source_id,
                repo_path=path,
                scope_id=self._scope_id,
                url=redact_url(self._source.url),
            )

    @staticmethod
    def forget_repack_due(source_id: str) -> None:
        """Drop a source's due repack when the source itself goes away.

        Called from the purge paths, next to forget_source_backoff: a
        scope deleted while a pass runs must not have the clone it left
        behind repacked at the end of that pass.
        """
        _repacks_due.pop(source_id, None)
        _repack_cooldown_logged_at.pop(source_id, None)

    @staticmethod
    @contextmanager
    def sync_pass(tracked_branches: Optional[Mapping[str, AbstractSet[str]]] = None):
        """Count a sync pass's phases as in flight (_sync_passes_in_flight),
        and record the pass's start for the syncs it runs
        (current_pass_started).

        ScopesService.sync_scopes wraps its two phases in this, and runs
        its due repacks only after it exits.

        Args:
            tracked_branches: Source id -> the branches the pass's scopes
                track on that clone, for its git command-line fetches to
                ask for.
        """
        global _sync_passes_in_flight
        _sync_passes_in_flight += 1
        sync_pass = _SyncPass(
            started=datetime.datetime.now(),
            tracked_branches={
                source_id: frozenset(branches)
                for source_id, branches in (tracked_branches or {}).items()
            },
        )
        token = _current_sync_pass.set(sync_pass)
        try:
            yield
        finally:
            # Before the reset, which raises ValueError when the pass's
            # coroutine is closed outside its task's context (the garbage
            # collector closing one whose loop is gone): a pass left counted
            # would hold every repack of this process back for good.
            _sync_passes_in_flight -= 1
            sync_pass.ended = True
            _log_in_flight_skips(sync_pass)
            _current_sync_pass.reset(token)

    @staticmethod
    def current_pass_started() -> Optional[datetime.datetime]:
        """When the sync pass the calling task runs in started.

        A pass's syncs run in tasks it starts inside sync_pass(), which
        inherit the pass; a task started anywhere else (the sync a request
        asks for while a pass runs) is not in it.

        Returns:
            The pass's start time, or None outside a pass or once it ended.
        """
        sync_pass = _running_sync_pass()
        return sync_pass.started if sync_pass is not None else None

    @staticmethod
    async def run_due_repacks(live_source_ids: AbstractSet[str]) -> None:
        """Repack every clone a fetch marked due: the sync pass's last step.

        Run after every notification of the pass, so within one pass a
        repack delays no notification, only the next syncs of its own
        clone: each repack runs under that clone's lock_source, which
        keeps every other git op of this process off the clone while git
        rewrites its packs. None starts while a pass runs (see
        _sync_passes_in_flight): a refresh that marks a clone during a pass
        leaves the repack to the end of that pass. One at a time, because
        repacks are single-flight: run side by side, all but one would be
        skipped.

        A mark whose source no scope uses any more (``live_source_ids``:
        every scope's, read at the start of the pass) is dropped. The rest
        go through run_due_repack. Like the sync it ends, never fails the
        pass: nothing but CancelledError (or another BaseException) leaves
        it.
        """
        for source_id in list(_repacks_due):
            if source_id not in live_source_ids:
                _repacks_due.pop(source_id, None)
                continue
            await GitPolicyFetcher.run_due_repack(source_id, wait_for_lock=False)

    @staticmethod
    async def run_due_repack(source_id: str, *, wait_for_lock: bool) -> None:
        """Repack ``source_id``'s clone if a fetch marked it due.

        Each due repack of a pass runs through here, and so does a
        refresh's: outside a pass, the watcher's trigger calls this for
        the refreshed scope's source once its sync is done (with
        POLICY_REFRESH_INTERVAL=0 no pass runs after the boot one).
        Never raises but CancelledError (or another BaseException).

        Under the clone's lock_source lock, and the mark is taken only
        under it, right before the repack runs, so every skip keeps it
        for a later pass or refresh: a sync pass in flight in this
        process, a clone with a git op still in flight, a lock a pass
        finds in use (below), a lock a purge took away while this waited
        for it, and a repack that could not start because another one is
        running (see _repack_due_clone). A mark gone by the time this
        starts (a purge, another repack) mints no lock for the clone.

        ``wait_for_lock`` False, a pass's: while any other task holds the
        clone's lock_source or is queued for it, the clone is skipped and
        keeps its mark for the next pass or refresh. A pass needs no
        clone's lock to end, and one held by a fetch that never returns
        (SCOPES_GIT_FETCH_TIMEOUT=0) would stop every later periodic
        pass, and the leader heartbeat with them. True, a refresh's: it
        waits, as the refresh's own sync just did. Nothing waits on the
        trigger, and skipping would starve the clone whose lock is never
        free at the end of a pass, the busiest one.
        """
        # Before the lock is minted: a purge may have taken the mark with
        # its source (while an earlier repack of the pass ran, say), and
        # nothing would remove a lock minted for it now.
        if source_id not in _repacks_due:
            return
        if GitPolicyFetcher._pass_defers_repack(source_id):
            return
        lock = GitPolicyFetcher.repo_locks.setdefault(source_id, asyncio.Lock())
        if not wait_for_lock and _lock_is_busy(lock):
            logger.debug(
                "Not repacking scope clone {source_id} in this pass: another "
                "sync of it holds or waits for its lock, so the next pass or "
                "refresh of it repacks it",
                source_id=source_id,
            )
            return
        # Nothing is awaited between the check and the acquire, so a lock
        # found free is taken without waiting.
        async with lock:
            if GitPolicyFetcher.repo_locks.get(source_id) is not lock:
                # lock_source's re-check, without its retry. Only a purge
                # unmaps a lock, while it holds it, so this one was taken
                # away while this waited: the source was purged, mark and
                # all, or the purge kept the clone and its mark (the delete
                # floor when it cannot read the store) for a later pass.
                # Retrying would mint a lock that can outlive the source.
                return
            if git_op_in_flight(source_id):
                # A git op of this clone outlived its awaiter (a fetch past
                # SCOPES_GIT_FETCH_TIMEOUT, say) and runs on through the
                # clone's cached handle. Run beside it, the repack would
                # rewrite the packs that op reads, clear its busy marker (the
                # markers are a set, so the next sync would fetch beside it
                # too) and free() the handle it uses. Checked before the mark
                # is taken, so it stays.
                logger.debug(
                    "Not repacking scope clone {source_id} now: a previous git "
                    "operation on it is still running after its timeout",
                    source_id=source_id,
                )
                return
            # Again: a refresh's wait for the lock can outlast the start of
            # a pass.
            if GitPolicyFetcher._pass_defers_repack(source_id):
                return
            due = _repacks_due.pop(source_id, None)
            if due is not None:
                await GitPolicyFetcher._repack_due_clone(due, lock)

    @staticmethod
    def _pass_defers_repack(source_id: str) -> bool:
        """Whether a sync pass in flight keeps this repack from starting.

        The mark stays for the pass to repack at its end (see
        _sync_passes_in_flight). Every deferral is counted as
        git_op_skipped with reason pass_in_flight.
        """
        if not _sync_passes_in_flight:
            return False
        metrics.increment(
            "opal_server.scopes.git_op_skipped", tags={"reason": "pass_in_flight"}
        )
        logger.debug(
            "Not repacking scope clone {source_id} while a sync pass runs: the "
            "pass repacks it at its end",
            source_id=source_id,
        )
        return True

    @staticmethod
    async def _repack_due_clone(due: _DueRepack, lock: asyncio.Lock) -> None:
        """Repack one clone marked due; best-effort.

        Called under the clone's lock_source, so nothing else in this
        process touches the clone meanwhile. A repack can delay the
        clone's next sync but never fail one: every outcome is logged and
        counted here, and nothing but CancelledError (or another
        BaseException) leaves this method.

        Checks again what the mark checked, since the pass can end long
        after the fetch that marked it: returns without doing or counting
        anything when the limit is 0 or negative, when git was found
        missing, while this source waits out a failed repack (in any
        process), or when the clone holds fewer packs than the limit
        (re-cloned since, say) and nothing for the ref steps
        (_ref_steps_due). Below the limit with something for them, only
        the ref steps run (_pack_clone_refs),
        counted, traced and logged on their own (git_pack_refs). A due
        clone while another repack is running in this pod, a previous
        leader's included, while a git command-line op holds the clone's
        lock, or while the git executor refuses new work, is skipped, never
        waited for, and keeps its mark for the next pass or refresh; the
        first two skips are counted as git_op_skipped with reason
        repack_running and clone_busy.
        """
        global _repack_git_missing
        limit = _repack_pack_limit()
        if limit <= 0 or _repack_git_missing or _repack_cooling_down(due.source_id):
            return
        path = due.repo_path
        try:
            packs_before = await run_sync(_count_pack_files, path)
        except OSError as e:
            logger.warning(
                "Could not count the packs of scope clone {path}, not repacking "
                "it: {err!r}",
                path=path,
                err=e,
            )
            return
        refs_only = packs_before < limit
        if refs_only and not await run_sync(_ref_steps_due, path):
            return
        if await run_sync(_repack_failed_recently, path):
            if await run_sync(_repack_lock_held, path):
                # The marker of a repack still running (a previous leader's
                # orphaned git, say): a skip like any other, mark kept.
                _emit_repack_skipped()
                GitPolicyFetcher._keep_due(due, lock)
                return
            GitPolicyFetcher._log_cooldown_once(due)
            return
        # Only a peek, so that a skip costs no git-executor slot or thread;
        # the executor thread's own non-blocking acquire is what decides.
        if _repack_lock.locked():
            _emit_repack_skipped()
            GitPolicyFetcher._keep_due(due, lock)
            return
        timeout = _repack_timeout_seconds()
        # Timed from here, a wait for a git-executor slot included: the
        # number that matters is how long the repack holds lock_source.
        started = time.monotonic()
        # For the log line, and outside the git executor's timeout, which
        # bounds git: a walk stats every file under refs/ and logs/, 126,000
        # on a libgit2 clone of a repository with 63,000 branches, and on a
        # slow volume that counted against it could make a repack that
        # finished in time a timeout. It holds lock_source that long (about
        # 0.7 s there) only until the ref steps have packed such a clone's
        # refs and removed its reflogs; from then on it stats the few refs
        # a fetch left loose (all of them while a pruning libgit2 fetch keeps
        # the refs loose, without reflogs).
        refs_before, reflogs_before = await run_sync(_ref_disk_bytes, path)
        try:
            # Its own span, so the pass span's duration can be told apart
            # from the repacks it ends with.
            with tracer.trace(
                "git_policy_fetcher.pack_refs"
                if refs_only
                else "git_policy_fetcher.repack",
                resource=due.scope_id,
            ) as span:
                sizes = await run_in_git_executor(
                    _repack_clone_exclusive,
                    path,
                    timeout,
                    refs_only,
                    timeout=timeout + _REPACK_EXECUTOR_SLACK_SECONDS,
                    busy_key=due.source_id,
                )
                if sizes is None:
                    # Not a repack of a few milliseconds: none ran.
                    span.set_tag("skipped", "repack_running")
        except GitConcurrencyLimitExceeded as e:
            # Refused before any thread started, so not an attempt: neither
            # counted nor cooled down. The cap is process-wide backpressure
            # that says nothing about this clone (the reason fetch refusals
            # arm no source backoff either), and run_in_git_executor has
            # already counted the refusal and logged the cap.
            logger.debug(
                "Not repacking scope clone {path} this time: {err}", path=path, err=e
            )
            GitPolicyFetcher._keep_due(due, lock)
            return
        except GitCliBusyError:
            # A git command-line op of another process (or one whose process
            # died, whose git still runs) holds the clone: as for a repack
            # running elsewhere, a skip that keeps the mark.
            metrics.increment(
                "opal_server.scopes.git_op_skipped", tags={"reason": "clone_busy"}
            )
            GitPolicyFetcher._keep_due(due, lock)
            logger.debug(
                "Not repacking scope clone {path} now: a git op holds the clone's lock",
                path=path,
            )
            return
        except GitNotFoundError as e:
            if not _repack_git_missing:
                _repack_git_missing = True
                _emit_repack_attempt("git_missing", refs_only=refs_only)
                logger.error(
                    "Not repacking scope clones: git is not installed ({err}). "
                    "Their pack files keep piling up until this process "
                    "restarts with git on PATH; SCOPES_GIT_REPACK_PACK_LIMIT=0 "
                    "turns repacking off.",
                    err=e,
                )
            return
        except Exception as e:
            GitPolicyFetcher._on_repack_failed(
                due, e, time.monotonic() - started, refs_only=refs_only
            )
            # On disk too, for the other processes and the next leader (a
            # failure before git started has no attempt stamp of its own);
            # after the in-memory record, which a cancel here cannot undo.
            await run_sync(_record_repack_failure, path)
            return
        if sizes is None:
            _emit_repack_skipped()
            GitPolicyFetcher._keep_due(due, lock)
            logger.debug(
                "Not repacking scope clone {path} now: another repack is running "
                "(in this process, or in another one such as a previous leader)",
                path=path,
            )
            return
        # Also after the ref steps alone: a libgit2 handle keeps the reflog
        # setting it was opened with, and one opened on a clone made with
        # reflogs on would write them again on its next fetch.
        GitPolicyFetcher._release_handle_after_repack(due)
        refs_after, reflogs_after = await run_sync(_ref_disk_bytes, path)
        seconds = time.monotonic() - started
        refs = (
            "refs {refs_before} -> {refs_after} bytes on disk, reflogs "
            "{reflogs_before} -> {reflogs_after}"
        )
        ref_sizes = {
            "refs_before": refs_before,
            "refs_after": refs_after,
            "reflogs_before": reflogs_before,
            "reflogs_after": reflogs_after,
        }
        if refs_only:
            _emit_repack_attempt("ok", seconds, refs_only=True)
            logger.info(
                "{what} of scope clone {path} ({url}) in {seconds:.1f}s: " + refs,
                what="Packed the refs" if _packing_refs() else "Removed the reflogs",
                path=path,
                url=due.url,
                seconds=seconds,
                **ref_sizes,
            )
            return
        _emit_repack_attempt("ok", seconds)
        logger.info(
            "Repacked scope clone {path} ({url}) in {seconds:.1f}s: "
            "{packs_before} packs ({bytes_before} bytes) -> "
            "{packs_after} ({bytes_after} bytes); " + refs,
            path=path,
            url=due.url,
            seconds=seconds,
            packs_before=packs_before,
            bytes_before=sizes.bytes_before,
            packs_after=sizes.packs_after,
            bytes_after=sizes.bytes_after,
            **ref_sizes,
        )

    @staticmethod
    def _log_cooldown_once(due: _DueRepack) -> None:
        """Say once per cooldown why a clone at the limit is not repacked: a
        repack of it failed, or never finished (its process died, an OOM
        kill of the container included), within the cooldown."""
        now = time.monotonic()
        logged = _repack_cooldown_logged_at.get(due.source_id)
        if logged is not None and now - logged < _REPACK_FAILURE_COOLDOWN_SECONDS:
            return
        _repack_cooldown_logged_at[due.source_id] = now
        logger.info(
            "Not repacking scope clone {path} ({url}): a repack of it failed or "
            "did not finish (its process died) less than {cooldown:.0f}s ago; "
            "see {marker}",
            path=due.repo_path,
            url=due.url,
            cooldown=_REPACK_FAILURE_COOLDOWN_SECONDS,
            marker=_REPACK_FAILED_MARKER,
        )

    @staticmethod
    def _keep_due(due: _DueRepack, lock: asyncio.Lock) -> None:
        """Put back the mark run_due_repack took for a repack that could not
        start, held under ``lock``, the clone's lock_source.

        Only while ``lock`` is still the clone's: a purge unmaps it (the
        purge handler then works under a fresh one) and drops the mark, and
        putting the mark back would revive a purged source. A fetch's newer
        mark wins.
        """
        if GitPolicyFetcher.repo_locks.get(due.source_id) is lock:
            _repacks_due.setdefault(due.source_id, due)

    @staticmethod
    def _on_repack_failed(
        due: _DueRepack, err: Exception, seconds: float, *, refs_only: bool = False
    ) -> None:
        """Count, log and cool down a repack, or a run of its ref steps alone
        (``refs_only``), that timed out or failed."""
        now = time.monotonic()
        # Expired entries go too, so the dict never outgrows the sources
        # cooling down right now (a deleted scope's entry included).
        for source_id, failed_at in list(_repack_failed_at.items()):
            if now - failed_at >= _REPACK_FAILURE_COOLDOWN_SECONDS:
                del _repack_failed_at[source_id]
        _repack_failed_at[due.source_id] = now
        outcome = "timeout" if isinstance(err, TimeoutError) else "error"
        still_running = GitPolicyFetcher._release_handle_after_repack(due)
        _emit_repack_attempt(outcome, seconds, refs_only=refs_only)
        if not refs_only:
            what = "Repack"
        elif _packing_refs():
            what = "Packing the refs"
        else:
            what = "Removing the reflogs"
        logger.warning(
            "{what} of scope clone {path} ({url}) failed after {seconds:.1f}s"
            "{detail}; not retrying it for {cooldown:.0f}s: {etype}: {err}",
            what=what,
            path=due.repo_path,
            url=due.url,
            seconds=seconds,
            detail=(
                " and its thread is still running, so no other repack starts "
                "until it exits"
                if still_running
                else ""
            ),
            cooldown=_REPACK_FAILURE_COOLDOWN_SECONDS,
            etype=type(err).__name__,
            err=err,
        )

    @staticmethod
    def _release_handle_after_repack(due: _DueRepack) -> bool:
        """Stop the cached pygit2 handle holding the packs a repack deleted,
        and the reflog setting its ref steps changed.

        An open or mmapped pack keeps its disk allocated after the
        unlink, whatever du says; the next sync reopens the clone via
        _get_repo(). While this source still has a git op in flight
        (run_in_git_executor stopped waiting for the repack's thread)
        the handle is only dropped from the cache, never free()'d, the
        rule purge_local_memory and reset_caches follow; CPython
        releases it with its last reference. Returns whether that op is
        still in flight.
        """
        if git_op_in_flight(due.source_id):
            GitPolicyFetcher.repos.pop(due.repo_path, None)
            return True
        GitPolicyFetcher.forget_repo(due.repo_path)
        return False

    async def _check_source_allowed(
        self, *, libgit2_clone: bool = False
    ) -> Tuple[ResolvedHosts, float]:
        """Before a clone or fetch, with either backend: refuse a source whose
        host has taken its SCOPES_GIT_HOST_SHARE, then one whose URL this
        server's settings refuse (scopes.source_url's check_stored_source,
        which resolves its host name; a libgit2 clone's looks at the disk too),
        within SCOPES_GIT_FETCH_TIMEOUT (check_source_off_loop). What it
        resolved, for the op to connect to, and what is left of the timeout,
        for the op itself.

        Raises:
            GitHostShareExceeded: the source's host has taken its share.
            LowDiskSpaceError: the clones' filesystem has less free space
                than SCOPES_GIT_MIN_FREE_BYTES.
            ScopeSourceRefusedError: the source's URL is refused.
            SourceLookupTimeoutError: the check ran past the timeout.
        """
        name = self._network_host()
        refuse_if_limited((name,) if name is not None else (), self._scope_id)
        return await check_source_off_loop(
            self._source.url,
            libgit2_clone=libgit2_clone,
            timeout=opal_server_config.SCOPES_GIT_FETCH_TIMEOUT,
            clones_dir=self._repo_path.parent,
        )

    def _network_host(self) -> Optional[str]:
        """The host name SCOPES_GIT_HOST_SHARE counts this source's clones and
        fetches for; None for POLICY_REPO_URL, which the operator sets."""
        url = self._source.url
        return None if is_policy_repo_url(url) else source_host(url)

    def _network_hosts(self, resolved: ResolvedHosts) -> Tuple[str, ...]:
        """What SCOPES_GIT_HOST_SHARE counts an op of this source for: its host
        name and the addresses its check found (``resolved``), so that many
        names of one address share that address's share."""
        name = self._network_host()
        if name is None:
            return ()
        found = {
            a for addresses in resolved.addresses.values() for a in addresses or ()
        }
        return (name, *sorted(found))

    def _count_refused_source(self, op: str, err: ScopeSourceRefusedError) -> None:
        """The source's URL is one this server's settings refuse: counted with
        reason source_refused, backed off (only a PUT of another URL, or a
        change of the settings and a restart, makes it work), and logged at
        ERROR with the setting that decides it."""
        metrics.increment(
            "opal_server.scopes.git_op_failures",
            tags={"op": op, "reason": "source_refused"},
        )
        self._record_source_failure(err)
        logger.error(
            "Could not {op} {url} for scope {scope}: {err}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=str(err),
        )

    def _discover_repository(self, path: Path) -> bool:
        git_path: Path = path / ".git"
        return discover_repository(str(path)) and git_path.exists()

    async def _fetch(
        self, repo: Repository, branches: Optional[FrozenSet[str]] = None
    ) -> None:
        """Fetch the clone's remote, with git (SCOPES_GIT_FETCH_WITH_CLI) or
        libgit2, then measure the clone (SCOPES_GIT_MAX_TOTAL_CLONE_BYTES).

        Pruned when configured, so a branch deleted on the remote leaves
        the clone: otherwise its stale remote-tracking ref is served as the
        head. With git, ``branches`` (not None) are the only branches asked
        for (see _narrow_fetch_args).

        Raises:
            ScopeSourceRefusedError: the source's URL is one this server's
                settings refuse (_check_source_allowed); nothing ran.
        """
        try:
            await self._fetch_unmeasured(repo, branches)
        finally:
            await self._measure_clone()

    async def _measure_clone(self) -> None:
        """After an op on the clone: what it takes on disk now, for
        SCOPES_GIT_MAX_TOTAL_CLONE_BYTES (git_cli.note_clone_size)."""
        if max_total_clone_bytes():
            await run_sync(note_clone_size, self._repo_path)

    async def _fetch_unmeasured(
        self, repo: Repository, branches: Optional[FrozenSet[str]]
    ) -> None:
        """_fetch's clone or fetch itself."""
        resolved, timeout = await self._check_source_allowed()
        if self._uses_git_cli():
            narrow: Dict[str, List[str]] = {}
            if branches is not None:
                narrow = await run_sync(self._narrow_fetch_args, repo, branches)
                if not narrow["refspecs"]:
                    raise GitCliLocalError(
                        128, "fatal: no branch this fetch asks for can be looked up"
                    )
            async with self._noting_a_recorded_host_key():
                await run_git_cli_op(
                    partial(
                        cli_fetch,
                        self._repo_path,
                        self._remote,
                        self._source,
                        prune=bool(opal_server_config.SCOPES_GIT_FETCH_PRUNE),
                        timeout=timeout,
                        resolved=resolved,
                        check_hop=partial(check_source_off_loop, libgit2_clone=False),
                        **narrow,
                    ),
                    timeout=timeout,
                    busy_key=self._source_id,
                    marker_dir=hung_marker_dir(self._repo_path),
                    mark_when_hung=reclone_hung_enabled(),
                    hosts=self._network_hosts(resolved),
                    scope=self._scope_id,
                )
            return
        self._refuse_auth_it_cannot_use()
        # What a git op whose process died left in the clone (a repack's
        # pack-refs killed with its container, say), as a git command-line
        # fetch removes it first: a stale packed-refs.lock or ref lock fails
        # every libgit2 fetch that has to update or prune that ref.
        await run_sync(git_cli.clean_up_unfinished_op, self._repo_path)
        await self._prepare_libgit2_ssh()
        await run_in_git_executor(
            repo.remotes[self._remote].fetch,
            callbacks=self._auth_callbacks,
            prune=(
                FetchPrune.PRUNE
                if opal_server_config.SCOPES_GIT_FETCH_PRUNE
                else FetchPrune.UNSPECIFIED
            ),
            timeout=timeout,
            busy_key=self._source_id,
            marker_dir=hung_marker_dir(self._repo_path),
            mark_when_hung=reclone_hung_enabled(),
            hosts=self._network_hosts(resolved),
            scope=self._scope_id,
        )

    def _narrow_fetch_args(
        self, repo: Repository, branches: FrozenSet[str]
    ) -> Dict[str, List[str]]:
        """cli_fetch's refspecs and negotiation tips for a fetch of
        ``branches`` alone.

        One one-wildcard pattern per branch,
        ``+refs/heads/B*:refs/remotes/<remote>/B*``, not the exact name:
        git sends a pattern as one protocol v2 ref prefix where it sends
        six for an exact name (its short-name guesses), and a pattern
        the remote has no branch for matches nothing, where an exact
        name the remote lacks fails the whole fetch, and every sync that
        rides it. The cost: a pattern also brings the branches whose
        names start with B. Each branch's remote-tracking ref, where the
        clone has one, is a negotiation tip, so git offers the remote
        those commits only instead of every ref the clone holds. Read
        under lock_source. A branch whose ref libgit2 cannot look up is
        left out of the fetch, with a WARNING once per branch: one name
        must not stop the fetch of every scope on the clone.
        """
        prefix = f"refs/remotes/{self._remote}/"
        refspecs, tips = [], []
        for branch in sorted(branches):
            try:
                found = repo.references.get(f"{prefix}{branch}") is not None
            except (ValueError, pygit2.GitError) as e:
                self._warn_unfetchable_branch(branch, e)
                continue
            refspecs.append(f"+refs/heads/{branch}*:{prefix}{branch}*")
            if found:
                tips.append(f"{prefix}{branch}")
        return {"refspecs": refspecs, "negotiation_tips": tips}

    def _warn_unfetchable_branch(self, branch: str, err: Exception) -> None:
        key = (self._source_id, branch)
        if key in _unfetchable_branches_warned:
            return
        _unfetchable_branches_warned.add(key)
        logger.warning(
            "Not fetching a branch of {source_id} ({length} characters, starting "
            "{start!r}): its ref cannot be looked up: {err}",
            source_id=self._source_id,
            length=len(branch),
            start=branch[:64],
            err=type(err).__name__,
        )

    async def _clone_repository(self) -> Repository:
        """Clone the source to the clone path, with git
        (SCOPES_GIT_FETCH_WITH_CLI) or libgit2, then measure it
        (SCOPES_GIT_MAX_TOTAL_CLONE_BYTES); a handle on the clone.

        Raises:
            ScopeSourceRefusedError: the source's URL is one this server's
                settings refuse (_check_source_allowed); nothing ran.
        """
        try:
            return await self._clone_unmeasured()
        finally:
            await self._measure_clone()

    async def _clone_unmeasured(self) -> Repository:
        """_clone_repository's clone itself: with SCOPES_GIT_FETCH_WITH_CLI on,
        within SCOPES_GIT_CLONE_TIMEOUT, else within SCOPES_GIT_FETCH_TIMEOUT
        (a source git clones whatever the setting too), the source's check
        included."""
        uses_git_cli = self._uses_git_cli()
        started = time.monotonic()
        resolved, timeout = await self._check_source_allowed(
            libgit2_clone=not uses_git_cli
        )
        if uses_git_cli:
            slot_timeout = None
            if git_cli_enabled():
                timeout = _time_left(clone_timeout(), started)
                # No longer than a fetch's: clones of remotes that never
                # answer would hold every slot for the clone timeout, and
                # every other git op of this process would wait behind them.
                slot_timeout = opal_server_config.SCOPES_GIT_FETCH_TIMEOUT
            async with self._noting_a_recorded_host_key():
                await run_git_cli_op(
                    partial(
                        cli_clone,
                        self._source.url,
                        self._repo_path,
                        self._source,
                        remote=self._remote,
                        timeout=timeout,
                        resolved=resolved,
                        check_hop=partial(check_source_off_loop, libgit2_clone=False),
                    ),
                    timeout=timeout,
                    busy_key=self._source_id,
                    marker_dir=hung_marker_dir(self._repo_path),
                    mark_when_hung=reclone_hung_enabled(),
                    hosts=self._network_hosts(resolved),
                    scope=self._scope_id,
                    slot_timeout=slot_timeout,
                )
            try:
                return await run_sync(Repository, str(self._repo_path))
            except pygit2.GitError as e:
                raise GitCliLocalError(
                    128, f"fatal: cannot open the new clone: {e}"
                ) from None
        self._refuse_auth_it_cannot_use()
        await self._prepare_libgit2_ssh()
        return await run_in_git_executor(
            clone_repository,
            self._source.url,
            str(self._repo_path),
            repository=_init_scope_clone,
            callbacks=self._auth_callbacks,
            timeout=timeout,
            busy_key=self._source_id,
            marker_dir=hung_marker_dir(self._repo_path),
            mark_when_hung=reclone_hung_enabled(),
            hosts=self._network_hosts(resolved),
            scope=self._scope_id,
        )

    def _refuse_auth_it_cannot_use(self) -> None:
        """Before a libgit2 op: refuse auth the source cannot use for its URL
        (git_cli.source_auth_problem), as the git command line refuses it
        before git runs. libgit2 asks for no credentials for a file:// or
        git:// URL, so its callback alone would let such a source sync.

        Raises:
            GitCliRefusedSourceError: the auth cannot be used.
        """
        problem = source_auth_problem(self._source.url, self._source.auth)
        if problem is not None:
            raise GitCliRefusedSourceError(128, f"fatal: {problem}")

    def _uses_git_cli(self) -> bool:
        """Whether this source's clones and fetches run git rather than
        libgit2: with SCOPES_GIT_FETCH_WITH_CLI on, and, whatever the setting,
        for an http(s) source with a token, a user and password, or a user or
        password in its URL, and for one git is to connect to the addresses
        its host name was checked at (git_cli.routes_through_git).

        git's credential helper answers only for the source's own
        protocol, host and port, after a redirect too.
        """
        return (
            git_cli_enabled()
            or _gives_credentials_over_http(self._source)
            or routes_through_git(self._source.url)
        )

    def _host_key_file(self) -> Path:
        """Where the host keys this source's SSH ops check are."""
        strict = known_hosts_file()
        if strict is not None:
            return Path(strict)
        host_port = ssh_host_port(self._source.url)
        if self._uses_git_cli() and host_port is not None:
            return host_key_record(self._repo_path.parent, *host_port)
        return libgit2_host_key_record(self._repo_path.parent)

    def _log_recorded_host_key(self, name: str) -> None:
        logger.info(
            "Recorded the SSH host key of {host} for {source_id} in {path}",
            host=name,
            source_id=self._source_id,
            path=self._host_key_file(),
        )

    @asynccontextmanager
    async def _noting_a_recorded_host_key(self):
        """Around a git command-line op: log a host key ssh recorded for the
        clone (trust on first use) during it, whatever its outcome."""
        host_port = ssh_host_port(self._source.url)
        if host_port is None or known_hosts_file() is not None:
            yield
            return
        record = host_key_record(self._repo_path.parent, *host_port)

        def _recorded() -> bool:
            try:
                return record.stat().st_size > 0
            except FileNotFoundError:
                return False

        before = await run_sync(_recorded)
        try:
            yield
        finally:
            if not before and await run_sync(_recorded):
                self._log_recorded_host_key(_known_hosts_name(*host_port))

    async def _prepare_libgit2_ssh(self) -> None:
        """Before a libgit2 op: its SSH host keys (see prepare_libgit2_ssh)."""
        recorded = await run_sync(
            prepare_libgit2_ssh, self._repo_path.parent, self._source.url
        )
        if recorded is not None:
            self._log_recorded_host_key(recorded)

    def _count_host_key_refusal(self, op: str, err: Exception) -> None:
        """The git host's SSH key was refused: counted, backed off (only a
        change on the host's side, or a reset of its record, fixes it), and
        logged with the file to reset."""
        metrics.increment(
            "opal_server.scopes.git_op_failures", tags={"op": op, "reason": "host_key"}
        )
        self._record_source_failure(err)
        path = self._host_key_file()
        refresh = (
            f"then refresh scope {self._scope_id} (POST "
            f"/scopes/{self._scope_id}/refresh), whose fetch records the new key"
        )
        host_port = ssh_host_port(self._source.url)
        try:
            trusted = _read_trusted_known_hosts() if host_port is not None else None
        except GitCliLocalError:
            trusted = None
        name = _known_hosts_name(*host_port).lower() if host_port is not None else ""
        listed = trusted is not None and bool(trusted.keys(name))
        if known_hosts_file() is not None:
            how = f"it is not in SCOPES_GIT_SSH_KNOWN_HOSTS ({path})"
        elif listed:
            how = (
                f"it is not one {trusted.path} lists for the host; if the host's key "
                "did change, update that file"
            )
        elif self._uses_git_cli():
            how = (
                f"it is not the one recorded in {path} for the host; if the "
                f"host's key did change, delete that file on each server, {refresh}"
            )
        else:
            how = (
                f"it is not one recorded in {path}; if the host's key did change, "
                f"delete the host's lines there on each server, {refresh}"
            )
        if not listed and trusted is not None and trusted.revoked(name):
            how += (
                f"; {trusted.path} marks keys of the host @revoked, which are refused"
            )
        logger.error(
            "Could not {op} {url} for scope {scope}: the git host's SSH key was "
            "refused, as {how}: {err}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            how=how,
            err=repr(err),
        )

    def _forget_url_credentials(self) -> None:
        """Once a clone or fetch of a source with credentials in its URL
        succeeded: the clone's remote keeps the URL without them
        (stored_remote_url), a clone libgit2 made, or one made before this,
        included. A config that cannot be written is logged and left; the
        next fetch tries again.

        Where the URL changes, the clone's reflogs go too, and are turned
        off, as a clone made now has them: libgit2 wrote ``clone: from
        <the URL>`` into them. OPAL reads none.
        """
        stored = stored_remote_url(self._source.url)
        if stored == self._source.url:
            return
        try:
            repo = Repository(str(self._repo_path))
            try:
                if repo.remotes[self._remote].url == stored:
                    return
                repo.remotes.set_url(self._remote, stored)
                repo.config[_REFLOGS_SETTING] = False
            finally:
                repo.free()
        except (KeyError, pygit2.GitError, OSError) as e:
            logger.warning(
                "Could not take the credentials out of {path}'s remote URL: {err!r}",
                path=self._repo_path,
                err=e,
            )
            return
        git_dir = self._repo_path / ".git"
        _set_reflogs_aside(git_dir)
        _remove_reflogs_set_aside(git_dir)

    async def _past_size_limit(self) -> Optional[CloneTooLargeError]:
        """Once a clone or fetch ended: the error for a clone past
        SCOPES_GIT_MAX_CLONE_BYTES (its git directory's size on disk), or
        None (within it, or no limit)."""
        limit = max_clone_bytes()
        if not limit:
            return None
        size = await run_sync(_tree_disk_bytes, self._repo_path / ".git")
        if size <= limit:
            return None
        return CloneTooLargeError(
            f"the clone takes {size} bytes, past SCOPES_GIT_MAX_CLONE_BYTES "
            f"({limit} bytes)"
        )

    async def _refuse_too_large(self, op: str, err: CloneTooLargeError) -> None:
        """A clone or fetch past SCOPES_GIT_MAX_CLONE_BYTES: counted with reason
        too_large, backed off, logged at ERROR naming the setting, and what is
        on disk of the clone removed when it is past the limit (a fetch libgit2
        stopped left the clone as it was)."""
        metrics.increment(
            "opal_server.scopes.git_op_failures", tags={"op": op, "reason": "too_large"}
        )
        self._record_source_failure(err)
        logger.error(
            "Could not {op} {url} for scope {scope}: {err}; raise "
            "OPAL_SCOPES_GIT_MAX_CLONE_BYTES to take it",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=str(err),
        )
        if await self._past_size_limit() is None:
            return
        GitPolicyFetcher.forget_repo(str(self._repo_path))
        try:
            removed = await run_sync(_rmtree_unless_locked, str(self._repo_path))
        except FileNotFoundError:
            return
        except OSError as e:
            logger.warning(
                "Failed to remove clone dir {path}: {err!r}",
                path=self._repo_path,
                err=e,
            )
            return
        if not removed:
            self._skip_locked_delete()

    def _skip_locked_delete(self) -> None:
        metrics.increment(
            "opal_server.scopes.git_op_skipped", tags={"reason": "clone_busy"}
        )
        logger.warning(
            "Not deleting {path} for scope {scope}: a git op of another process "
            "holds its lock",
            path=self._repo_path,
            scope=self._scope_id,
        )

    async def _clone(self):
        if self._tried_earlier_in_pass("clone"):
            return
        self._tried_in_this_pass("clone")
        if self._repo_path.exists():
            # A failed/interrupted clone leaves a partial dir;
            # clone_repository refuses a non-empty destination, which would
            # wedge every retry for this source.
            try:
                removed = await run_sync(_rmtree_unless_locked, str(self._repo_path))
            except FileNotFoundError:
                removed = True  # already gone — the intended end state
            except OSError as e:
                removed = True
                logger.warning(f"Failed to remove clone dir {self._repo_path}: {e!r}")
            if not removed:
                self._skip_locked_delete()
                return
            if self._repo_path.exists():
                # Part of it is left (a directory this server cannot read):
                # a clone into it would fail, and back the source off for a
                # fault of this server's.
                logger.error(
                    "Not cloning {url} for scope {scope}: {path} is still there "
                    "after a delete that failed; remove it, or make it removable "
                    "by this server",
                    url=redact_url(self._source.url),
                    scope=self._scope_id,
                    path=self._repo_path,
                )
                return
        logger.info(
            "Cloning repo at '{url}' to '{path}'",
            url=redact_url(self._source.url),
            path=self._repo_path,
        )
        # Same start-time rule as the fetch path above: the clone's
        # negotiation reflects remote state at clone START, so that is the
        # timestamp req_time comparisons need.
        clone_started = datetime.datetime.now()
        try:
            repo = await self._clone_repository()
        except ScopeSourceRefusedError as exc:
            self._count_refused_source("clone", exc)
        except GitCliBusyError as exc:
            self._skip_busy(exc)
        except GitCliLocalError as exc:
            self._count_local_failure("clone", exc)
        except (GitCliHostKeyError, HostKeyRefusedError) as exc:
            self._count_host_key_refusal("clone", exc)
        except CloneTooLargeError as exc:
            await self._refuse_too_large("clone", exc)
        except (pygit2.GitError, GitCliError, TimeoutError) as exc:
            metrics.increment(
                "opal_server.scopes.git_op_failures",
                tags={
                    "op": "clone",
                    # The distinction the log line cannot carry: a steady rate of
                    # timeouts against known-unreachable repos is expected after
                    # SCOPES_GIT_FETCH_TIMEOUT landed; a git_error is not.
                    "reason": "timeout"
                    if isinstance(exc, TimeoutError)
                    else "git_error",
                },
            )
            self._record_source_failure(exc)
            logger.error(
                "Could not clone repo at {url}: {err}",
                url=redact_url(self._source.url),
                err=repr(exc),
            )
        else:
            too_large = await self._past_size_limit()
            if too_large is not None:
                repo.free()
                await self._refuse_too_large("clone", too_large)
                return
            await run_sync(self._forget_url_credentials)
            logger.info(f"Clone completed: {redact_url(self._source.url)}")
            # Cleared on the awaited SUCCESS of the git op itself, before the
            # local bookkeeping below: the remote is demonstrably reachable, so
            # a later failure inside _notify_on_changes (a corrupt object
            # store, say) must not leave the source marked as unreachable.
            self._clear_source_backoff()
            # Cache the fresh handle so the next sync's _get_repo() reuses it
            # instead of reopening (or hitting a stale predecessor).
            GitPolicyFetcher.repos[str(self._repo_path)] = repo
            await self._record_clone_landed()
            # A reclone just downloaded current remote state — record it so
            # _fetched_after() doesn't force a redundant fetch next cycle.
            GitPolicyFetcher.repos_last_fetched[self._source_id] = clone_started
            await self._record_fetch(
                None, frozenset(), clone_started, _FetchOutcome.SUCCEEDED
            )
            try:
                await self._notify_on_changes(repo)
            finally:
                # A libgit2 clone's refs are each in a file of their own;
                # marked whether or not this scope's change check succeeded,
                # as after a fetch.
                await self._mark_repack_due()

    async def _record_clone_landed(self) -> None:
        """Record in the new clone's config that its clone finished
        (clone_says_it_landed).

        Not recorded (logged), a missing branch reads as a clone in
        progress for as long as what the clone holds says so.
        """
        config_path = str(self._repo_path / ".git" / "config")

        def _record() -> None:
            pygit2.Config(config_path)[_CLONED_KEY] = True

        try:
            await run_sync(_record)
        except (OSError, pygit2.GitError) as e:
            logger.warning(
                "Could not record in {path} that its clone finished: {err}",
                path=config_path,
                err=repr(e),
            )

    def _get_repo(self) -> Repository:
        path = str(self._repo_path)
        if path not in GitPolicyFetcher.repos:
            GitPolicyFetcher.repos[path] = Repository(path)
        return GitPolicyFetcher.repos[path]

    def _get_valid_repo(self) -> Repository:
        """The clone's repository, once it is known to be usable.

        Raises:
            _InvalidClone: pygit2 says the clone is not a repository or is
                corrupt (a pygit2.GitError), the object the branch names
                is gone, or the clone may hold what another scope's
                credentials fetched (clone_id_problem).
            OSError: the server could not read the clone (too many open
                files, a permission): pygit2 raises OSError for libgit2's
                OS errors, which say nothing about the clone.
        """
        problem = clone_id_problem(self._repo_path)
        if problem is not None:
            logger.warning(
                "Not using the scope clone {path}, which is cloned again: {problem}",
                path=self._repo_path,
                problem=problem,
            )
            raise _InvalidClone("unknown_id")
        try:
            repo = self._get_repo()
            RepoInterface.verify_found_repo_matches_remote(repo, self._source.url)
            # A clone can be discoverable yet unusable: refs and config
            # intact but the object store gutted (crash mid-gc, disk
            # corruption). A fetch then negotiates "up to date" against the
            # intact refs and downloads nothing, so without this check the
            # scope serves 500s forever with no self-heal. Validate that the
            # tracked branch's head object is actually readable FROM DISK:
            # the check must use a short-lived fresh handle, because the
            # cached warm handle keeps deleted pack files readable through
            # its open mmaps (unlink does not invalidate them) and would
            # report the object as present. Partial corruption deeper in
            # the tree is NOT caught here (that would need fsck-grade
            # checks).
            probe = Repository(str(self._repo_path))
            try:
                try:
                    ref = probe.lookup_reference(
                        f"refs/remotes/{self._remote}/{self._source.branch}"
                    )
                except KeyError, pygit2.InvalidSpecError, ValueError:
                    # Branch not fetched yet — the fetch path handles that.
                    # Nor one that cannot be a ref (an empty name, ``x~1``, a
                    # name too long for libgit2: ValueError): raised, it
                    # stopped the fetch of the clone, which the scope's
                    # siblings on it wait for in a sync pass.
                    return repo
                if probe.get(ref.target) is None:
                    _check_object_dirs_readable(
                        self._repo_path / ".git", str(ref.target)
                    )
                    logger.warning(
                        "Repo at {path} has refs but an unreadable object "
                        "store (missing head object) — treating as invalid",
                        path=self._repo_path,
                    )
                    raise _InvalidClone("missing_object")
                return repo
            finally:
                probe.free()
        except pygit2.GitError as e:
            logger.warning(
                "Invalid repo at {path}: {err}", path=self._repo_path, err=repr(e)
            )
            raise _InvalidClone("invalid") from None

    async def _should_fetch(
        self,
        repo: Repository,
        hinted_hash: Optional[str] = None,
        force_fetch: bool = False,
        req_time: datetime.datetime = None,
        pass_started: Optional[datetime.datetime] = None,
    ) -> bool:
        # A fetch stands in for this sync's own only if it asked for this
        # scope's branch (a fetch of every branch, or a clone, asks for all):
        # with the git command line a fetch may ask for other branches only.
        # One that reached the remote and failed counts once (_stood_in).
        branch = self._source.branch
        self._failed_stand_in_at = None
        if force_fetch:
            if req_time is not None and self._stood_in(branch, req_time):
                logger.debug(
                    "Repo was fetched after refresh request, override force_fetch with False"
                )
            else:
                return True  # must fetch

        if not RepoInterface.has_remote_branch(repo, branch, self._remote):
            if req_time is not None and self._stood_in(branch, req_time):
                # A fetch that started after this request already looked for
                # the branch, so a burst of requests for a branch the remote
                # does not have costs one fetch, not one per request.
                logger.debug(
                    "Target branch was not found in local clone, but the remote "
                    "was fetched after this request; not fetching again"
                )
                return False
            if (
                pass_started is not None
                and self._fetched_after(branch, pass_started) is not None
            ):
                # The same rule for the syncs of a pass (the boot preload
                # included): phase 1 fetches every clone, asking for every
                # branch the pass's scopes track on it, so the scopes of one
                # clone whose branches the remote lacks cost the pass that one
                # fetch, not one each. The next pass fetches again.
                logger.debug(
                    "Target branch was not found in local clone, but the remote "
                    "was fetched in this sync pass; not fetching again"
                )
                return False
            if self._tried_earlier_in_pass("fetch"):
                # A fetch of this pass that failed on this server (busy, a
                # local error, the zombie cap) left neither a fetch time nor
                # a backoff, and the pass tries each clone once.
                return False
            logger.info(
                "Target branch was not found in local clone, re-fetching the remote"
            )
            return True  # missing branch

        if hinted_hash is not None:
            try:
                _ = repo.revparse_single(hinted_hash)
                return False  # hinted commit was found, no need to fetch
            # InvalidSpecError: a hint that is no revision at all, taken for
            # one the clone does not have.
            except KeyError, pygit2.InvalidSpecError:
                logger.info(
                    "Hinted commit hash was not found in local clone, re-fetching the remote"
                )
                return True  # hinted commit was not found

        # by default, we try to avoid re-fetching the repo for performance
        return False

    def _stood_in(self, branch: str, t: datetime.datetime) -> bool:
        """Whether a fetch that asked for ``branch`` (or every branch), and
        reached the remote, started after ``t``: it stands in for this sync's
        own fetch.

        One that failed there is noted in _failed_stand_in_at, so that
        outside a pass this sync fetches once more
        (_sync_after_failed_stand_in): a failure counts only for its own
        sync.
        """
        attempt = self._attempt_after(branch, t)
        if attempt is None:
            return False
        if not attempt[1]:
            self._failed_stand_in_at = attempt[0]
        return True

    @property
    def local_branch_name(self) -> str:
        """The branch in the clone that holds the head this scope was last
        given: scopes/<scope id>, so that scopes on one branch keep theirs
        apart, or, for a scope id that cannot be in a ref name, scopes-hex/
        and the id's hex, which no scope id's own form can be."""
        branch_name_unescaped = f"scopes/{self._scope_id}"
        if reference_is_valid_name(branch_name_unescaped):
            return branch_name_unescaped
        return f"scopes-hex/{self._scope_id.encode().hex()}"

    async def _notify_on_changes(self, repo: Repository):
        # Get the latest commit hash of the target branch
        new_revision = RepoInterface.get_commit_hash(
            repo, self._source.branch, self._remote
        )
        if new_revision is None:
            self._report_missing_branch()
            return

        # Get the previous commit hash of the target branch
        local_branch = RepoInterface.get_local_branch(repo, self.local_branch_name)
        if local_branch is None:
            # First sync of a new branch (the first synced branch in this repo was set by the clone (see `checkout_branch`))
            old_revision = None
            local_branch = RepoInterface.create_local_branch_ref(
                repo, self.local_branch_name, self._remote, self._source.branch
            )
        else:
            old_revision = str(local_branch.target)

        await self.callbacks.on_update(old_revision, new_revision)

        # Bring forward local branch (a bit like "pull"), so we won't detect
        # changes again. Only when it moved: every pass checks every scope,
        # and a ref write costs several times more in a clone whose refs are
        # packed, as a git clone's are.
        if str(local_branch.target) != new_revision:
            local_branch.set_target(new_revision)

    def _report_missing_branch(self) -> None:
        """Log that the remote lacks this scope's branch: in a sync pass once
        per branch, since every scope naming it reports the same fetch.

        In a pass, only once a fetch or clone of the clone that asked for
        the branch succeeded in it: after one that failed the pass does not
        fetch the clone again, and has not reached the remote, so a branch
        the clone lacks says nothing about the remote. That is logged at
        DEBUG; the failure was logged where it happened. A branch that
        cannot be a ref no remote has, and no fetch asks for.
        """
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            if (
                self.branch_can_be_a_ref()
                and self._fetched_after(self._source.branch, sync_pass.started)
                is not True
            ):
                logger.debug(
                    "scope {scope}: target branch {branch} is not in the clone of "
                    "{url}, and no fetch of it in this sync pass reached the remote",
                    scope=self._scope_id,
                    branch=self._source.branch,
                    url=redact_url(self._source.url),
                )
                return
            key = (self._source_id, self._source.branch)
            if key in sync_pass.missing_branches_logged:
                logger.debug(
                    "scope {scope}: target branch {branch} is not on the remote "
                    "(already logged in this sync pass)",
                    scope=self._scope_id,
                    branch=self._source.branch,
                )
                return
            sync_pass.missing_branches_logged.add(key)
        logger.error(
            "Did not find target branch on remote: {branch} ({url})",
            branch=self._source.branch,
            url=redact_url(self._source.url),
        )

    def _get_current_branch_head(self) -> str:
        # Opened fresh per call instead of using the shared cached handle:
        # this runs on executor threads (run_sync(make_bundle) in the policy-
        # bundle route) and outside lock_source, where the cached handle can
        # be free()'d concurrently by a scope delete or invalid-repo recovery.
        # asyncio locks don't exclude executor threads — sharing the handle
        # here is a use-after-free. Same fresh-probe pattern as
        # _get_valid_repo's disk-truth check.
        problem = clone_id_problem(self._repo_path)
        if problem is not None:
            # Taken for a clone not made yet: the sync a held bundle request
            # asks for clones it again.
            raise CloneNotPopulatedError(
                f"The clone at {self._repo_path} is not served: {problem}"
            )
        repo = Repository(str(self._repo_path))
        try:
            # Resolve the branch ref inline rather than via
            # RepoInterface.get_commit_hash, which collapses BOTH failure modes
            # to None. On the serving path we must tell them apart:
            #   * KeyError  -> the branch ref genuinely does not exist: a
            #     PERMANENT misconfiguration (wrong/deleted branch). Surface it
            #     as BranchHeadNotFoundError -> the bundle route's 409
            #     "not retryable".
            #   * pygit2.GitError -> the ref is present but its object can't be
            #     resolved right now (object store transiently gutted by a
            #     concurrent re-clone/fetch). This is TRANSIENT and the sync
            #     path is already self-healing it, so let it propagate: the
            #     bundle route's own pygit2.GitError handler turns it into a
            #     retryable 503, instead of telling the client "not retryable"
            #     for a scope that will recover on its own.
            # pygit2's NotFoundError is both: a KeyError and a GitError, for
            # a missing ref and for a missing object alike. The ref tells
            # them apart.
            try:
                commit = remote_branch_commit(repo, self._remote, self._source.branch)
                head_commit_hash = str(commit.id)
            except KeyError:
                if RepoInterface.has_remote_branch(
                    repo, self._source.branch, self._remote
                ):
                    raise BranchHeadObjectMissingError(
                        f"{self._remote}/{self._source.branch} names a commit "
                        f"{self._repo_path} does not have"
                    ) from None
                # Split the KeyError by DISK STATE, not by the in-flight marker:
                # an empty remote-tracking namespace means the clone has not been
                # populated yet (transient), whereas siblings present but ours
                # missing means the configured branch is wrong (permanent).
                # A libgit2 clone writes its remote-tracking refs one at a
                # time, in place: until it has landed, a missing branch may
                # be one it has not written yet.
                # A clone that records its clone finished has landed, with
                # or without refs (an empty remote has none).
                git_dir = Path(repo.path)
                if not clone_says_it_landed(
                    git_dir
                ) and not self._has_remote_tracking_refs(git_dir):
                    raise CloneNotPopulatedError(
                        f"No refs/remotes/{self._remote}/* refs yet at {self._repo_path}"
                    )
                if not clone_landed(git_dir):
                    raise CloneNotPopulatedError(
                        f"The first clone or fetch of {self._repo_path} has not "
                        "finished"
                    )
                head_commit_hash = None
            except ValueError:
                # A branch that cannot be a ref (x~1, stored before PUT
                # refused such names): no fetch brings it, so it is missing
                # whatever the clone holds.
                head_commit_hash = None
        finally:
            free = getattr(repo, "free", None)
            if callable(free):
                free()
        if not head_commit_hash:
            # DEBUG: every caller reports the exception, and a held bundle
            # request may see this before its branch arrives.
            message = (
                "Could not find current branch head: "
                f"{self._remote}/{self._source.branch}"
            )
            logger.debug(message)
            raise BranchHeadNotFoundError(message)
        return head_commit_hash

    def _has_remote_tracking_refs(self, git_dir: Path) -> bool:
        """Whether the clone has any refs/remotes/<remote>/* ref, read from disk
        without listing every ref: a clone of a repository with tens of
        thousands of branches has as many ref files.

        A libgit2 clone writes its refs loose, so the first loose ref under the
        remote's ref directory answers; a branch directory left empty or a
        ``.lock`` file is not one. packed-refs is read only when there is none,
        and only until the first match.
        """
        directories = [git_dir / "refs" / "remotes" / self._remote]
        while directories:
            try:
                with os.scandir(directories.pop()) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            directories.append(Path(entry.path))
                        elif not entry.name.endswith(".lock"):
                            return True
            except FileNotFoundError, NotADirectoryError:
                pass
        needle = f" refs/remotes/{self._remote}/"
        try:
            with open(git_dir / "packed-refs", encoding="utf-8", errors="replace") as f:
                return any(needle in line for line in f)
        except FileNotFoundError:
            return False

    @property
    def clone_source_id(self) -> str:
        """The source id of this fetcher's source: the clone it reads."""
        return self._source_id

    @property
    def branch(self) -> str:
        return self._source.branch

    def branch_can_be_a_ref(self) -> bool:
        """Whether the scope's branch name can name a ref at all.

        One that cannot (``x~1``, say, or one whose remote-tracking ref is
        too long for libgit2) is never brought by a fetch, so a bundle
        request does not wait for it, and PUT /scopes refuses it.
        """
        return _can_be_a_branch(self._source.branch, self._remote)

    def has_branch_ref(self) -> bool:
        """Whether the clone has the scope's remote-tracking ref: one ref
        lookup, which is what a held bundle request polls before building a
        bundle. False when there is no clone (yet) either; make_bundle is what
        tells the reasons apart. Only for a branch that can be a ref
        (branch_can_be_a_ref): the lookup raises InvalidSpecError otherwise.

        A fresh handle, for the reason _get_current_branch_head gives.
        False for a clone that may hold what another scope's credentials
        fetched too (clone_id_problem), which the next sync clones
        again.
        """
        if clone_id_problem(self._repo_path) is not None:
            return False
        try:
            repo = Repository(str(self._repo_path))
        except pygit2.GitError:
            return False
        try:
            return RepoInterface.has_remote_branch(
                repo, self._source.branch, self._remote
            )
        finally:
            repo.free()

    @tracer.wrap("git_policy_fetcher.make_bundle")
    def make_bundle(self, base_hash: Optional[str] = None) -> PolicyBundle:
        if not self.branch_can_be_a_ref():
            # No fetch brings such a branch (x~1, stored before PUT refused
            # them), whatever the clone holds, or whether it exists at all:
            # with libgit2's shards it may hash to a clone no other scope
            # made. The 409 of a missing branch, never a 503 to retry.
            raise BranchHeadNotFoundError(
                "Could not find current branch head: "
                f"{self._remote}/{self._source.branch} cannot be a ref"
            )
        # Closed on the way out: the persistent `git cat-file` processes an
        # open Repo keeps would otherwise live until the garbage collector
        # breaks its reference cycle, and hold every pack they read open,
        # including the ones a repack has since deleted, whose disk is then
        # not freed.
        with Repo(str(self._repo_path)) as repo:
            bundle_maker = BundleMaker(
                repo,
                {Path(p) for p in self._source.directories},
                extensions=self._source.extensions,
                root_manifest_path=self._source.manifest,
                bundle_ignore=self._source.bundle_ignore,
            )
            current_head_commit = repo.commit(self._get_current_branch_head())
            base_commit = diff_base_commit(repo, base_hash, current_head_commit)
            if base_commit is None:
                if base_hash:
                    logger.info(
                        "Scope {scope_id}: base_hash is not the full hash of a "
                        "commit in the history of the scope's branch; serving "
                        "the full policy bundle",
                        scope_id=self._scope_id,
                    )
                return bundle_maker.make_bundle(current_head_commit)
            return bundle_maker.make_diff_bundle(base_commit, current_head_commit)

    @staticmethod
    def repo_hash(url: str) -> str:
        """The part of a source id that names its repository for a source
        without credentials (or any source with
        SCOPES_GIT_CLONE_PER_CREDENTIALS off): the sha256 of the URL as the
        scope writes it.

        A source with credentials has its own (source_id).
        """
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    @staticmethod
    def repo_source_ids(url: str) -> List[str]:
        """The source ids of every clone of the repository at ``url`` that
        sources without credentials use (repo_hash): one per index below
        clone_shards()."""
        base = GitPolicyFetcher.repo_hash(url)
        return [f"{base}-{index}" for index in range(clone_shards())]

    @staticmethod
    def source_id(source: GitPolicyScopeSource) -> str:
        """The id of the clone ``source`` is fetched into: its directory's name
        in git_sources, and the key of its fetch state and backoff.

        Sources on one URL share a clone only when their credentials are
        the same, or when they have none (_credentials_fingerprint), so
        no scope is served or fetches into a clone another scope's
        credentials made. An id of a source without credentials, or of
        any source with SCOPES_GIT_CLONE_PER_CREDENTIALS off, is the
        URL's alone, as in earlier releases. The branch picks one of
        clone_shards() clones: one with the git command-line fetch,
        SCOPES_REPO_CLONES_SHARDS with libgit2.
        """
        fingerprint = _credentials_fingerprint(source.url, source.auth)
        key = source.url if fingerprint is None else f"{source.url}\n{fingerprint}"
        base = hashlib.sha256(key.encode("utf-8")).hexdigest()
        shards = clone_shards()
        index = hashlib.sha256(source.branch.encode("utf-8")).digest()[0] % shards
        return f"{base}-{index}"

    @staticmethod
    def base_dir(base_dir: Path) -> Path:
        return base_dir / "git_sources"

    @staticmethod
    def repo_clone_path(base_dir: Path, source: GitPolicyScopeSource) -> Path:
        return GitPolicyFetcher.base_dir(base_dir) / GitPolicyFetcher.source_id(source)

    @staticmethod
    def forget_repo(path: str) -> None:
        """Drop the cached repository for a clone path and release its handles.

        The cached ``pygit2.Repository`` keeps OS file descriptors and mmapped
        pack indexes open; without this, a deleted scope's repo pins memory and
        inodes for the lifetime of the process even after the clone is removed.
        ``Repository.free()`` is called only when available (the pinned pygit2
        always has it; the guard defends against test doubles and future API
        changes); otherwise the dropped reference is reclaimed by GC.
        """
        repo = GitPolicyFetcher.repos.pop(path, None)
        if repo is None:
            return
        free = getattr(repo, "free", None)
        if callable(free):
            try:
                free()
            except Exception as e:
                logger.warning(
                    f"pygit2 Repository.free() failed for {path}: {e!r}; "
                    "relying on GC to release the handles"
                )

    @staticmethod
    def reset_caches() -> None:
        """Free and drop every cached repo handle, lock, and timestamp.

        Called in the gunicorn master after preload and before fork so
        no fetcher state is inherited by workers. A forked worker that
        inherited a handle for a scope it never syncs (sync is leader-
        only) could never purge it — the fleet-wide purge broadcast only
        reaches workers whose broadcaster reader is running — so it
        would pin that handle for life. Workers re-open handles lazily
        from the on-disk clones (preserved). Inherited repo_locks are
        asyncio.Locks bound to the master's event loop and meaningless
        post-fork regardless.

        A source whose git op is still in flight (lingering past its
        timeout on a daemon thread) is skipped: its handle is only
        dropped from the cache, never free()'d, since the pool thread
        may still be reading from it — free()'ing it here would be a
        use-after-free. GC reclaims it once the blocking call actually
        returns.

        ``source_backoff`` is deliberately NOT cleared. It holds no handles,
        no fds and no loop-bound objects, so none of the reasons above apply —
        and the preload this runs after is exactly where a dead repo's clone
        failures are discovered. Letting the forked leader inherit them is
        the point when a periodic pass follows: otherwise the leader starts
        by re-hammering the same unreachable repos, which is the boot storm the
        backoff exists to collapse. (When no periodic pass follows,
        ScopesPolicyWatcherTask.start() drops the inherited entries itself, so
        the one boot sync still attempts every source once.)
        ``_reset_git_executor_after_fork`` leaves it alone for the same
        reason.
        """
        for path in list(GitPolicyFetcher.repos):
            source_id = os.path.basename(path.rstrip("/"))
            if git_op_in_flight(source_id):
                # Still in use on a pool thread — drop the reference, never free
                # (free()'ing a handle a daemon thread holds is a use-after-free).
                # GC reclaims it once the blocking call returns. Mirrors
                # purge_local_memory's guard.
                GitPolicyFetcher.repos.pop(path, None)
                continue
            GitPolicyFetcher.forget_repo(path)
        GitPolicyFetcher.repos.clear()
        GitPolicyFetcher.repos_last_fetched.clear()
        GitPolicyFetcher.pending_branches.clear()
        GitPolicyFetcher.branch_attempts.clear()
        GitPolicyFetcher.repo_locks.clear()


# --- SSH host keys of the libgit2 fetch ----------------------------------------
#
# libgit2 checks an SSH host's key against <its home>/.ssh/known_hosts, its home
# being one for the whole process. With SCOPES_GIT_SSH_KNOWN_HOSTS unset (trust
# on first use) the home is this directory of the clones' directory. Its record
# (libgit2_host_key_record) holds, per host and port, every key ssh-keyscan read
# from the host the first time, and its known_hosts is made again before each op
# from that record and the server user's known_hosts as it is then. With the
# setting set, the home is the "strict" directory in it, whose known_hosts is a
# link to the configured file.
LIBGIT2_HOME = ".libgit2-home"
_LIBGIT2_STRICT_HOME = "strict"
_LIBGIT2_RECORD = "recorded_known_hosts"
_KEYSCAN_TYPES = "ed25519,ecdsa,rsa"
_KEYSCAN_CONNECT_SECONDS = 10
_KEYSCAN_TIMEOUT_SECONDS = 60
_KEYSCAN_STDERR_TAIL_CHARS = 300
# libgit2's home is one for the whole process: set by one thread at a time.
_libgit2_home_lock = threading.Lock()
# The known_hosts libgit2 reads is made by one thread of the process at a time;
# the file lock beside it orders the processes.
_libgit2_known_hosts_lock = threading.Lock()
# One ssh-keyscan at a time per host and port in this process; the file lock
# beside the known_hosts orders the writes of processes.
_keyscan_locks: Dict[Tuple[str, int], threading.Lock] = {}
_keyscan_locks_lock = threading.Lock()


def libgit2_known_hosts(clones_dir: Path) -> Path:
    """The known_hosts file libgit2 checks SSH host keys against for the clones
    in ``clones_dir``; absolute, as libgit2's home must be."""
    home = Path(os.path.abspath(clones_dir)) / LIBGIT2_HOME
    if known_hosts_file() is not None:
        home = home / _LIBGIT2_STRICT_HOME
    return home / ".ssh" / "known_hosts"


def libgit2_host_key_record(clones_dir: Path) -> Path:
    """The SSH host keys libgit2's ops on the clones in ``clones_dir`` trusted
    on first use: one file for all of them, with, per host and port, each key
    ssh-keyscan read from the host the first time. libgit2 reads it through
    libgit2_known_hosts, made from it before each op."""
    return Path(os.path.abspath(clones_dir)) / LIBGIT2_HOME / ".ssh" / _LIBGIT2_RECORD


def _known_hosts_name(host: str, port: int) -> str:
    """How known_hosts (and ssh-keyscan) names ``host`` on ``port``."""
    return host if port == 22 else f"[{host}]:{port}"


@dataclass(frozen=True)
class _KnownHostsLine:
    """One line of a known_hosts file: its marker (``@revoked``,
    ``@cert-authority`` or none), its host field and its key (type and
    data)."""

    marker: str
    hosts: str
    key: str


def _known_hosts_lines(data: bytes) -> List[_KnownHostsLine]:
    """The lines of a known_hosts file, whatever bytes it holds (names and keys
    are ASCII; a comment need not be); comments and lines with no key left
    out."""
    lines = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        marker = ""
        if fields[0].startswith("@"):
            marker, fields = fields[0], fields[1:]
        if len(fields) < 3:
            continue
        lines.append(_KnownHostsLine(marker, fields[0], f"{fields[1]} {fields[2]}"))
    return lines


def _host_pattern_matches(pattern: str, name: str) -> bool:
    regex = "".join(
        ".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern
    )
    return re.fullmatch(regex, name, re.DOTALL) is not None


def _field_names(field: str, name: str) -> bool:
    """Whether a known_hosts host field names ``name`` (a known_hosts name, in
    lower case), as ssh reads the field: a hashed name (``|1|salt|hash``), or
    comma-separated patterns in which ``*`` and ``?`` match, and a matching
    ``!pattern`` means no match."""
    if field.startswith("|"):
        parts = field.split("|")
        if len(parts) != 4 or parts[1] != "1":
            return False
        try:
            salt = base64.b64decode(parts[2], validate=True)
            digest = base64.b64decode(parts[3], validate=True)
        except binascii.Error, ValueError:
            return False
        mine = hmac.new(salt, name.encode("utf-8"), hashlib.sha1).digest()
        return hmac.compare_digest(mine, digest)
    named = False
    for pattern in field.lower().split(","):
        negated = pattern.startswith("!")
        if _host_pattern_matches(pattern[1:] if negated else pattern, name):
            if negated:
                return False
            named = True
    return named


@dataclass(frozen=True)
class _TrustedKnownHosts:
    """The server user's known_hosts (git_cli.trusted_known_hosts) as it is
    now."""

    path: str
    lines: List[_KnownHostsLine]

    def revoked(self, name: str) -> Set[str]:
        """The keys it marks @revoked for ``name`` (a known_hosts name, in
        lower case)."""
        return {
            line.key
            for line in self.lines
            if line.marker == "@revoked" and _field_names(line.hosts, name)
        }

    def keys(self, name: str) -> List[str]:
        """The keys it lists for ``name`` (a known_hosts name, in lower case),
        less those it revokes for it; @cert-authority lines are not used
        (libgit2 checks no certificate)."""
        revoked = self.revoked(name)
        return [
            line.key
            for line in self.lines
            if not line.marker
            and _field_names(line.hosts, name)
            and line.key not in revoked
        ]


def _read_trusted_known_hosts() -> Optional[_TrustedKnownHosts]:
    """The server user's known_hosts as it is now; None when there is none to
    read (git_cli.trusted_known_hosts).

    Raises:
        GitCliLocalError: the file is there but cannot be read: it may name
            the host, so no scan stands in for it.
    """
    path = git_cli.trusted_known_hosts()
    if path is None:
        return None
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise GitCliLocalError(
            128,
            f"fatal: cannot read {path}, which lists the SSH host keys trusted for "
            f"the hosts it names: {e}",
        ) from None
    return _TrustedKnownHosts(path, _known_hosts_lines(data))


def _recorded_keys(record: Path) -> List[Tuple[str, str]]:
    """The (name, key) of each line of libgit2's record that names one host."""
    try:
        data = record.read_bytes()
    except FileNotFoundError:
        return []
    return [
        (line.hosts, line.key)
        for line in _known_hosts_lines(data)
        if not line.marker and "," not in line.hosts and not line.hosts.startswith("|")
    ]


def _names_host(record: Path, name: str) -> bool:
    return any(recorded == name for recorded, _ in _recorded_keys(record))


def _write_libgit2_known_hosts(
    known_hosts: Path,
    record: Path,
    trusted: Optional[_TrustedKnownHosts],
    name: str,
) -> None:
    """Make the known_hosts libgit2 reads: for each host it names by now, the
    record names, or ``name``, the keys the server user's known_hosts lists for
    the host if it lists any, else those recorded for it, either less those
    that file revokes. Each host as libgit2 looks it up, one per line. Replaced
    in one step, and only when it changes, so that an op of another thread or
    process reading it meanwhile finds its own host's lines either way.

    Raises:
        OSError: it could not be written.
    """
    lock_path = known_hosts.with_name(f"{known_hosts.name}.lock")
    with _libgit2_known_hosts_lock, open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            current = known_hosts.read_bytes().decode("utf-8", errors="replace")
        except FileNotFoundError:
            current = ""
        recorded = _recorded_keys(record)
        names = [line.hosts for line in _known_hosts_lines(current.encode())]
        names += [recorded_name for recorded_name, _ in recorded] + [name]
        text = ""
        for host in dict.fromkeys(names):
            keys = trusted.keys(host.lower()) if trusted is not None else []
            if not keys:
                revoked = trusted.revoked(host.lower()) if trusted is not None else ()
                keys = [k for n, k in recorded if n == host and k not in revoked]
            text += "".join(f"{host} {key}\n" for key in dict.fromkeys(keys))
        if text == current:
            return
        new = known_hosts.with_name(f"{known_hosts.name}.{secrets.token_hex(4)}")
        new.write_text(text)
        os.replace(new, known_hosts)


def _point_libgit2_home_at(known_hosts: Path) -> None:
    """Make ``known_hosts``'s directory (0700) and its home libgit2's."""
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    home = str(known_hosts.parent.parent)
    if pygit2.settings.homedir != home:
        pygit2.settings.homedir = home


def _link_strict_known_hosts(link: Path, target: str) -> None:
    """``link`` a link to ``target``, replaced in one step when it points
    elsewhere, so libgit2 reads the configured file as it is on each op."""
    if os.path.islink(link) and os.readlink(link) == target:
        return
    new = link.with_name(f"{link.name}.{secrets.token_hex(4)}")
    os.symlink(target, new)
    os.replace(new, link)


def _keyscan_lock(host: str, port: int) -> threading.Lock:
    with _keyscan_locks_lock:
        return _keyscan_locks.setdefault((host.lower(), port), threading.Lock())


def _keyscan(host: str, port: int) -> List[str]:
    """The host's key lines, as ssh-keyscan reads them, named as libgit2 looks
    the host up: as the URL writes it (ssh-keyscan writes it in lower case).

    Raises:
        GitCliLocalError: there is no ssh-keyscan, or it cannot run.
        TimeoutError: it ran past _KEYSCAN_TIMEOUT_SECONDS.
        pygit2.GitError: it read no key from the host.
    """
    keyscan = shutil.which("ssh-keyscan")
    if keyscan is None:
        raise GitCliLocalError(
            127,
            "fatal: there is no ssh-keyscan on PATH, which records an SSH host's "
            "key for libgit2 the first time",
        )
    name = _known_hosts_name(host, port)
    argv = [
        keyscan,
        "-T",
        str(_KEYSCAN_CONNECT_SECONDS),
        "-p",
        str(port),
        "-t",
        _KEYSCAN_TYPES,
        "--",
        host,
    ]
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=_KEYSCAN_TIMEOUT_SECONDS,
            env={"PATH": os.environ.get("PATH", "")},
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(
            f"ssh-keyscan of {name} ran past {_KEYSCAN_TIMEOUT_SECONDS} seconds"
        ) from None
    except (OSError, subprocess.SubprocessError) as e:
        raise GitCliLocalError(127, f"fatal: ssh-keyscan failed: {e}") from None
    scanned = _known_hosts_name(host.lower(), port)
    keys = []
    for line in done.stdout.splitlines():
        fields = line.split(maxsplit=1)
        # The one host asked for, alone: a line that names others too would
        # record its keys for them.
        if len(fields) == 2 and "," not in fields[0] and fields[0].lower() == scanned:
            keys.append(f"{name} {fields[1]}")
    if not keys:
        said = redact_sensitive_text(done.stderr.strip())[-_KEYSCAN_STDERR_TAIL_CHARS:]
        raise pygit2.GitError(
            f"ssh-keyscan read no SSH host key from {name}"
            + (f": {said}" if said else "")
        )
    return keys


def _append_unless_named(record: Path, name: str, keys: List[str]) -> bool:
    """Append ``keys`` to libgit2's ``record`` unless it names ``name`` by now
    (an op of another process recorded it), under the file lock beside it, each
    on a line of its own; whether it did."""
    lock_path = record.with_name(f"{record.name}.lock")
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _names_host(record, name):
            return False
        with open(record, "a+") as f:
            end = f.seek(0, os.SEEK_END)
            newline = ""
            if end > 0:
                f.seek(end - 1)
                newline = "" if f.read(1) == "\n" else "\n"
            f.write(newline + "".join(f"{key}\n" for key in keys))
    return True


def prepare_libgit2_ssh(clones_dir: Path, url: str) -> Optional[str]:
    """Before a libgit2 op on ``url``, an SSH source's: point libgit2's home at
    the known_hosts of ``clones_dir`` and, with host keys trusted on first use,
    record the host's keys (libgit2_host_key_record) if they are not yet, then
    make that known_hosts again (_write_libgit2_known_hosts). Nothing for
    another source.

    A host the server user's known_hosts names (git_cli.trusted_known_hosts)
    is checked against the keys that file lists as it is now: it is neither
    scanned nor recorded. Only one ssh-keyscan of a host and port runs at a
    time in the process; an op on another host, or on one recorded already,
    does not wait for it.

    Returns:
        The host's known_hosts name, when its keys were recorded now.

    Raises:
        ScopeSourceRefusedError: the host holds a character known_hosts
            reads as a list of hosts or a pattern (POLICY_REPO_URL's too,
            which check_stored_source does not check).
        GitCliLocalError: SCOPES_GIT_SSH_KNOWN_HOSTS cannot be read, nor
            can the server user's known_hosts (_read_trusted_known_hosts), the home
            cannot be set up, or there is no ssh-keyscan.
        TimeoutError: ssh-keyscan ran past its bound.
        pygit2.GitError: ssh-keyscan read no key from the host.
    """
    host_port = ssh_host_port(url)
    if host_port is None:
        return None
    if holds_host_pattern(host_port[0]):
        raise ScopeSourceRefusedError(f"the source's URL {HOST_PATTERN_PROBLEM}")
    known_hosts = libgit2_known_hosts(clones_dir)
    strict = known_hosts_file()
    name = _known_hosts_name(*host_port)
    try:
        with _libgit2_home_lock:
            _point_libgit2_home_at(known_hosts)
            if strict is not None:
                problem = known_hosts_problem()
                if problem is not None:
                    raise GitCliLocalError(128, f"fatal: {problem}")
                _link_strict_known_hosts(known_hosts, strict)
        if strict is not None:
            return None
        record = libgit2_host_key_record(clones_dir)
        trusted = _read_trusted_known_hosts()
        recorded_now = None
        # A host the server user's known_hosts lists keys for is not scanned,
        # nor recorded: the file is read again before each op.
        if (trusted is None or not trusted.keys(name.lower())) and not _names_host(
            record, name
        ):
            with _keyscan_lock(*host_port):
                if not _names_host(record, name):
                    keys = _keyscan(*host_port)
                    if _append_unless_named(record, name, keys):
                        recorded_now = name
        _write_libgit2_known_hosts(known_hosts, record, trusted, name)
        return recorded_now
    except TimeoutError:
        raise
    except OSError as e:
        raise GitCliLocalError(
            128, f"fatal: cannot set up libgit2's SSH host keys: {e}"
        ) from None


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _authority(url: str) -> Tuple[str, str]:
    """The scheme and the host[:port] of ``url``, both lowercased and without
    any user or password, as written: an IPv6 host may come with or without its
    brackets."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        return "", ""
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
    return scheme.lower(), authority.lower()


def _is_ipv6(text: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False


def _bracketed(authority: str) -> Optional[str]:
    """``authority`` with an IPv6 host in brackets, as libgit2 leaves them out
    of the URL it asks credentials for; None when that cannot be told: the
    address with a port (``2001:db8::1`` on 8080) and an address on the
    scheme's port (``2001:db8::1:8080``) read the same."""
    if authority.startswith("[") or authority.count(":") < 2:
        return authority
    head, _, tail = authority.rpartition(":")
    with_port = tail.isdigit() and int(tail) <= 65535 and _is_ipv6(head)
    whole = _is_ipv6(authority)
    if with_port and whole:
        return None
    if with_port:
        return f"[{head}]:{tail}"
    return f"[{authority}]" if whole else None


def _authority_form(host: str, port: Optional[int]) -> str:
    """How a URL writes ``host`` and ``port`` (None: none written)."""
    written = f"[{host}]" if ":" in host else host
    return written if port is None else f"{written}:{port}"


def _gives_credentials_over_http(source: GitPolicyScopeSource) -> bool:
    """Whether ``source`` is an http(s) one with credentials: a token, a user
    and password, or a user or password in its URL."""
    scheme, _ = _authority(source.url)
    if scheme not in _DEFAULT_PORTS:
        return False
    if isinstance(source.auth, (GitHubTokenAuthData, UserPassAuthData)):
        return True
    return stored_remote_url(source.url) != source.url


def _asks_for_the_source(source_url: str, asked_url: str) -> bool:
    """Whether libgit2 asks credentials for ``asked_url`` on the source's own
    server.

    As the git command line's credential helper answers: the source's
    host (any case) and port, a port its scheme implies counting as
    written, over the source's scheme or, for an http source, https
    (where a redirect to https on its host takes libgit2). libgit2 1.9.5
    and later ask with the URL that asks, after a redirect, and leave a
    default port and an IPv6 host's brackets out of it: an IPv6 host
    whose port cannot be told from its address that way is no source's.
    Users and passwords in either URL do not count.
    """
    try:
        source = urlsplit(source_url)
        source_port = source.port
    except ValueError:
        return False
    source_scheme = source.scheme.lower()
    asked_scheme, asked = _authority(asked_url)
    if asked_scheme != source_scheme and (source_scheme, asked_scheme) != (
        "http",
        "https",
    ):
        return False
    host = source.hostname or ""
    if source_port == _DEFAULT_PORTS.get(source_scheme):
        source_port = None
    forms = {_authority_form(host, source_port)}
    if source_port is None:
        forms.add(_authority_form(host, _DEFAULT_PORTS.get(asked_scheme)))
    return bool(host) and _bracketed(asked) in forms


class GitCallback(RemoteCallbacks):
    def __init__(self, source: GitPolicyScopeSource, clones_dir: Optional[Path] = None):
        super().__init__()
        self._source = source
        self._fetch_options = None
        # For SCOPES_GIT_MIN_FREE_BYTES: where the clone goes, and when its
        # filesystem's free space was last read (time.monotonic()).
        self._clones_dir = clones_dir
        self._disk_read_at: Optional[float] = None
        # For SCOPES_GIT_MAX_TOTAL_CLONE_BYTES: what the clones took as the
        # op's download began.
        self._clones_at_start: Optional[int] = None

    @property
    def fetch_options(self):
        return self._fetch_options

    def transfer_progress(self, stats) -> None:
        """Stop a clone or fetch whose download passes
        SCOPES_GIT_MAX_CLONE_BYTES, or that leaves the clones' filesystem with
        less free space than SCOPES_GIT_MIN_FREE_BYTES, read at most every
        _DISK_READ_SECONDS (libgit2 aborts the op on the raise).

        Raises:
            CloneTooLargeError: it passed the size.
            LowDiskSpaceError: it took the disk below the floor.
        """
        limit = max_clone_bytes()
        if limit and stats.received_bytes > limit:
            raise CloneTooLargeError(
                f"the download passed SCOPES_GIT_MAX_CLONE_BYTES ({limit} bytes)"
            )
        if self._clones_dir is None:
            return
        budget = max_total_clone_bytes()
        if budget:
            if self._clones_at_start is None:
                self._clones_at_start = clones_total(self._clones_dir)
            if self._clones_at_start + stats.received_bytes >= budget:
                problem = total_problem(self._clones_dir, stats.received_bytes)
                if problem is not None:
                    raise LowDiskSpaceError(problem)
        now = time.monotonic()
        if self._disk_read_at is not None and now - self._disk_read_at < (
            _DISK_READ_SECONDS
        ):
            return
        self._disk_read_at = now
        problem = low_disk_problem(self._clones_dir)
        if problem is not None:
            raise LowDiskSpaceError(problem)

    def certificate_check(self, certificate: None, valid: bool, host: bytes) -> bool:
        """The verdict of libgit2: for an SSH source, on the host's key against the
        known_hosts prepare_libgit2_ssh points it at; for another source, on
        its TLS certificate (or on an SSH key no record names).

        Raises:
            HostKeyRefusedError: the host's SSH key is not in that file.
        """
        if ssh_host_port(self._source.url) is None:
            # libgit2's verdict: for TLS what pygit2 does without this
            # callback; for an SSH connection of a URL that names no host
            # here, a refusal (nothing recorded it).
            return bool(valid)
        if not valid:
            raise HostKeyRefusedError(
                f"the SSH host key of {host.decode(errors='replace')} is not the "
                "one known for it"
            )
        return True

    @fetch_options.setter
    def fetch_options(self, options) -> None:
        """Pygit2 sets this to the libgit2 fetch options of the clone or fetch
        these callbacks are for, before it runs it.

        They follow no HTTP redirect to another host
        (GIT_REMOTE_REDIRECT_NONE), where libgit2 follows one on the
        first request by default, with SCOPES_GIT_ALLOWED_HOSTS set, for
        an http(s) source whose redirects OPAL would check
        (checks_redirects), which libgit2 fetches only where git cannot
        be pinned, and for an http(s) source with a token or a user and
        password, which the fetcher clones and fetches with git anyway
        (GitPolicyFetcher._uses_git_cli).
        """
        self._clones_at_start = None
        if (
            follow_no_redirects(self._source.url)
            or checks_redirects(self._source.url)
            or _gives_credentials_over_http(self._source)
        ):
            options.follow_redirects = libgit2.GIT_REMOTE_REDIRECT_NONE
        self._fetch_options = options

    def credentials(
        self,
        url: str,
        username_from_url: Optional[str],
        allowed_types: CredentialType,
    ) -> Union[KeypairFromMemory, UserPass, Username]:
        """The source's credentials for libgit2's request for ``url``.

        An SSH key goes to any SSH request, for the URL's user, else the
        source's username (which libgit2 first asks for alone, when the URL
        names no user). For an http(s) source, or an http(s) request, the
        source's token (as user ``git``) or its user and password go only to
        its own server (see _asks_for_the_source), and only as a user and
        password: libgit2 names the URL that asks here, after a redirect
        too.

        Raises:
            CredentialsNotGivenError: such a request for another server, or
                one the source has no token or user and password for; or
                auth the source cannot use for its URL
                (git_cli.source_auth_problem, which the fetcher checks before
                libgit2 starts too).
        """
        problem = source_auth_problem(self._source.url, self._source.auth)
        if problem is not None:
            raise CredentialsNotGivenError(problem)
        if isinstance(self._source.auth, SSHAuthData):
            auth = cast(SSHAuthData, self._source.auth)
            username = username_from_url or auth.username
            if allowed_types == CredentialType.USERNAME:
                return Username(username)
            ssh_key = dict(
                username=username,
                pubkey=auth.public_key or "",
                privkey=auth.private_key,
                passphrase="",
            )
            return KeypairFromMemory(**ssh_key)
        asked_scheme, asked = _authority(url)
        source_scheme, _ = _authority(self._source.url)
        if _DEFAULT_PORTS.keys() & {asked_scheme, source_scheme}:
            if _bracketed(asked) is None:
                raise CredentialsNotGivenError(
                    f"no credentials for {asked_scheme}://{asked}: libgit2 names "
                    "this IPv6 host and its port in a way that reads as another "
                    "address too; use the git command line for this source"
                )
            if not _asks_for_the_source(self._source.url, url):
                raise CredentialsNotGivenError(
                    f"no credentials for {asked_scheme}://{asked}: it is not the "
                    "source's own server"
                )
            if not isinstance(
                self._source.auth, (GitHubTokenAuthData, UserPassAuthData)
            ) or not (allowed_types & CredentialType.USERPASS_PLAINTEXT):
                raise CredentialsNotGivenError(
                    f"{asked_scheme}://{asked} asks for credentials the source "
                    "has none of"
                )
        if isinstance(self._source.auth, GitHubTokenAuthData):
            auth = cast(GitHubTokenAuthData, self._source.auth)

            return UserPass(username="git", password=auth.token)
        if isinstance(self._source.auth, UserPassAuthData):
            return UserPass(
                username=self._source.auth.username,
                password=self._source.auth.password,
            )

        return Username(username_from_url)


def _syncs_in_batch(source_id: str) -> int:
    """How many syncs wait in the clone's batch (pending_branches), for the
    line of the fetch that takes it."""
    return sum(GitPolicyFetcher.pending_branches.get(source_id, {}).values())


def _fetch_asks(
    fetcher: GitPolicyFetcher,
    requested: Optional[FrozenSet[str]],
    taken: FrozenSet[str],
) -> str:
    """Which branches a fetch asks for, as its rollout line says it: how many
    by name, or every branch and why."""
    if requested is not None:
        return f"{len(requested)} branches by name"
    if not git_cli_enabled():
        # A source git fetches whatever the setting (_uses_git_cli) fetches
        # every branch too, as in 0.10.0.
        if fetcher._uses_git_cli():
            return "every branch (OPAL_SCOPES_GIT_FETCH_WITH_CLI off)"
        return "every branch (libgit2)"
    most = opal_server_config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES
    if most <= 0:
        return "every branch (OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES=0)"
    names = set(taken) | {fetcher.branch}
    sync_pass = _running_sync_pass()
    if sync_pass is not None:
        names |= set(sync_pass.tracked_branches.get(fetcher.clone_source_id, ()))
    branches = [name for name in names if _can_be_a_branch(name, fetcher._remote)]
    if not branches:
        return "every branch (no tracked branch can be a ref)"
    return (
        f"every branch ({len(branches)} tracked, "
        f"OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES={most})"
    )


def _log_rollout_fetch(
    fetcher: GitPolicyFetcher,
    requested: Optional[FrozenSet[str]],
    taken: FrozenSet[str],
    *,
    joined: int,
    cold_start: bool,
) -> None:
    """One INFO line per fetch a sync pass makes, and per fetch the sync of a
    client with no policy makes (lines for the 0.10 rollout, see the monitoring
    docs): the source, which branches the fetch asks for, and how many syncs of
    the clone's batch it fetches for."""
    logger.info(
        (
            "Cold-start fetching {url} ({source_id}) for a client with no policy"
            if cold_start
            else "Sync pass fetching {url} ({source_id})"
        )
        + ": {asked}, with {joined} syncs from the clone's batch",
        url=redact_url(fetcher._source.url),
        source_id=fetcher.clone_source_id,
        asked=_fetch_asks(fetcher, requested, taken),
        joined=joined,
    )
