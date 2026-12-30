import asyncio
import base64
import binascii
import datetime as dt
import errno
import fcntl
import hashlib
import hmac
import inspect
import itertools
import json
import math
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import threading
import time
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import thread as cf_thread
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, cast, override

import pygit2
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
from ddtrace.trace import tracer
from git import Commit as GitCommit
from git import Repo
from git.exc import GitCommandError
from opal_common.async_utils import run_sync
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.git_utils.kill_leftovers import (
    PACK_TEMP_PREFIXES,
    killed_by_signal,
    remove_kill_leftovers,
)
from opal_common.git_utils.process_group import stop_group, watched_argv
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    SSHAuthData,
    UserPassAuthData,
)
from opal_server import git_cli, source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    CloneTooLargeError,
    GitCliBusyError,
    GitCliError,
    GitCliHostKeyError,
    GitCliLocalError,
    GitCliLookupError,
    GitCliRefusedSourceError,
    LowDiskSpaceError,
    RepackMode,
    cli_clone,
    cli_fetch,
    cli_list_branches,
    clone_id_problem,
    clone_timeout,
    host_key_record,
    known_hosts_file,
    max_clone_bytes,
    measure_clone,
    no_room_beside,
    no_room_without,
    refuse_low_disk,
    ssh_host_port,
    stored_remote_url,
)
from opal_server.scopes.source_url import (
    HostLookupError,
    PrivateAddressRefusedError,
    ResolvedHosts,
    ScopeSourceRefusedError,
    check_stored_source,
    is_policy_repo_url,
    source_host,
)
from opal_server.source_trouble import TroubleKind
from pygit2 import Repository, discover_repository, reference_is_valid_name

if TYPE_CHECKING:
    import queue
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Collection,
        Generator,
        Iterable,
        Mapping,
        Sequence,
    )
    from collections.abc import Set as AbstractSet
    from typing import SupportsFloat

    from opal_common.schemas.policy import PolicyBundle

# Busy keys (source ids) of the git ops in flight in this process: a clone or
# fetch (run_git_cli_op) until git has been stopped and its clone cleaned up,
# past its timeout included, and a repack (run_in_git_executor) until its call
# returns on its thread. Guarded by a lock because a repack's key is cleared on
# that thread and the fork handler resets the set. Used to keep one git op at a
# time on a clone.
_git_busy: set[str] = set()
_git_busy_lock = threading.Lock()
# A wait for an op to be gone: the waiting event loop, and the future it awaits.
_OpGoneWaiter = tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]
# What waits for a source's git op to leave flight (wait_for_git_op_gone):
# source id -> its waiters. Guarded by _git_busy_lock: an op of
# run_in_git_executor leaves flight on its own thread.
_op_gone_waiters: dict[str, list[_OpGoneWaiter]] = {}
# How long each op in flight may live (busy key -> seconds; 0 or less, or not
# finite: no bound): a git command-line op its cli_op_bound, an op on a thread
# of run_in_git_executor its timeout. A sync waiting for it waits that long
# (fetch_and_notify_on_changes). Guarded by _git_busy_lock.
_git_op_bounds: dict[str, float] = {}


class GitConcurrencyLimitExceededError(RuntimeError):
    """Raised when in-flight (live + zombie) git ops reach SCOPES_GIT_MAX_ZOMBIES."""


class GitHostShareExceededError(GitConcurrencyLimitExceededError):
    """Raised for a clone or fetch of a source whose host has used up its share of timeouts.

    Raised for a clone or fetch of a source whose host has taken its
    SCOPES_GIT_HOST_SHARE of timed-out ops while another of its ops is in
    flight.
    """


class GitScopeOpInFlightError(GitConcurrencyLimitExceededError):
    """Raised for a clone or fetch of a scope that has one alive already.

    Raised for a clone or fetch of a scope that has one alive already, past
    its timeout or not, whatever its source: a scope never has more than
    one.
    """


class SourceLookupTimeoutError(TimeoutError):
    """Raised when a source's check before its clone or fetch ran past its timeout.

    The check of a source's URL before its clone or fetch, the lookup of its
    host name included, ran past SCOPES_GIT_FETCH_TIMEOUT; nothing ran.

    A TimeoutError, so the op counts, logs and backs off as one.
    """


class CloneNotPopulatedError(ValueError):
    """Raised for a clone whose first clone or fetch has not populated it yet.

    This clone has not been populated yet: the remote-tracking namespace
    is EMPTY (no refs/remotes/<remote>/* at all), or its first clone or fetch
    has not finished (clone_landed).

    Distinct from BranchHeadNotFoundError, which means a populated clone
    lacks the configured branch: a misconfiguration, or a branch pushed after
    the clone's last fetch (see that class). This is transient by
    construction: git clones into a ``.<source id>.clone-*`` directory
    beside the final path, which is renamed into place once complete. Until
    then the final path does not exist, or a damaged clone is there: the
    bundle route raises this for a missing final path, and for what cannot
    be read from the damaged clone, while such a directory sits beside it
    (git_cli.clone_under_way). A clone an earlier
    release made in place with libgit2 had no remote refs, then some of
    them, written one at a time, until it ended.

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


class _InvalidCloneError(Exception):
    """The clone is not a repository, is corrupt, or is not to be served: clone it again.

    ``reason`` tags opal_server.scopes.clone_deletions. With ``unknown_id`` nobody may be served
    from it. With any other the scopes on its branches that can be read still are.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _check_object_dirs_readable(git_dir: Path, oid: str) -> None:
    """Raise PermissionError when a directory libgit2 reads an object from cannot be listed.

    Raise PermissionError when this process cannot list a directory libgit2
    reads ``oid`` from: objects/, its loose fan-out directory, objects/pack.

    libgit2 reads an object in a directory it cannot list as not found, which
    says nothing about the clone. A fan-out or pack directory that is not
    there is no fault: the object lives elsewhere.
    """
    objects = git_dir / "objects"
    for directory in (objects, objects / oid[:2], objects / "pack"):
        try:
            is_dir = stat.S_ISDIR(directory.stat().st_mode)
        except FileNotFoundError:
            continue
        if is_dir and not os.access(directory, os.R_OK | os.X_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(directory))


def _check_object_dirs_openable(git_dir: Path) -> None:
    """Raise OSError when the clone's object directories cannot be opened for want of an fd.

    Raise OSError (EMFILE, ENFILE) when this process cannot open the
    clone's objects/ or objects/pack directory for want of a file descriptor.

    libgit2 reads an object in a pack it cannot open as not found, which
    then says nothing about the clone. Any other error opening them (a
    directory that is not there, say) says nothing about descriptors and is
    left to the read of the object.
    """
    objects = git_dir / "objects"
    for directory in (objects, objects / "pack"):
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as e:
            if e.errno in (errno.EMFILE, errno.ENFILE):
                raise
            continue
        os.close(fd)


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
    """Raised when the clone has the branch's ref but not the commit it names.

    The clone has the branch's remote-tracking ref but not the commit it
    names: an object store gutted under it (a crash mid-gc, a corrupt disk).

    A pygit2.GitError, so the bundle route answers the retryable 503. A sync
    of the scope finds the commit gone and puts a new clone in the place of
    this one, which the route asks for (scopes/api.py).
    """


class GitRepackError(RuntimeError):
    """Raised when git repack, or a ref step of a repack, failed on a scope clone.

    ``git repack`` on a scope clone exited non-zero, or ``command``, the git
    pack-refs or git config of a run of the ref steps alone, failed: exited
    non-zero, or for git pack-refs exited 0 and left refs in files of their own
    (``returncode`` 0).

    ``stderr_tail`` is the end of what git wrote to stderr (the ``fatal:``
    line comes last), capped so a chatty failure cannot flood the log line
    that reports it.
    """

    def __init__(self, returncode: int, stderr_tail: str, *, command: str = "git repack") -> None:
        message = f"{command} exited with status {returncode}"
        super().__init__(f"{message}: {stderr_tail}" if stderr_tail else message)
        self.returncode = returncode
        self.stderr_tail = stderr_tail


class GitRepackIncompleteError(RuntimeError):
    """Raised when git repack exited 0 but did not merge the clone's earlier packs.

    A full repack (``git repack -a -d``) exited 0, yet more than one of the
    packs the clone held before it started is still there; or a geometric one
    did (``git repack --geometric``, which keeps the large packs), yet what is
    still there of the packs and loose objects from before it would mark the
    clone due again: SCOPES_GIT_REPACK_PACK_LIMIT packs, or
    _LOOSE_OBJECTS_REPACK_LIMIT loose objects.

    A full repack replaces every pack it started with by one, and a
    geometric one leaves fewer than its limit, so the exit status is
    not to be believed: a ``waitpid(-1)`` elsewhere in this process (a
    SIGCHLD reaper) reaps git first, and subprocess then reads exit 0 for
    whatever git really did. Treated as a failed repack. Only packs that
    were there when git started count, by name: a fetch in another process
    (the preload's lingering one in the gunicorn master, a worker that just
    lost the leadership) can land a pack while git runs, and the next
    repack merges it. One of those names may remain, when the merged pack
    hashes to the name of a pack git started with and renames over it. Only
    packs with an index count: a ``.pack`` without its ``.idx`` is no pack
    to git or pygit2.

    That fetch can also land its pack BEFORE git lists the packs, and move
    its ref only after pack-objects has read the refs. Its objects are then
    in a pack git replaces, reachable from no ref git saw, while the ref
    update succeeds because they are still on disk. Without ``-k`` git
    deletes that pack and with it the only copy of the commit the ref now
    names: the clone is left with a dangling ref, ``_get_valid_repo`` finds
    the head object missing, and the whole repository is cloned
    again. With ``-k`` such objects are copied into the new pack, so a
    repack never deletes an object, and git still leaves a single pack. A
    geometric repack copies every object of the packs it merges, whatever
    reaches them, and leaves the other packs as they are.
    """

    def __init__(self, packs: int, *, loose: int = 0) -> None:
        remain = f"{packs} packs" + (f" and about {loose} loose objects" if loose else "")
        super().__init__(f"git repack exited 0 but {remain} remain")
        self.packs = packs
        self.loose = loose


class GitNotFoundError(FileNotFoundError):
    """There is no ``git`` on PATH to repack a scope clone with.

    Its own class because the sync reads it as "git is not installed" and
    stops repacking for the life of the process: any other
    FileNotFoundError out of a repack (a clone or clones dir that vanished)
    says nothing about the image and must not do that.
    """


_zombie_cap_logged = False
_non_daemon_workers_logged = False
# The positional arguments of concurrent.futures.thread._worker that
# _DaemonThreadPoolExecutor passes.
_WORKER_ARGS = 3


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """A ``ThreadPoolExecutor`` whose worker threads are daemon threads.

    A blocking call on such a thread (a host name lookup that never returns,
    a read of a clone on a volume that hangs) can stay blocked well past its
    timeout. With the stdlib's non-daemon workers, ``concurrent.futures``'
    atexit handler would ``join()`` such a thread and hang interpreter
    shutdown. Daemon workers let the process exit promptly.

    Only thread creation is customised, mirroring CPython 3.14's
    ``_adjust_thread_count``. If a future CPython changes the internals we rely
    on, we fall back to the stdlib (non-daemon) behaviour, and say so once.
    """

    @override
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
            self._stdlib_adjust_thread_count()
            return
        try:
            if len(inspect.signature(worker).parameters) != _WORKER_ARGS:
                self._stdlib_adjust_thread_count()
                return
        except TypeError, ValueError:
            self._stdlib_adjust_thread_count()
            return
        # If idle threads are available, don't spin up new ones.
        if self._idle_semaphore.acquire(timeout=0):
            return

        # The queue holds the work items and the None that wakes a worker to
        # exit, which typeshed's element type leaves out.
        def weakref_cb(_: object, q: queue.SimpleQueue[Any] = self._work_queue) -> None:
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = f"{self._thread_name_prefix or self}_{num_threads:d}"
            t = threading.Thread(
                name=thread_name,
                target=worker,
                args=(
                    weakref.ref(self, weakref_cb),
                    self._create_worker_context(),
                    self._work_queue,
                ),
                daemon=True,
            )
            t.start()
            # A set at run time; typeshed types it as a read-only AbstractSet.
            cast("set[threading.Thread]", self._threads).add(t)
            # Deliberately NOT registered in ``cf_thread._threads_queues``:
            # the stdlib's ``_python_exit`` atexit handler iterates that global
            # and ``join()``s every thread in it regardless of ``daemon=True``,
            # which would block interpreter shutdown on a lingering (timed-out)
            # git call — the exact "stuck on an offline repo" hang this class
            # exists to avoid, relocated to shutdown/restart. Normal shutdown
            # uses ``self._threads`` + queue sentinels and is unaffected.

    def _stdlib_adjust_thread_count(self) -> None:
        global _non_daemon_workers_logged  # noqa: PLW0603  # module state the tests use by name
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
    """Reset the git executor's state in the child after a fork.

    after_in_child fork handler: _git_busy_lock is held on entry (the paired
    'before' handler acquired it and the child inherits it LOCKED). Reinit it in
    place FIRST (dropping it without a matching acquire — re-acquiring would
    deadlock), then mutate _git_busy directly (child is single-threaded here).
    """
    global _git_busy_lock, _repack_lock  # noqa: PLW0603  # module state the tests use by name
    global _sync_passes_in_flight  # noqa: PLW0603  # module state the tests use by name
    global _host_ops_generation  # noqa: PLW0603  # module state the tests use by name
    global _source_lookups  # noqa: PLW0603  # module state the tests use by name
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
    _scope_op_bounds.clear()
    _scope_op_starts.clear()
    _git_op_bounds.clear()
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
        with suppress(OSError):
            os.close(fd)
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


def _mark_git_op_started(key: str, bound: float | None = None) -> None:
    with _git_busy_lock:
        _git_busy.add(key)
        if bound is not None:
            _git_op_bounds[key] = bound
        count = len(_git_busy)
    _emit_git_ops_in_flight(count)


def _mark_git_op_done(key: str) -> None:
    global _zombie_cap_logged  # noqa: PLW0603  # module state the tests use by name
    with _git_busy_lock:
        _git_busy.discard(key)
        _git_op_bounds.pop(key, None)
        count = len(_git_busy)
        waiters = _op_gone_waiters.pop(key, [])
        if _zombie_cap_logged and len(_git_busy) < opal_server_config.SCOPES_GIT_MAX_ZOMBIES:
            _zombie_cap_logged = False
    _emit_git_ops_in_flight(count)
    if waiters:
        _wake_op_gone_waiters(waiters, f"the git op on {key}")


def _wake_op_gone_waiters(waiters: list[_OpGoneWaiter], what: str) -> None:
    """Resolve the waiters of an op that is gone, each on its own loop.

    Resolve, each on its own loop, the waiters of an op that is gone (taken
    out of their dict under _git_busy_lock); ``what`` names the op for the
    log.
    """
    for loop, gone in waiters:
        try:
            loop.call_soon_threadsafe(_resolve_op_gone, gone)
        except RuntimeError:
            # The waiter's loop has closed, and nothing awaits the future.
            logger.debug("A waiter for {what} outlived its loop", what=what)


def _resolve_op_gone(gone: asyncio.Future[None]) -> None:
    if not gone.done():
        gone.set_result(None)


async def _wait_until_op_gone(
    waiters: dict[str, list[_OpGoneWaiter]],
    key: str,
    alive: Callable[[], bool],
    timeout: float,  # noqa: ASYNC109  # returns False at the deadline rather than raising
) -> bool:
    """Wait up to ``timeout`` seconds for an op to be gone.

    Wait up to ``timeout`` seconds for the op that ``alive`` (read under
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


async def wait_for_git_op_gone(
    key: str,
    timeout: float,  # noqa: ASYNC109  # returns False at the deadline rather than raising
) -> bool:
    """Wait up to ``timeout`` seconds for the git op of ``key`` to leave flight.

    Wait up to ``timeout`` seconds for the git op of ``key`` in flight in
    this process to leave flight (git_op_in_flight).

    An op of run_in_git_executor leaves flight once its call returns on its
    thread, past its timeout included; a git op (run_git_cli_op) once git
    has been stopped and its clone cleaned up.

    Returns:
        True at once when no op of ``key`` is in flight, True once it leaves
        flight, False after ``timeout`` seconds with it still in flight.
    """
    return await _wait_until_op_gone(_op_gone_waiters, key, lambda: key in _git_busy, timeout)


async def wait_for_scope_op_gone(
    scope: str,
    timeout: float,  # noqa: ASYNC109  # returns False at the deadline rather than raising
) -> bool:
    """Wait up to ``timeout`` seconds for the clone or fetch of ``scope`` to be gone.

    Wait up to ``timeout`` seconds for the clone or fetch of ``scope`` alive
    in this process (see _HostOp: one at most) to be gone.

    It is gone when wait_for_git_op_gone's op would leave flight: once git
    has been stopped and its clone cleaned up.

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


# Written to a scope clone's config once its clone call returned: whatever
# the clone holds (no branch at all, from an empty remote), it has landed.
_CLONED_KEY = "opal.cloned"


def clone_says_it_landed(git_dir: Path) -> bool:
    """Whether a scope clone's config records that its clone finished (_CLONED_KEY).

    A config that cannot be read records nothing.
    """
    try:
        config = pygit2.Config(str(git_dir / "config"))
        return _CLONED_KEY in config and config.get_bool(_CLONED_KEY)
    except OSError, pygit2.GitError:
        return False


def clone_landed(git_dir: Path) -> bool:
    """Return whether a scope clone's first clone or fetch has finished.

    Whether a scope clone's first clone or fetch has finished, read from
    disk, so every worker reads the same.

    A clone this server made records it in its config once the clone call
    returned (clone_says_it_landed). For a clone made before that, what it
    holds tells: a git clone is put in place complete, with its refs
    packed; an earlier release's libgit2 cloned in place, creating an empty
    FETCH_HEAD before it wrote the first remote-tracking ref, then writing
    them one at a time, and checked out the branch (writing the index) only
    once every ref was written; its fetch filled FETCH_HEAD once its refs
    were written.
    So such a clone has landed once it has an index, a packed-refs file (a
    git clone, or any clone since its refs were packed) or a FETCH_HEAD
    with content. A FETCH_HEAD that cannot be read reads as empty.

    Args:
        git_dir: The clone's git directory (``<clone>/.git``).
    """
    if clone_says_it_landed(git_dir):
        return True
    try:
        fetch_head = (git_dir / "FETCH_HEAD").stat()
    except OSError:
        fetched = False
    else:
        fetched = stat.S_ISREG(fetch_head.st_mode) and fetch_head.st_size > 0
    return fetched or (git_dir / "index").is_file() or (git_dir / "packed-refs").is_file()


def _served_clone_problem(repo_path: Path) -> str | None:
    """Return clone_id_problem for the calls that serve a clone.

    clone_id_problem for the calls that serve a clone: a marker the server
    cannot read for a reason of its own (an OSError: too many open files, a
    permission) is answered as for a clone that is not served yet. A sync
    tells the two apart, and keeps the clone (_get_valid_repo).
    """
    try:
        return clone_id_problem(repo_path)
    except OSError as e:
        return f"its {git_cli.CLONE_ID_MARKER} cannot be read: {e!r}"


def git_op_bound(key: str) -> float | None:
    """Return how long the git op of ``key`` in flight in this process may live.

    How long the git op of ``key`` in flight in this process may live (see
    _git_op_bounds); None when none is in flight or it was started without
    a bound.
    """
    with _git_busy_lock:
        return _git_op_bounds.get(key)


def scope_op_bound(scope: str) -> float | None:
    """Return how long the clone or fetch of ``scope`` alive in this process may live.

    How long the clone or fetch of ``scope`` alive in this process may live
    once it has its git slot (its cli_op_bound); None when it has none alive
    or it was started without a bound.
    """
    with _git_busy_lock:
        return _scope_op_bounds.get(scope)


async def wait_for_scope_op_end(scope: str, bound: float) -> bool:
    """Wait for the clone or fetch of ``scope`` alive in this process to be gone.

    Wait for the clone or fetch of ``scope`` alive in this process to be
    gone: as long as it waits for its git slot, then up to ``bound`` seconds
    from when it took the slot, or from this call if it had it already.

    Returns:
        True at once when the scope has no op alive, True once it is gone,
        False once it outlived ``bound``.
    """
    called = time.monotonic()
    while True:
        with _git_busy_lock:
            started = _scope_op_starts.get(scope)
        if started is None:
            wait = bound
        else:
            wait = max(0.0, max(called, started) + bound - time.monotonic())
        if await wait_for_scope_op_gone(scope, wait):
            return True
        if started is not None:
            return False


def git_op_in_flight(key: str) -> bool:
    """Return whether a git op for ``key`` is still in flight.

    True while a git op for ``key`` is still in flight: a git op until git
    has been stopped and its clone cleaned up, past its timeout included, an
    op of run_in_git_executor until its call returns on its thread.
    """
    with _git_busy_lock:
        return key in _git_busy


def drain_git_ops(timeout: float) -> bool:
    """Block up to `timeout`s for all in-flight git ops to finish.

    Returns True if drained, False if the timeout elapsed with ops still in
    flight. Called once the preload's event loop has ended, when a clone or
    fetch has left flight already; what it can find is a call still running
    on a thread of run_in_git_executor (a repack), which is left running,
    its handles left alone by reset_caches's in-flight guard. timeout<=0 =
    don't wait. A git command-line op still being stopped counts as in
    flight.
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
    """Return whether this process holds, waits for or runs a git op on the source.

    Whether a task of this process holds or waits for the source's
    lock_source, or a git op of it is still in flight (git_op_in_flight).
    """
    lock = GitPolicyFetcher.repo_locks.get(source_id)
    return git_op_in_flight(source_id) or (lock is not None and _lock_is_busy(lock))


def git_busy_count() -> int:
    """Return the number of scope git ops in flight in this process.

    Number of scope git ops in flight in this process (git_op_in_flight),
    timed-out ones not yet gone included.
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
    kind: TroubleKind = TroubleKind.UNREACHABLE


# The exponent is clamped here rather than left to grow with the failure count.
# `2.0 ** (n-1)` raises OverflowError once the exponent passes ~1023 — from
# inside the except clause that is handling the git failure. With a 10s base,
# 2**64 * 10s is ~5.8e12 years: the clamp changes no reachable outcome, it
# only keeps a very old dead source from raising instead of being skipped.
_MAX_BACKOFF_DOUBLINGS = 64

# Past this delay a source is, for practical purposes, abandoned until an
# explicit refresh/PUT or a process restart — worth one WARNING when crossed.
_BACKOFF_ABANDONED_SECONDS = 24 * 3600.0


def _finite_positive_or_zero(value: object) -> float:
    """Read a config number as a positive finite float, else 0.0.

    Confi parses the environment at import, so a non-numeric value fails the
    process at startup and never reaches this; what this covers is a value
    assigned to the config object at runtime, plus `nan`/`inf`, which parse
    cleanly, start the process, and are not durations anyone meant to set.
    """
    try:
        # Any value: float() raises TypeError for one it cannot read.
        f = float(cast("SupportsFloat", value))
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


def _repack_timeout_or_default(value: object) -> float:
    """``value`` as a positive finite number of seconds, else the default.

    Unlike run_in_git_executor's timeout, 0 does NOT mean "no limit": a
    repack holds the clone's sync lock, so an unbounded one would stall
    every scope on that clone behind a stuck git process. 0, negative,
    nan and inf all fall back to the default, and a value over a day is
    capped at a day (logged once).
    """
    global _repack_timeout_cap_logged  # noqa: PLW0603  # module state the tests use by name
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
        live = sum(1 for e in GitPolicyFetcher.source_backoff.values() if e.next_attempt_at > now)
    metrics.gauge(
        "opal_server.scopes.sources_in_backoff",
        live,
        tags={"pid": str(os.getpid())},
    )


# Public name for callers outside this module (the per-pass emission in
# scopes/service.py); the underscore-prefixed one stays for in-module use.
emit_sources_in_backoff = _emit_sources_in_backoff


# What git, or the remote through it, prints for the causes of a failed fetch
# or clone that _git_error_cause tells apart. Each host words them its own
# way; these are the words of git itself, GitHub, GitLab and Bitbucket.
_HOST_MOVED_RE = re.compile(r"\bmoved\b[^\n]*\bhost\b", re.IGNORECASE)
_KEY_REJECTED_RE = re.compile(
    r"permission denied \(publickey|authentication failed|could not read (?:username|password)"
    r"|invalid username or password|returned error: 40[13]\b",
    re.IGNORECASE,
)
_REPO_NOT_FOUND_RE = re.compile(
    r"repository not found|repository '[^'\n]*' (?:not found|does not exist)"
    r"|does not appear to be a git repository|project you were looking for could not be found"
    r"|returned error: 404\b",
    re.IGNORECASE,
)


def _git_error_cause(err: BaseException) -> str:
    """Return the ``cause`` tag of a git_op_failures with reason git_error.

    Read from what git printed, credentials redacted: ``host_moved`` (the git
    host moved its SSH host, as Bitbucket's ``bitbucket.org`` did),
    ``key_rejected`` (the remote refused the source's SSH key or its
    credentials), ``repo_not_found`` (no such repository, or none the
    credentials may read), else ``other``.
    """
    text = str(err)
    if _HOST_MOVED_RE.search(text):
        return "host_moved"
    if _KEY_REJECTED_RE.search(text):
        return "key_rejected"
    if _REPO_NOT_FOUND_RE.search(text):
        return "repo_not_found"
    return "other"


# The reason of a failure on this server's own side in GitPolicyFetcher.failures_logged.
_LOCAL_FAILURE = "local"

# A source that keeps failing for one reason has its failure logged at ERROR again
# this long after the last time (GitPolicyFetcher._level_of_failure).
_FAILURE_LOGGED_AGAIN_AFTER = 3600.0

# The user of an SSH URL, which redact_url masks as it does every user of a URL.
_SSH_USER_RE = re.compile(r"\A((?:git\+)?ssh://)[^/@:?#]*@", re.IGNORECASE)


class _LoggedFailure(NamedTuple):
    """A source's failure, as last logged at ERROR."""

    # "timeout", the cause of a git error (_git_error_cause), or _LOCAL_FAILURE.
    reason: str
    # time.monotonic() then.
    at: float


def _holds_a_secret(url: str) -> bool:
    """Whether redact_url masks more of ``url`` than the user of an SSH URL, which is no secret."""
    url = _SSH_USER_RE.sub(r"\1", url)
    return redact_url(url) != url


# The failures of a source whose log line keeps its level on every try, unlike a
# timeout's and a git error's (GitPolicyFetcher._failure_log_level).
_FAILURES_LOGGED_EVERY_TIME = (
    CloneTooLargeError,
    GitCliHostKeyError,
    GitCliRefusedSourceError,
    ScopeSourceRefusedError,
)


def trouble_kind(err: BaseException) -> TroubleKind:
    """Whether a clone or fetch that failed may work when tried again, or needs a repair first."""
    if isinstance(err, _FAILURES_LOGGED_EVERY_TIME):
        return TroubleKind.NO_ACCESS
    if not isinstance(err, TimeoutError) and _git_error_cause(err) != "other":
        return TroubleKind.NO_ACCESS
    return TroubleKind.UNREACHABLE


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
    """Return whether SCOPES_GIT_RECLONE_HUNG_ON_START is on."""
    return bool(opal_server_config.SCOPES_GIT_RECLONE_HUNG_ON_START)


def hung_marker_dir(repo_path: Path) -> Path:
    """Return the directory of hung-op markers beside a clone.

    The directory of hung-op markers beside a clone, never inside it: a
    clone that hangs may not have a .git yet, and deleting the clone must not
    delete its markers.

    Each hung op writes its own file in it, so one op that returns never
    clears another's.
    """
    return repo_path.parent / f"{repo_path.name}{_HUNG_MARKER_SUFFIX}"


def _hung_marker_name() -> str:
    """This op's own marker file name: host, pid, a per-process sequence and a random part."""
    return f"{_HUNG_MARKER_HOST}-{os.getpid()}-{next(_hung_marker_seq)}-{secrets.token_hex(4)}"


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


def _start_marker_thread(target: Callable[..., object], *args: Any, what: str, path: Path) -> None:
    """Run marker housekeeping on a daemon thread of its own.

    Never raises: at the process's thread limit (most likely while many
    timed-out git threads linger) the start fails, and that must not
    replace the git op's own outcome. The markers then stay as they
    are until a later op's housekeeping. what and path say, in the
    warning, which clone lost what.
    """
    try:
        threading.Thread(target=target, args=args, name="opal-git-hung-marker", daemon=True).start()
    except RuntimeError as e:
        logger.warning(
            "Could not start a thread to {what} {path}: {err}",
            what=what,
            path=path,
            err=repr(e),
        )


def clear_hung_markers(markers: Path) -> None:
    """Remove a source's hung-op markers after a successful fetch or clone.

    After a successful fetch or clone of this source, by any process: the
    clone works, so whatever hang the markers recorded no longer calls for a
    fresh clone.

    Not tied to the setting, so markers left while it was on cannot
    outlive a later good fetch. Blocking: an op's hung-op marker
    (_HungOpMarker) runs it on a thread of its own. Never raises.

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
    """Run git_cli.sweep_clone_leftovers for the scope clones under BASE_DIR.

    git_cli.sweep_clone_leftovers for the scope clones under BASE_DIR: for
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
    live_source_ids: AbstractSet[str] | None,
    required_source_ids: AbstractSet[str] = frozenset(),
) -> int:
    """Delete every scope clone with a hung-op marker; return how many were deleted.

    Delete every scope clone with a hung-op marker, left by a git op that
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
            "Not checking scope clones for hung git ops: a repack holds the lock on {root}",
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
    live_source_ids: AbstractSet[str] | None,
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
    hung = _hung_source_ids(root, names, clones)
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
        GitPolicyFetcher.repo_hash(url) for url in opal_server_config.SCOPES_READY_REQUIRED_REPOS
    }
    deleted = 0
    for source_id in hung:
        clone = root / source_id
        is_required = source_id in required_source_ids or _repo_of(source_id) in required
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


def _hung_source_ids(root: Path, names: list[str], clones: set[str]) -> list[str]:
    """Return the source ids among ``names`` with at least one hung-op marker.

    Removes the markers of a clone that is gone (the scope was deleted), and a
    marker directory left empty (every op returned). A marker directory that
    cannot be read is logged and passed over.
    """
    hung: list[str] = []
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
    return hung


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


def _consume_future_result(fut: asyncio.Future[Any]) -> None:
    # A future left running after its awaiter timed out is never awaited again;
    # retrieve its outcome so asyncio doesn't log "exception never retrieved".
    if not fut.cancelled():
        with suppress(Exception):
            fut.exception()


class HostReserveSemaphore:
    """A semaphore for scope git work on one event loop that keeps a reserve for other hosts.

    A semaphore of ``slots`` slots, for scope git work on one event loop,
    that keeps a reserve for other source hosts (SCOPES_GIT_MAX_WORKERS, and
    the threads that build change notifications).

    Once it has been asked for slots by ops of more than one source host (or
    from the start, with ``several_hosts``), the ops of one host hold at most
    ``per_host`` of them, at least 1 (by default all but a tenth,
    ``slots - max(1, slots // 10)``, so with one slot nothing is held back);
    a host's further ops wait while other hosts' ops take the slots left.
    Hosts are counted as SCOPES_GIT_HOST_SHARE counts them: an op
    names its hosts (its source's host name first, then the addresses that
    name was checked at) and waits while any of them holds its cap. Only the
    first, the name, tells hosts seen apart, so one name at many addresses
    is one host. An op that names none (POLICY_REPO_URL's, a repack) is no
    host and is never held back.

    Slots go to the ops in the order they asked, but for an op held back by
    one of its hosts: it keeps its place while ops of other hosts pass it,
    and no op passes an earlier one that names a host it names, so a host's
    ops start in the order they asked. Used on its own loop only.
    """

    def __init__(
        self,
        slots: int,
        *,
        several_hosts: bool = False,
        per_host: int | None = None,
    ) -> None:
        slots = max(1, slots)
        self._free = slots
        if per_host is None:
            per_host = slots - max(1, slots // 10)
        self._per_host = max(1, per_host)
        # Per host, the slots its ops hold.
        self._held: dict[str, int] = {}
        # (hosts, future) of each op waiting for a slot, in the order they
        # asked; a future is done here only once its op was cancelled, and
        # that op's acquire takes it out.
        self._waiting: list[tuple[tuple[str, ...], asyncio.Future[None]]] = []
        self._first_host: str | None = None
        self._several_hosts = several_hosts

    def locked(self) -> bool:
        """Whether no slot is free."""
        return self._free == 0

    async def acquire(self, hosts: Sequence[str] = ()) -> None:
        """Wait for a slot for an op of ``hosts``; release it with the same ``hosts``."""
        hosts = tuple(dict.fromkeys(hosts))
        if hosts and not self._several_hosts:
            if self._first_host is None:
                self._first_host = hosts[0]
            elif hosts[0] != self._first_host:
                self._several_hosts = True
        given = cast("asyncio.Future[None]", asyncio.get_running_loop().create_future())
        entry = (hosts, given)
        self._waiting.append(entry)
        self._hand_out()
        try:
            await given
        except BaseException:
            if given.done() and not given.cancelled():
                # Given a slot just as it was cancelled: pass the slot on.
                self.release(hosts)
            else:
                self._waiting.remove(entry)
                self._hand_out()
            raise

    def release(self, hosts: Sequence[str] = ()) -> None:
        """Give back the slot an op of ``hosts`` acquired."""
        for host in dict.fromkeys(hosts):
            left = self._held[host] - 1
            if left:
                self._held[host] = left
            else:
                del self._held[host]
        self._free += 1
        self._hand_out()

    @asynccontextmanager
    async def held(self, hosts: Sequence[str] = ()) -> AsyncGenerator[None]:
        """A slot for an op of ``hosts`` for the length of the block."""
        await self.acquire(hosts)
        try:
            yield
        finally:
            self.release(hosts)

    def _at_cap(self, hosts: tuple[str, ...]) -> bool:
        return self._several_hosts and any(
            self._held.get(host, 0) >= self._per_host for host in hosts
        )

    def _hand_out(self) -> None:
        """Give the free slots to the ops waiting that may take one."""
        if not self._free:
            return
        waiting, self._waiting = self._waiting, []
        passed: set[str] = set()
        for entry in waiting:
            hosts, given = entry
            if given.done():
                self._waiting.append(entry)
                continue
            if self._free and passed.isdisjoint(hosts) and not self._at_cap(hosts):
                self._free -= 1
                for host in hosts:
                    self._held[host] = self._held.get(host, 0) + 1
                given.set_result(None)
                continue
            passed.update(hosts)
            self._waiting.append(entry)


# The SCOPES_GIT_MAX_WORKERS slots of git ops. asyncio primitives are loop-bound, so
# the semaphore is minted per running loop (WeakKeyDictionary: a dead loop's
# entry vanishes with it), and the hosts it has seen are the loop's, which is
# its worker process's. A fetch holds its slot until it returns, git's stop
# past its timeout included, and both its tries; a clone until it returns or has run
# SCOPES_GIT_FETCH_TIMEOUT (run_git_cli_op's slot_timeout); a repack until its
# timeout, its thread lingering after. What runs on past its slot holds none,
# and still counts toward SCOPES_GIT_MAX_ZOMBIES.
_live_ops_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, HostReserveSemaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_live_ops_semaphore() -> HostReserveSemaphore:
    loop = asyncio.get_running_loop()
    sem = _live_ops_semaphores.get(loop)
    if sem is None:
        sem = HostReserveSemaphore(opal_server_config.SCOPES_GIT_MAX_WORKERS)
        _live_ops_semaphores[loop] = sem
    return sem


async def run_in_git_executor[T](
    func: Callable[..., T],
    *args: Any,
    timeout: float,  # noqa: ASYNC109  # its thread runs on past it; callers pass timeout=
    busy_key: str | None = None,
    **kwargs: Any,
) -> T:
    """Run a blocking git call on its own daemon thread with a hard timeout.

    ``SCOPES_GIT_MAX_WORKERS`` bounds LIVE (non-timed-out) ops via a
    HostReserveSemaphore; each op still gets its own single-use daemon-thread
    executor, so a lingering ("zombie") op after a timeout never occupies a
    shared pool slot — it keeps running on its private thread but no longer
    counts against the concurrency bound.

    Raises the builtin ``TimeoutError`` when the call exceeds ``timeout``
    seconds (``timeout <= 0`` means no limit). NOTE: the timeout unblocks the
    event loop and the awaiting coroutine, but the underlying call keeps
    running on its own daemon thread, and that thread (and this key's
    in-flight marker) stays alive until it returns.
    ``SCOPES_GIT_MAX_ZOMBIES`` bounds how many ops are in flight at once.

    When ``busy_key`` is given it is marked in-flight for the *entire real
    duration* of the call — including any lingering time after a timeout — and
    cleared only when the blocking call actually returns (on its own thread).
    Callers use ``git_op_in_flight`` to avoid starting a second git op against
    the same repository while a timed-out one is still running.

    Raises GitConcurrencyLimitExceededError at the SCOPES_GIT_MAX_ZOMBIES ceiling.
    """
    _refuse_at_zombie_cap()
    loop = asyncio.get_running_loop()

    def _runner() -> T:
        try:
            return func(*args, **kwargs)
        finally:
            if busy_key is not None:
                _mark_git_op_done(busy_key)

    sem = _get_live_ops_semaphore()
    await sem.acquire()
    try:
        # Single-use executor: the op gets a private daemon thread, so a zombie
        # never blocks the next op the way a fixed shared pool does. shutdown
        # with wait=False just drops bookkeeping; the daemon thread dies with
        # the call (or the process).
        executor = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="opal-git")
        if busy_key is not None:
            _mark_git_op_started(busy_key, timeout)
        try:
            fut = loop.run_in_executor(executor, _runner)
        except BaseException:
            if busy_key is not None:
                _mark_git_op_done(busy_key)
            executor.shutdown(wait=False)
            raise
        fut.add_done_callback(lambda _: executor.shutdown(wait=False))

        if not (timeout and timeout > 0):
            return await fut

        # asyncio.wait (not wait_for) so a timeout does NOT cancel the future:
        # the thread runs to completion and clears busy_key; the done-callback
        # retrieves the eventual result to avoid "exception never retrieved".
        fut.add_done_callback(_consume_future_result)
        done, _pending = await asyncio.wait({fut}, timeout=timeout)
        if not done:
            # Zombie: free the capacity slot (finally); the private daemon
            # thread lingers until the OS gives up, tracked only by busy_key.
            msg = f"git operation exceeded {timeout}s"
            raise TimeoutError(msg)
        return fut.result()
    finally:
        sem.release()


def _refuse_at_zombie_cap() -> None:
    """Raise GitConcurrencyLimitExceededError once in-flight git ops reach SCOPES_GIT_MAX_ZOMBIES.

    Raise GitConcurrencyLimitExceededError once the in-flight git ops (live and
    timed-out) reach SCOPES_GIT_MAX_ZOMBIES.
    """
    global _zombie_cap_logged  # noqa: PLW0603  # module state the tests use by name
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
        metrics.increment("opal_server.scopes.git_ops_refused", tags={"pid": str(os.getpid())})
        msg = (
            f"in-flight git ops ({git_busy_count()}) reached SCOPES_GIT_MAX_ZOMBIES ({max_zombies})"
        )
        raise GitConcurrencyLimitExceededError(msg)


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


# Guarded by _git_busy_lock, as _git_busy is: the fork handler resets them
# together. Kept across a fork, as the source backoff is, with no op in
# flight: the master's ops are not the child's. An op admitted before a fork
# is of an older generation, and counts no more.
_host_ops: dict[str, _HostOps] = {}
_host_ops_generation = 0
# Per scope id, its clones and fetches alive (admitted and not gone, a
# timed-out one included): never more than one. Guarded by _git_busy_lock.
_scope_ops: dict[str, int] = {}
# Per scope id with an op alive, how long that op may live once it has its git
# slot (its cli_op_bound, in seconds; 0 or less, or not finite: no bound),
# which a sync refused for it waits (fetch_and_notify_on_changes). Guarded by
# _git_busy_lock.
_scope_op_bounds: dict[str, float] = {}
# Per scope id with an op alive that has taken its git slot, when it took it
# (time.monotonic()): an op alive with none here still waits for one.
# Guarded by _git_busy_lock.
_scope_op_starts: dict[str, float] = {}
# What waits for a scope's op alive to be gone (wait_for_scope_op_gone): scope
# id -> its waiters. Guarded by _git_busy_lock, as _scope_ops is.
_scope_op_gone_waiters: dict[str, list[_OpGoneWaiter]] = {}


def _host_share() -> int | None:
    """Return how many timed-out ops one host may take; None for no limit per host.

    How many timed-out ops one host may take (SCOPES_GIT_HOST_SHARE of
    SCOPES_GIT_MAX_ZOMBIES, rounded up); None for no limit per host.
    """
    share = opal_server_config.SCOPES_GIT_HOST_SHARE
    ceiling = opal_server_config.SCOPES_GIT_MAX_ZOMBIES
    if ceiling <= 0 or not 0 < share < 1:
        return None
    return math.ceil(share * ceiling)


def _settle_host(host: str, ops: _HostOps, share: int | None) -> None:
    """End the episode of a host no longer limited, and drop a record with nothing to count.

    Under _git_busy_lock: end the episode of a host no longer limited, and
    drop the record of one with nothing left to count.
    """
    if share is None or not ops.limited(share):
        ops.logged = False
    if not (ops.in_flight or ops.timed_out or ops.unanswered):
        _host_ops.pop(host, None)


def share_host(url: str) -> str | None:
    """Return the host name that the host share and the slot reserve count a source for.

    The host name SCOPES_GIT_HOST_SHARE, and the reserve on git slots
    (HostReserveSemaphore), count the clones and fetches of a source on
    ``url`` for; None for POLICY_REPO_URL, which the operator sets, and for a
    source with no host (a local one).
    """
    return None if is_policy_repo_url(url) else source_host(url)


def refuse_if_limited(hosts: Sequence[str], scope: str | None) -> None:
    """Raise what _HostOp.admit raises for a new op of ``hosts`` and ``scope``.

    Raise what _HostOp.admit raises for a new op of ``hosts`` and ``scope``,
    counting nothing: so that such an op does no work, a name lookup
    included, before its executor refuses it.
    """
    _HostOp(hosts, scope).admit(count=False)


class _Refusal(NamedTuple):
    """A host an op is refused for: whether it is its episode's first refusal, its counts."""

    host: str
    first: bool
    timed_out: int
    unanswered: int


class _HostOp:
    """One clone or fetch's place in the _HostOps of its hosts and in its scope's count.

    One clone or fetch's place in the _HostOps of its hosts (the host name
    of its source, and the addresses that name was checked at) and in its
    scope's count of ops alive.

    ``admit`` before the op waits for a git slot, ``start`` once it has
    one, ``overdue`` when an op with a longer timeout of its own (a git
    command-line clone) passes SCOPES_GIT_FETCH_TIMEOUT, ``timed_out`` when
    it passes its timeout, ``answered`` when it finishes within it, and
    ``gone`` once nothing of it is left or it never ran: exactly once, from
    any thread. With no hosts and no scope it counts nowhere. ``bound`` is
    how long the op may live once ``start`` has it, which a sync refused for
    its scope waits (wait_for_scope_op_end).
    """

    def __init__(
        self,
        hosts: Sequence[str],
        scope: str | None = None,
        bound: float | None = None,
    ) -> None:
        self._hosts = tuple(dict.fromkeys(hosts))
        self._scope = scope
        self._bound = bound
        self._generation: int | None = None
        self._overdue = False
        self._timed_out = False
        self._gone = False

    def _counted(self) -> bool:
        """Under _git_busy_lock: whether this op counts (admitted, and not before a fork)."""
        return self._generation == _host_ops_generation

    def _refusal(self, share: int | None, others: int) -> _Refusal | None:
        """Return the limited host for which to refuse an op, or None.

        Under _git_busy_lock: for an op to refuse, one of its hosts limited
        with more than ``others`` of its ops in flight: that host, whether
        this is the first refusal of its episode and its two counts; None
        otherwise.
        """
        if share is None:
            return None
        for host in self._hosts:
            ops = _host_ops.get(host)
            if ops is None or not ops.limited(share) or ops.in_flight <= others:
                continue
            first = not ops.logged
            ops.logged = True
            return _Refusal(host, first, ops.timed_out, ops.unanswered)
        return None

    def admit(self, *, count: bool = True) -> None:
        """Count the op for its hosts and its scope (only check, without ``count``).

        Raises:
            GitScopeOpInFlightError: another op of the scope is alive.
            GitHostShareExceededError: one of its hosts is limited and another of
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
                    _scope_op_starts.pop(self._scope, None)
                    if self._bound is not None:
                        _scope_op_bounds[self._scope] = self._bound
                self._generation = _host_ops_generation
        if busy:
            self._refuse_scope()
        if refusal is not None:
            self._refuse(cast("int", share), refusal)

    def start(self) -> None:
        """Refuse the op if one of its hosts was limited while it waited for its git slot.

        Once the op has its git slot: refuse it if one of its hosts was
        limited while it waited and another of that host's ops is in flight.

        Raises:
            GitHostShareExceededError: as for admit; the op is gone.
        """
        share = _host_share()
        with _git_busy_lock:
            refusal = self._refusal(share, 1) if self._counted() else None
            if refusal is None and self._counted() and self._scope is not None:
                _scope_op_starts[self._scope] = time.monotonic()
        if refusal is not None:
            self.gone()
            self._refuse(cast("int", share), refusal)

    def overdue(self) -> None:
        """Count the op among its hosts' ops past their timeout.

        The op ran past SCOPES_GIT_FETCH_TIMEOUT and runs on within its own
        longer timeout: from now it counts among its hosts' ops past their
        timeout (``_HostOps.timed_out``), as every op past that timeout does,
        and as a timeout (``unanswered``) only once it passes its own.
        """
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
                # None when the op was the host's only one and is gone already.
                ops = _host_ops.setdefault(host, _HostOps())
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
        waiters: list[_OpGoneWaiter] = []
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
                    _scope_op_bounds.pop(self._scope, None)
                    _scope_op_starts.pop(self._scope, None)
                    waiters = _scope_op_gone_waiters.pop(self._scope, [])
        if waiters:
            _wake_op_gone_waiters(waiters, f"the git op of scope {self._scope}")

    def _refuse_scope(self) -> None:
        metrics.increment(
            "opal_server.scopes.git_ops_refused",
            tags={"pid": str(os.getpid()), "reason": "scope_busy"},
        )
        msg = f"scope {self._scope} has a git op still running, past its timeout or not"
        raise GitScopeOpInFlightError(msg)

    def _refuse(self, share: int, refusal: _Refusal) -> None:
        host, first, timed_out, unanswered = refusal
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
        msg = (
            f"host {host} has taken its share ({share}) of timed-out git ops "
            "(SCOPES_GIT_HOST_SHARE) and has an op in flight"
        )
        raise GitHostShareExceededError(msg)


# The threads that check a source's URL before each clone and fetch, the
# lookup of its host name included (see check_source_off_loop). Made on first
# use, and again in a forked child, whose copy of the parent's has no threads.
_source_lookups: ThreadPoolExecutor | None = None


def _source_lookup_threads() -> ThreadPoolExecutor:
    """Return the thread pool the source lookups run on.

    As many threads as SCOPES_GIT_MAX_WORKERS, so that the lookups of a sync
    pass's ops wait for none but each other's hung ones; not the event loop's
    default executor, whose threads build policy bundles.

    They are daemon threads, so that a lookup that never returns does
    not hold up the process's exit.
    """
    global _source_lookups  # noqa: PLW0603  # module state the tests use by name
    if _source_lookups is None:
        _source_lookups = _DaemonThreadPoolExecutor(
            max_workers=max(1, opal_server_config.SCOPES_GIT_MAX_WORKERS),
            thread_name_prefix="opal-git-lookup",
        )
    return _source_lookups


def _check_before_op(
    url: str, clones_dir: Path | None, *, redirected: bool = False
) -> ResolvedHosts:
    if clones_dir is not None:
        refuse_low_disk(clones_dir)
    return check_stored_source(url, redirected=redirected)


async def check_source_off_loop(
    url: str,
    *,
    timeout: float,  # noqa: ASYNC109  # what is left of it is returned for the op itself
    clones_dir: Path | None = None,
    redirected: bool = False,
) -> tuple[ResolvedHosts, float]:
    """Check a source on the lookup threads, within ``timeout``.

    On the lookup threads, within ``timeout`` (none when it is 0 or less, or
    not finite): refuse_low_disk for ``clones_dir``, then check_stored_source,
    given ``redirected``.
    What it resolved, and what is left of ``timeout`` for the op itself.

    Raises:
        LowDiskSpaceError: the clones' filesystem is below
            SCOPES_GIT_MIN_FREE_BYTES.
        ScopeSourceRefusedError: the source's URL is refused.
        HostLookupError: a host name could not be looked up.
        SourceLookupTimeoutError: the check ran past ``timeout``; a check
            still queued for a thread never runs.
    """
    started = time.monotonic()
    check = asyncio.get_running_loop().run_in_executor(
        _source_lookup_threads(),
        partial(_check_before_op, url, clones_dir, redirected=redirected),
    )
    if not (timeout > 0 and math.isfinite(timeout)):
        return await check, timeout
    ran_out = SourceLookupTimeoutError(
        "checking the source's URL, resolving its host name included, took "
        f"longer than its limit ({timeout}s), SCOPES_GIT_FETCH_TIMEOUT at most, so "
        "nothing was fetched; check the server's DNS resolver"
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
    """Return what is left now of ``timeout`` seconds counted from ``started``.

    What is left now of ``timeout`` seconds counted from ``started`` (a
    time.monotonic()); ``timeout`` itself when it is no limit (0 or less, or
    not finite).
    """
    if not (timeout > 0 and math.isfinite(timeout)):
        return timeout
    return timeout - (time.monotonic() - started)


class _HungOpMarker:
    """One git op's hung-op marker (see run_git_cli_op).

    ``timed_out`` is called on the event loop when the op passes its
    timeout or says so (once counts), ``returned`` on it too once the op has actually returned (its
    on_gone); the file I/O runs on threads of its own. The lock guards only
    the flags, never file I/O, so no thread ever waits on another's disk
    access.
    """

    def __init__(self, marker_dir: Path | None, *, mark_when_hung: bool) -> None:
        self._dir = marker_dir
        self._marker = (
            marker_dir / _hung_marker_name() if marker_dir is not None and mark_when_hung else None
        )
        self._lock = threading.Lock()
        self._returned = False
        self._timed_out = False
        self._marked = False

    def timed_out(self) -> None:
        with self._lock:
            if self._timed_out or self._returned:
                return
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
        marker = cast("Path", self._marker)
        with self._lock:
            returned = self._returned
        if returned:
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

    def returned(self, *, succeeded: bool) -> None:
        """Remove the op's own marker, or look for stale ones after a success.

        The op returned: remove its own marker when it wrote one, or look
        for stale ones after a success within its timeout.

        The file I/O, on the clones' volume, goes to a thread of its own; the
        flags are set here all the same.
        """
        if self._dir is None:
            return
        with self._lock:
            self._returned = True
            timed_out, marked = self._timed_out, self._marked
        if not marked and (timed_out or not succeeded):
            return
        _start_marker_thread(
            partial(self._after_return, marked=marked),
            what="tidy the hung-op markers in",
            path=self._dir,
        )

    def _after_return(self, *, marked: bool) -> None:
        if marked:
            # Only this op's own marker: another process's op on the same
            # clone may still be hung.
            _remove_hung_marker(cast("Path", self._marker))
        elif cast("Path", self._dir).is_dir():
            # Finished within its timeout: the clone works, so no earlier hang
            # calls for a fresh clone.
            clear_hung_markers(cast("Path", self._dir))


# How far past the point where a git command-line op should have stopped git
# (its timeout, SCOPES_GIT_CLI_KILL_GRACE and git_cli.KILL_WAIT_SECONDS) the
# op may still be awaited before cli_ops_past_bound counts it: its clean-up.
# The stop and clean-up of its first try, when it has one, get as long.
_CLI_OP_BOUND_SLACK_SECONDS = 30.0
# Each git command-line op this process awaits that has a timeout -> the
# monotonic time past which it counts as stuck (see cli_ops_past_bound): its
# bound from its start, then from git's first start once git started.
_cli_ops_awaited: dict[int, float] = {}
_cli_op_tokens = itertools.count()


def cli_op_bound(timeout: float) -> float:
    """Return how long a git command-line op started with ``timeout`` may live.

    How long a git command-line op started with ``timeout`` may live: its
    timeout, then the stop of a git that ran past it (SCOPES_GIT_CLI_KILL_GRACE,
    then git_cli's wait for the group after SIGKILL), then 30 seconds for the
    removal of what git left. Before that, the op's first try and its stop, when
    it has one (git_cli.first_try_seconds).

    An op past it is stuck in this process (cli_ops_past_bound), and a sync
    waiting for the op waits this long (fetch_and_notify_on_changes).
    ``timeout`` as it is when it is no limit (0 or less, or not finite): such
    an op has no bound.
    """
    if not (math.isfinite(timeout) and timeout > 0):
        return timeout
    return _first_try_bound(timeout) + timeout + _cli_stop_bound()


def _cli_stop_bound() -> float:
    return git_cli.kill_grace_seconds() + git_cli.KILL_WAIT_SECONDS + _CLI_OP_BOUND_SLACK_SECONDS


def _first_try_bound(timeout: float) -> float:
    """Return how long an op's first try and its stop may take, 0 when it has none."""
    first_try = git_cli.first_try_seconds(timeout)
    return 0.0 if first_try is None else first_try + _cli_stop_bound()


def cli_ops_past_bound(now: float | None = None) -> int:
    """How many git command-line ops this process still awaits past their bound (cli_op_bound).

    An op stops git itself well within that, so one past it is stuck in this
    process (the scopes leader's heartbeat stops for it). An op with no
    timeout has no bound.

    Args:
        now: The monotonic time to compare with; the current one when None.
    """
    if now is None:
        now = time.monotonic()
    return sum(1 for deadline in _cli_ops_awaited.values() if deadline < now)


async def run_git_cli_op[T](
    op: Callable[..., Awaitable[T]],
    *,
    timeout: float,  # noqa: ASYNC109  # git's, which the op stops it at; tests pass timeout=
    busy_key: str,
    marker_dir: Path | None = None,
    mark_when_hung: bool = False,
    hosts: Sequence[str] = (),
    scope: str | None = None,
    slot_timeout: float | None = None,
) -> T:
    """Run a git op within the limits on the scopes' git ops, and return what it returns.

    Run a git op (``git_cli.cli_fetch``, ``cli_clone`` or
    ``cli_list_branches``, given every argument but ``on_gone`` and
    ``on_started``) within the limits on the scopes' git ops.

    The op stops git itself at ``timeout``, which must be the timeout it
    was given, counted from git's start, as the op reports it through
    ``on_started``; so is ``timeout`` here, from the last start of an op
    whose git started over after its first try. What the op does before git
    starts (a read of the clone's size, however slow) never makes it look
    timed out. From its start until its ``on_gone`` (its process group
    gone and its clone cleaned up, which for a stop or a git that outlives
    SIGKILL can be after the op returned) it counts as in flight
    (``busy_key``, SCOPES_GIT_MAX_ZOMBIES); it holds a
    SCOPES_GIT_MAX_WORKERS slot until it returns or, with a positive and
    finite ``slot_timeout``, until it has run that long, and then runs on
    outside the limit, counted for its ``hosts`` as past its timeout
    (_HostOp.overdue). It writes a
    hung-op marker at ``timeout`` when ``mark_when_hung`` says so and removes it
    at its on_gone; an op that succeeds within its timeout removes every
    marker in ``marker_dir``. An op the end of the event loop cut short
    (on_gone told None: SIGKILLed, its clean-up left to the next op on the
    clone) leaves flight but keeps its marker, as an op still running when
    its process ended does. ``hosts`` are what the op counts for in
    SCOPES_GIT_HOST_SHARE and in the live slots' reserve for other hosts
    (its source's host name, first, and the addresses it was checked at),
    and ``scope`` the scope it runs for, which has no other op alive: they
    count the op (its slot for its ``hosts`` as long as it holds it) past
    its timeout until its on_gone; a local failure (GitCliLocalError) is no
    answer of the host's. Awaited past its bound (cli_op_bound), counted
    from its start and, once git started, from git's start, it counts in
    cli_ops_past_bound.

    Raises what the op raises, GitConcurrencyLimitExceededError at the cap,
    GitHostShareExceededError once one of ``hosts`` has taken its share, and
    GitScopeOpInFlightError while ``scope`` has another op alive.
    """
    _refuse_at_zombie_cap()
    bound = cli_op_bound(timeout)
    host_op = _HostOp(hosts, scope, bound)
    host_op.admit()
    hung = _HungOpMarker(marker_dir, mark_when_hung=mark_when_hung)
    loop = asyncio.get_running_loop()
    sem = _get_live_ops_semaphore()
    try:
        await sem.acquire(hosts)
    except BaseException:
        host_op.gone()
        raise
    holds_slot = True

    def _give_slot_back() -> None:
        nonlocal holds_slot
        if holds_slot:
            holds_slot = False
            sem.release(hosts)

    def _past_slot_timeout() -> None:
        host_op.overdue()
        _give_slot_back()

    slot_timer = None
    try:
        if slot_timeout is not None and math.isfinite(slot_timeout) and slot_timeout > 0:
            slot_timer = loop.call_later(slot_timeout, _past_slot_timeout)
        host_op.start()
        _mark_git_op_started(busy_key, bound)
        return await _await_cli_op(
            op, host_op=host_op, hung=hung, busy_key=busy_key, op_timeout=timeout, bound=bound
        )
    finally:
        if slot_timer is not None:
            slot_timer.cancel()
        _give_slot_back()


class _CliOpClock:
    """What a git op awaited here is timed by: its timeout, and the bound past which it is stuck.

    The timeout counts from git's last start; it does not run out while a first try and its
    stop take no longer than they may (_first_try_bound). The bound (cli_op_bound, which
    covers both tries) counts from the op's start, then from git's first start. An op with no
    timeout has neither.
    """

    def __init__(self, timeout: float, bound: float, timed_out: Callable[[], None]) -> None:
        self._timeout = timeout
        self._bound = bound
        self._timed_out = timed_out
        self._limited = bool(timeout and math.isfinite(timeout) and timeout > 0)
        self._token = next(_cli_op_tokens)
        self._timer: asyncio.TimerHandle | None = None
        # Until git starts: an op stuck before it counts as stuck too.
        self._count_from_now()

    def _count_from_now(self) -> None:
        if self._limited:
            _cli_ops_awaited[self._token] = time.monotonic() + self._bound

    def git_started(self) -> None:
        if not self._limited:
            return
        limit = self._timeout
        if self._timer is None:
            self._count_from_now()
            limit = max(limit, _first_try_bound(limit))
        else:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(limit, self._timed_out)

    def gone(self) -> None:
        """Nothing of the op is left: it no longer times out."""
        if self._timer is not None:
            self._timer.cancel()

    def returned(self) -> None:
        """The op is awaited no more: it is not stuck here."""
        _cli_ops_awaited.pop(self._token, None)


async def _await_cli_op[T](
    op: Callable[..., Awaitable[T]],
    *,
    host_op: _HostOp,
    hung: _HungOpMarker,
    busy_key: str,
    op_timeout: float,
    bound: float,
) -> T:
    """Await a git op that run_git_cli_op admitted and gave a slot to, and return its result.

    Arms the op's timeout each time git starts, and counts the op's outcome for
    its hosts (``host_op``), its hung-op marker (``hung``) and its busy key.
    """

    def _timed_out() -> None:
        host_op.timed_out()
        hung.timed_out()

    clock = _CliOpClock(op_timeout, bound, _timed_out)

    def _gone(how: bool | None) -> None:  # noqa: FBT001  # git_cli's OnGone passes it positionally
        clock.gone()
        host_op.gone()
        _mark_git_op_done(busy_key)
        if how is not None:
            hung.returned(succeeded=how)

    try:
        result = await op(on_gone=_gone, on_started=clock.git_started)
    except TimeoutError:
        # Before the timer, when a first try's git outlived its stop.
        _timed_out()
        raise
    except GitCliLocalError:
        raise
    except Exception:
        host_op.answered()
        raise
    finally:
        clock.returned()
    host_op.answered()
    return result


# The most a list of a remote's branches gets (branch_list_timeout). A fetch's timeout is for
# what a fetch downloads, and a list is small. While one hangs, nothing else finds out whether
# its remote answers again.
_BRANCH_LIST_SECONDS = 60.0


def branch_list_timeout() -> float:
    """Return how long a list of a remote's branches may take, its host's lookup included.

    SCOPES_GIT_FETCH_TIMEOUT, but no more than _BRANCH_LIST_SECONDS, also when that setting
    is no limit (0 or less, or not finite).
    """
    fetch_timeout = _finite_positive_or_zero(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
    return min(fetch_timeout or _BRANCH_LIST_SECONDS, _BRANCH_LIST_SECONDS)


def branch_list_key(lane: int) -> str:
    """What a list of a remote's branches in ``lane`` counts as in flight under.

    Also the name of its lock in the clones' directory; no source id is one.
    """
    return f"remote-check-{lane}"


# --- scope clone repack -------------------------------------------------------
#
# Each fetch writes a pack of its own (git_cli runs git with fetch.unpackLimit=1
# and no auto maintenance), and nothing merges them, so a scope clone's pack dir
# grows without bound; ``_repack_clone`` merges them with git repack. A fetch
# over git's dumb HTTP transport writes loose objects instead, which the same
# repack packs.
# Everything here is plain blocking code; the caller runs it on a git-executor
# daemon thread. The one piece of module-level state is the set of repack lock
# fds this process holds, kept for the fork handler.

# How long git gets to exit on SIGTERM before SIGKILL. On TERM, repack removes
# its own ``.tmp-<pid>-pack-*`` files; pack-objects just dies (see the sweep).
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
# killed while it deletes leaves the .idx alone; the libgit2 fetch of earlier
# releases, which held no clone lock, left one only for the milliseconds
# between committing the .idx and renaming the .pack in.
_ORPHAN_INDEX_MIN_AGE_SECONDS = 60.0
# A file in a scope clone's .git dir whose mtime is the start of its last repack
# that did not finish (it is removed when one does), so the failure cooldown
# outlives the process that recorded it: a new leader, a restarted worker, or a
# container OOM-killed mid-repack. git ignores files it does not know in .git.
_REPACK_FAILED_MARKER = "opal-repack-failed"
# What that file holds when that repack was a geometric one, so that the clone's
# next repack is a full one; it is empty after any other. Whoever reads only its
# mtime (an earlier release's server) finds the same cooldown either way.
_GEOMETRIC_REPACK_FAILED = b"geometric\n"
# Reflogs are off in every scope clone: nothing in OPAL reads one, and git keeps
# a file per ref for them. Set in a clone's own config when it is made
# (git_cli's clone), and by every repack for clones made before.
_REFLOGS_SETTING = "core.logAllRefUpdates"
# The share of SCOPES_GIT_REPACK_TIMEOUT the ref steps get when git repack
# follows them: past it they are stopped, and git repack gets the rest, since
# its packs matter more than the refs.
_REF_STEPS_TIMEOUT_SHARE = 0.5
# A scope clone whose loose objects reach this, by git's own estimate of them
# (_loose_objects_estimate), is repacked whatever its pack count: a fetch over
# git's dumb HTTP transport writes every object it downloads as a loose object,
# and no pack. git repack, full or geometric, packs them all, unreachable ones
# included, and removes them. gc.auto's default, at which git gc --auto would
# pack them.
_LOOSE_OBJECTS_REPACK_LIMIT = 6700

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
    # Scope clones are non-bare: a .git directory, with no worktree checked out.
    return Path(repo_path) / ".git" / "objects" / "pack"


def _ref_steps_due(repo_path: str | os.PathLike[str]) -> bool:
    """Return whether a scope clone has refs for the repack's ref steps to pack.

    Whether a scope clone has refs for the repack's ref steps (_tidy_refs)
    to pack: no packed-refs file, so each ref is in a file of its own (a clone
    an earlier release made with libgit2, until its first repack; a git clone
    writes packed-refs).

    False without a clone, and for one that cannot be read. Never raises:
    its callers never fail the sync (_mark_repack_due) or the pass's other
    repacks (_repack_due_clone).
    """
    git_dir = Path(repo_path) / ".git"
    if not git_dir.is_dir():
        return False
    return not os.path.lexists(git_dir / "packed-refs")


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


# A loose object's file name: the rest of its id after the two digits of its
# directory, in a SHA-1 or a SHA-256 repository.
_LOOSE_OBJECT_NAME = re.compile(r"[0-9a-f]{38}|[0-9a-f]{62}")


# How many directories the first two digits of an object id spread loose
# objects over.
_LOOSE_OBJECT_DIRS = 256


def _loose_objects_sample(repo_path: str | os.PathLike[str]) -> frozenset[str]:
    """The names of a scope clone's loose objects in objects/17, empty without it.

    Only object files, not a dumb HTTP download's ``.temp``, say.
    """
    try:
        with os.scandir(Path(repo_path) / ".git" / "objects" / "17") as entries:
            return frozenset(e.name for e in entries if _LOOSE_OBJECT_NAME.fullmatch(e.name))
    except FileNotFoundError:
        return frozenset()


def _loose_objects_estimate(repo_path: str | os.PathLike[str]) -> int:
    """About how many loose objects a scope clone holds, 0 without objects/17.

    git's own estimate (gc.auto's): the object files in objects/17, one of
    the 256 directories that the first two digits of an object id spread
    loose objects over, times 256. One directory listing, however many
    objects the clone holds. Only an object file counts, as in git's.
    """
    return len(_loose_objects_sample(repo_path)) * _LOOSE_OBJECT_DIRS


def _loose_objects_listed(repo_path: str | os.PathLike[str]) -> frozenset[str]:
    """``_loose_objects_sample``, or empty (logged) when it cannot be listed.

    For the check after a repack: a listing that fails says nothing about
    the repack, and must not count as its failure.
    """
    try:
        return _loose_objects_sample(repo_path)
    except OSError as e:
        logger.warning(
            "Could not list the loose objects of {path}: {err!r}",
            path=os.fspath(repo_path),
            err=e,
        )
        return frozenset()


def _pack_dir_names(pack_dir: Path) -> frozenset[str] | None:
    """Every name in ``pack_dir``: empty without the dir, None (logged) when it cannot be listed.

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

    A directory listing is no snapshot: one taken while a pack is installed
    without the clone's lock (the libgit2 fetch of earlier releases committed
    the ``.idx`` first) can hold its ``.pack`` and miss the ``.idx`` renamed
    in just before it.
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
    """Return the pack indexes in ``names`` seen without their pack long enough.

    The ``pack-*.idx`` in ``names`` that this process has now seen without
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
            orphans.add(Path(path).name)
            # About to be removed; one that survives the unlink is seen anew.
            del _orphan_index_first_seen[path]
    return frozenset(orphans)


# An orphan .idx this old is one whatever this process has seen of it (a day).
_ORPHAN_INDEX_SETTLED_AGE_SECONDS = 86400.0


def _older_than_a_day(path: str) -> bool:
    """Return whether ``path``'s mtime is a day old.

    Whether ``path``'s mtime is a day old: no clock skew stretches that far,
    so it settles an orphan a process change kept from being seen twice.
    """
    try:
        return time.time() - os.lstat(path).st_mtime >= _ORPHAN_INDEX_SETTLED_AGE_SECONDS
    except OSError:
        return False


# Full path of an .idx seen without its .pack -> time.monotonic() when a sweep
# first saw it so; see _orphan_indexes. Touched only by sweeps, which run under
# the repack lock, one at a time per pod.
_orphan_index_first_seen: dict[str, float] = {}


def _remove_repack_leftovers(pack_dir: Path, why: str) -> None:
    """Delete what dead or failed repacks left in ``pack_dir``.

    Called with the repack lock held and git's process group gone, so no
    repack that could still be writing here is alive, and every git temp
    file (``tmp_*`` from a pack-objects, ``.tmp-<pid>-pack-*`` staged by a
    repack) is garbage, whichever repack left it.

    So is every ``pack-*.pack`` without its ``.idx``, with the files git
    installs beside it before the ``.idx`` (``_pack_companions``). Git installs
    a new pack ``.pack`` first and ``.idx`` last, so a repack stopped in
    between leaves a full-size pack that no reader and no later repack will
    ever see. A git fetch installs its pack in the same order, but holds the
    clone's lock, which the repack holds too, so none is under way here, and
    the repack lock keeps out any other repack. A pack whose ``.idx`` turns out
    to be there after all (see ``_index_may_exist``) stays too, with its
    companions.

    An ``.idx`` without its ``.pack`` can be a pack being installed
    without the clone's lock (``_index_may_exist``), caught between its two
    renames, and stays. One seen so for ``_ORPHAN_INDEX_MIN_AGE_SECONDS`` is not: git deletes an
    old pack's ``.pack`` before its ``.idx``, so a repack killed while it
    deletes leaves the ``.idx`` (the size of the pack's index) for good.
    That one goes, with its companions, unless a ``.keep`` asks to keep
    the pack.

    The checks run while the delete set is built, not right before each
    unlink: under the clone's lock nothing installs a pack meanwhile.

    Never raises; a file left behind is a disk cost, not a reason to mask
    the error the caller is about to see.
    """
    names = _pack_dir_names(pack_dir)
    if names is None:
        return
    doomed = {n for n in names if n.startswith(PACK_TEMP_PREFIXES)}
    for pack in _unindexed_packs(names):
        if not _index_may_exist(pack_dir, pack):
            doomed.add(pack)
            doomed |= _pack_companions(pack) & names
    for index in _orphan_indexes(pack_dir, names):
        doomed.add(index)
        doomed |= _pack_companions(_pack_name(index)) & names
    for name in sorted(doomed):
        try:
            (pack_dir / name).unlink()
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
    """Return the directory whose flock is the repack lock.

    The directory whose flock is the repack lock: the one holding the
    clone (git_sources, see GitPolicyFetcher.repo_clone_path).
    """
    return Path(repo_path).parent


def _take_repack_lock(path: Path) -> int | None:
    """Return an fd holding the repack lock on ``path``, or None while another repack holds it.

    An fd on the directory ``path``, holding the repack lock, or None while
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
    err: OSError | None = None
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
    git op holds the clone's own lock (_rmtree_unless_locked). The clone's
    lock file goes too once the clone is gone, a clone never made
    included (_remove_lock_file_of_gone_clone).

    Raises what _rmtree_clone raises, FileNotFoundError when the clone or
    the clones' directory is gone, and otherwise what taking the lock raises
    (where it cannot be taken at all, the clone stays).
    """
    deadline = time.monotonic() + _repack_timeout_seconds() + _REPACK_STOP_SECONDS
    while True:
        fd = _take_repack_lock(_repack_lock_dir(path))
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
        return _rmtree_unless_locked(path, remove_lock_file=True)
    finally:
        _drop_repack_lock(fd)


def _rmtree_unless_locked(path: str, *, remove_lock_file: bool = False) -> bool:
    """Remove a scope clone under its own lock; return whether it ran.

    ``shutil.rmtree(path)`` of a scope clone under the clone's own lock
    (git_cli.take_clone_lock): whether it ran. False, having removed nothing,
    while a git op holds that lock (a git op of another process, one whose
    worker died included, or a repack). Blocking.

    With ``remove_lock_file``, for a clone no scope uses any more, its lock
    file goes too, still held, once the clone is gone, a clone that was
    gone already included (taking the lock made the file then):
    _remove_lock_file_of_gone_clone. Not for a clone made again at once,
    whose op would only make the file anew.

    Raises what _rmtree_clone raises, FileNotFoundError when the clone is
    gone included (the clones' directory with it, for the lock file), and
    otherwise what taking the lock raises: where it cannot be taken at all
    (flock failing on NFS mounted without local_lock=flock, say), the clone
    stays, as every git op on it fails there too.
    """
    repo_path = Path(path)
    fd = git_cli.take_clone_lock(repo_path)
    if fd is None:
        return False
    try:
        try:
            _rmtree_clone(path)
        finally:
            git_cli.forget_clone_size(repo_path)
            if remove_lock_file:
                _remove_lock_file_of_gone_clone(repo_path, fd)
    finally:
        git_cli.drop_clone_lock(fd)
    return True


# What a delete's rmdir fails with on a directory written into meanwhile:
# ENOTEMPTY, or EEXIST, which POSIX also allows.
_DIR_WRITTEN_INTO_ERRNOS = frozenset({errno.ENOTEMPTY, errno.EEXIST})


def _rmtree_clone(path: str | os.PathLike[str]) -> None:
    """Remove a scope clone whose locks the caller holds, retrying once.

    ``shutil.rmtree(path)`` of a scope clone whose locks the caller holds,
    run once more when it fails on a directory written into meanwhile.

    A sync that will not fetch the clone writes its FAILED fetch mark
    outside lock_source and the clone's lock (_mark_sync_skipped), so the
    mark can land in .git/opal-fetched after the delete emptied it. A
    second such failure raises, and any other OSError raises at once.
    Blocking.
    """
    try:
        shutil.rmtree(path)
    except OSError as e:
        if e.errno not in _DIR_WRITTEN_INTO_ERRNOS:
            raise
        logger.debug(
            "Removing the scope clone {path} again: something was written "
            "into it while it was removed ({err!r})",
            path=str(path),
            err=e,
        )
    else:
        return
    shutil.rmtree(path)


def remove_gone_clone_lock_file(path: str) -> bool:
    """Remove the lock file of a scope clone that is gone; return whether it was removed.

    The lock file of a scope clone that is gone, for the orphan sweep
    (scopes/orphans.py): whether it was removed.

    The clone's lock is taken without waiting, and the file is removed
    only while held (_remove_lock_file_of_gone_clone): it stays while a
    git op holds the lock, once a clone is there again, and while what an
    op whose process died left beside the clone stays. Blocking.

    Raises:
        OSError: the lock cannot be taken at all (flock failing on NFS
            mounted without local_lock=flock, say).
    """
    repo_path = Path(path)
    if not os.path.lexists(git_cli.clone_lock_path(repo_path)):
        return False  # gone already: taking the lock would make it again
    fd = git_cli.take_clone_lock(repo_path)
    if fd is None:
        return False
    try:
        return _remove_lock_file_of_gone_clone(repo_path, fd)
    finally:
        git_cli.drop_clone_lock(fd)


def _remove_lock_file_of_gone_clone(repo_path: Path, fd: int) -> bool:
    """Remove the lock file of a clone that is gone, its lock held through ``fd``.

    Remove the lock file of a clone that is gone, its lock held by the
    caller through ``fd`` (take_clone_lock then opens a new one); whether
    it went.

    Kept while the clone is there. An op whose process died, recorded in
    the file, first has what it left beside the clone removed
    (git_cli.remove_dead_op_leftovers), and keeps the file, its record
    with it, while any of that stays: the next op on the clone or the
    pre-fork sweep tries again. Logged, never raised.
    """
    if os.path.lexists(repo_path):
        return False
    lock_file = git_cli.clone_lock_path(repo_path)
    try:
        if os.fstat(fd).st_size > 0 and not git_cli.remove_dead_op_leftovers(repo_path):
            return False
        lock_file.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(
            "Could not remove the lock file {path} of the scope clone "
            "{source_id}, which is gone: {err!r}",
            path=str(lock_file),
            source_id=repo_path.name,
            err=e,
        )
        return False
    return True


def reclaim_clone_dir_unless_busy(path: str) -> bool | None:
    """Remove a scope clone no scope uses, and what lies beside it, unless it is busy.

    Remove a scope clone no scope uses, and what lies beside it, for the
    orphan sweep (scopes/orphans.py): True once removed, False, having removed
    nothing, while a repack or a git op holds it, None when it is gone already.

    Under the repack lock and the clone's own lock (git_cli.take_clone_lock),
    each taken without waiting, and never without them: a clone whose lock
    cannot be taken at all stays. ``path`` is removed only as a
    real directory, never through a symlink. Then what lies beside it goes:
    the directories a clone of it was being made in, its hung-op markers,
    and last its lock file, removed while held (take_clone_lock then opens
    a new one). The SSH host-key record is its host's
    (git_cli.host_key_record), which every clone of that host shares, and
    stays. What of those cannot be removed is logged and left. Blocking.

    Raises:
        OSError: a lock cannot be taken at all, ``path`` is not a real
            directory, or removing it failed (part of it may be gone;
            _rmtree_clone).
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
            return _reclaim_under_locks(repo_path, path)
        finally:
            git_cli.drop_clone_lock(clone_fd)
    finally:
        _drop_repack_lock(repack_fd)


def _reclaim_under_locks(repo_path: Path, path: str) -> bool | None:
    """Remove a scope clone, and what lies beside it, under the locks the caller holds.

    Returns:
        True once removed, None when it is gone already.

    Raises:
        OSError: ``path`` is not a real directory, or removing it failed.
    """
    try:
        mode = os.lstat(repo_path).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(errno.ENOTDIR, "not a real directory (a symlink?)", path)
    try:
        _rmtree_clone(repo_path)
    except FileNotFoundError:
        return None
    _remove_beside_reclaimed_clone(repo_path)
    return True


def _remove_beside_reclaimed_clone(repo_path: Path) -> None:
    """Remove what lies beside a clone reclaim_clone_dir_unless_busy just removed.

    What lies beside a clone reclaim_clone_dir_unless_busy just removed,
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
            "Could not remove {path} beside the removed scope clone {source_id}: {err!r}",
            path=str(lock_file),
            source_id=repo_path.name,
            err=e,
        )


# How long a repack can hold the repack lock past its timeout: the SIGTERM
# grace, the SIGKILL wait and a sweep of the pack dir.
_REPACK_STOP_SECONDS = _REPACK_TERM_GRACE_SECONDS + _REPACK_KILL_WAIT_SECONDS + 10.0
_REMOVE_CLONE_POLL_SECONDS = 0.25


def _stop_repack(
    proc: subprocess.Popen[bytes], grace: float, what: str = "git of a scope repack"
) -> bool:
    """Stop a repack's git (process_group.stop_group); whether its whole group has exited.

    False when a member outlived the SIGKILL wait (stuck in uninterruptible
    I/O), and so may still be renaming files: the next repack sweeps them.
    """
    return stop_group(proc, grace, kill_wait=_REPACK_KILL_WAIT_SECONDS, what=what)


def _repack_clone(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    term_grace: float = _REPACK_TERM_GRACE_SECONDS,
    mode: RepackMode = RepackMode.full,
) -> bool:
    """Merge every pack of a scope clone into one, or its small ones only.

    Merge every pack of a scope clone into one: ``git repack -a -d -k``,
    after packing its refs and removing its reflogs (``_tidy_refs``). With
    ``mode`` geometric, merge only its small packs and its loose objects:
    ``git repack --geometric=2 -d`` (see ``_repack_argv``).

    Blocking; run it off the event loop. ``-a -d -k`` writes one pack
    holding every object of the clone, reachable from a ref or reflog or
    not (``-k``, see ``GitRepackIncompleteError``), deletes the packs it
    replaced, and (via prune-packed) the loose objects now in it;
    ``--geometric=2 -d`` does the same with the packs it merges. Readers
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
        GitRepackIncompleteError: git exited 0 but did not merge the packs.
        GitNotFoundError: there is no ``git`` on PATH.
        OSError: the repack lock could not be taken (its directory is gone).
    """
    return _repack_under_locks(
        repo_path, timeout, term_grace=term_grace, refs_only=False, mode=mode
    )


def _pack_clone_refs(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    term_grace: float = _REPACK_TERM_GRACE_SECONDS,
) -> bool:
    """Run the repack's ref steps alone, with no git repack.

    The repack's ref steps alone (``_tidy_refs``), with no git repack: for a
    clone they have something to do on (``_ref_steps_due``: a clone an earlier
    release made with libgit2, whose refs are all in files of their own) while
    it holds fewer packs than the repack limit.

    Everything else is as for ``_repack_clone``: the locks, the record, the
    timeout, the cleanup and what it raises, a failed git pack-refs
    included (git config when the refs are not packed; GitRepackError).
    """
    return _repack_under_locks(repo_path, timeout, term_grace=term_grace, refs_only=True)


def _repack_under_locks(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    term_grace: float,
    refs_only: bool,
    mode: RepackMode = RepackMode.full,
) -> bool:
    """``_repack_clone`` and ``_pack_clone_refs``: their locks, then ``_run_repack``."""
    timeout = _repack_timeout_or_default(timeout)
    env = {k: os.environ[k] for k in _REPACK_ENV_ALLOWLIST if k in os.environ}
    # repack never contacts a remote, but it must never be able to block on
    # a credential prompt either (and with its own session it has no tty).
    env["GIT_TERMINAL_PROMPT"] = "0"
    # In a clone it cannot read git looks for a repository above it, and would
    # repack that one.
    env["GIT_CEILING_DIRECTORIES"] = os.fspath(Path(repo_path).absolute().parent)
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
            raise GitCliBusyError(128, f"fatal: a git op holds the lock of {os.fspath(repo_path)}")
        watchdog_pipe: list[int] = []
        try:
            # Stamped before git starts and removed only once the repack is
            # done, so a repack that never reports back counts as failed: on
            # Kubernetes with cgroup v2 an OOM kill takes the whole container,
            # git and every opal-server process with it, and nothing would be
            # left to record the failure. The restarted server then waits out
            # the cooldown instead of repacking the same clone straight into
            # the same OOM.
            _record_repack_failure(repo_path, mode)
            # The watchdog's pipe (see _watched_argv): this process holds its
            # write end until every git of the repack is done, so a worker
            # that dies (SIGKILL, an OOM kill) takes its git with it, rather
            # than leave git holding both locks with no timeout.
            watchdog_pipe.extend(os.pipe())
            _run_repack(
                git=git,
                env=env,
                repo_path=repo_path,
                timeout=timeout,
                term_grace=term_grace,
                repack_lock_fd=lock_fd,
                clone_lock_fd=clone_fd,
                stdin=watchdog_pipe[0],
                refs_only=refs_only,
                mode=mode,
            )
            _clear_repack_failure(repo_path)
        finally:
            for fd in watchdog_pipe:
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
    env: dict[str, str],
    repo_path: str | os.PathLike[str],
    timeout: float,
    term_grace: float,
    repack_lock_fd: int,
    clone_lock_fd: int,
    stdin: int,
    refs_only: bool,
    mode: RepackMode,
) -> None:
    """Run a repack, or its ref steps alone, under the repack lock and the clone's.

    ``_repack_clone``'s body, or ``_pack_clone_refs``'s (``refs_only``), run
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
        _repack_steps(git, repo_path, step, refs_only=refs_only, unfinished=unfinished, mode=mode)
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
    step: _RepackStep,
    *,
    refs_only: bool,
    unfinished: bool,
    mode: RepackMode,
) -> None:
    """Run the ref steps and git repack, after removing what dead ones left.

    The ref steps and git repack (only the ref steps when ``refs_only``),
    after removing what dead ones left: in the pack dir always, and in the
    rest of the clone when the op before this one never finished
    (``unfinished``).
    """
    pack_dir = _clone_pack_dir(repo_path)
    _remove_repack_leftovers(pack_dir, "left by a repack that died")
    if unfinished:
        # The op the record names died with its git running (a pack-refs
        # killed with its container, say): the locks it left are removed,
        # whatever their age, as a git command-line op does before it starts.
        # A pack-refs that left packed-refs.lock behind fails every later
        # pack-refs, and every fetch that rewrites packed-refs, while it is
        # there. Only then: with no such record, a lock in the clone may be
        # a live op's.
        logger.warning(
            "The last git op on {path} never finished (its process died): removing what it left",
            path=os.fspath(repo_path),
        )
        step.removed(complete=git_cli.remove_dead_op_leftovers(Path(repo_path)))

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
    # (see GitRepackIncompleteError for the fetch that needs it). A geometric
    # repack needs no -k for that: it never looks at the refs.
    # -n: no update-server-info. Nothing serves a scope clone over dumb HTTP,
    # and on a repository with many branches .git/info/refs is large (7 MB
    # per clone of a 61k-branch one), rewritten on every repack.
    # The success check below counts only what is here now.
    before = _indexed_packs(_pack_dir_names(pack_dir) or frozenset())
    geometric = mode is RepackMode.geometric
    loose_before = _loose_objects_listed(repo_path) if geometric else frozenset()
    # A git that outlived its SIGKILL may still be renaming files in the pack
    # dir: a sweep then could delete a .pack whose .idx lands after it, so
    # _clean_up runs only once the group is gone. The next repack sweeps,
    # once the lock says git is gone.
    returncode, stderr = step.run(
        _repack_argv(git, repo_path, mode),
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
    loose = 0
    if geometric:
        # A good run keeps a few large packs, always fewer than the limit
        # (see git_cli.GEOMETRIC_MIN_PACK_LIMIT), and no loose object. So it
        # counts as good when what is left from before it would not mark the
        # clone due again. A git that did nothing and still reads as exit 0
        # leaves all of it: without the failure and its cooldown the clone
        # would be repacked after every fetch.
        loose = len(loose_before & _loose_objects_listed(repo_path)) * _LOOSE_OBJECT_DIRS
        incomplete = packs >= _repack_pack_limit() or loose >= _LOOSE_OBJECTS_REPACK_LIMIT
    else:
        incomplete = packs > 1
    if incomplete:
        _clean_up()
        raise GitRepackIncompleteError(packs, loose=loose)


@dataclass
class _RepackStep:
    """How each git command of one repack runs.

    How each git command of one repack runs: under the repack lock and the
    clone's, whose fds (``lock_fds``) git inherits, and under the watchdog
    whose pipe's read end is ``stdin`` (see _watched_argv), until the
    repack's one deadline (``time.monotonic()``), or for a ref step the ref
    steps' own, earlier one. ``outlived`` says whether one of them is still
    running after its stop (stuck in uninterruptible I/O), and so may still
    write into the clone; ``left_behind``, whether something a git left
    could not be removed.
    """

    env: dict[str, str]
    deadline: float
    timeout: float  # the repack's, for the TimeoutError, which names the step
    refs_deadline: float
    refs_timeout: float  # the ref steps' share of it
    term_grace: float
    lock_fds: tuple[int, ...]
    stdin: int
    outlived: bool = False
    left_behind: bool = False

    def removed(self, *, complete: bool) -> None:
        """Note a clean-up's outcome: whether all of what it was for is gone."""
        if not complete:
            self.left_behind = True

    def run(
        self,
        argv: list[str],
        *,
        what: str,
        after_stop: Callable[[], None],
        refs_step: bool = False,
    ) -> tuple[int, bytes]:
        """Run ``argv`` until the repack's deadline; return its exit status and stderr.

        Run ``argv`` (an ``sh`` under the watchdog, from _watched_argv)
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
        proc = subprocess.Popen(  # noqa: S603  # sh's fixed watchdog script, then git's argv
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
            msg = f"{limit} ran out during {what}"
            raise TimeoutError(msg) from None
        except BaseException:
            self._stop(proc, 0.0, after_stop, what)
            raise
        # Set once communicate() returned: typeshed's int | Any is for before.
        return cast("int", proc.returncode), stderr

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
    """Turn the clone's reflogs off, set them aside for removal, and pack its refs.

    A clone an earlier release made with libgit2 keeps every ref in a file of
    its own, and a reflog file beside each: on a clone of a repository with
    63,207 branches 250 MB of ref files and 250 MB of reflogs on 4 KB blocks,
    against 33 MB of objects, in 126,000 files. ``git pack-refs --all`` writes
    every ref into the one packed-refs file (6.7 MB there) and removes the ref
    files (1.5 s there on ext4). The reflogs go with their directory, moved
    aside here in one rename and removed once the clone's lock is released
    (``_remove_reflogs_set_aside``; ``git reflog expire --all`` took 2.4 s and
    leaves a file per ref, which git keeps appending to). Only once reflogs are
    off in the clone's config: git appends to a reflog that exists whatever the
    setting, and creates one only while it is on; libgit2 1.9.7 writes none
    while it is off (both measured). Nothing in OPAL reads a reflog. The
    setting is replaced, not set: a clone made by ``git clone -c
    core.logAllRefUpdates=false``, with no -c for it before ``clone``, has it
    twice, clone's own true and then false, and git config refuses to set a key
    that has more than one value (status 5).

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
    a signal (killed_by_signal): git removes its own when it exits
    with a status of its own, and a lock there then is another op's (a
    pack-refs exits 128 on a packed-refs.lock it finds, git config 255 on a
    config.lock). What cannot be removed keeps the repack recorded in the
    clone's lock file, for the next op on the clone to try again.
    """
    path = os.fspath(repo_path)
    git_dir = Path(repo_path) / ".git"
    returncode = _run_ref_step(
        step,
        git,
        repo_path,
        "config",
        ["config", "--replace-all", _REFLOGS_SETTING, "false"],
        refs_only=refs_only,
    )
    if returncode is None:
        return
    if returncode == 0:
        _set_reflogs_aside(git_dir)
    returncode = _run_ref_step(
        step, git, repo_path, "pack-refs", ["pack-refs", "--all"], refs_only=refs_only
    )
    if returncode != 0:
        return
    # --all leaves no ref in a file of its own but a symbolic one.
    loose = _loose_ref_count(git_dir)
    if loose:
        _emit_ref_step_failed("pack_refs")
        message = f"git pack-refs in {path} exited 0 but left {loose} refs in files of their own"
        if refs_only:
            raise GitRepackError(0, message, command="git pack-refs")
        logger.warning("{message}", message=message)


# The ref step whose failure fails a run of the ref steps alone.
_REFS_RUN_FAILING_STEP = "pack-refs"


def _clean_up_ref_step(step: _RepackStep, repo_path: str | os.PathLike[str]) -> None:
    """Remove the locks a ref step's git left."""
    step.removed(complete=remove_kill_leftovers(Path(repo_path)))


def _run_ref_step(
    step: _RepackStep,
    git: str,
    repo_path: str | os.PathLike[str],
    name: str,
    args: list[str],
    *,
    refs_only: bool,
) -> int | None:
    """Run ``git <args>`` in the clone as a ref step of _tidy_refs.

    Returns:
        Its exit status, None once it ran past the ref steps' share of the
        timeout and was stopped (TimeoutError when that share is all of it,
        or when its git outlived the stop).
    """
    path = os.fspath(repo_path)
    what = f"git {name} in {path}"
    try:
        returncode, stderr = step.run(
            _watched_argv([git, "-C", path, *args]),
            what=what,
            after_stop=partial(_clean_up_ref_step, step, repo_path),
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
    if killed_by_signal(returncode):
        _clean_up_ref_step(step, repo_path)  # an OOM kill, say
    if returncode != 0:
        _emit_ref_step_failed(name.replace("-", "_"))
        if refs_only and name == _REFS_RUN_FAILING_STEP:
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


def _loose_ref_count(git_dir: Path) -> int:
    """Return the number of refs in files of their own under ``git_dir``/refs.

    The refs in files of their own under ``git_dir``/refs: every file but a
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
    """Move a clone's reflogs out of git's way in one rename.

    Move a clone's reflogs, the whole ``logs`` dir, out of git's way in one
    rename, to a name of its own that starts with git_cli.REFLOGS_SET_ASIDE:

    removing tens of thousands of files takes seconds on a slow volume,
    and minutes for a thread short of the GIL, too long to spend inside
    the repack's timeout and the clone's lock. Never raises.
    """
    logs = git_dir / "logs"
    try:
        logs.rename(git_dir / f"{git_cli.REFLOGS_SET_ASIDE}{secrets.token_hex(4)}")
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


def _reflogs_set_aside(git_dir: Path) -> list[Path]:
    """Return every reflog dir ``_set_reflogs_aside`` moved in ``git_dir``.

    Every reflog dir ``_set_reflogs_aside`` moved in ``git_dir``, those of a
    process that died before it removed them included.
    """
    try:
        with os.scandir(git_dir) as entries:
            return [Path(e.path) for e in entries if e.name.startswith(git_cli.REFLOGS_SET_ASIDE)]
    except OSError:
        return []


def _remove_reflogs(asides: list[Path]) -> None:
    """Remove ``asides``, counting a failure.

    Remove ``asides`` (see ``_remove_reflogs_set_aside``): a failure is
    logged by git_cli.remove_tree, and counted here.
    """
    for aside in asides:
        if not git_cli.remove_tree(aside):
            _emit_ref_step_failed("reflogs")


def _remove_reflogs_set_aside(git_dir: Path) -> bool:
    """Remove the reflogs ``_set_reflogs_aside`` moved, on a thread of its own.

    Remove the reflogs ``_set_reflogs_aside`` moved, on a daemon thread of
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
    """Remove the reflogs that a repack set aside and a dead process left.

    For a scopes leader's start: remove the reflogs that a repack set aside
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


def _watched_argv(argv: list[str]) -> list[str]:
    """Return ``argv`` under ``sh``, which starts the watchdog of the git command-line fetch.

    ``argv`` under ``sh``, which starts the watchdog the git command-line
    fetch uses (process_group.WATCHDOG_SCRIPT: the group ends itself when the process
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
        if Path(_OOM_SCORE_ADJ_PATH).exists()
        else ""
    )
    return watched_argv(argv, prelude=oom)


def _repack_argv(
    git: str, repo_path: str | os.PathLike[str], mode: RepackMode = RepackMode.full
) -> list[str]:
    """The command ``_run_repack`` runs: git repack under the watchdog (_watched_argv).

    ``pack.packSizeLimit=0``: an operator's global git config must not
    split the merged pack, which would read as an incomplete repack every
    time.

    ``--geometric=2``: git merges the smallest packs, with every object in
    them and every loose one, whether a ref reaches it or not, so that each
    pack left holds at least twice the objects of the next smaller one. It
    takes neither ``-a`` nor ``-k``. ``repack.writeBitmaps=false``: git
    refuses a geometric repack that is to write bitmaps, which an operator's
    global git config can turn on.
    """
    argv = [
        git,
        "-C",
        os.fspath(repo_path),
        "-c",
        "pack.threads=1",
        "-c",
        "pack.packSizeLimit=0",
    ]
    if mode is RepackMode.geometric:
        argv += ["-c", "repack.writeBitmaps=false", "repack", "--geometric=2", "-d", "-n", "-q"]
    else:
        argv += ["repack", "-a", "-d", "-k", "-n", "-q"]
    return _watched_argv(argv)


_OOM_SCORE_ADJ_PATH = "/proc/self/oom_score_adj"


def _indexed_packs(names: frozenset[str]) -> frozenset[str]:
    """The ``pack-*.pack`` names in ``names`` that have their ``.idx``."""
    return frozenset(n for n in names if _is_pack(n) and _index_name(n) in names)


# --- scope clone repack: when the sync runs it --------------------------------
#
# A fetch that leaves a clone at SCOPES_GIT_REPACK_PACK_LIMIT, or at
# _LOOSE_OBJECTS_REPACK_LIMIT, only marks it due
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
_REPACK_EXECUTOR_SLACK_SECONDS = _REPACK_TERM_GRACE_SECONDS + _REPACK_KILL_WAIT_SECONDS + 10.0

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
_repack_failed_at: dict[str, float] = {}

# Latched the first time git turns out not to be installed: one ERROR, then
# every later repack in this process is skipped. Also inherited across fork:
# the child runs from the same image. Per process on purpose: a missing git
# fails at once, so a new process finding out again costs nothing.
_repack_git_missing = False

# Sync passes running in this process right now (phases 1 and 2; a pass leaves
# the count before it repacks). The leader runs up to two at once, a poll and
# one of every scope (the watcher's pass queue). A repack does not start while
# one runs: the pass's syncs of a clone being repacked would wait for the
# repack under that clone's lock_source, and phase 2 starts only once phase 1
# has synced every clone, so a repack during phase 1 would hold up the whole
# pass, every other clone's scopes included, until it ended. The mark stays,
# and the pass repacks it at its end: of two, the last one to end. Mutated only
# on the event loop; a forked child starts from 0.
_sync_passes_in_flight = 0


@dataclass
class _SyncPass:
    """The sync pass a task runs in: see GitPolicyFetcher.sync_pass."""

    started: dt.datetime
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
    # Sources whose fetch a sync of this pass would have run, but its scope had
    # another op alive (GitScopeOpInFlightError): the clone's next sync in the pass
    # fetches it in its place (GitPolicyFetcher._fetch_left_to_this_sync).
    fetches_left: set[str] = field(default_factory=set)
    # Source id -> every branch the scopes the pass listed track on that clone,
    # those it does not poll included: what a git command-line fetch of the
    # pass asks for (GitPolicyFetcher._requested_branches).
    tracked_branches: dict[str, frozenset[str]] = field(default_factory=dict)
    # Source URL (redacted) -> how many of the pass's syncs skipped that clone
    # because a git op of this process was still running on it: logged in one
    # WARNING as the pass ends (_log_in_flight_skips).
    in_flight_skips: dict[str, int] = field(default_factory=dict)
    # Sources whose clones the pass could not bring up to date, for a reason
    # that may pass by itself (GitPolicyFetcher.trouble).
    unreached: set[str] = field(default_factory=set)
    # The new head of each notice the pass sent -> how many scopes it told.
    told: Counter[str] = field(default_factory=Counter)
    # Set when sync_pass() exits. A task the pass started can outlive it with
    # the pass still in its context; an ended pass counts as none.
    ended: bool = False


# Per task, not per process: asyncio copies the context into every task it
# starts, so the syncs a pass runs see that pass, while a sync a bundle request
# or a refresh asked for, running beside the pass in a task of its own, sees
# none.
_current_sync_pass: ContextVar[_SyncPass | None] = ContextVar("_current_sync_pass", default=None)


def _running_sync_pass() -> _SyncPass | None:
    """The pass the calling task runs in, or None outside one or once that pass has ended."""
    sync_pass = _current_sync_pass.get()
    if sync_pass is None or sync_pass.ended:
        return None
    return sync_pass


def _log_in_flight_skips(sync_pass: _SyncPass) -> None:
    """Log the pass's one WARNING for its syncs that skipped a busy clone.

    The pass's one WARNING for its syncs that skipped a clone because a git
    op of this process was still running on it (each logged at DEBUG and
    counted as it was skipped), naming each clone once.
    """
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
    # refused host key, a download stopped at SCOPES_GIT_MAX_CLONE_BYTES.
    FAILED = "failed"
    # It never reached the remote: the clone busy, a local failure, the
    # zombie cap, a cancel.
    NOT_REACHED = "not_reached"


class _SyncFetch(Enum):
    """How a sync's own fetch ended, for _sync_valid_clone."""

    FETCHED = "fetched"
    # Not fetched, and the sync goes on to check the scope for changes.
    NOT_FETCHED = "not_fetched"
    # The sync ends here, with nothing more done (it returns False).
    SYNC_ENDS = "sync_ends"


class _SyncAgain(Enum):
    """Why a sync did not fetch and asks to run once more.

    Why a sync (GitPolicyFetcher._sync_once) did not fetch and asks to run
    once more, besides a git op still running on its clone.
    """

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

# The branch of a scope that follows the remote's default branch. PUT /scopes refuses it, and
# scopes stored before it did are still served. In a clone it is a symbolic ref to the default
# branch's own, and no remote has a branch of that name to fetch.
DEFAULT_BRANCH = "HEAD"


def _can_be_a_branch(name: str, remote: str) -> bool:
    """Return whether a fetch can ask for the branch ``name``.

    Whether a fetch can ask for the branch ``name``: one that cannot be a
    ref (``x~1``, an empty name) no fetch brings, nor one whose remote-tracking
    ref libgit2 cannot look up (_REF_NAME_MAX_BYTES).
    """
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
_fetch_marks_warned: set[str] = set()
# (source id, branch) of each branch _narrow_fetch_args left out of a fetch: a
# WARNING once each.
_unfetchable_branches_warned: set[tuple[str, str]] = set()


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
            new.replace(path)
        except BaseException:
            new.unlink(missing_ok=True)
            raise
    if _FETCH_MARK_ALL in names:
        _tidy_fetch_marks(marks, started)


def _tidy_fetch_marks(marks: Path, all_at: float) -> None:
    """Remove every fetch mark dated before ``all_at``, when ALL is dated then.

    Remove every mark dated before ``all_at``, when ALL is dated then: none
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


def _bounded_fresh_within(seconds: object) -> float | None:
    """Return a published fresh_within as seconds in (0, 55], or None.

    A published fresh_within as a number of seconds in (0, 55], or None (not
    the sync a policy bundle request waits for).
    """
    try:
        # Any value: float() raises TypeError for one it cannot read.
        value = float(cast("SupportsFloat", seconds))
    except TypeError, ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(value, _FRESH_WITHIN_MAX_SECONDS)


def fetch_mark_after(repo_path: Path, branch: str, t: float) -> bool | None:
    """Return whether a fetch of the clone that started after ``t`` brought ``branch``.

    Whether a git command-line fetch of the clone at ``repo_path`` that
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
            return (marks / name).stat().st_mtime > t
        except OSError:
            return False

    if dated_after(_fetch_mark_name(branch)) or dated_after(_FETCH_MARK_ALL):
        return True
    if dated_after(_fetch_failed_mark_name(branch)) or dated_after(_FETCH_MARK_FAILED):
        return False
    return None


def clone_has_branch(repo_path: Path, branch: str, remote: str = "origin") -> bool:
    """Return whether the clone at ``repo_path`` has the remote-tracking ref of ``branch``.

    One ref lookup, on a fresh handle, for the reason _get_current_branch_head
    gives. False when there is no clone (yet) and for a name that cannot be a
    branch. False too for a clone that may hold what another scope's
    credentials fetched (_served_clone_problem), which the next sync clones
    again.
    """
    if _served_clone_problem(repo_path) is not None:
        return False
    try:
        repo = Repository(str(repo_path))
    except pygit2.GitError:
        return False
    try:
        return RepoInterface.has_remote_branch(repo, branch, remote)
    finally:
        repo.free()


# A branch's fetch mark name, as _fetch_mark_name and _fetch_failed_mark_name
# write it: the branch's hash in group 1.
_FETCH_MARK_NAME_RE = re.compile(r"\A([0-9a-f]{32})(?:\.failed)?\Z")
# A temp file of the mark writer (_write_fetch_marks), of any mark.
_FETCH_MARK_TEMP_RE = re.compile(r"\A\.(?:[0-9a-f]{32}(?:\.failed)?|ALL|FAILED)\.[0-9a-f]{8}\Z")


def _stale_fetch_mark(entry: os.DirEntry[str], tracked: AbstractSet[str], before: float) -> bool:
    """Whether remove_stale_fetch_marks removes ``entry``."""
    if not entry.is_file(follow_symlinks=False):
        return False
    info = entry.stat(follow_symlinks=False)
    if _FETCH_MARK_TEMP_RE.match(entry.name):
        return info.st_ctime < before - _FETCH_MARK_TEMP_SECONDS
    named = _FETCH_MARK_NAME_RE.match(entry.name)
    return named is not None and named.group(1) not in tracked and info.st_mtime < before


def remove_stale_fetch_marks(repo_path: Path, branches: AbstractSet[str], before: float) -> int:
    """Remove the stale fetch marks of the clone at ``repo_path``; return how many.

    Remove the branch fetch marks of the clone at ``repo_path``, of success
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
        stale = [entry.name for entry in entries if _stale_fetch_mark(entry, tracked, before)]
    removed = 0
    for name in stale:
        try:
            (marks / name).unlink()
        except FileNotFoundError:
            continue
        removed += 1
    return removed


# source_id -> time.monotonic() when _log_cooldown_once last logged it.
_repack_cooldown_logged_at: dict[str, float] = {}

# Logged once per process, the first time SCOPES_GIT_REPACK_PACK_LIMIT is 1.
_repack_limit_clamp_logged = False


def _repack_pack_limit() -> int:
    """SCOPES_GIT_REPACK_PACK_LIMIT as the repack uses it: 0 when off, and never 1.

    A clone holds at least one pack after any fetch, so at 1 every fetch would mark it and every
    repack would rewrite it whole.
    """
    global _repack_limit_clamp_logged  # noqa: PLW0603  # module state the tests use by name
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


def _record_repack_failure(
    repo_path: str | os.PathLike[str], mode: RepackMode = RepackMode.full
) -> None:
    """Stamp the clone's failure marker with now, and the repack's ``mode``; never raises."""
    marker = _repack_failed_marker(repo_path)
    content = _GEOMETRIC_REPACK_FAILED if mode is RepackMode.geometric else b""
    try:
        marker.touch()
        # Written only when it changes: on a full disk, which fails repacks,
        # the write would empty the file and then fail.
        if marker.read_bytes() != content:
            marker.write_bytes(content)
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


def _next_repack_mode(repo_path: str | os.PathLike[str]) -> RepackMode:
    """The mode the clone's next repack runs in.

    Geometric when SCOPES_GIT_REPACK_MODE says so and this server can
    (git_cli.geometric_repack_problem), unless the clone's last repack was a
    geometric one that did not finish, by its failure marker: what geometric
    repacks keep failing on, a full one may get past. A full one that fails
    is followed by a geometric one again, so a clone too large for a full
    repack is not left with that alone.

    Blocking.
    """
    if (
        git_cli.repack_mode() is not RepackMode.geometric
        or git_cli.geometric_repack_problem() is not None
    ):
        return RepackMode.full
    try:
        geometric_failed = _repack_failed_marker(repo_path).read_bytes() == _GEOMETRIC_REPACK_FAILED
    except OSError:
        geometric_failed = False
    return RepackMode.full if geometric_failed else RepackMode.geometric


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
    window = _REPACK_FAILURE_COOLDOWN_SECONDS + _repack_timeout_seconds() + _REPACK_STOP_SECONDS
    return -_REPACK_FAILURE_COOLDOWN_SECONDS <= age < window


def _repack_lock_held(repo_path: str | os.PathLike[str]) -> bool:
    """Return whether a repack holds the pod-wide repack lock right now.

    Whether a repack holds the pod-wide repack lock right now (probed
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
    """A clone a fetch left at the pack limit.

    A clone a fetch left at the pack limit: what its repack logs and
    tags, and no handle, fd or credential.
    """

    source_id: str
    repo_path: str
    scope_id: str  # of the sync whose fetch marked it: the span's resource
    url: str  # redacted


# source_id -> its clone, marked due by a fetch and repacked at the end of the
# next sync pass, or by the refresh that marked it. Mutated only on the event
# loop, so no lock. Inherited across fork on purpose: the preload in the
# gunicorn master marks but never repacks, and the forked leader's first pass
# runs what it marked.
_repacks_due: dict[str, _DueRepack] = {}


def _repack_cooling_down(source_id: str) -> bool:
    failed_at = _repack_failed_at.get(source_id)
    return failed_at is not None and time.monotonic() - failed_at < _REPACK_FAILURE_COOLDOWN_SECONDS


class _RepackSizes(NamedTuple):
    bytes_before: int
    packs_after: int
    bytes_after: int


def _tree_disk_bytes(path: Path) -> int:
    """Return the bytes the files and directories under ``path`` take on disk.

    Bytes the files and directories under ``path`` take on disk (allocated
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


def _ref_disk_bytes(repo_path: str | os.PathLike[str]) -> tuple[int, int]:
    """Return what a scope clone's refs and its reflogs take on disk.

    What a scope clone's refs (refs/ and packed-refs) and its reflogs
    (logs/) take on disk (allocated blocks), for the log line: what the ref
    steps are for.
    """
    git_dir = Path(repo_path) / ".git"
    refs = _tree_disk_bytes(git_dir / "refs")
    with suppress(OSError):
        refs += os.lstat(git_dir / "packed-refs").st_blocks * 512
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
                # One that vanished between the listing and the stat counts as 0.
                with suppress(OSError):
                    total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return total


def _repack_clone_exclusive(
    repo_path: str | os.PathLike[str],
    timeout: float,
    *,
    refs_only: bool = False,
    mode: RepackMode = RepackMode.full,
) -> _RepackSizes | None:
    """Run a repack, or its ref steps alone, under the process-wide single-flight lock.

    ``_repack_clone`` in ``mode``, or ``_pack_clone_refs`` when
    ``refs_only``, under the process-wide single-flight lock.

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
        if refs_only:
            ran = _pack_clone_refs(repo_path, timeout)
        else:
            ran = _repack_clone(repo_path, timeout, mode=mode)
        if not ran:
            return None
        return _RepackSizes(
            bytes_before=bytes_before,
            packs_after=_count_pack_files(repo_path),
            bytes_after=_pack_dir_bytes(repo_path),
        )
    finally:
        lock.release()


def _emit_repack_attempt(
    outcome: str,
    seconds: float | None = None,
    *,
    refs_only: bool = False,
    mode: RepackMode = RepackMode.full,
) -> None:
    # The counter is per attempt, never per skip: a skip happens on every
    # fetch of a clone below the limit. Tagged by outcome, and a repack by the
    # mode that ran, never by scope or source, to keep the cardinality fixed.
    # The duration is a distribution, not a gauge: a gauge keeps only the last
    # value of each flush interval, and every repack's duration matters. A run of the ref
    # steps alone has metrics of its own, git_pack_refs, so that git_repack's
    # counts and durations stay those of repacks.
    metric = "opal_server.scopes." + ("git_pack_refs" if refs_only else "git_repack")
    tags = {"outcome": outcome}
    if not refs_only:
        tags["mode"] = mode.value
    metrics.increment(metric, tags=tags)
    if seconds is not None:
        metrics.distribution(f"{metric}_seconds", seconds, tags=tags)


def _emit_repack_skipped() -> None:
    # A clone at or over the limit whose repack did not start because another
    # repack is running, in this process or anywhere in the pod. Counted,
    # unlike the skips below the limit, so that a repack lock nobody
    # releases (a holder stuck in uninterruptible I/O) shows up: skips
    # climbing while git_repack stays flat. Tagged like the backoff skip,
    # by reason only.
    metrics.increment("opal_server.scopes.git_op_skipped", tags={"reason": "repack_running"})


def _lock_is_busy(lock: asyncio.Lock) -> bool:
    """Whether acquiring ``lock`` now would wait: it is held, or a task is queued for it.

    locked() alone is not enough: between a release and the queued task
    it wakes taking the lock, locked() is False, and an acquire then
    queues behind that task's whole hold. asyncio.Lock has no public way
    to ask, nor a non-blocking acquire. Its queue is ``_waiters`` on
    CPython 3.14 and 3.15; without one this falls
    back to locked() alone. A cancelled waiter does not count, as it does
    not for the lock's own acquire.
    """
    waiters = getattr(lock, "_waiters", None) or ()
    return lock.locked() or any(not w.cancelled() for w in waiters)


# The source id of each sync somebody asked for, such as a refresh's or a PUT's,
# that waits for its clone's lock or holds it, once per sync (_lock_for_sync).
_asked_syncs: list[str] = []


class PolicyFetcherCallbacks:
    """What a policy fetcher calls when the branch it follows moves; this one does nothing."""

    async def on_update(self, old_head: str | None, head: str) -> None:
        """Called once the branch moved from ``old_head`` (None: no head before) to ``head``."""

    async def on_fetched(self, moved: Mapping[str, str]) -> None:
        """Called before on_update, once a fetch outside a sync pass moved or brought branches.

        Args:
            moved: Those of them that a sync waited for, each with its new head.
        """


class PolicyFetcher:
    """Fetches a policy and tells its ``callbacks`` when it changes."""

    def __init__(self, callbacks: PolicyFetcherCallbacks) -> None:
        self.callbacks = callbacks


def remote_branch_commit(repo: Repository, remote: str, branch: str) -> pygit2.Commit:
    """Return the commit ``branch`` of ``remote`` is at in the clone.

    The commit ``branch`` of ``remote`` is at in the clone: what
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
        msg = f"{branch!r} names no ref"
        raise KeyError(msg) from None
    return ref.peel(pygit2.Commit)


def _branch_has_commit(repo: Repository, remote: str, branch: str, commit: str) -> bool:
    """Whether ``commit`` is the head of a branch in the clone, or in its history.

    Not whether the clone has it: a fetch may have brought it with another branch, which says
    nothing of this one.

    Args:
        repo: The clone.
        remote: The remote's name.
        branch: The branch.
        commit: What the caller calls the commit, any text. Text that names none is not there.
    """
    try:
        head = remote_branch_commit(repo, remote, branch).id
        wanted = repo.revparse_single(commit).peel(pygit2.Commit).id
        return head == wanted or repo.descendant_of(head, wanted)
    except KeyError, ValueError, pygit2.GitError:
        return False


def _local_branch_of(scope_id: str) -> str:
    """The branch of a scope's own in its clone: GitPolicyFetcher.local_branch_name."""
    name = f"scopes/{scope_id}"
    return name if reference_is_valid_name(name) else f"scopes-hex/{scope_id.encode().hex()}"


def _told_head(repo: Repository, scope_id: str) -> str | None:
    """The head a scope's clients were last told, as its local branch says; None without one."""
    try:
        local_branch = RepoInterface.get_local_branch(repo, _local_branch_of(scope_id))
    except pygit2.GitError, ValueError:
        # One that cannot be read counts as none: the scope's sync meets the same error, and
        # reports it.
        return None
    return None if local_branch is None else str(local_branch.target)


class ComparedBranch(NamedTuple):
    """A branch of a clone, and the scopes on it whose clients were not told of its head.

    Not ``complete`` when it leaves out scopes that wait for the branch to be read from the remote
    (GitPolicyFetcher.read_since_start): it is to be compared again after the next fetch, also
    when that fetch does not move it.
    """

    branch: str
    head: str
    behind: list[str]
    complete: bool = True


class BranchState(NamedTuple):
    """A branch of a clone: its head, None without one, and whether it has some commit."""

    head: str | None
    has_commit: bool


class RepoInterface:
    """Manages a git repo with pygit2."""

    @staticmethod
    def has_remote_branch(repo: Repository, branch: str, remote: str) -> bool:
        """Return whether the clone has the remote-tracking ref of ``branch``."""
        try:
            repo.lookup_reference(f"refs/remotes/{remote}/{branch}")
        except KeyError, pygit2.InvalidSpecError, ValueError:
            # Nor one that cannot be a ref (an empty name, ``x~1``, a name
            # too long for libgit2: ValueError): no fetch brings it, so its
            # scope reports a missing branch.
            return False
        else:
            return True

    @staticmethod
    def get_local_branch(repo: Repository, branch: str) -> pygit2.Reference | None:
        """Return the local branch ``branch``, or None when there is none."""
        try:
            return repo.lookup_reference(f"refs/heads/{branch}")
        except KeyError:
            return None

    @staticmethod
    def get_commit_hash(repo: Repository, branch: str, remote: str) -> str | None:
        """Return the hash of the commit ``branch`` of ``remote`` is at, or None."""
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
    ) -> None:
        """Verify that the repo found in the directory matches the repo to clone.

        Verifies that the repo we found in the directory matches the repo we
        are wishing to clone: a remote's URL is the source's, or the source's
        without its credentials (stored_remote_url).

        Raises:
            ValueError: no remote of the repo has the source's URL.
        """
        expected = {expected_remote_url, stored_remote_url(expected_remote_url)}
        for remote in repo.remotes:
            url = remote.url
            if url is not None and url in expected:
                logger.debug(
                    "found target repo url is referred by remote: {}, url={}",
                    remote.name,
                    redact_url(url),
                )
                return
        found = [None if r.url is None else redact_url(r.url) for r in repo.remotes]
        error: str = (
            f"Repo mismatch! No remote matches target url: {redact_url(expected_remote_url)}, "
            f"found urls: {found}"
        )
        logger.error(error)
        raise ValueError(error)


def diff_base_commit(repo: Repo, base_hash: str | None, head: GitCommit) -> GitCommit | None:
    """Return the commit a client's ``base_hash`` names, when a bundle may be diffed from it.

    The commit a client's ``base_hash`` names, when a policy bundle may be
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
    if base_hash is None or not _COMMIT_HASH_RE.match(base_hash):
        return None
    try:
        base_commit = repo.commit(base_hash)
        in_history = base_commit.hexsha == base_hash and repo.is_ancestor(base_commit, head)
    except ValueError, GitCommandError:
        return None
    return base_commit if in_history else None


def _diff_base_hash(repo: Repository, base_hash: str | None, head: pygit2.Oid) -> str | None:
    """Return ``base_hash`` when a bundle of ``head`` may be diffed from it, else None.

    The rule of diff_base_commit, read with pygit2 for the key of a bundle.
    """
    if base_hash is None or not _COMMIT_HASH_RE.match(base_hash):
        return None
    try:
        base = repo.get(base_hash)
        if not isinstance(base, pygit2.Commit):
            return None
        in_history = base.id == head or repo.descendant_of(head, base.id)
    except KeyError, ValueError, pygit2.GitError:
        return None
    return base_hash if in_history else None


# How long a server worker counts a commit its clone has not reached as held since a request first
# sent it as base_hash: a fetch since then that did not bring the commit shows that the branch does
# not hold it. It is five times opal-client's longest wait between two retries, as a retry can
# reach a worker that has not seen the commit yet, and starts that worker's count. Not for good: a
# commit that a force push took off the branch can be pushed again.
HELD_COMMIT_SECONDS = 600.0


def base_hash_not_reached(repo: Repo, base_hash: str | None, head: GitCommit) -> bool:
    """Return whether the clone, at ``head``, has not reached a client's ``base_hash``.

    Whether the clone, at ``head``, has not reached a client's
    ``base_hash``: the full hash of a commit the clone does not have, or of
    one whose history holds ``head`` (GitPolicyFetcher.branch_behind, for
    the policy repository's clone).

    A client that sends such a base_hash holds a newer commit than this
    clone, from a server whose clone was fetched later, unless a force push
    has taken it off the branch since or it was never the repository's: only
    a fetch can tell. False for any other base_hash (one diff_base_commit
    diffs from, or one the full bundle answers at once).
    """
    if base_hash is None or not _COMMIT_HASH_RE.match(base_hash):
        return False
    base_sha = bytes.fromhex(base_hash)
    try:
        kind = repo.odb.info(base_sha).type
    except ValueError:
        # git cat-file: missing.
        return True
    if kind != b"commit" or base_hash == head.hexsha:
        return False
    try:
        # git merge-base reads each commit as its hash.
        return repo.is_ancestor(head, GitCommit(repo, base_sha))
    except GitCommandError:
        return False


# PBKDF2 rounds for a userpass source's password in its clone id: the id is
# in directory names, purge messages and logs, and a guessable password hashed
# once could be found from it by trying candidates. Salted with the URL, so
# that no table of hashes serves two URLs. A token or a private key, which
# nobody picks by hand, is hashed once.
_PASSWORD_HASH_ROUNDS = 100_000


# (password, URL) -> _stretched_password's hash, per process.
_stretched_passwords: dict[tuple[str, str], str] = {}
# How many threads compute clone ids at once (compute_clone_ids): they are the
# default executor's, which serves the policy route's bundles too.
_CLONE_ID_THREADS = 4


def _stretched_password(password: str, url: str) -> str:
    """Return the PBKDF2 stretch of ``password`` for ``url``, computed once per process.

    Once per password and URL in a process (7 to 50 ms each), whatever the
    number of scopes, syncs and requests that read the id; compute_clone_ids
    computes it off the event loop.
    """
    key = (password, url)
    stretched = _stretched_passwords.get(key)
    if stretched is None:
        stretched = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            f"opal-scope-clone:{url}".encode(),
            _PASSWORD_HASH_ROUNDS,
        ).hex()
        _stretched_passwords[key] = stretched
    return stretched


async def compute_clone_ids(sources: Iterable[object]) -> None:
    """Compute, on threads, the slow part of the clone ids of the scope ``sources``.

    Compute, on threads, the slow part of the clone ids of the scope
    ``sources`` this process has not computed yet (a userpass password's
    PBKDF2, an SSH key's parse), so that GitPolicyFetcher.source_id, which runs
    on the event loop, finds it cached. Nothing with
    SCOPES_GIT_CLONE_PER_CREDENTIALS off. Never raises: what fails here is
    computed by source_id when it is read.

    pbkdf2_hmac lets go of the GIL, so a few run at once.
    """
    if not opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS:
        return
    work: dict[object, Callable[[], str]] = {}
    for source in sources:
        if not isinstance(source, GitPolicyScopeSource):
            continue
        auth = source.auth
        if isinstance(auth, UserPassAuthData):
            key = (auth.password, source.url)
            if key not in _stretched_passwords:
                work[key] = partial(_stretched_password, *key)
        elif isinstance(auth, SSHAuthData) and auth.private_key not in _ssh_key_fingerprints:
            work[auth.private_key] = partial(_ssh_key_fingerprint, auth.private_key)
    if not work:
        return
    limit = asyncio.Semaphore(_CLONE_ID_THREADS)

    async def _one(compute: Callable[[], str]) -> None:
        async with limit:
            await run_sync(compute)

    try:
        await asyncio.gather(*(_one(compute) for compute in work.values()))
    except Exception as e:  # noqa: BLE001  # never raises: source_id computes it when read
        logger.warning(
            "Could not compute {count} clone ids off the event loop; they are "
            "computed when read: {err!r}",
            count=len(work),
            err=e,
        )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _private_numbers(text: str) -> list[str | int] | None:
    """Return the numbers that make the private key ``text`` parses to, or None.

    The numbers that make the private key ``text`` parses to (OpenSSH or PEM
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
_ssh_key_fingerprints: dict[str, str] = {}


def _ssh_key_fingerprint(private_key: str) -> str:
    """Return a hash of the SSH private key ``private_key`` holds.

    A hash of the SSH private key ``private_key`` holds, the same for every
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


def _credentials_fingerprint(url: str, auth: object) -> str | None:
    """Return what sets apart the clones of ``url`` fetched with ``auth``.

    What sets apart the clones of ``url`` fetched with ``auth``: its type,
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


# The callbacks of a GitPolicyFetcher made without any: one instance for all.
_NO_CALLBACKS = PolicyFetcherCallbacks()


class GitPolicyFetcher(PolicyFetcher):
    """Clones and fetches a scope's policy source with git, and serves its policy bundles.

    The class attributes are this process's state of every scope clone, shared
    by the fetchers of all scopes.
    """

    # source id -> the lock every change to the clone takes (lock_source).
    repo_locks: ClassVar[dict[str, asyncio.Lock]] = {}
    # clone path -> the cached pygit2 handle on the clone.
    repos: ClassVar[dict[str, Repository]] = {}
    # source id -> when the clone was last fetched or cloned whole.
    repos_last_fetched: ClassVar[dict[str, dt.datetime]] = {}
    # source_id -> how long the periodic pass keeps skipping this source after
    # consecutive clone/fetch failures. Per process and in memory only.
    #
    # Mutated ONLY on the event loop: the awaited outcome of a git op is what
    # counts, so a daemon thread that finally returns long after its awaiter
    # timed out never touches this (that late result is unobserved by
    # construction — see run_in_git_executor). No lock is therefore needed, and
    # the read in fetch_and_notify_on_changes deliberately happens before
    # lock_source so a skipped source costs nothing.
    source_backoff: ClassVar[dict[str, SourceBackoff]] = {}
    # With the git command line: source id -> branch -> how many syncs that
    # wait for the clone want it (each adds its own before lock_source, and
    # takes it out when it ends with it still there); the clone's next fetch
    # takes them all, replacing the dict, so a sync tells its own entry by the
    # dict it added it to.
    pending_branches: ClassVar[dict[str, dict[str, int]]] = {}
    # With the git command line: source id -> branch -> (start, succeeded) of
    # the last fetch that asked for that branch (see _fetched_after).
    branch_attempts: ClassVar[dict[str, dict[str, tuple[dt.datetime, bool]]]] = {}
    # source id -> the clones and fetches of it that failed in a row, for the
    # leader's opal_server.scopes.repo_fetch_failures; counted whatever the
    # backoff, and dropped by its next success.
    fetch_failures: ClassVar[dict[str, int]] = {}
    # source id -> why its clone or fetch failed, and when that was logged at
    # ERROR, for the last such line since its last success: its next failures
    # for the same reason are logged at DEBUG for an hour (_level_of_failure),
    # and its next success at INFO. Dropped by that success, by a failure that
    # is logged every time (_FAILURES_LOGGED_EVERY_TIME), with the source
    # (forget_source_backoff), and before the fork (reset_caches).
    failures_logged: ClassVar[dict[str, _LoggedFailure]] = {}
    # source id -> the branches of it whose absence from the remote was logged
    # at ERROR (_report_missing_branch): logged at DEBUG while they stay
    # missing, and at INFO once a sync finds one there again. Dropped with the
    # source (forget_source_backoff), by a sync pass for a branch no stored
    # scope is on any more (sync_pass), and before the fork (reset_caches).
    missing_branches: ClassVar[dict[str, set[str]]] = {}
    # The ids of the sources whose last clone or fetch was refused because they
    # are on a private address, or redirect to one; kept as fetch_failures is.
    # A source in its backoff is skipped, and still in here.
    private_sources: ClassVar[set[str]] = set()
    # source id -> scope id -> the branch whose head this process last moved
    # the scope's local branch to (_notify_on_changes). A head that does not
    # follow the local branch's is a rewrite of the branch only when the scope
    # was on that branch: a scope moved to another branch of its repository
    # goes to a head of another history. Per process: a scope's first sync in
    # it reports no rewrite.
    scope_branches: ClassVar[dict[str, dict[str, str]]] = {}
    # source id -> scope id -> the head the scope's clients were last told, as
    # its local branch says too, so that comparing the scopes on a branch
    # (scopes_behind) reads no ref for each of them. Set where that branch is
    # made or moved (_notify_on_changes), and dropped with the clone (_clone).
    told_heads: ClassVar[dict[str, dict[str, str]]] = {}
    # source id -> branch -> the head the scopes on it were last compared with
    # (scopes_behind): after a fetch that did not move the branch since, only
    # those are looked at that are owed a notice whatever the head is. Dropped
    # as told_heads is, and a branch's once a scope on it is told another head
    # (_notify_on_changes).
    compared_heads: ClassVar[dict[str, dict[str, str]]] = {}
    # (source id, branch) -> its head, and the earlier heads that were checked
    # for a rewritten history against it (_report_rewritten_history).
    history_checked: ClassVar[dict[tuple[str, str], tuple[str, set[str]]]] = {}
    # When this server started, if it may serve clones from its disk that were
    # not fetched since (SCOPES_KEEP_LAST_POLICY; see read_since_start); else
    # None. Set before any git runs (note_start_from_disk): in gunicorn's
    # master where it preloads the scopes, and kept across the fork
    # (reset_caches), else in each worker as it starts.
    started_from_disk_at: ClassVar[dt.datetime | None] = None

    def __init__(
        self,
        base_dir: Path,
        scope_id: str,
        source: GitPolicyScopeSource,
        callbacks: PolicyFetcherCallbacks = _NO_CALLBACKS,
        *,
        remote_name: str = "origin",
        liveness_probe: Callable[[], Awaitable[bool]] | None = None,
        also_branches: Collection[str] = (),
        counts_in_backoff: bool = True,
        only_tells: bool = False,
    ) -> None:
        """Make the fetcher of one sync of a scope.

        Args:
            base_dir: The scopes' BASE_DIR.
            scope_id: The scope.
            source: Its source.
            callbacks: What to call when a branch moved.
            remote_name: The clone's remote.
            liveness_probe: Whether the scope is still stored on this source.
            also_branches: Branches that a fetch of this sync asks for besides the scope's own.
            counts_in_backoff: Whether a clone or fetch of this sync that fails counts towards the
                source's failure backoff and its repo_fetch_failures. Not for a try again that
                nobody asked for: those are many, and would back the source off for days.
            only_tells: The sync is there to tell the scope's clients what the clone has. It
                leaves a source alone whose last clone or fetch failed (_left_to_a_try_again).
        """
        super().__init__(callbacks)
        self._base_dir = GitPolicyFetcher.base_dir(base_dir)
        self._source = source
        self._source_id = GitPolicyFetcher.source_id(self._source)
        self._repo_path = self._base_dir / self._source_id
        self._remote = remote_name
        self._scope_id = scope_id
        self._liveness_probe = liveness_probe
        # The start of the failed fetch that stood in for this sync's own, as
        # _should_fetch last found it (_stood_in).
        self._failed_stand_in_at: dt.datetime | None = None
        # Whether the sync's last look at the clone found it without the
        # scope's branch: there is no head to tell the scope's clients of.
        self.branch_missing = False
        # The branches a fetch of this sync brought: those it asked for, None
        # for every branch, and empty when it did not fetch.
        self.fetched: frozenset[str] | None = frozenset()
        self._also_branches = frozenset(also_branches)
        self._counts_in_backoff = counts_in_backoff
        self._only_tells = only_tells
        # Why this sync could not read the remote although it was to; None when
        # it did, or had no need to. UNREACHABLE too when it was not tried (no
        # git slot free, the clone in use, the source in backoff).
        self.trouble: TroubleKind | None = None
        # A clone or fetch of this sync was tried, and failed.
        self.fetch_failed = False
        # The source's last clones or fetches had failed, until one of this sync worked.
        self.ended_trouble = False
        # What the clone took on disk after this fetcher's last op on it
        # (_measure_clone).
        self._clone_bytes = 0
        # The sync was asked for a commit, and did not find it on the scope's
        # branch before it fetched. Whether its fetch brought it is not in here.
        self.hint_unmet = False
        # The heads, before this sync's fetch, of the branches syncs waited for.
        self._heads_before: dict[str, str | None] = {}
        # The failed fetch this fetcher raised last whose source had a failure
        # logged at ERROR already (repeats_logged_failure).
        self._repeated_failure: BaseException | None = None
        logger.debug(
            "Initializing git fetcher: scope_id={}, url={}, branch={}, source_id={}",
            scope_id,
            redact_url(source.url),
            self._source.branch,
            self._source_id,
        )

    @staticmethod
    @asynccontextmanager
    async def lock_source(source_id: str) -> AsyncGenerator[bool]:
        """Serialize all mutation of a source's clone dir and cached handles.

        Locks are minted on demand into ``repo_locks`` (asyncio.Lock: process-
        local but fair, unlike the previous file-based lock). A scope delete
        pops the dict entry while holding the lock, so after acquiring we must
        re-check that ``repo_locks`` still maps ``source_id`` to the lock we
        acquired — a waiter woken after a delete would otherwise proceed under
        the stale lock, unserialized against holders of the freshly-minted one.
        run_due_repack takes the same lock the same way, but gives up instead
        of retrying when it finds it unmapped.

        Yields whether this acquisition minted the lock it holds. A sync that
        finds its scope deleted under the lock pops the entry only when it
        minted it: then the delete's purge has already run, and no later purge
        names the source to pop it.
        """
        while True:
            lock = GitPolicyFetcher.repo_locks.get(source_id)
            minted = lock is None
            if minted:
                lock = GitPolicyFetcher.repo_locks[source_id] = asyncio.Lock()
            async with lock:
                if GitPolicyFetcher.repo_locks.get(source_id) is lock:
                    yield minted
                    return

    def _backoff_entry(self) -> SourceBackoff | None:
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
        """Count one failed clone/fetch against this source and re-arm the delay.

        Called for failures that come from the source, not from this server:
        a timeout, a git error, a refused host key, a clone past
        SCOPES_GIT_MAX_CLONE_BYTES, and a refused source (one the settings
        refuse, or one git is not given). Not for a failure on this server's
        own side (reason local, such as no git, a full disk or a host name
        lookup the resolver could not do), which the next sync tries again.
        Backpressure from the global zombie cap is deliberately not
        recorded: at that ceiling every scope is refused, healthy ones
        included, so recording it would put the whole fleet into backoff
        because of one bad repo.

        A failure of a sync that does not count in the backoff is only noted
        as the source's trouble (source_trouble).
        """
        kind = trouble_kind(err)
        self._note_failed_fetch(kind)
        if self._counts_in_backoff:
            GitPolicyFetcher.fetch_failures[self._source_id] = (
                GitPolicyFetcher.fetch_failures.get(self._source_id, 0) + 1
            )
        # A refused redirect's error has the refusal of its URL as its cause.
        if any(isinstance(error, PrivateAddressRefusedError) for error in (err, err.__cause__)):
            GitPolicyFetcher.private_sources.add(self._source_id)
        else:
            GitPolicyFetcher.private_sources.discard(self._source_id)
        if isinstance(err, _FAILURES_LOGGED_EVERY_TIME):
            # The source's last logged reason is now this one: a timeout or a
            # git error after it is a change again.
            GitPolicyFetcher.failures_logged.pop(self._source_id, None)
        if self._counts_in_backoff and _backoff_base_seconds() > 0:  # 0 is a kill switch
            self._back_off(err, kind)

    def _back_off(self, err: BaseException, kind: TroubleKind) -> None:
        """Have passes skip this source for twice as long as after the failure before."""
        previous = GitPolicyFetcher.source_backoff.get(self._source_id)
        n = (previous.consecutive_failures if previous is not None else 0) + 1
        delay = _backoff_delay(n)
        GitPolicyFetcher.source_backoff[self._source_id] = SourceBackoff(
            consecutive_failures=n,
            next_attempt_at=time.monotonic() + delay,
            last_error=repr(err),
            kind=kind,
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
            _backoff_delay(previous.consecutive_failures) if previous is not None else None
        )
        entering = previous is None
        crossed_abandoned = delay >= _BACKOFF_ABANDONED_SECONDS and (
            previous_delay is None or previous_delay < _BACKOFF_ABANDONED_SECONDS
        )
        cap = _backoff_max_seconds()
        reached_cap = (
            cap > 0
            and delay >= max(cap, _backoff_base_seconds())
            and (previous_delay is None or previous_delay < max(cap, _backoff_base_seconds()))
        )
        log = logger.warning if (entering or crossed_abandoned or reached_cap) else logger.debug
        log(
            "Backing off {url} for {delay:.0f}s after {n} consecutive failures: {err}",
            url=redact_url(self._source.url),
            delay=delay,
            n=n,
            err=repr(err),
        )
        _emit_sources_in_backoff()

    def _note_trouble(self, kind: TroubleKind) -> None:
        """Note that this sync could not read the remote although it was to (``trouble``).

        In a sync pass for the pass as well, which fetches a clone once for all its scopes.
        """
        self.trouble = kind
        sync_pass = _running_sync_pass()
        if sync_pass is not None and kind is TroubleKind.UNREACHABLE:
            sync_pass.unreached.add(self._source_id)

    def _note_failed_fetch(self, kind: TroubleKind) -> None:
        """Note that a clone or fetch of this sync was tried and failed (``fetch_failed``)."""
        self._note_trouble(kind)
        self.fetch_failed = True
        source_trouble.note_failure(self._source_id, kind, required=self._is_required_repo())

    def _is_required_repo(self) -> bool:
        """Whether readiness waits for this source's repository (SCOPES_READY_REQUIRED_REPOS)."""
        return self._source.url in opal_server_config.SCOPES_READY_REQUIRED_REPOS

    def _failure_log_level(self, err: BaseException) -> str:
        """Return the level of the log line of ``err``, a failed clone or fetch of this source.

        ERROR for the source's first failure since its last success or since
        this worker was forked (reset_caches), for one with another reason
        than the last one logged at ERROR (a timeout, or another cause of a
        git error, see _git_error_cause), for the first one an hour or more
        after that line, and for every failure of a repository readiness
        waits for (SCOPES_READY_REQUIRED_REPOS) but those of a try again that
        nobody asked for; DEBUG for the others, which
        opal_server.scopes.git_op_failures counts all the same. The failure
        line of a source that keeps failing for one reason is thus an ERROR
        once an hour at most, until its next success, which logs one INFO
        line (_clear_source_backoff); the lines each of its tries logs are at
        DEBUG meanwhile (source_trouble.level_of_a_try). For a timeout and a
        git error; the failures that need a fix on this server's side or a
        change of the source's settings (a refused host key, a clone too
        large, a refused source, a local failure) log at their level every
        time, and the timeout or git error after one is an ERROR again.
        """
        reason = "timeout" if isinstance(err, TimeoutError) else _git_error_cause(err)
        return self._level_of_failure(
            reason, every_time=self._is_required_repo() and self._counts_in_backoff
        )

    def _level_of_failure(self, reason: str, *, every_time: bool) -> str:
        """Return the level for a failure of this source, and note one at ERROR as logged.

        Args:
            reason: Why it failed (_LoggedFailure.reason).
            every_time: Log it at ERROR also when it was, for the same reason,
                less than an hour ago.
        """
        now = time.monotonic()
        last = GitPolicyFetcher.failures_logged.get(self._source_id)
        repeated = (
            last is not None
            and last.reason == reason
            and now - last.at < _FAILURE_LOGGED_AGAIN_AFTER
        )
        if repeated and not every_time:
            return "DEBUG"
        GitPolicyFetcher.failures_logged[self._source_id] = _LoggedFailure(reason, now)
        return "ERROR"

    def failures_note(self) -> str:
        """Return the end of this source's failure line: which one it is, and its failures so far.

        That is the ``repo`` tag of its metrics (health.emit_repo_fetch_metrics)
        and how many of its clones and fetches in a row failed, the leader's
        own tries again included, which repo_fetch_failures leaves out; without
        the number when the last one worked.

        The tag is not shown for a URL that holds a credential, as it is made
        from the URL.
        """
        trouble = source_trouble.troubles.get(self._source_id)
        failures = max(
            GitPolicyFetcher.fetch_failures.get(self._source_id, 0),
            trouble.failures if trouble is not None else 0,
        )
        repo = (
            "repo: not shown, as the URL holds a credential"
            if _holds_a_secret(self._source.url)
            else f"repo:{self._source_id[:12]}"
        )
        return f"({repo}; failures in a row: {failures})" if failures else f"({repo})"

    def _level_of_a_try(self, level: str = "INFO") -> str:
        """Return ``level`` for a line each try logs, DEBUG when the last one failed."""
        return source_trouble.level_of_a_try(self._source_id, level)

    def repeats_logged_failure(self, error: BaseException) -> bool:
        """Return whether ``error`` repeats a failure logged at ERROR less than an hour ago.

        ``error`` is what this fetcher's sync raised: sync_scope logs it at
        DEBUG when this is true (_failure_log_level), at ERROR otherwise.
        """
        return error is self._repeated_failure

    def _skip_busy(self, err: GitCliBusyError) -> None:
        """Skip the git op while another process's git op holds this clone.

        Another process's git op holds this clone (git_cli): skip the git
        op, as for an op of this process still in flight.

        Not a failure.
        """
        self._note_trouble(TroubleKind.UNREACHABLE)
        metrics.increment("opal_server.scopes.git_op_skipped", tags={"reason": "clone_busy"})
        logger.warning(
            "Not syncing {url} with the remote for scope {scope}: {err}",
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=err.stderr_tail,
        )

    def _local_failure_level(self) -> str:
        """Return the level for a failure on this server's own side, and note it as logged.

        ERROR every time, but for a try again that nobody asked for: once an
        hour while the source's last failure was one of these too, else DEBUG.
        A timeout or a git error after it is a change (_failure_log_level).
        """
        return self._level_of_failure(_LOCAL_FAILURE, every_time=self._counts_in_backoff)

    def _count_local_failure(self, op: str, err: GitCliLocalError) -> None:
        """Count and log a git command-line op that failed on this machine.

        A git command-line op failed on this machine (git missing, a clone
        directory that cannot be set up, an unreadable known_hosts, a host
        name the resolver could not look up): counted with reason local and
        logged at ERROR (_local_failure_level), but no backoff, which is for a
        source that fails.
        """
        self._note_failed_fetch(TroubleKind.UNREACHABLE)
        metrics.increment("opal_server.scopes.git_op_failures", tags={"op": op, "reason": "local"})
        logger.log(
            self._local_failure_level(),
            "Could not {op} {url} for scope {scope} (a problem on this server, "
            "not the remote's): {err}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=repr(err),
        )

    def _count_refused_git_source(self, op: str, err: GitCliRefusedSourceError) -> None:
        """Count, log and back off a source that git was not given.

        Git was not given the source (its host name resolves to no address,
        a redirect leads where this server does not fetch from, its URL or
        credentials cannot be given to git safely): no problem of this
        server's, and it repeats until the scope's source changes, or the
        setting that refuses a redirect's host, which the reason names.
        Counted with reason source_refused, logged at WARNING with why, and
        backed off; a PUT, which changes the source, syncs regardless.
        """
        metrics.increment(
            "opal_server.scopes.git_op_failures",
            tags={"op": op, "reason": "source_refused"},
        )
        self._record_source_failure(err)
        # The cause of a refused redirect's error is the refusal by the settings.
        by_settings = isinstance(err.__cause__, ScopeSourceRefusedError)
        logger.warning(
            "Refused to {op} {url} for scope {scope}: {reason}.{fix} {note}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            reason=err.stderr_tail.removeprefix("fatal: "),
            fix="" if by_settings else " Only a change to the scope's source fixes this.",
            note=self.failures_note(),
        )

    def _tried_earlier_in_pass(self, op: str) -> bool:
        """Return whether a sync of this sync's pass already did ``op`` on this source.

        Whether a sync of the sync pass this sync runs in already did ``op``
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

    def _refuse_if_scope_busy(self) -> None:
        """Refuse this sync while its scope has another op alive.

        Before this sync takes the clone's fetch or clone: refuse it while
        its scope has another op alive, before the pass counts the clone as
        tried and before the sync takes the clone's batch. The refusal is the
        scope's, not the clone's: in a pass, the clone's next sync fetches it
        in its place (_fetch_left_to_this_sync).

        Raises:
            GitScopeOpInFlightError: the scope has another op alive.
        """
        try:
            refuse_if_limited((), self._scope_id)
        except GitScopeOpInFlightError:
            sync_pass = _running_sync_pass()
            if sync_pass is not None:
                sync_pass.fetches_left.add(self._source_id)
            raise

    def _fetch_left_to_this_sync(self) -> bool:
        """Return whether this sync fetches the clone in place of an earlier sync of the pass.

        Whether this sync of a pass fetches the clone in place of an earlier
        sync of it whose scope had another op alive (_refuse_if_scope_busy),
        as that sync would have: no sync of the pass has tried the clone
        yet.
        """
        sync_pass = _running_sync_pass()
        return (
            sync_pass is not None
            and self._source_id in sync_pass.fetches_left
            and self._source_id not in sync_pass.fetched_sources
            and self._source_id not in sync_pass.cloned_sources
        )

    def _tried_in_this_pass(self, op: str) -> None:
        """Record that this sync is about to do ``op`` on this source.

        Record that this sync of the running sync pass is about to do ``op``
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
        """A git op against this source succeeded — drop its failure history.

        A source that had failed logs one INFO line, with the backoff on or
        off: after its first failure's ERROR, the line that says it works
        again (_failure_log_level).
        """
        self.trouble = None
        if source_trouble.kind_of(self._source_id) is not None:
            self.ended_trouble = True
        source_trouble.clear(self._source_id)
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            sync_pass.unreached.discard(self._source_id)
        failures = GitPolicyFetcher.fetch_failures.pop(self._source_id, None)
        GitPolicyFetcher.private_sources.discard(self._source_id)
        GitPolicyFetcher.failures_logged.pop(self._source_id, None)
        previous = GitPolicyFetcher.source_backoff.pop(self._source_id, None)
        if previous is None and failures is None:
            return
        logger.info(
            "Source {url} recovered after {n} failures",
            url=redact_url(self._source.url),
            n=max(failures or 0, previous.consecutive_failures if previous is not None else 0),
        )
        if previous is not None:
            _emit_sources_in_backoff()

    def note_remote_answers(self) -> None:
        """Drop the source's failure history: its remote answers, and gave what was asked for."""
        self._clear_source_backoff()

    @staticmethod
    def forget_source_backoff(source_id: str) -> None:
        """Drop a source's backoff entry and failure history when the source itself goes away.

        Its failures and missing branches already logged at ERROR go too, so
        a scope that brings the source back logs them at ERROR again.

        Called from the purge paths (delete/repoint), never from ``forget_repo``
        — that one is keyed by clone PATH and is also reached mid-sync from the
        invalid-repo recovery branch, where the source is very much still ours
        and its failure history must survive.
        """
        source_trouble.clear(source_id)
        GitPolicyFetcher.fetch_failures.pop(source_id, None)
        GitPolicyFetcher.private_sources.discard(source_id)
        GitPolicyFetcher.failures_logged.pop(source_id, None)
        GitPolicyFetcher.missing_branches.pop(source_id, None)
        if GitPolicyFetcher.source_backoff.pop(source_id, None) is not None:
            _emit_sources_in_backoff()

    @staticmethod
    def backoff_left(source_id: str) -> float:
        """How many seconds of its failure backoff a source has left; 0 without one."""
        entry = GitPolicyFetcher.source_backoff.get(source_id)
        return 0.0 if entry is None else max(0.0, entry.next_attempt_at - time.monotonic())

    @staticmethod
    def _forget_untracked_missing_branches(tracked: Mapping[str, AbstractSet[str]]) -> None:
        """Forget the missing branches logged at ERROR that no stored scope is on any more.

        A scope deleted, or moved to another branch, of a source that other
        scopes keep: a scope made later on its branch, still missing, logs
        its absence at ERROR again.

        Args:
            tracked: Source id -> the branches every stored scope on it
                tracks.
        """
        for source_id, logged in list(GitPolicyFetcher.missing_branches.items()):
            logged.intersection_update(tracked.get(source_id, ()))
            if not logged:
                del GitPolicyFetcher.missing_branches[source_id]

    def _fetched_after(self, branch: str, t: dt.datetime) -> bool | None:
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

    def _attempt_after(self, branch: str, t: dt.datetime) -> tuple[dt.datetime, bool] | None:
        """The fetch _fetched_after reads, as (start, succeeded), or None."""
        last_fetched = GitPolicyFetcher.repos_last_fetched.get(self._source_id)
        if last_fetched is not None and last_fetched > t:
            return last_fetched, True
        attempt = GitPolicyFetcher.branch_attempts.get(self._source_id, {}).get(branch)
        if attempt is None or attempt[0] <= t:
            return None
        return attempt

    def _requested_branches(self) -> frozenset[str] | None:
        """Return the branches the next fetch of the clone asks for; None for every branch.

        The branches the next git command-line fetch of the clone asks for;
        None for every branch (the clone's whole refspec).

        This scope's branch, those of the syncs waiting for the clone
        (pending_branches) and those this sync was given besides
        (also_branches), and in a sync pass every branch the pass's scopes
        track on the clone. A name that cannot be a branch is
        left out. None with SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES at 0
        or below the number of branches, with DEFAULT_BRANCH among them,
        which only a fetch of every branch brings, and in a pass with no name
        left; an empty set, nothing to fetch, outside a pass with none left.
        """
        most = opal_server_config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES
        if most <= 0:
            return None
        names = set(GitPolicyFetcher.pending_branches.get(self._source_id, {}))
        names |= {self._source.branch} | self._also_branches
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            names.update(sync_pass.tracked_branches.get(self._source_id, ()))
        if DEFAULT_BRANCH in names:
            return None
        branches = frozenset(name for name in names if _can_be_a_branch(name, self._remote))
        if len(branches) > most or (not branches and sync_pass is not None):
            return None
        return branches

    def _join_batch(self) -> dict[str, int] | None:
        """Add this sync's branch to the clone's batch; return the batch.

        Add this sync's branch to the clone's batch (pending_branches), so
        that a fetch that starts meanwhile asks for it; the batch it was added
        to, for _leave_batch.

        Only outside a pass, for a branch a fetch can ask for.
        """
        if _running_sync_pass() is not None or not _can_be_a_branch(
            self._source.branch, self._remote
        ):
            return None
        batch = GitPolicyFetcher.pending_branches.setdefault(self._source_id, {})
        batch[self._source.branch] = batch.get(self._source.branch, 0) + 1
        return batch

    def _leave_batch(self, batch: dict[str, int] | None) -> None:
        """Take this sync's branch out of the batch it joined, unless a fetch took it.

        Take this sync's branch out of the batch it joined, unless a fetch
        took that batch: a sync that did not fetch leaves nothing for the
        clone's next fetch to ask for.
        """
        if batch is None or GitPolicyFetcher.pending_branches.get(self._source_id) is not batch:
            return
        branch = self._source.branch
        wanted = batch.get(branch, 0) - 1
        if wanted > 0:
            batch[branch] = wanted
        else:
            batch.pop(branch, None)
        if not batch:
            GitPolicyFetcher.pending_branches.pop(self._source_id, None)

    def _take_batch(self) -> tuple[frozenset[str] | None, frozenset[str]]:
        """Return what the fetch about to start asks for, and take the clone's batch.

        What the fetch about to start asks for (_requested_branches), and
        the waiting syncs' branches it takes, emptying the clone's batch: in
        one step, so that no sync adds a branch in between.
        """
        requested = self._requested_branches()
        taken = GitPolicyFetcher.pending_branches.pop(self._source_id, {})
        return requested, frozenset(taken)

    async def _note_heads(self, repo: Repository, taken: Collection[str]) -> None:
        """Note the heads that the branches a fetch is to bring have before it (_heads_before).

        Those of the syncs that wait for it: this one's, the batch's (``taken``), and the ones a
        try again is for. A pass's fetch is for no sync's request, and notes none.
        """
        if _running_sync_pass() is not None:
            return
        waited_for = {self._source.branch, *taken} | self._also_branches
        self._heads_before = await run_sync(self._heads, repo, waited_for)

    def _heads(self, repo: Repository, branches: Iterable[str]) -> dict[str, str | None]:
        return {b: RepoInterface.get_commit_hash(repo, b, self._remote) for b in branches}

    async def _report_moved(self, repo: Repository) -> None:
        """Tell the callbacks which of the branches in _heads_before a fetch moved or brought."""
        before = self._heads_before
        if not before:
            return
        after = await run_sync(self._heads, repo, before)
        moved = {b: head for b, head in after.items() if head is not None and head != before[b]}
        if moved:
            await self.callbacks.on_fetched(moved)

    async def _record_fetch(
        self,
        requested: frozenset[str] | None,
        taken: frozenset[str],
        started: dt.datetime,
        outcome: _FetchOutcome,
    ) -> None:
        """Record how a git command-line fetch ended.

        Record how a git command-line fetch that started at ``started`` and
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
        if outcome is _FetchOutcome.NOT_REACHED:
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

    async def _write_fetch_marks(self, marks: list[str], started: dt.datetime) -> None:
        """Write the clone's fetch marks off the event loop.

        Write the clone's fetch marks off the event loop; one that cannot be
        written is a WARNING, once per clone.
        """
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
        """Write the FAILED fetch mark for a sync outside a pass that will not fetch.

        A sync outside a pass that will not fetch the clone (the source in
        backoff, a git op still running on it, its op refused at the host's
        cap) writes the FAILED mark: a bundle request waiting for this
        server's fetch of the branch (SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS)
        stops waiting at once. Not on a clone that is not there, nor for a
        sync the scope's own op kept back (GitScopeOpInFlightError): the clone's
        marks are every scope's on it.
        """
        if _running_sync_pass() is not None:
            return
        if not await run_sync(os.path.isdir, self._repo_path / ".git"):
            return
        await self._write_fetch_marks([_FETCH_MARK_FAILED], dt.datetime.now(dt.UTC))

    @staticmethod
    def forget_fetches(source_id: str) -> None:
        """Forget what this process knows of a source's fetches.

        Forget what this process knows of a source's fetches: when it was
        last fetched or cloned whole, the branches waiting for its next fetch,
        each branch's last attempt, the branch each scope's local branch
        last followed and the head it was moved to, and the heads the
        branches were compared at.
        """
        GitPolicyFetcher.repos_last_fetched.pop(source_id, None)
        GitPolicyFetcher.pending_branches.pop(source_id, None)
        GitPolicyFetcher.branch_attempts.pop(source_id, None)
        GitPolicyFetcher.scope_branches.pop(source_id, None)
        GitPolicyFetcher.told_heads.pop(source_id, None)
        GitPolicyFetcher.compared_heads.pop(source_id, None)
        for checked in [c for c in GitPolicyFetcher.history_checked if c[0] == source_id]:
            del GitPolicyFetcher.history_checked[checked]

    @staticmethod
    def forget_scope(source_id: str, scope_id: str) -> None:
        """Forget what this process keeps of a scope that is no longer on a clone."""
        for kept in (GitPolicyFetcher.scope_branches, GitPolicyFetcher.told_heads):
            by_scope = kept.get(source_id, {})
            by_scope.pop(scope_id, None)
            if not by_scope:
                kept.pop(source_id, None)

    @staticmethod
    def forget_branch(source_id: str, branch: str) -> None:
        """Forget what this process keeps of a clone's branch that no scope is on any more."""
        GitPolicyFetcher.compared_heads.get(source_id, {}).pop(branch, None)
        GitPolicyFetcher.branch_attempts.get(source_id, {}).pop(branch, None)
        GitPolicyFetcher.history_checked.pop((source_id, branch), None)

    async def fetch_and_notify_on_changes(
        self,
        hinted_hash: str | None = None,
        *,
        force_fetch: bool = False,
        req_time: dt.datetime | None = None,
        honor_backoff: bool = False,
        fresh_within: float | None = None,
    ) -> None:
        """Makes sure the repo is already fetched and is up to date.

        - if no repo is found, the repo will be cloned.
        - if the repo is found and it is deemed out-of-date, the configured remote will be fetched.
        - if after a fetch new commits are detected, a callback will be triggered.
        - if the hinted commit hash is provided and is already found in the local clone
        we use this hint to avoid an necessary fetch.

        ``honor_backoff`` says this call is pass-originated (the periodic sync
        and the boot preload), or is the sync a bundle request asked for
        because the scope's branch was missing from its clone, and may be
        skipped while the source is serving out a failure backoff. It
        defaults to False so every explicit path —
        POST /scopes/{id}/refresh, POST /scopes/refresh, PUT /scopes — attempts
        the source immediately: those are someone asking for this repo, now,
        and the most likely reason they are asking is that they just fixed it.

        A sync that finds a git op of this process still running on the clone
        (one being stopped) skips it. Outside a sync pass, where nothing else
        would sync the clone again for this request, it then waits for it to
        end as long as that op may live (git_op_bound: a git command-line op's
        own timeout, SCOPES_GIT_CLONE_TIMEOUT for a clone and
        SCOPES_GIT_FETCH_TIMEOUT for a fetch, then git's stop and clean-up;
        with no timeout, it does not wait) and syncs once more. A pass's sync
        does not wait: the pass would hold every other clone's scopes for it,
        and the next pass syncs the clone.

        A scope has one clone or fetch alive at a time, whatever its source,
        so a sync whose op is refused because another op of the scope is
        alive (GitScopeOpInFlightError: a PUT moved the scope to this source while
        an op of its old one runs) waits for that op the same way outside a
        pass (_sync_once_after_scope_op), and a pass's sync is refused, the
        clone's fetch left to its next sync in the pass
        (_refuse_if_scope_busy).

        With the git command line, a sync outside a pass whose fetch another
        sync's fetch stood in for, which reached the remote and failed,
        fetches once more when the source's backoff allows
        (_sync_after_failed_stand_in).

        With the git command line, a sync outside a pass that skips its
        source for the backoff, gives up on a git op still running on the
        clone, or whose op is refused (GitConcurrencyLimitExceededError: the
        SCOPES_GIT_MAX_ZOMBIES cap or a host's SCOPES_GIT_HOST_SHARE), writes
        the clone's FAILED fetch mark (_mark_sync_skipped). It does not wait
        for the cap or a host's share: both last until a remote answers
        again, so there is no bound to wait for. A sync the scope's other op
        kept back writes none: the clone's marks are every scope's on it.

        ``fresh_within`` (seconds, the wait of the policy bundle request with
        no base_hash, with one a server's clone had not reached, or of a scope
        that was just moved to its branch, that asked
        for this sync) marks such a sync. It fetches
        as any forced sync does: only a fetch that started after
        ``req_time`` stands in for its own, for a fetch from before the
        request may predate a branch or a commit pushed since.

        The fetches are timed in UTC; a naive ``req_time`` is local time, as
        ScopesPolicyWatcherTask passes it.

        Raises:
            GitConcurrencyLimitExceededError: the op was refused at the cap or at
                its host's share.
            GitScopeOpInFlightError: another op of the scope is alive, and this is
                a pass's sync, or that op has no timeout to wait for.
        """
        # Text that is no full hash is no commit to look for again.
        self.hint_unmet = hinted_hash is not None and bool(_COMMIT_HASH_RE.match(hinted_hash))
        try:
            await self._sync_once_more_outside_a_pass(
                hinted_hash,
                force_fetch=force_fetch,
                req_time=None if req_time is None else req_time.astimezone(dt.UTC),
                honor_backoff=honor_backoff,
                fresh_within=_bounded_fresh_within(fresh_within),
            )
        except GitScopeOpInFlightError:
            # The scope's own op kept it from syncing, not one on the clone:
            # the clone's fetch marks, which every scope on it reads, say
            # nothing of it.
            self._note_trouble(TroubleKind.UNREACHABLE)
            raise
        except GitConcurrencyLimitExceededError:
            self._note_trouble(TroubleKind.UNREACHABLE)
            await self._mark_sync_skipped()
            raise

    async def _sync_once_more_outside_a_pass(
        self,
        hinted_hash: str | None,
        *,
        force_fetch: bool,
        req_time: dt.datetime | None,
        honor_backoff: bool,
        fresh_within: float | None,
    ) -> None:
        """Run fetch_and_notify_on_changes's sync, then once more outside a pass when needed.

        fetch_and_notify_on_changes's sync: _sync_once_after_scope_op, then,
        outside a pass, once more after a git op on the clone or a failed
        stand-in. A sync once more that finds a git op on the clone again is
        not waited for a second time: the scope is not synced (a WARNING),
        and the clone gets its FAILED fetch mark (_mark_sync_skipped). One
        that finds a failed stand-in fetches once more, as the first does
        (_sync_after_failed_stand_in).
        """
        skipped = await self._sync_once_after_scope_op(
            hinted_hash,
            force_fetch=force_fetch,
            req_time=req_time,
            honor_backoff=honor_backoff,
            fresh_within=fresh_within,
        )
        if not skipped or _running_sync_pass() is not None:
            return
        if skipped is _SyncAgain.AFTER_FAILED_STAND_IN:
            await self._sync_after_failed_stand_in(
                hinted_hash, force_fetch=force_fetch, honor_backoff=honor_backoff
            )
            return
        bound = git_op_bound(self._source_id)
        if bound is None:
            bound = cli_op_bound(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
        if not (math.isfinite(bound) and bound > 0):
            self._note_trouble(TroubleKind.UNREACHABLE)
            await self._mark_sync_skipped()
            return
        if not await wait_for_git_op_gone(self._source_id, bound):
            logger.warning(
                "Not syncing {url} for scope {scope}: its previous git operation "
                "is still running {bound:.0f}s later",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                bound=bound,
            )
            self._note_trouble(TroubleKind.UNREACHABLE)
            await self._mark_sync_skipped()
            return
        logger.info(
            "The previous git operation on {url} ended; syncing scope {scope} now",
            url=redact_url(self._source.url),
            scope=self._scope_id,
        )
        again = await self._sync_once(
            hinted_hash, force_fetch=force_fetch, req_time=req_time, honor_backoff=honor_backoff
        )
        if again is _SyncAgain.AFTER_FAILED_STAND_IN:
            await self._sync_after_failed_stand_in(
                hinted_hash, force_fetch=force_fetch, honor_backoff=honor_backoff
            )
        elif again is True:
            logger.warning(
                "Not syncing {url} for scope {scope}: another git operation "
                "started on it before the scope's sync could run",
                url=redact_url(self._source.url),
                scope=self._scope_id,
            )
            self._note_trouble(TroubleKind.UNREACHABLE)
            await self._mark_sync_skipped()

    async def _sync_once_after_scope_op(
        self,
        hinted_hash: str | None,
        *,
        force_fetch: bool,
        req_time: dt.datetime | None,
        honor_backoff: bool,
        fresh_within: float | None,
    ) -> bool | _SyncAgain:
        """_sync_once; outside a pass, once more after the scope's other op.

        A clone or fetch refused because another op of the scope is alive
        (GitScopeOpInFlightError) leaves the scope unsynced, and outside a pass
        nothing else syncs it for this request: with POLICY_REFRESH_INTERVAL
        0 no timed pass runs, and a timed one syncs only scopes that poll
        (poll_updates). So the sync waits for that op to be gone: as long as
        it waits for its git slot, then as long as it may live
        (wait_for_scope_op_end with scope_op_bound; a fetch's when it has
        none recorded), git's stop past its timeout included. It then runs
        once more, still carrying the request's notify-all: a repoint's
        clients are told of the new source. When the op outlives the wait
        the scope is not synced (a WARNING). Neither writes a fetch mark:
        the clone may be another scope's, whose syncs go on, and every scope
        on it reads its marks.

        Returns:
            What the last _sync_once returned; False when the wait gave up.

        Raises:
            GitScopeOpInFlightError: in a pass, whose next pass syncs the scope;
                when the op has no timeout (it is not waited for); or when
                the scope has another op again by the time it syncs once
                more.
        """
        try:
            return await self._sync_once(
                hinted_hash,
                force_fetch=force_fetch,
                req_time=req_time,
                honor_backoff=honor_backoff,
                fresh_within=fresh_within,
            )
        except GitScopeOpInFlightError:
            if _running_sync_pass() is not None:
                raise
            bound = scope_op_bound(self._scope_id)
            if bound is None:
                bound = cli_op_bound(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
            if not (math.isfinite(bound) and bound > 0):
                raise
        if not await wait_for_scope_op_end(self._scope_id, bound):
            logger.warning(
                "Not syncing {url} for scope {scope}: a git operation the scope "
                "started earlier is still running {bound:.0f}s later",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                bound=bound,
            )
            self._note_trouble(TroubleKind.UNREACHABLE)
            return False
        logger.info(
            "The scope's earlier git operation ended; syncing {url} for scope {scope} now",
            url=redact_url(self._source.url),
            scope=self._scope_id,
        )
        return await self._sync_once(
            hinted_hash, force_fetch=force_fetch, req_time=req_time, honor_backoff=honor_backoff
        )

    async def _sync_after_failed_stand_in(
        self, hinted_hash: str | None, *, force_fetch: bool, honor_backoff: bool
    ) -> None:
        """Sync once more after the fetch that stood in for this sync's own failed.

        The fetch that stood in for this sync's own reached the remote and
        failed: sync once more, fetching unless a fetch that asked for the
        branch started after that failure, once the source's backoff allows.

        Its own sync is the only one a failed fetch counts for: without this
        the scope of every other sync it carried would not see its commit
        until its next refresh. The sync joins the clone's batch before it
        waits, so the first one of those behind the same failure to fetch
        asks for all of their branches, and each asks from the failed
        fetch's start: the others ride that fetch, whatever comes of it, and
        none fetches a third time. Past _FAILED_STAND_IN_MAX_WAIT_SECONDS of
        backoff it does not wait: the backoff governs then. When a git op is
        running on the clone by then, the scope is not synced (a WARNING),
        and the clone gets its FAILED fetch mark (_mark_sync_skipped).
        """
        failed_at = self._failed_stand_in_at
        if failed_at is None:  # set by _should_fetch with the skip
            return
        entry = GitPolicyFetcher.source_backoff.get(self._source_id)
        delay = 0.0 if entry is None else entry.next_attempt_at - time.monotonic()
        if delay > _FAILED_STAND_IN_MAX_WAIT_SECONDS:
            logger.debug(
                "Not fetching {url} again for scope {scope}: the fetch it waited "
                "for failed, and the source is backed off for {delay:.0f}s more",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                delay=delay,
            )
            return
        logger.debug(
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
            again = await self._sync_under_lock(
                hinted_hash,
                force_fetch=force_fetch,
                req_time=failed_at,
                honor_backoff=honor_backoff,
            )
        finally:
            self._leave_batch(batch)
        if again is True:
            logger.warning(
                "Not syncing {url} for scope {scope} after the fetch it waited "
                "for failed: a git operation is running on it",
                url=redact_url(self._source.url),
                scope=self._scope_id,
            )
            self._note_trouble(TroubleKind.UNREACHABLE)
            await self._mark_sync_skipped()

    async def _sync_once(
        self,
        hinted_hash: str | None,
        *,
        force_fetch: bool,
        req_time: dt.datetime | None,
        honor_backoff: bool,
        fresh_within: float | None = None,
    ) -> bool | _SyncAgain:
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
        #
        # Not outside a pass, where a policy request asked for the sync, while
        # one that somebody asked for (a refresh, a PUT) has the clone or waits
        # for it: that one does not honour the backoff, and its fetch may be
        # about to end it. Skipped now, this sync would write the FAILED mark,
        # which every request that waits for a fetch of the clone reads: they
        # would give up on one that works. A pass, or a fetch tried again,
        # is not waited for: while the host hangs one of them has the clone for
        # a whole timeout, again and again, and every request would be held.
        waits_for_another = self._source_id in _asked_syncs and _running_sync_pass() is None
        if honor_backoff and not waits_for_another and await self._skipped_in_backoff():
            return False
        # Into the clone's batch before waiting for its lock: a fetch that
        # starts meanwhile, this sync's own or another's, asks for it.
        batch = self._join_batch()
        try:
            return await self._sync_under_lock(
                hinted_hash,
                force_fetch=force_fetch,
                req_time=req_time,
                honor_backoff=honor_backoff,
                fresh_within=fresh_within,
            )
        finally:
            self._leave_batch(batch)

    async def _sync_under_lock(
        self,
        hinted_hash: str | None,
        *,
        force_fetch: bool,
        req_time: dt.datetime | None,
        honor_backoff: bool,
        fresh_within: float | None = None,
    ) -> bool | _SyncAgain:
        """_sync_once's part under the clone's lock_source.

        A sync that minted the clone's lock checks first that its scope is
        still stored on this source (_scope_still_on_source). The source had
        no lock: this is its first sync in this process, or the purge of a
        delete or a repoint dropped the lock, and this sync read its scope
        before that change. A sync of a scope gone from the source neither
        fetches nor clones, and drops the lock it minted, which nothing else
        would drop: no later purge names the source. A sync that took a lock
        already in the table checks only before a clone: the purge of a
        delete that lands meanwhile waits behind it for that lock and drops
        what it leaves, and a purge keeps the lock only of a source a stored
        scope still uses.
        """
        async with self._lock_for_sync(honor_backoff=honor_backoff) as minted_lock:
            if minted_lock and not await self._scope_still_on_source():
                # Popped under the lock: a sync of a scope stored on the
                # source since, waiting for it, re-mints one (lock_source).
                GitPolicyFetcher.repo_locks.pop(self._source_id, None)
                return False
            # Re-checked under the lock: N syncs of one source that honour the
            # backoff and arrive together — phase 2 syncs a few of a clone's
            # scopes at once, and bundle requests ask for syncs — all pass the
            # cheap pre-lock check before the first has failed and recorded,
            # then serialise here; without this second look each would perform
            # its own full clone attempt against the dead remote.
            if honor_backoff and await self._skipped_in_backoff():
                return False
            if git_op_in_flight(self._source_id):
                # A previous git op for this repo exceeded its timeout and is
                # still running on a pool thread. pygit2 Repository objects are
                # not thread-safe, so skip this cycle rather than touch the same
                # repo concurrently. Outside a pass fetch_and_notify_on_changes
                # waits for it and syncs again; a pass leaves it to the next,
                # and logs its skips in one WARNING as it ends.
                self._count_in_flight_skip()
                return True
            with tracer.trace(
                "git_policy_fetcher.fetch_and_notify_on_changes",
                resource=self._scope_id,
            ):
                damaged: str | None = None
                if self._discover_repository(self._repo_path):
                    logger.debug("Repo found at {path}", path=self._repo_path)
                    try:
                        return await self._sync_found_clone(
                            hinted_hash,
                            force_fetch=force_fetch,
                            req_time=req_time,
                            honor_backoff=honor_backoff,
                            fresh_within=fresh_within,
                        )
                    except _InvalidCloneError as invalid:
                        damaged = invalid.reason
                else:
                    logger.log(
                        self._level_of_a_try(), "Repo not found at {path}", path=self._repo_path
                    )
                await self._clone_for_sync(damaged, minted_lock=minted_lock)
                return False

    async def _clone_for_sync(self, damaged: str | None, *, minted_lock: bool) -> None:
        """Clone the source for a sync that found no clone it can use, if it still is to.

        Args:
            damaged: Why the clone it found is invalid (_InvalidCloneError.reason); None when it
                found none.
            minted_lock: Whether the sync minted the clone's lock, and looked then whether its
                scope is still stored on this source.
        """
        if damaged is not None and self._tried_earlier_in_pass("clone"):
            return
        if damaged == "unknown_id":
            # Nobody may be served from it: gone before anything else is tried,
            # and whatever comes of that.
            if not await self._delete_invalid_clone(damaged):
                return
            damaged = None
        if not minted_lock and not await self._scope_still_on_source():
            return
        if not self._left_to_a_try_again():
            await self._clone(damaged)

    def _left_to_a_try_again(self) -> bool:
        """Whether this sync leaves a clone or fetch it needs to what tries the source again.

        One that only tells the scope's clients does, once the source's last clone or fetch
        failed. What tries that again does it once for all of the source's scopes, at a pace of
        its own. Each scope that is owed a notice would try for itself, one after the other.
        """
        trouble = source_trouble.kind_of(self._source_id) if self._only_tells else None
        if trouble is None:
            return False
        self._note_trouble(trouble)
        return True

    @asynccontextmanager
    async def _lock_for_sync(self, *, honor_backoff: bool) -> AsyncGenerator[bool]:
        """lock_source for this sync, listed in _asked_syncs meanwhile if somebody asked for it.

        Nobody asked for a sync that honours the backoff, for a pass's, for one that only tells
        the scope's clients, or for a fetch tried again. Such a try names the branches it is for
        (also_branches); it does not count in the backoff at first, and does later.

        Yields what lock_source yields.
        """
        asked = (
            not honor_backoff
            and self._counts_in_backoff
            and not self._also_branches
            and not self._only_tells
            and _running_sync_pass() is None
        )
        if asked:
            _asked_syncs.append(self._source_id)
        try:
            async with GitPolicyFetcher.lock_source(self._source_id) as minted_lock:
                yield minted_lock
        finally:
            if asked:
                _asked_syncs.remove(self._source_id)

    async def _skipped_in_backoff(self) -> bool:
        """Skip a sync of a source serving out a failure backoff; whether it skipped it.

        Counted, logged at DEBUG, and the clone's FAILED fetch mark written
        (_mark_sync_skipped).
        """
        entry = self._backoff_entry()
        if entry is None:
            return False
        self._note_trouble(entry.kind)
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
        return True

    def _count_in_flight_skip(self) -> None:
        """Count and log a sync skipped because a git op of this process runs on the clone.

        In a sync pass the skip is also counted for the pass's one WARNING
        (_log_in_flight_skips).
        """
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
            self._note_trouble(TroubleKind.UNREACHABLE)

    async def _sync_found_clone(
        self,
        hinted_hash: str | None,
        *,
        force_fetch: bool,
        req_time: dt.datetime | None,
        honor_backoff: bool,
        fresh_within: float | None,
    ) -> bool | _SyncAgain:
        """Sync the clone found on disk.

        Returns:
            What _sync_under_lock returns.

        Raises:
            _InvalidCloneError: the source is to be cloned again.
        """
        # The probe opens/parses a fresh Repository handle from
        # disk — off the event loop so a slow disk can't stall
        # every other request being served on this worker.
        try:
            repo = await run_sync(self._get_valid_repo)
        except OSError as e:
            # The server's side, not the clone's: a re-clone
            # would cost minutes and fix none of it.
            metrics.increment(
                "opal_server.scopes.git_op_skipped",
                tags={"reason": "clone_unreadable"},
            )
            logger.warning(
                "Could not open scope clone {path}, keeping it for the next sync: {err}",
                path=self._repo_path,
                err=repr(e),
            )
            self._note_trouble(TroubleKind.UNREACHABLE)
            return False
        return await self._sync_valid_clone(
            repo,
            hinted_hash,
            force_fetch=force_fetch,
            req_time=req_time,
            honor_backoff=honor_backoff,
            fresh_within=fresh_within,
        )

    async def _delete_invalid_clone(self, reason: str, why: str = "") -> bool:
        """Delete an invalid clone before its source is cloned again; whether the sync goes on.

        Args:
            reason: Why it is invalid (_InvalidCloneError.reason).
            why: Why it is not kept until then, for the log line.
        """
        logger.warning("Deleting invalid repo: {path}{why}", path=self._repo_path, why=why)
        GitPolicyFetcher.forget_repo(str(self._repo_path))
        try:
            removed = await run_sync(_rmtree_unless_locked, str(self._repo_path))
            if removed:
                self._count_invalid_clone_gone(reason)
        except FileNotFoundError:
            removed = True  # already gone — the intended end state
        except OSError as e:
            # A partial dir left by an abandoned (timed-out)
            # clone may still be written to; a failed delete
            # self-heals via the clone below (or next cycle).
            removed = True
            logger.warning("Failed to remove clone dir {}: {!r}", self._repo_path, e)
        if not removed:
            self._tried_in_this_pass("clone")
            self._skip_locked_delete()
        return removed

    @staticmethod
    def _count_invalid_clone_gone(reason: str) -> None:
        """Count an invalid clone that was deleted, or that a new one took the place of."""
        metrics.increment("opal_server.scopes.clone_deletions", tags={"reason": reason})

    async def _sync_valid_clone(
        self,
        repo: Repository,
        hinted_hash: str | None,
        *,
        force_fetch: bool,
        req_time: dt.datetime | None,
        honor_backoff: bool,
        fresh_within: float | None,
    ) -> bool | _SyncAgain:
        """Fetch the valid clone ``repo`` when it should be, then check the scope for changes.

        Returns:
            What _sync_under_lock returns.
        """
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
        if should_fetch and self._left_to_a_try_again():
            return False
        fetched = False
        if should_fetch and not self._tried_earlier_in_pass("fetch"):
            fetch = await self._fetch_in_sync(
                repo,
                force_fetch=force_fetch,
                pass_started=pass_started,
                fresh_within=fresh_within,
            )
            if fetch is _SyncFetch.SYNC_ENDS:
                return False
            fetched = fetch is _SyncFetch.FETCHED
        # Outside a pass, whether a fetch for this sync read the remote: its
        # own, unless it never reached it (a failure on this server, a refused
        # source), or the one that stood in for it, unless that one failed.
        remote_read = fetched if should_fetch else self._failed_stand_in_at is None
        if not should_fetch:
            self.trouble = None if remote_read else self._kind_of_last_failure()
        if fetched:
            await self._report_moved(repo)

        # New commits might be present because of a previous fetch made by another scope.
        # Skipped when the sync a bundle request asked for rode
        # another's fetch for a branch the clone lacks
        # (_should_fetch): nothing can have changed for it, and
        # an ERROR on every server per request is noise. Other
        # syncs (PUT /scopes, the refresh routes) keep the line
        # once a fetch for them read the remote, and a pass's
        # syncs log it once per branch per pass
        # (_report_missing_branch), once a fetch in the pass
        # reached the remote.
        try:
            if (
                should_fetch
                or not honor_backoff
                or pass_started is not None
                or RepoInterface.has_remote_branch(repo, self._source.branch, self._remote)
            ):
                await self._notify_on_changes(repo, remote_read=remote_read)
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

    async def _fetch_in_sync(
        self,
        repo: Repository,
        *,
        force_fetch: bool,
        pass_started: dt.datetime | None,
        fresh_within: float | None,
    ) -> _SyncFetch:
        """Fetch the clone for this sync, taking the clone's batch, and record how it ended.

        Raises:
            pygit2.GitError, GitCliError: the fetch failed at the remote
                (counted and backed off).
        """
        self._refuse_if_scope_busy()
        self._tried_in_this_pass("fetch")
        logger.debug(
            "Fetching remote (force_fetch={}): {} ({})",
            force_fetch,
            self._remote,
            redact_url(self._source.url),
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
        requested, taken = self._take_batch_for_fetch(pass_started, fresh_within)
        fetch_started = dt.datetime.now(dt.UTC)
        try:
            await self._fetch_on_record(repo, requested, taken, fetch_started)
        except (ScopeSourceRefusedError, GitCliLocalError) as exc:
            # Not reached: the change check below still reads what
            # the clone holds.
            self._count_not_reached("fetch", exc)
            return _SyncFetch.NOT_FETCHED
        except GitCliHostKeyError as exc:
            self._count_host_key_refusal("fetch", exc)
            return _SyncFetch.SYNC_ENDS
        except CloneTooLargeError as exc:
            # git_cli stopped git while it downloaded: the
            # remote was reached, and the clone is as it
            # was. The syncs this fetch carried fetch once
            # more when the backoff allows, not each at once.
            await self._refuse_too_large("fetch", exc)
            return _SyncFetch.SYNC_ENDS
        except TimeoutError as exc:
            # What git downloaded before it was stopped,
            # past the limit in the last half second, or
            # a clone past it already, which the watch had
            # yet to read: not kept until the next fetch.
            too_large = self._past_size_limit()
            if too_large is not None:
                await self._refuse_too_large("fetch", too_large)
            else:
                self._count_fetch_timeout(exc)
            return _SyncFetch.SYNC_ENDS
        except (pygit2.GitError, GitCliError) as exc:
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
                tags={"op": "fetch", "reason": "git_error", "cause": _git_error_cause(exc)},
            )
            self._record_source_failure(exc)
            # Re-raised, not swallowed: sync_scope's per-scope
            # handler logs it, at DEBUG when it repeats a
            # failure logged at ERROR less than an hour ago.
            repeated = self._failure_log_level(exc) == "DEBUG"
            self._repeated_failure = exc if repeated else None
            raise
        too_large = self._past_size_limit()
        if too_large is not None:
            # On record as done before its size was read: no sync it carried
            # may go by that, now that the clone is not kept.
            await self._record_fetch(requested, taken, fetch_started, _FetchOutcome.FAILED)
            await self._refuse_too_large("fetch", too_large)
            return _SyncFetch.SYNC_ENDS
        await run_sync(self._forget_url_credentials)
        if requested is None:
            GitPolicyFetcher.repos_last_fetched[self._source_id] = fetch_started
        self._clear_source_backoff()
        self.fetched = requested
        logger.debug("Fetch completed: {}", redact_url(self._source.url))
        return _SyncFetch.FETCHED

    async def _fetch_on_record(
        self,
        repo: Repository,
        requested: frozenset[str] | None,
        taken: frozenset[str],
        started: dt.datetime,
    ) -> None:
        """Fetch the clone's remote, record how that ended, then measure the clone.

        In this order: a policy request waiting for this fetch goes on once
        the clone's fetch marks say how it ended (fetch_mark_after), and the
        read of a clone with many refs can take longer than the fetch did.

        Args:
            repo: The clone.
            requested: The branches to ask for; None for every branch.
            taken: The branches the fetch carries for other syncs.
            started: When the fetch started.

        Raises:
            Exception: whatever _note_heads and _fetch raise.
        """
        outcome = _FetchOutcome.NOT_REACHED
        try:
            await self._note_heads(repo, taken)
            await self._fetch(repo, requested)
            outcome = _FetchOutcome.SUCCEEDED
        except ScopeSourceRefusedError, GitCliLocalError:
            raise
        except CloneTooLargeError, TimeoutError, pygit2.GitError, GitCliError:
            outcome = _FetchOutcome.FAILED
            raise
        finally:
            await self._record_fetch(requested, taken, started, outcome)
            await self._measure_clone()

    def _kind_of_last_failure(self) -> TroubleKind:
        """Why the source's last clone or fetch, which stood in for this sync's own, failed."""
        return source_trouble.kind_of(self._source_id) or TroubleKind.UNREACHABLE

    def _take_batch_for_fetch(
        self, pass_started: dt.datetime | None, fresh_within: float | None
    ) -> tuple[frozenset[str] | None, frozenset[str]]:
        """Take the clone's batch for a sync's fetch (_take_batch), logged in a rollout.

        A fetch in a pass, or for a sync a bundle request asked for, is
        logged as a rollout fetch (_log_rollout_fetch).
        """
        joined = _syncs_in_batch(self._source_id)
        requested, taken = self._take_batch()
        if pass_started is not None or fresh_within is not None:
            self._log_rollout_fetch(
                requested,
                taken,
                joined=joined,
                cold_start=pass_started is None,
            )
        return requested, taken

    def _fetch_asks(self, requested: frozenset[str] | None, taken: frozenset[str]) -> str:
        """Return which branches a fetch asks for, as its rollout line says it.

        Which branches a fetch asks for, as its rollout line says it: how many
        by name, or every branch and why.
        """
        if requested is not None:
            return f"{len(requested)} branches by name"
        most = opal_server_config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES
        if most <= 0:
            return "every branch (OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES=0)"
        names = set(taken) | {self.branch}
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            names |= set(sync_pass.tracked_branches.get(self.clone_source_id, ()))
        if DEFAULT_BRANCH in names:
            return f"every branch (a scope is on {DEFAULT_BRANCH})"
        branches = [name for name in names if _can_be_a_branch(name, self._remote)]
        if not branches:
            return "every branch (no tracked branch can be a ref)"
        return (
            f"every branch ({len(branches)} tracked, "
            f"OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES={most})"
        )

    def _log_rollout_fetch(
        self,
        requested: frozenset[str] | None,
        taken: frozenset[str],
        *,
        joined: int,
        cold_start: bool,
    ) -> None:
        """Log one INFO line per fetch of a sync pass or of a waited-for sync.

        One INFO line per fetch a sync pass makes, and per fetch the sync a
        policy request waits for makes (fresh_within: a client with no policy, or
        one ahead of a server's clone, which the sync cannot tell apart; lines
        for the 0.10 rollout, see the monitoring docs): the source, which
        branches the fetch asks for, and how many syncs of the clone's batch it
        fetches for. At DEBUG for a source whose last try failed.
        """
        message = (
            "Cold-start fetching {url} ({source_id}) for a waiting policy request"
            ": {asked}, with {joined} syncs from the clone's batch"
            if cold_start
            else "Sync pass fetching {url} ({source_id})"
            ": {asked}, with {joined} syncs from the clone's batch"
        )
        logger.log(
            self._level_of_a_try(),
            message,
            url=redact_url(self._source.url),
            source_id=self.clone_source_id,
            asked=self._fetch_asks(requested, taken),
            joined=joined,
        )

    def _count_not_reached(self, op: str, exc: ScopeSourceRefusedError | GitCliLocalError) -> None:
        """Count a fetch or clone (``op``) that did not reach the remote, by its reason."""
        if isinstance(exc, ScopeSourceRefusedError):
            self._count_refused_source(op, exc)
        elif isinstance(exc, GitCliBusyError):
            # Not this sync's to fetch or clone.
            self._skip_busy(exc)
        elif isinstance(exc, GitCliRefusedSourceError):
            self._count_refused_git_source(op, exc)
        else:
            self._count_local_failure(op, exc)

    def _count_fetch_timeout(self, exc: TimeoutError) -> None:
        """Count, back off and log a sync's fetch that timed out.

        Logged at ERROR the first time and once an hour while it goes on, else
        at DEBUG (_failure_log_level).
        """
        # Expected when a repo is unreachable: log cleanly
        # (no traceback) and skip, matching the clone path.
        # repos_last_fetched stays stale so the next cycle
        # retries and force_fetch is not wrongly suppressed.
        metrics.increment(
            "opal_server.scopes.git_op_failures",
            tags={"op": "fetch", "reason": "timeout"},
        )
        self._record_source_failure(exc)
        logger.log(
            self._failure_log_level(exc),
            "Timed out fetching {url}, skipping: {err} {note}",
            url=redact_url(self._source.url),
            err=repr(exc),
            note=self.failures_note(),
        )

    async def _scope_still_on_source(self) -> bool:
        """Return whether the scope is still stored on this source (the liveness probe).

        A scope deleted, or moved to another source, while this sync waited
        for the clone's lock had its source purged: fetching or cloning it now
        would bring back the dead scope's clone and fill the caches its purge
        emptied. Runs under lock_source, so it is serialized against any purge
        on THIS process. Fails open: a store hiccup must not block the sync.
        """
        if self._liveness_probe is None:
            return True
        try:
            alive = await self._liveness_probe()
        except Exception as e:  # noqa: BLE001  # fails open: logged, and the sync goes on
            logger.warning(
                "Liveness probe for scope {scope} failed, syncing it anyway: {err}",
                scope=self._scope_id,
                err=describe_error(e),
            )
            return True
        if not alive:
            logger.info(
                "Scope {scope} was deleted or moved to another source mid-sync, not syncing {url}",
                scope=self._scope_id,
                url=redact_url(self._source.url),
            )
        return alive

    async def _mark_repack_due(self) -> None:
        """Mark this clone due for a repack, or for the repack's ref steps alone.

        Mark this clone due for a repack once its fetch packs or its loose
        objects pile up, or for the repack's ref steps alone while they have
        something to do.

        Each fetch writes a pack of its own and nothing merges them (see
        SCOPES_GIT_REPACK_PACK_LIMIT). A fetch over git's dumb HTTP transport
        writes loose objects instead, which no pack count sees: the clone is
        marked too once git's own estimate of them (_loose_objects_estimate)
        reaches _LOOSE_OBJECTS_REPACK_LIMIT. And a clone an earlier release made
        with libgit2 keeps every ref in a file of its own, a reflog beside
        each: such a clone of a repository with 63,000 branches holds
        259 MB of ref files on 4 KB blocks, which would wait for the
        clone's first repack, as many fetches later as the limit. A clone
        with no packed-refs file (_ref_steps_due) is therefore marked too, below the limit,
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
        packs than the limit, fewer loose objects than
        _LOOSE_OBJECTS_REPACK_LIMIT and nothing for the ref steps. A failure in
        another process (_REPACK_FAILED_MARKER) is the due repack's to read.
        """
        limit = _repack_pack_limit()
        if limit <= 0 or _repack_git_missing or _repack_cooling_down(self._source_id):
            return
        path = str(self._repo_path)
        try:
            packs = await run_sync(_count_pack_files, path)
            loose = await run_sync(_loose_objects_estimate, path)
        except OSError as e:
            logger.warning(
                "Could not count the packs or loose objects of scope clone {path}, "
                "not repacking it: {err!r}",
                path=path,
                err=e,
            )
            return
        # A clone whose repack failed in another process (its marker) is marked
        # all the same: the due repack reads the marker, names the clone once
        # per cooldown and tells a dead repack from one still running.
        if (
            packs >= limit
            or loose >= _LOOSE_OBJECTS_REPACK_LIMIT
            or await run_sync(_ref_steps_due, path)
        ):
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
    def sync_pass(
        tracked_branches: Mapping[str, AbstractSet[str]] | None = None,
        *,
        complete: bool = True,
    ) -> Generator[_SyncPass]:
        """Count a sync pass's phases as in flight and record the pass's start.

        Count a sync pass's phases as in flight (_sync_passes_in_flight),
        and record the pass's start for the syncs it runs
        (current_pass_started).

        ScopesService.sync_scopes wraps its two phases in this, and runs
        its due repacks only after it exits.

        Args:
            tracked_branches: Source id -> the branches the stored scopes
                track on that clone, for the pass's git command-line fetches
                to ask for.
            complete: Whether ``tracked_branches``, when given, lists every
                stored scope's branch. Then what was logged of a missing
                branch no scope is on any more (missing_branches) is
                forgotten, as is what was reported of its history
                (history_checked).

        Yields:
            The pass, which counts the scopes it told (``told``).
        """
        global _sync_passes_in_flight  # noqa: PLW0603  # module state the tests use by name
        tracked = {
            source_id: frozenset(branches)
            for source_id, branches in (tracked_branches or {}).items()
        }
        if tracked_branches is not None and complete:
            GitPolicyFetcher._forget_untracked_missing_branches(tracked)
            for source_id, branch in list(GitPolicyFetcher.history_checked):
                if branch not in tracked.get(source_id, ()):
                    del GitPolicyFetcher.history_checked[source_id, branch]
        _sync_passes_in_flight += 1
        sync_pass = _SyncPass(started=dt.datetime.now(dt.UTC), tracked_branches=tracked)
        token = _current_sync_pass.set(sync_pass)
        try:
            yield sync_pass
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
    def note_told(head: str) -> None:
        """Count one scope whose clients the calling task's sync pass, if any, told of ``head``."""
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            sync_pass.told[head] += 1

    @staticmethod
    def current_pass_started() -> dt.datetime | None:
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
    async def run_due_repacks(live_source_ids: AbstractSet[str] | None) -> None:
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
        every scope's, read at the start of the pass) is dropped; none is
        when that is None, for a pass that did not read every scope. The rest
        go through run_due_repack. Like the sync it ends, never fails the
        pass: nothing but CancelledError (or another BaseException) leaves
        it.
        """
        for source_id in list(_repacks_due):
            if live_source_ids is not None and source_id not in live_source_ids:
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
                # unmaps a lock, while it holds it, or a sync that found its
                # scope deleted after that purge, so this one was taken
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
        metrics.increment("opal_server.scopes.git_op_skipped", tags={"reason": "pass_in_flight"})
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
        (re-cloned since, say), fewer loose objects than
        _LOOSE_OBJECTS_REPACK_LIMIT (_loose_objects_estimate) and nothing
        for the ref steps (_ref_steps_due). Below both limits with something
        for them, only the ref steps run (_pack_clone_refs),
        counted, traced and logged on their own (git_pack_refs). A due
        clone while another repack is running in this pod, a previous
        leader's included, while a git command-line op holds the clone's
        lock, or while the git executor refuses new work, is skipped, never
        waited for, and keeps its mark for the next pass or refresh; the
        first two skips are counted as git_op_skipped with reason
        repack_running and clone_busy.
        """
        limit = _repack_pack_limit()
        if limit <= 0 or _repack_git_missing or _repack_cooling_down(due.source_id):
            return
        path = due.repo_path
        try:
            packs_before = await run_sync(_count_pack_files, path)
            loose = await run_sync(_loose_objects_estimate, path)
        except OSError as e:
            logger.warning(
                "Could not count the packs or loose objects of scope clone {path}, "
                "not repacking it: {err!r}",
                path=path,
                err=e,
            )
            return
        refs_only = packs_before < limit and loose < _LOOSE_OBJECTS_REPACK_LIMIT
        if refs_only and not await run_sync(_ref_steps_due, path):
            return
        if not await GitPolicyFetcher._repack_may_start(due, lock):
            return
        await GitPolicyFetcher._run_due_repack(
            due, lock, packs_before=packs_before, loose=loose, refs_only=refs_only
        )

    @staticmethod
    async def _repack_may_start(due: _DueRepack, lock: asyncio.Lock) -> bool:
        """Return whether a due clone's repack may start now; a skip keeps its mark.

        Not while the source waits out a failed repack (logged once), nor
        while another repack runs in this process or, by the marker it
        leaves, in another one.
        """
        if await run_sync(_repack_failed_recently, due.repo_path):
            if await run_sync(_repack_lock_held, due.repo_path):
                # The marker of a repack still running (a previous leader's
                # orphaned git, say): a skip like any other, mark kept.
                _emit_repack_skipped()
                GitPolicyFetcher._keep_due(due, lock)
                return False
            GitPolicyFetcher._log_cooldown_once(due)
            return False
        # Only a peek, so that a skip costs no git-executor slot or thread;
        # the executor thread's own non-blocking acquire is what decides.
        if _repack_lock.locked():
            _emit_repack_skipped()
            GitPolicyFetcher._keep_due(due, lock)
            return False
        return True

    @staticmethod
    async def _run_due_repack(
        due: _DueRepack, lock: asyncio.Lock, *, packs_before: int, loose: int, refs_only: bool
    ) -> None:
        """Repack a due clone, or run the repack's ref steps alone, and log how it went.

        The part of _repack_due_clone past its checks: every outcome is
        logged and counted here. A repack runs in the mode _next_repack_mode
        gives.
        """
        global _repack_git_missing  # noqa: PLW0603  # module state the tests use by name
        path = due.repo_path
        mode = RepackMode.full if refs_only else await run_sync(_next_repack_mode, path)
        timeout = _repack_timeout_seconds()
        # Timed from here, a wait for a git-executor slot included: the
        # number that matters is how long the repack holds lock_source.
        started = time.monotonic()
        # For the log line, and outside the git executor's timeout, which
        # bounds git: a walk stats every file under refs/ and logs/, 126,000
        # on a libgit2 clone (an earlier release's) of a repository with 63,000
        # branches, and on a slow volume that counted against it could make a
        # repack that finished in time a timeout. It holds lock_source that long (about
        # 0.7 s there) only until the ref steps have packed such a clone's
        # refs and removed its reflogs; from then on it stats the few refs
        # a fetch left loose.
        refs_before, reflogs_before = await run_sync(_ref_disk_bytes, path)
        try:
            # Its own span, so the pass span's duration can be told apart
            # from the repacks it ends with.
            with tracer.trace(
                "git_policy_fetcher.pack_refs" if refs_only else "git_policy_fetcher.repack",
                resource=due.scope_id,
            ) as span:
                if not refs_only:
                    span.set_tag("mode", mode.value)
                sizes = await run_in_git_executor(
                    _repack_clone_exclusive,
                    path,
                    timeout,
                    refs_only=refs_only,
                    mode=mode,
                    timeout=timeout + _REPACK_EXECUTOR_SLACK_SECONDS,
                    busy_key=due.source_id,
                )
                if sizes is None:
                    # Not a repack of a few milliseconds: none ran.
                    span.set_tag("skipped", "repack_running")
        except GitConcurrencyLimitExceededError as e:
            # Refused before any thread started, so not an attempt: neither
            # counted nor cooled down. The cap is process-wide backpressure
            # that says nothing about this clone (the reason fetch refusals
            # arm no source backoff either), and run_in_git_executor has
            # already counted the refusal and logged the cap.
            logger.debug("Not repacking scope clone {path} this time: {err}", path=path, err=e)
            GitPolicyFetcher._keep_due(due, lock)
            return
        except GitCliBusyError:
            # A git command-line op of another process (or one whose process
            # died, whose git still runs) holds the clone: as for a repack
            # running elsewhere, a skip that keeps the mark.
            metrics.increment("opal_server.scopes.git_op_skipped", tags={"reason": "clone_busy"})
            GitPolicyFetcher._keep_due(due, lock)
            logger.debug(
                "Not repacking scope clone {path} now: a git op holds the clone's lock",
                path=path,
            )
            return
        except GitNotFoundError as e:
            if not _repack_git_missing:
                _repack_git_missing = True
                _emit_repack_attempt("git_missing", refs_only=refs_only, mode=mode)
                logger.exception(
                    "Not repacking scope clones: git is not installed ({err}). "
                    "Their pack files keep piling up until this process "
                    "restarts with git on PATH; SCOPES_GIT_REPACK_PACK_LIMIT=0 "
                    "turns repacking off.",
                    err=e,
                )
            return
        except Exception as e:  # noqa: BLE001  # a repack never fails a sync: logged and counted
            GitPolicyFetcher._on_repack_failed(
                due, e, time.monotonic() - started, refs_only=refs_only, mode=mode
            )
            # On disk too, for the other processes and the next leader (a
            # failure before git started has no attempt stamp of its own);
            # after the in-memory record, which a cancel here cannot undo.
            await run_sync(_record_repack_failure, path, mode)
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
        # Also after the ref steps alone: a pygit2 handle keeps the reflog
        # setting it was opened with, and one opened on a clone made with
        # reflogs on would write them again on a ref it updates.
        GitPolicyFetcher._release_handle_after_repack(due)
        refs_after, reflogs_after = await run_sync(_ref_disk_bytes, path)
        seconds = time.monotonic() - started
        ref_sizes = {
            "refs_before": refs_before,
            "refs_after": refs_after,
            "reflogs_before": reflogs_before,
            "reflogs_after": reflogs_after,
        }
        if refs_only:
            _emit_repack_attempt("ok", seconds, refs_only=True)
            logger.info(
                "{what} of scope clone {path} ({url}) in {seconds:.1f}s: "
                "refs {refs_before} -> {refs_after} bytes on disk, reflogs "
                "{reflogs_before} -> {reflogs_after}",
                what="Packed the refs",
                path=path,
                url=due.url,
                seconds=seconds,
                **ref_sizes,
            )
            return
        _emit_repack_attempt("ok", seconds, mode=mode)
        # The loose objects too, which the pack dir's bytes leave out: a
        # repack of a clone of loose objects alone goes from 0 packs to 1.
        logger.info(
            "Repacked scope clone {path} ({url}) in {seconds:.1f}s: "
            "{how}{packs_before} packs ({bytes_before} bytes) -> "
            "{packs_after} ({bytes_after} bytes), with about {loose_before} "
            "loose objects (git's estimate); "
            "refs {refs_before} -> {refs_after} bytes on disk, reflogs "
            "{reflogs_before} -> {reflogs_after}",
            path=path,
            url=due.url,
            seconds=seconds,
            how="geometric, " if mode is RepackMode.geometric else "",
            packs_before=packs_before,
            bytes_before=sizes.bytes_before,
            packs_after=sizes.packs_after,
            bytes_after=sizes.bytes_after,
            loose_before=loose,
            **ref_sizes,
        )

    @staticmethod
    def _log_cooldown_once(due: _DueRepack) -> None:
        """Log once per cooldown why a clone at the limit is not repacked.

        Say once per cooldown why a clone at the limit is not repacked: a
        repack of it failed, or never finished (its process died, an OOM
        kill of the container included), within the cooldown.
        """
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
        """Put back the mark run_due_repack took for a repack that could not start.

        Put back the mark run_due_repack took for a repack that could not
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
        due: _DueRepack,
        err: Exception,
        seconds: float,
        *,
        refs_only: bool = False,
        mode: RepackMode = RepackMode.full,
    ) -> None:
        """Count, log and cool down a repack that timed out or failed.

        Count, log and cool down a repack in ``mode``, or a run of its ref
        steps alone (``refs_only``), that timed out or failed.
        """
        now = time.monotonic()
        # Expired entries go too, so the dict never outgrows the sources
        # cooling down right now (a deleted scope's entry included).
        for source_id, failed_at in list(_repack_failed_at.items()):
            if now - failed_at >= _REPACK_FAILURE_COOLDOWN_SECONDS:
                del _repack_failed_at[source_id]
        _repack_failed_at[due.source_id] = now
        outcome = "timeout" if isinstance(err, TimeoutError) else "error"
        still_running = GitPolicyFetcher._release_handle_after_repack(due)
        _emit_repack_attempt(outcome, seconds, refs_only=refs_only, mode=mode)
        if refs_only:
            what = "Packing the refs"
        elif mode is RepackMode.geometric:
            what = "Geometric repack"
        else:
            what = "Repack"
        logger.warning(
            "{what} of scope clone {path} ({url}) failed after {seconds:.1f}s"
            "{detail}; not retrying it for {cooldown:.0f}s: {etype}: {err}",
            what=what,
            path=due.repo_path,
            url=due.url,
            seconds=seconds,
            detail=(
                " and its thread is still running, so no other repack starts until it exits"
                if still_running
                else ""
            ),
            cooldown=_REPACK_FAILURE_COOLDOWN_SECONDS,
            etype=type(err).__name__,
            err=err,
        )

    @staticmethod
    def _release_handle_after_repack(due: _DueRepack) -> bool:
        """Release the cached pygit2 handle after a repack; return whether its op is in flight.

        Stop the cached pygit2 handle holding the packs a repack deleted,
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
        self, *, for_a_list: bool = False
    ) -> tuple[ResolvedHosts, float]:
        """Check the source before a clone or fetch, within SCOPES_GIT_FETCH_TIMEOUT.

        Before a clone or fetch: refuse a source whose host has taken its
        SCOPES_GIT_HOST_SHARE, then one whose URL this server's settings
        refuse (scopes.source_url's check_stored_source, which resolves its
        host name), within SCOPES_GIT_FETCH_TIMEOUT (check_source_off_loop).
        What it resolved, for git to connect to, and what is left of the
        timeout, for the op itself.

        Args:
            for_a_list: Whether the op is a list of the remote's branches. It has a
                limit of its own (branch_list_timeout), and is none of the scope's ops,
                of which it may have one alive.

        Raises:
            GitHostShareExceededError: the source's host has taken its share.
            GitScopeOpInFlightError: the scope has another op alive.
            LowDiskSpaceError: the clones' filesystem has less free space
                than SCOPES_GIT_MIN_FREE_BYTES.
            ScopeSourceRefusedError: the source's URL is refused.
            GitCliLookupError: a host name of the source could not be looked
                up (HostLookupError): no refusal of the source.
            SourceLookupTimeoutError: the check ran past the timeout.
        """
        name = self._network_host()
        refuse_if_limited(
            (name,) if name is not None else (), None if for_a_list else self._scope_id
        )
        fetch_timeout = opal_server_config.SCOPES_GIT_FETCH_TIMEOUT
        try:
            return await check_source_off_loop(
                self._source.url,
                timeout=branch_list_timeout() if for_a_list else fetch_timeout,
                clones_dir=self._repo_path.parent,
            )
        except HostLookupError as e:
            raise GitCliLookupError(128, f"fatal: {e}") from None

    def _network_host(self) -> str | None:
        """share_host of this source."""
        return share_host(self._source.url)

    def _network_hosts(self, resolved: ResolvedHosts) -> tuple[str, ...]:
        """Return the hosts SCOPES_GIT_HOST_SHARE counts an op of this source for.

        What SCOPES_GIT_HOST_SHARE counts an op of this source for: its host
        name and the addresses its check found (``resolved``), so that many
        names of one address share that address's share.
        """
        name = self._network_host()
        if name is None:
            return ()
        found = {a for addresses in resolved.addresses.values() for a in addresses or ()}
        return (name, *sorted(found))

    def _count_refused_source(self, op: str, err: ScopeSourceRefusedError) -> None:
        """Count, back off and log a source whose URL this server's settings refuse.

        The source's URL is one this server's settings refuse: counted with
        reason source_refused, backed off (only a PUT of another URL, or a
        change of the settings and a restart, makes it work), and logged at
        ERROR with the setting that decides it.
        """
        metrics.increment(
            "opal_server.scopes.git_op_failures",
            tags={"op": op, "reason": "source_refused"},
        )
        self._record_source_failure(err)
        logger.error(
            "Could not {op} {url} for scope {scope}: {err} {note}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=str(err),
            note=self.failures_note(),
        )

    def _discover_repository(self, path: Path) -> bool:
        git_path: Path = path / ".git"
        found = discover_repository(str(path))
        return found is not None and found != "" and git_path.exists()

    async def _fetch(self, repo: Repository, branches: frozenset[str] | None = None) -> None:
        """Fetch the clone's remote with git.

        Pruned when configured, so a branch deleted on the remote leaves
        the clone: otherwise its stale remote-tracking ref is served as the
        head. Pruned or not, the ref of a deleted branch that git cannot hold
        beside a new one leaves it (cli_fetch). ``branches`` (not None) are the
        only branches asked for (see _narrow_fetch_args).

        Raises:
            ScopeSourceRefusedError: the source's URL is one this server's
                settings refuse (_check_source_allowed); nothing ran.
        """
        resolved, timeout = await self._check_source_allowed()
        narrow: dict[str, list[str]] = {}
        if branches is not None:
            narrow = await run_sync(self._narrow_fetch_args, repo, branches)
            if not narrow["refspecs"]:
                raise GitCliLocalError(128, "fatal: no branch this fetch asks for can be looked up")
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
                    check_hop=partial(check_source_off_loop, redirected=True),
                    **narrow,
                ),
                timeout=timeout,
                busy_key=self._source_id,
                marker_dir=hung_marker_dir(self._repo_path),
                mark_when_hung=reclone_hung_enabled(),
                hosts=self._network_hosts(resolved),
                scope=self._scope_id,
            )

    async def _measure_clone(self) -> None:
        """Read what the clone takes on disk after an op on it, once for both size limits.

        For _past_size_limit, and noted for the clone's next op and for the
        total of the clones (git_cli.measure_clone).
        """
        self._clone_bytes = await run_sync(measure_clone, self._repo_path)

    def _narrow_fetch_args(
        self, repo: Repository, branches: frozenset[str]
    ) -> dict[str, list[str]]:
        """cli_fetch's refspecs and negotiation tips for a fetch of ``branches`` alone.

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
        under lock_source. A branch whose ref pygit2 cannot look up is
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

    async def commits_of(self, branches: Collection[str]) -> dict[str, str]:
        """Read the commit that the clone has for each of ``branches`` of the source.

        Without the clone's lock_source, on a handle of its own, off the event
        loop. A branch the clone does not have is left out, so there is none
        when there is no clone or it is not this source's (clone_id_problem).

        Raises:
            OSError: the clone could not be read for a reason of the server's.
            pygit2.GitError: the clone is damaged.
        """
        return await run_sync(self._commits_of, branches)

    def _commits_of(self, branches: Collection[str]) -> dict[str, str]:
        path = self._repo_path
        if clone_id_problem(path) is not None or not (path / ".git").is_dir():
            return {}
        repo = Repository(str(path))
        try:
            heads = self._heads(repo, branches)
        finally:
            repo.free()
        return {branch: head for branch, head in heads.items() if head is not None}

    async def list_remote_branches(self, lane: int) -> dict[str, str]:
        """Ask the source's remote for its branches: the commit of each (cli_list_branches).

        Within branch_list_timeout, in one try, and within the limits a fetch
        has, but beside any op on the source's clone, whose lock it does not
        take, and whatever other op the scope has alive. It changes nothing of
        the source's: neither its backoff nor what is counted or logged of its
        failures.

        Args:
            lane: Which of the lists that may run at once this one is.

        Raises:
            GitCliError: as cli_list_branches says, GitCliTimeoutError (a
                TimeoutError) included.
            GitConcurrencyLimitExceededError: too many git ops of this process
                are past their timeout and still running.
            GitHostShareExceededError: the source's host has taken its share.
            LowDiskSpaceError: as _check_source_allowed says.
            ScopeSourceRefusedError: the source's URL is refused.
            SourceLookupTimeoutError: its host name was not looked up in time.
        """
        resolved, timeout = await self._check_source_allowed(for_a_list=True)
        key = branch_list_key(lane)
        async with self._noting_a_recorded_host_key():
            return await run_git_cli_op(
                partial(
                    cli_list_branches,
                    self._source,
                    self._repo_path.parent / key,
                    timeout=timeout,
                    resolved=resolved,
                    check_hop=partial(check_source_off_loop, redirected=True),
                ),
                timeout=timeout,
                busy_key=key,
                hosts=self._network_hosts(resolved),
            )

    async def _clone_measured(self, *, replace: bool = False) -> Repository:
        """Clone the source with git, then measure it; return a handle on the clone.

        Clone the source to the clone path with git, then measure it
        (_measure_clone); a handle on the clone. With ``replace``, in the place
        of the clone there, which is what is measured when the new one fails.

        Raises:
            ScopeSourceRefusedError: the source's URL is one this server's
                settings refuse (_check_source_allowed); nothing ran.
        """
        try:
            return await self._clone_unmeasured(replace=replace)
        finally:
            await self._measure_clone()

    async def _clone_unmeasured(self, *, replace: bool = False) -> Repository:
        """Clone the source within SCOPES_GIT_CLONE_TIMEOUT, the source's check included.

        _clone_measured's clone itself, within SCOPES_GIT_CLONE_TIMEOUT,
        the source's check included.

        Raises:
            SourceLookupTimeoutError: the check left nothing of the timeout.
        """
        started = time.monotonic()
        resolved, _ = await self._check_source_allowed()
        limit = clone_timeout()
        timeout = _time_left(limit, started)
        # 0 or less would be no limit to git, unless it is the setting itself
        if timeout <= 0 < limit:
            msg = (
                "checking the source's URL, resolving its host name included, used up "
                f"SCOPES_GIT_CLONE_TIMEOUT ({limit}s), so nothing was cloned; check the "
                "server's DNS resolver"
            )
            raise SourceLookupTimeoutError(msg)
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
                    check_hop=partial(check_source_off_loop, redirected=True),
                    replace=replace,
                ),
                timeout=timeout,
                busy_key=self._source_id,
                marker_dir=hung_marker_dir(self._repo_path),
                mark_when_hung=reclone_hung_enabled(),
                hosts=self._network_hosts(resolved),
                scope=self._scope_id,
                # No longer than a fetch's: clones of remotes that never
                # answer would hold every slot for the clone timeout, and
                # every other git op of this process would wait behind them.
                slot_timeout=opal_server_config.SCOPES_GIT_FETCH_TIMEOUT,
            )
        try:
            return await run_sync(Repository, str(self._repo_path))
        except pygit2.GitError as e:
            raise GitCliLocalError(128, f"fatal: cannot open the new clone: {e}") from None

    def _host_key_file(self, host_port: tuple[str, int]) -> Path:
        """Return the known_hosts file this SSH source's ops on ``host_port`` check.

        Where the host keys this SSH source's ops, on ``host_port``, check
        are: SCOPES_GIT_SSH_KNOWN_HOSTS, else the host's record
        (git_cli.host_key_record).
        """
        strict = known_hosts_file()
        if strict is not None:
            return Path(strict)
        return host_key_record(self._repo_path.parent, *host_port)

    @asynccontextmanager
    async def _noting_a_recorded_host_key(self) -> AsyncGenerator[None]:
        """Carry over libgit2 host keys, then log a host key ssh recorded during the op.

        Around a git command-line op: first carry over the host's keys that
        an earlier release's libgit2 fetch recorded (carry_over_libgit2_host_keys),
        then log a host key ssh recorded for the clone (trust on first use)
        during the op, whatever its outcome.

        Raises:
            GitCliLocalError: the carry-over could not read or write what it
                needs; the op does not run.
        """
        host_port = ssh_host_port(self._source.url)
        if host_port is None or known_hosts_file() is not None:
            yield
            return
        clones_dir = self._repo_path.parent
        record = host_key_record(clones_dir, *host_port)
        if await run_sync(carry_over_libgit2_host_keys, clones_dir, *host_port):
            logger.info(
                "Carried the SSH host key of {host} that an earlier release "
                "recorded over to {record}",
                host=_known_hosts_name(*host_port),
                record=record,
            )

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
                logger.info(
                    "Recorded the SSH host key of {host} for {source_id} in {path}",
                    host=_known_hosts_name(*host_port),
                    source_id=self._source_id,
                    path=record,
                )

    def _count_host_key_refusal(self, op: str, err: Exception) -> None:
        """Count, back off and log a refused SSH host key of the git host.

        The git host's SSH key was refused: counted, backed off (only a
        change on the host's side, or a reset of its record, fixes it), and
        logged with the file to reset.
        """
        metrics.increment(
            "opal_server.scopes.git_op_failures", tags={"op": op, "reason": "host_key"}
        )
        self._record_source_failure(err)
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
            how = f"it is not in SCOPES_GIT_SSH_KNOWN_HOSTS ({known_hosts_file()})"
        elif listed:
            how = (
                f"it is not one {trusted.path} lists for the host; if the host's key "
                "did change, update that file"
            )
        elif host_port is not None:
            how = (
                f"it is not the one recorded in {self._host_key_file(host_port)} for "
                "the host; if the host's key did change, delete that file on each "
                f"server, {refresh}"
            )
        else:
            how = "it is not the one recorded for the host"
        if not listed and trusted is not None and trusted.revoked(name):
            how += f"; {trusted.path} marks keys of the host @revoked, which are refused"
        logger.error(
            "Could not {op} {url} for scope {scope}: the git host's SSH key was "
            "refused, as {how}: {err} {note}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            how=how,
            err=repr(err),
            note=self.failures_note(),
        )

    def _forget_url_credentials(self) -> None:
        """Drop the URL's credentials from the clone's remote after a successful op.

        Once a clone or fetch of a source with credentials in its URL
        succeeded: the clone's remote keeps the URL without them
        (stored_remote_url), a clone an earlier release made included. A config
        that cannot be written is logged and left; the next fetch tries again.

        Where the URL changes, the clone's reflogs go too, and are turned
        off, as a clone made now has them: an earlier release's libgit2
        clone wrote ``clone: from <the URL>`` into them. OPAL reads none.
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

    def _past_size_limit(self) -> CloneTooLargeError | None:
        """Return the error for a clone past SCOPES_GIT_MAX_CLONE_BYTES, or None.

        Once a clone or fetch ended, or was stopped: the error for a clone
        past SCOPES_GIT_MAX_CLONE_BYTES (its git directory's size on disk, as
        _measure_clone read it after that op), or None (within it, gone, or no
        limit).
        """
        limit = max_clone_bytes()
        if not limit or self._clone_bytes <= limit:
            return None
        return CloneTooLargeError(
            f"the clone takes {self._clone_bytes} bytes, past SCOPES_GIT_MAX_CLONE_BYTES "
            f"({limit} bytes)"
        )

    async def _refuse_too_large(self, op: str, err: CloneTooLargeError) -> None:
        """Count, back off, log and remove a clone past SCOPES_GIT_MAX_CLONE_BYTES.

        A clone or fetch past SCOPES_GIT_MAX_CLONE_BYTES, once it ended or
        while it ran (git_cli stopped it then): counted with reason too_large,
        backed off, logged at ERROR naming the setting, and what is on disk of
        the clone removed when it is past the limit (a stopped fetch's clone
        is as it was, so only one that was past it already).
        """
        metrics.increment(
            "opal_server.scopes.git_op_failures", tags={"op": op, "reason": "too_large"}
        )
        self._record_source_failure(err)
        logger.error(
            "Could not {op} {url} for scope {scope}: {err}; raise "
            "OPAL_SCOPES_GIT_MAX_CLONE_BYTES to take it {note}",
            op=op,
            url=redact_url(self._source.url),
            scope=self._scope_id,
            err=str(err),
            note=self.failures_note(),
        )
        if self._past_size_limit() is None:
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
        self._note_trouble(TroubleKind.UNREACHABLE)
        metrics.increment("opal_server.scopes.git_op_skipped", tags={"reason": "clone_busy"})
        logger.warning(
            "Not deleting {path} for scope {scope}: a git op of another process holds its lock",
            path=self._repo_path,
            scope=self._scope_id,
        )

    async def _clone(self, damaged: str | None = None) -> None:
        """Clone the source, and tell the scope's clients of what came.

        Args:
            damaged: Why the clone that is there is invalid, for one that stays until the new one
                takes its place (_clone_in_place_of). None: what is there goes first.
        """
        if self._tried_earlier_in_pass("clone"):
            return
        self._refuse_if_scope_busy()
        self._tried_in_this_pass("clone")
        # A failed/interrupted clone leaves a partial dir;
        # a clone cannot be renamed onto a non-empty directory, which would
        # wedge every retry for this source.
        if damaged is None and self._repo_path.exists() and not await self._clone_path_cleared():
            return
        # The scopes' local branches went with the clone that was here, whatever
        # took it away, so the new one says that nobody was told yet. Here, not
        # once it is kept: one that lands after its sync gave up on it is not.
        # So does the cached handle, which judged the damaged clone: it would find
        # the new one invalid too, in every sync. For a damaged clone that stays,
        # because the new one failed, all of it is read from the clone again.
        GitPolicyFetcher.forget_repo(str(self._repo_path))
        GitPolicyFetcher.told_heads.pop(self._source_id, None)
        GitPolicyFetcher.compared_heads.pop(self._source_id, None)
        logger.log(
            self._level_of_a_try(),
            "Cloning repo at '{url}' to '{path}'",
            url=redact_url(self._source.url),
            path=self._repo_path,
        )
        # Same start-time rule as the fetch path above: the clone's
        # negotiation reflects remote state at clone START, so that is the
        # timestamp req_time comparisons need.
        clone_started = dt.datetime.now(dt.UTC)
        try:
            repo = await self._clone_in_place_of(damaged)
        except (ScopeSourceRefusedError, GitCliLocalError) as exc:
            self._count_not_reached("clone", exc)
        except GitCliHostKeyError as exc:
            self._count_host_key_refusal("clone", exc)
        except CloneTooLargeError as exc:
            await self._refuse_too_large("clone", exc)
        except (GitCliError, TimeoutError) as exc:
            # The distinction the log line cannot carry: a steady rate of
            # timeouts against known-unreachable repos is expected after
            # SCOPES_GIT_FETCH_TIMEOUT landed; a git_error is not.
            if isinstance(exc, TimeoutError):
                metrics.increment(
                    "opal_server.scopes.git_op_failures",
                    tags={"op": "clone", "reason": "timeout"},
                )
            else:
                metrics.increment(
                    "opal_server.scopes.git_op_failures",
                    tags={"op": "clone", "reason": "git_error", "cause": _git_error_cause(exc)},
                )
            self._record_source_failure(exc)
            # ERROR the first time and once an hour while it goes on, else DEBUG:
            # retried every pass, and the metric counts each try.
            logger.log(
                self._failure_log_level(exc),
                "Could not clone repo at {url}: {err} {note}",
                url=redact_url(self._source.url),
                err=repr(exc),
                note=self.failures_note(),
            )
        else:
            if repo is not None:
                await self._keep_clone(repo, clone_started)

    async def _clone_in_place_of(self, damaged: str | None) -> Repository | None:
        """Clone the source (_clone_measured), in the place of a damaged clone if there is one.

        The scopes on the branches of a damaged clone that can be read are served from it until
        the new clone is complete, and go on so when that fails. Where the disk has no room for
        both (no_room_beside), or git is stopped because it has not, the damaged one goes first.

        Args:
            damaged: Why the clone that is there is invalid; None when there is none.

        Returns:
            A handle on the new clone; None when the damaged one had to go, and did not.

        Raises:
            LowDiskSpaceError: the disk has no room for a clone, with the damaged one gone either,
                which therefore stays.
        """
        if damaged is not None:
            no_room = await run_sync(no_room_beside, self._repo_path)
            if no_room is None:
                logger.log(
                    self._level_of_a_try(),
                    "Replacing invalid repo: {path} stays until its new clone is complete",
                    path=self._repo_path,
                )
                try:
                    repo = await self._clone_measured(replace=True)
                except LowDiskSpaceError as e:
                    no_room = str(e)
                else:
                    self._count_invalid_clone_gone(damaged)
                    return repo
            if (full := await run_sync(no_room_without, self._repo_path)) is not None:
                raise LowDiskSpaceError(full)
            why = f", as the disk has no room for a second clone beside it: {no_room}"
            if not await self._delete_invalid_clone(damaged, why):
                return None
            if self._repo_path.exists() and not await self._clone_path_cleared():
                return None
        return await self._clone_measured()

    async def _clone_path_cleared(self) -> bool:
        """Delete what is left at the clone path for a clone; whether the clone may go on.

        A delete that a git op of another process holds back, or one that
        leaves part of the directory, ends the clone.
        """
        try:
            removed = await run_sync(_rmtree_unless_locked, str(self._repo_path))
        except FileNotFoundError:
            removed = True  # already gone — the intended end state
        except OSError as e:
            removed = True
            logger.warning("Failed to remove clone dir {}: {!r}", self._repo_path, e)
        if not removed:
            self._skip_locked_delete()
            return False
        if self._repo_path.exists():
            # Part of it is left (a directory this server cannot read):
            # a clone into it would fail, and back the source off for a
            # fault of this server's. The clone not made counts as one of
            # the server's own (reason local), which backs nothing off.
            metrics.increment(
                "opal_server.scopes.git_op_failures",
                tags={"op": "clone", "reason": "local"},
            )
            logger.log(
                self._local_failure_level(),
                "Not cloning {url} for scope {scope}: {path} is still there "
                "after a delete that failed; remove it, or make it removable "
                "by this server",
                url=redact_url(self._source.url),
                scope=self._scope_id,
                path=self._repo_path,
            )
            self._note_trouble(TroubleKind.UNREACHABLE)
            return False
        return True

    async def _keep_clone(self, repo: Repository, clone_started: dt.datetime) -> None:
        """Keep a clone that succeeded, unless it is past the size limit, and check for changes.

        Args:
            repo: The new clone's handle.
            clone_started: When the clone started, which it counts as a
                fetch of every branch from.
        """
        too_large = self._past_size_limit()
        if too_large is not None:
            repo.free()
            await self._refuse_too_large("clone", too_large)
            return
        await run_sync(self._forget_url_credentials)
        logger.info("Clone completed: {}", redact_url(self._source.url))
        # Cleared on the awaited SUCCESS of the git op itself, before the
        # local bookkeeping below: the remote is demonstrably reachable, so
        # a later failure inside _notify_on_changes (a corrupt object
        # store, say) must not leave the source marked as unreachable.
        self._clear_source_backoff()
        # Cache the fresh handle so the next sync's _get_repo() reuses it
        # instead of reopening (or hitting a stale predecessor).
        GitPolicyFetcher.repos[str(self._repo_path)] = repo
        # A damaged clone was there until now, and its scopes may have been compared
        # with it (scopes_behind). Those it could not serve wait for a notice of a
        # head that has not moved.
        GitPolicyFetcher.compared_heads.pop(self._source_id, None)
        await self._record_clone_landed()
        # A reclone just downloaded current remote state — record it so
        # _fetched_after() doesn't force a redundant fetch next cycle.
        GitPolicyFetcher.repos_last_fetched[self._source_id] = clone_started
        await self._record_fetch(None, frozenset(), clone_started, _FetchOutcome.SUCCEEDED)
        self.fetched = None
        if _running_sync_pass() is None:
            waited_for = {self._source.branch, *self._also_branches}
            waited_for.update(GitPolicyFetcher.pending_branches.get(self._source_id, ()))
            self._heads_before = dict.fromkeys(waited_for)
            await self._report_moved(repo)
        try:
            await self._notify_on_changes(repo)
        finally:
            # Marked whether or not this scope's change check succeeded,
            # as after a fetch.
            await self._mark_repack_due()

    async def _record_clone_landed(self) -> None:
        """Record in the new clone's config that its clone finished (clone_says_it_landed).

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
            _InvalidCloneError: pygit2 says the clone is not a repository or is
                corrupt (a pygit2.GitError), the object the branch names
                is gone, or the clone may hold what another scope's
                credentials fetched (clone_id_problem).
            OSError: the server could not read the clone (too many open
                files, a permission): pygit2 raises OSError for libgit2's
                OS errors, which say nothing about the clone. Raised too when
                the branch's head object reads as missing while this process
                cannot open a file (_head_object_missing).
        """
        problem = clone_id_problem(self._repo_path)
        if problem is not None:
            logger.warning(
                "Not using the scope clone {path}, which is cloned again: {problem}",
                path=self._repo_path,
                problem=problem,
            )
            msg = "unknown_id"
            raise _InvalidCloneError(msg)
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
                    ).resolve()
                except KeyError, pygit2.InvalidSpecError, ValueError:
                    # Branch not fetched yet — the fetch path handles that.
                    # Nor one that cannot be a ref (an empty name, ``x~1``, a
                    # name too long for libgit2: ValueError): raised, it
                    # stopped the fetch of the clone, which the scope's
                    # siblings on it wait for in a sync pass.
                    return repo
                if probe.get(ref.target) is None and self._head_object_missing(ref.target):
                    logger.log(
                        self._level_of_a_try("WARNING"),
                        "Repo at {path} has refs but an unreadable object "
                        "store (missing head object) — treating as invalid",
                        path=self._repo_path,
                    )
                    msg = "missing_object"
                    raise _InvalidCloneError(msg)
                return repo
            finally:
                probe.free()
        except pygit2.GitError as e:
            logger.log(
                self._level_of_a_try("WARNING"),
                "Invalid repo at {path}: {err}",
                path=self._repo_path,
                err=repr(e),
            )
            msg = "invalid"
            raise _InvalidCloneError(msg) from None

    def _head_object_missing(self, oid: pygit2.Oid | str) -> bool:
        """Return whether the branch's head object ``oid`` is gone from the clone.

        Whether the branch's head object ``oid``, which a read through a
        fresh handle did not find, is gone from the clone.

        libgit2 reads an object in a pack it cannot open as not found, so a
        directory of the object store this process cannot list, or no file
        descriptor left, would pass for a gutted clone. Once the process is
        shown to list and open those directories, the object is read once
        more through a new handle: one missed while descriptors were short
        for a moment is found then.

        Raises:
            PermissionError: a directory of the object store cannot be
                listed (_check_object_dirs_readable).
            OSError: no file descriptor left to open one
                (_check_object_dirs_openable), or the second read failed
                for a reason of the server's own side.
        """
        git_dir = self._repo_path / ".git"
        _check_object_dirs_readable(git_dir, str(oid))
        _check_object_dirs_openable(git_dir)
        again = Repository(str(self._repo_path))
        try:
            if again.get(oid) is None:
                return True
        finally:
            again.free()
        logger.warning(
            "Found the head object of scope clone {path} only on a second read: "
            "the first may have met this process's limit of open files "
            "(ulimit -n); keeping the clone",
            path=self._repo_path,
        )
        return False

    async def _should_fetch(
        self,
        repo: Repository,
        *,
        hinted_hash: str | None = None,
        force_fetch: bool = False,
        req_time: dt.datetime | None = None,
        pass_started: dt.datetime | None = None,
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

        if self._fetch_left_to_this_sync():
            return True

        if not RepoInterface.has_remote_branch(repo, branch, self._remote):
            return self._fetch_for_missing_branch(branch, req_time, pass_started)

        # by default, we try to avoid re-fetching the repo for performance
        return hinted_hash is not None and await self._fetch_for_hint(repo, hinted_hash, req_time)

    async def _fetch_for_hint(
        self, repo: Repository, hinted_hash: str, req_time: dt.datetime | None
    ) -> bool:
        """Return whether a sync fetches for the commit it was asked for.

        Not when the scope's branch has that commit, as its head or in its
        history, nor when a fetch that asked for the branch started after the
        sync's request: the remote does not have the commit yet, or, when that
        fetch failed, the syncs behind it fetch once more together (_stood_in).
        """
        branch = self._source.branch
        # Off the event loop: a commit that another branch brought is looked
        # for in this branch's whole history.
        if await run_sync(_branch_has_commit, repo, self._remote, branch, hinted_hash):
            self.hint_unmet = False
            return False
        if req_time is not None and self._stood_in(branch, req_time):
            logger.debug(
                "Hinted commit hash was not found on the scope's branch, but the remote "
                "was fetched after this request; not fetching again"
            )
            return False
        logger.log(
            self._level_of_a_try(),
            "Hinted commit hash was not found on the scope's branch in the local clone, "
            "re-fetching the remote",
        )
        return True

    def _fetch_for_missing_branch(
        self, branch: str, req_time: dt.datetime | None, pass_started: dt.datetime | None
    ) -> bool:
        """Return whether a sync fetches for its branch, which the clone does not have.

        Not when a fetch that asked for it started after the sync's request
        or in its pass, nor when the pass has tried the clone's fetch already.
        """
        if req_time is not None and self._stood_in(branch, req_time):
            # A fetch that started after this request already looked for
            # the branch, so a burst of requests for a branch the remote
            # does not have costs one fetch, not one per request.
            logger.debug(
                "Target branch was not found in local clone, but the remote "
                "was fetched after this request; not fetching again"
            )
            return False
        if pass_started is not None and self._fetched_after(branch, pass_started) is not None:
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
        logger.log(
            self._level_of_a_try(),
            "Target branch was not found in local clone, re-fetching the remote",
        )
        return True  # missing branch

    def _stood_in(self, branch: str, t: dt.datetime) -> bool:
        """Return whether a fetch that asked for ``branch`` started after ``t``.

        Whether a fetch that asked for ``branch`` (or every branch), and
        reached the remote, started after ``t``: it stands in for this sync's
        own fetch.

        One that failed there is noted in _failed_stand_in_at, so that
        outside a pass this sync fetches once more
        (_sync_after_failed_stand_in): a failure counts only for its own
        sync. For a sync that only tells the scope's clients it stands in for
        nothing: that sync leaves its fetch to what tries the source again
        (_left_to_a_try_again).
        """
        attempt = self._attempt_after(branch, t)
        if attempt is None or (self._only_tells and not attempt[1]):
            return False
        if not attempt[1]:
            self._failed_stand_in_at = attempt[0]
        return True

    @property
    def local_branch_name(self) -> str:
        """Return the branch in the clone that holds the head this scope was last given.

        The branch in the clone that holds the head this scope was last
        given: scopes/<scope id>, so that scopes on one branch keep theirs
        apart, or, for a scope id that cannot be in a ref name, scopes-hex/
        and the id's hex, which no scope id's own form can be.
        """
        return _local_branch_of(self._scope_id)

    @staticmethod
    def can_be_fetched(branch: str, remote: str = "origin") -> bool:
        """Whether a fetch can ask for ``branch``: some names can be no branch of a remote."""
        return _can_be_a_branch(branch, remote)

    @staticmethod
    async def branch_state(
        clone: Path, branch: str, commit: str, *, remote: str = "origin"
    ) -> BranchState:
        """Read a branch of a clone: its head, and whether it has ``commit``.

        As scopes_behind reads the clone: without its lock_source, on a handle of its own, off
        the event loop. In a clone that is not there, or cannot be opened, no branch has a head.
        """

        def _read() -> BranchState:
            try:
                repo = Repository(str(clone))
            except pygit2.GitError:
                return BranchState(None, has_commit=False)
            try:
                return BranchState(
                    RepoInterface.get_commit_hash(repo, branch, remote),
                    _branch_has_commit(repo, remote, branch, commit),
                )
            finally:
                repo.free()

        return await run_sync(_read)

    @staticmethod
    async def scopes_behind(
        clone: Path,
        tracked: Mapping[str, Collection[str]],
        *,
        owes: Callable[[str], bool],
        only_moved: bool,
        unless: Collection[str] = (),
        remote: str = "origin",
    ) -> list[ComparedBranch]:
        """Compare the scopes on some branches of a clone with the branches' heads there.

        Without the clone's lock_source, on a handle of its own, off the event loop: one read of
        each branch, and of a scope's local branch only when told_heads does not know the scope.

        Args:
            clone: The clone's directory, named by its source id.
            tracked: The branches, each with the ids of the scopes on it.
            owes: Whether a scope's clients are to be told whatever its local branch says.
            only_moved: Leave out a branch whose head is the one it was last compared at, but for
                the scopes on it that ``owes`` names.
            unless: The branches that ``only_moved`` does not leave out.
            remote: The clone's remote.

        Returns:
            The compared branches, those with the fewest scopes first. A branch the clone does not
            have is left out, and so is every branch of a clone that is not there. A scope without
            a local branch is left out while the branch was not read since the start
            (read_since_start), as its sync would tell it nothing.
        """
        source_id = clone.name
        compared = GitPolicyFetcher.compared_heads.get(source_id, {})
        told = GitPolicyFetcher.told_heads.get(source_id, {})

        def _compare() -> list[ComparedBranch]:
            if not clone.exists():
                return []
            repo = Repository(str(clone))
            try:
                found = []
                for branch, scope_ids in sorted(tracked.items(), key=lambda item: len(item[1])):
                    head = RepoInterface.get_commit_hash(repo, branch, remote)
                    if head is None:
                        continue
                    ids = tuple(scope_ids)
                    if only_moved and branch not in unless and compared.get(branch) == head:
                        ids = tuple(filter(owes, ids))
                        if not ids:
                            continue
                    known = ids
                    if not GitPolicyFetcher.read_since_start(clone, branch):
                        known = tuple(
                            s for s in ids if s in told or _told_head(repo, s) is not None
                        )
                    behind = [
                        scope_id
                        for scope_id in known
                        if owes(scope_id)
                        or (told.get(scope_id) or _told_head(repo, scope_id)) != head
                    ]
                    found.append(
                        ComparedBranch(branch, head, behind, complete=len(known) == len(ids))
                    )
                return found
            finally:
                repo.free()

        return await run_sync(_compare)

    @staticmethod
    def read_since_start(clone: Path, branch: str) -> bool:
        """Return whether a fetch or clone brought ``branch`` since this server started; blocking.

        Always True unless the server may have started from the clones on its disk
        (started_from_disk_at). The head such a clone holds can be older than what the clients
        have from another server, so it is no news for a scope of which the clone does not say
        what its clients were told.

        Args:
            clone: The clone's directory, named by its source id.
            branch: The branch.
        """
        start = GitPolicyFetcher.started_from_disk_at
        if start is None:
            return True
        whole = GitPolicyFetcher.repos_last_fetched.get(clone.name)
        if whole is not None and whole > start:
            return True
        attempt = GitPolicyFetcher.branch_attempts.get(clone.name, {}).get(branch)
        if attempt is not None and attempt[1] and attempt[0] > start:
            return True
        # What the preload or an earlier leader fetched, this process knows only from the marks.
        return fetch_mark_after(clone, branch, start.timestamp()) is True

    async def _notify_on_changes(self, repo: Repository, *, remote_read: bool = True) -> None:
        """Tell the scope's callbacks of a new head of its branch in ``repo``.

        The scope's own branch (local_branch_name) says what its clients were
        told: it is made, or moved, only once on_update returned, and to the
        very commit on_update got. An on_update that raises leaves it, so the
        scope's next sync tells the change again. A scope without one is told
        nothing, and gets none, before its branch was read from the remote
        since the server started from its disk (read_since_start).

        Args:
            repo: The scope's clone.
            remote_read: Outside a sync pass, whether a fetch or clone for
                this sync read the remote: when not, a branch the clone lacks
                is not reported missing on the remote (_report_missing_branch).
        """
        # Get the latest commit hash of the target branch
        new_revision = RepoInterface.get_commit_hash(repo, self._source.branch, self._remote)
        self.branch_missing = new_revision is None
        if new_revision is None:
            self._report_missing_branch(remote_read=remote_read)
            return
        self._report_branch_found()

        # Get the previous commit hash of the target branch
        local_branch = RepoInterface.get_local_branch(repo, self.local_branch_name)
        if (
            local_branch is None
            and GitPolicyFetcher.started_from_disk_at is not None
            and not await run_sync(self.read_since_start, self._repo_path, self._source.branch)
        ):
            logger.debug(
                "Not telling scope {scope} of head {head}: its branch was not fetched since the "
                "server started from its disk",
                scope=self._scope_id,
                head=new_revision,
            )
            return
        # None at the scope's first sync in this clone.
        old_revision = None if local_branch is None else str(local_branch.target)

        await self.callbacks.on_update(old_revision, new_revision)

        # Bring forward local branch (a bit like "pull"), so we won't detect
        # changes again. Only when it moved: every pass checks every scope,
        # and a ref write costs several times more in a clone whose refs are
        # packed, as a git clone's are.
        if local_branch is None:
            repo.create_reference(f"refs/heads/{self.local_branch_name}", new_revision)
        elif old_revision is not None and old_revision != new_revision:
            local_branch.set_target(new_revision)
            self._report_rewritten_history(repo, old_revision, new_revision)
        GitPolicyFetcher.scope_branches.setdefault(self._source_id, {})[self._scope_id] = (
            self._source.branch
        )
        GitPolicyFetcher.told_heads.setdefault(self._source_id, {})[self._scope_id] = new_revision
        compared = GitPolicyFetcher.compared_heads.get(self._source_id, {})
        if compared.get(self._source.branch) != new_revision:
            # Told another head than the branch's scopes were compared with: should the branch go
            # back to that one, this scope is behind it.
            compared.pop(self._source.branch, None)

    def _report_rewritten_history(
        self, repo: Repository, old_revision: str, new_revision: str
    ) -> None:
        """Log at WARNING and count a rewritten history of the scope's branch, once per branch.

        Log at WARNING and count a new head of the scope's branch that does
        not follow the head the scope had: the branch's history was rewritten
        (a force push), as BranchTracker reports it for the policy repository.
        The scope follows the new head all the same.

        Only when this process last moved the scope along the same branch
        (scope_branches). The walk from the new head back to the old one
        reads the commits the push brought, and is made for the first of the
        clone's scopes that moves between the two (history_checked).
        """
        known = GitPolicyFetcher.scope_branches.get(self._source_id, {})
        if known.get(self._scope_id) != self._source.branch:
            return
        branch = (self._source_id, self._source.branch)
        head, checked = GitPolicyFetcher.history_checked.get(branch, ("", set()))
        if head != new_revision:
            checked = set()
            GitPolicyFetcher.history_checked[branch] = (new_revision, checked)
        if old_revision in checked:
            return
        checked.add(old_revision)
        try:
            follows = repo.descendant_of(new_revision, old_revision)
        except pygit2.GitError as e:
            logger.warning(
                "Could not tell whether the new head {new} of branch '{branch}' ({url}) "
                "follows {old}, the head scope {scope} had: {err}",
                new=new_revision,
                branch=self._source.branch,
                url=redact_url(self._source.url),
                old=old_revision,
                scope=self._scope_id,
                err=e,
            )
            return
        if follows:
            return
        logger.warning(
            "The history of branch '{branch}' ({url}) was rewritten (a force push): "
            "its head {new} does not follow {old}, the head scope {scope} had; the "
            "scopes on the branch now follow the new history",
            branch=self._source.branch,
            url=redact_url(self._source.url),
            new=new_revision,
            old=old_revision,
            scope=self._scope_id,
        )
        metrics.increment("opal_server.policy_repo.history_rewritten", tags={"repo": "scope"})

    def _report_missing_branch(self, *, remote_read: bool = True) -> None:
        """Count and log that the remote lacks this scope's branch.

        Count (opal_server.scopes.missing_branches) and log that the remote
        lacks this scope's branch: in a sync pass once per branch, since
        every scope naming it reports the same fetch. The line is an ERROR
        the first time for the clone's branch, then DEBUG until a sync finds
        the branch on the remote again (_report_branch_found), a sync pass
        finds no stored scope on it (sync_pass), or the source goes; for a
        repository readiness waits for (SCOPES_READY_REQUIRED_REPOS), an
        ERROR every time.

        Only once a fetch or clone that asked for the branch read the
        remote: in a pass, one of the clone that succeeded in it (after one
        that failed the pass does not fetch the clone again); outside a pass,
        when ``remote_read`` says that this sync's own fetch, or the one that
        stood in for it, did. Otherwise a branch the clone lacks says nothing
        about the remote: that is logged at DEBUG, and not counted; the
        failure was logged where it happened. A branch that cannot be a ref
        no remote has, and no fetch asks for.
        """
        sync_pass = _running_sync_pass()
        if sync_pass is not None:
            remote_read = self._fetched_after(self._source.branch, sync_pass.started) is True
        if self.branch_can_be_a_ref() and not remote_read:
            logger.debug(
                "scope {scope}: target branch {branch} is not in the clone of "
                "{url}, and no fetch of it {fetched_for} reached the remote",
                scope=self._scope_id,
                branch=self._source.branch,
                url=redact_url(self._source.url),
                fetched_for="for this sync" if sync_pass is None else "in this sync pass",
            )
            return
        if sync_pass is not None:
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
        self.report_missing(self._source.branch)

    def report_missing(self, branch: str) -> None:
        """Count and log that the remote lacks a branch that a scope on this source is on.

        At the levels _report_missing_branch gives.
        """
        metrics.increment("opal_server.scopes.missing_branches")
        logged = GitPolicyFetcher.missing_branches.setdefault(self._source_id, set())
        first = branch not in logged
        logged.add(branch)
        logger.log(
            "ERROR" if first or self._is_required_repo() else "DEBUG",
            "Did not find target branch on remote: {branch} ({url})",
            branch=branch,
            url=redact_url(self._source.url),
        )

    def _report_branch_found(self) -> None:
        """Log at INFO that the remote has this scope's branch again, once it was logged missing.

        Only for a branch _report_missing_branch logged at ERROR for the
        clone; the next time the branch is missing logs an ERROR again.
        """
        logged = GitPolicyFetcher.missing_branches.get(self._source_id)
        if logged is None or self._source.branch not in logged:
            return
        logged.discard(self._source.branch)
        if not logged:
            GitPolicyFetcher.missing_branches.pop(self._source_id, None)
        logger.info(
            "Found target branch on remote again: {branch} ({url})",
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
        problem = _served_clone_problem(self._repo_path)
        if problem is not None:
            # Taken for a clone not made yet: the sync a held bundle request
            # asks for clones it again.
            msg = f"The clone at {self._repo_path} is not served: {problem}"
            raise CloneNotPopulatedError(msg)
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
            except KeyError as err:
                if RepoInterface.has_remote_branch(repo, self._source.branch, self._remote):
                    msg = (
                        f"{self._remote}/{self._source.branch} names a commit "
                        f"{self._repo_path} does not have"
                    )
                    raise BranchHeadObjectMissingError(msg) from None
                # Split the KeyError by DISK STATE, not by the in-flight marker:
                # an empty remote-tracking namespace means the clone has not been
                # populated yet (transient), whereas siblings present but ours
                # missing means the configured branch is wrong (permanent).
                # An earlier release's libgit2 clone wrote its remote-tracking
                # refs one at a time, in place: until it has landed, a missing
                # branch may be one it has not written yet.
                # A clone that records its clone finished has landed, with
                # or without refs (an empty remote has none).
                git_dir = Path(repo.path)
                if not clone_says_it_landed(git_dir) and not self._has_remote_tracking_refs(
                    git_dir
                ):
                    msg = f"No refs/remotes/{self._remote}/* refs yet at {self._repo_path}"
                    raise CloneNotPopulatedError(msg) from err
                if not clone_landed(git_dir):
                    msg = f"The first clone or fetch of {self._repo_path} has not finished"
                    raise CloneNotPopulatedError(msg) from err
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
        if head_commit_hash is None or head_commit_hash == "":
            # DEBUG: every caller reports the exception, and a held bundle
            # request may see this before its branch arrives.
            message = f"Could not find current branch head: {self._remote}/{self._source.branch}"
            logger.debug(message)
            raise BranchHeadNotFoundError(message)
        return head_commit_hash

    def _has_remote_tracking_refs(self, git_dir: Path) -> bool:
        """Return whether the clone has any refs/remotes/<remote>/* ref.

        Whether the clone has any refs/remotes/<remote>/* ref, read from disk
        without listing every ref: a clone of a repository with tens of
        thousands of branches has as many ref files.

        A clone an earlier release made with libgit2 has its refs loose until
        its first repack, so the first loose ref under the remote's ref
        directory answers; a branch directory left empty or a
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
            with (git_dir / "packed-refs").open(encoding="utf-8", errors="replace") as f:
                return any(needle in line for line in f)
        except FileNotFoundError:
            return False

    @property
    def clone_source_id(self) -> str:
        """The source id of this fetcher's source: the clone it reads."""
        return self._source_id

    @property
    def clone_path(self) -> Path:
        """Where the clone of this fetcher's source is, or goes."""
        return self._repo_path

    @property
    def source(self) -> GitPolicyScopeSource:
        """The scope's policy source, with its credentials."""
        return self._source

    @property
    def branch(self) -> str:
        """The branch of the source this scope follows."""
        return self._source.branch

    def branch_can_be_a_ref(self) -> bool:
        """Whether the scope's branch name can name a ref at all.

        One that cannot (``x~1``, say, or one whose remote-tracking ref is
        too long for libgit2) is never brought by a fetch, so a bundle
        request does not wait for it, and PUT /scopes refuses it.
        """
        return _can_be_a_branch(self._source.branch, self._remote)

    def has_branch_ref(self) -> bool:
        """Return whether the clone has the scope's remote-tracking ref.

        Whether the clone has the scope's remote-tracking ref
        (clone_has_branch), which is what a held bundle request polls before
        building a bundle. make_bundle is what tells the reasons apart when it
        does not.
        """
        return clone_has_branch(self._repo_path, self._source.branch, self._remote)

    def branch_behind(self, base_hash: str | None) -> bool:
        """Return whether the clone's head of the scope's branch has not reached ``base_hash``.

        Whether the clone's head of the scope's branch has not reached
        ``base_hash``: the full hash of a commit the clone does not have, or
        of one whose history holds that head.

        A client that sends such a base_hash holds a newer commit than this
        clone, from a server whose clone was fetched later, unless a force
        push has taken it off the branch since or it was never the
        repository's: only a fetch of the branch can tell. False for any
        other base_hash (one make_bundle diffs from, or answers with the
        full bundle at once), and when the clone or the branch's ref cannot
        be read, which make_bundle tells apart.

        A fresh handle, for the reason _get_current_branch_head gives.
        """
        if base_hash is None or not _COMMIT_HASH_RE.match(base_hash):
            return False
        if _served_clone_problem(self._repo_path) is not None:
            return False
        try:
            repo = Repository(str(self._repo_path))
        except pygit2.GitError:
            return False
        try:
            head = remote_branch_commit(repo, self._remote, self._source.branch)
            base = repo.get(base_hash)
            if base is None:
                return True
            return isinstance(base, pygit2.Commit) and repo.descendant_of(base.id, head.id)
        except KeyError, ValueError, pygit2.GitError:
            return False
        finally:
            repo.free()

    def commit_time(self, commit_hash: str) -> int | None:
        """Return when the commit ``commit_hash`` was made, by its committer's clock.

        A fresh handle, for the reason _get_current_branch_head gives.

        Args:
            commit_hash: The full hash of a commit.

        Returns:
            The time in seconds since the epoch. None for anything but the full hash of a commit
            the clone has, and when the clone cannot be read.
        """
        if not _COMMIT_HASH_RE.match(commit_hash):
            return None
        if _served_clone_problem(self._repo_path) is not None:
            return None
        try:
            repo = Repository(str(self._repo_path))
        except pygit2.GitError:
            return None
        try:
            commit = repo.get(commit_hash)
            return commit.commit_time if isinstance(commit, pygit2.Commit) else None
        except ValueError, pygit2.GitError:
            return None
        finally:
            repo.free()

    def bundle_key(self, base_hash: str | None) -> tuple[str, str, str, str | None, str] | None:
        """Return what make_bundle would make the scope's bundle of now.

        What make_bundle would make the scope's bundle of now: the clone, the
        head of the scope's branch in it, the commit the bundle is diffed from
        (``base_hash``, or None for the full bundle, which every base_hash
        that cannot be diffed from gets), and the source's settings but its
        URL and credentials. Calls with equal keys get the same bundle. The
        URL is in the clone's path, and so are the credentials wherever they
        make a clone of their own; they change nothing else in the bundle,
        and the key holds no secret of theirs.

        None when the clone or the head of the branch in it cannot be read,
        which make_bundle tells apart.

        A fresh handle, for the reason _get_current_branch_head gives.
        """
        if _served_clone_problem(self._repo_path) is not None:
            return None
        try:
            repo = Repository(str(self._repo_path))
        except pygit2.GitError:
            return None
        try:
            head = remote_branch_commit(repo, self._remote, self._source.branch).id
            base = _diff_base_hash(repo, base_hash, head)
        except KeyError, ValueError, pygit2.GitError:
            return None
        finally:
            repo.free()
        settings = self._source.model_dump_json(exclude={"url", "auth"})
        return (str(self._repo_path), self._remote, str(head), base, settings)

    @tracer.wrap("git_policy_fetcher.make_bundle")
    def make_bundle(self, base_hash: str | None = None, *, head: str | None = None) -> PolicyBundle:
        """Make the scope's policy bundle from its branch head in the clone.

        Args:
            base_hash: The full hash of a commit the client has; when it is
                in the history of the scope's branch, the bundle is a diff
                from it, else the full bundle.
            head: The head of the scope's branch that bundle_key read: the
                bundle is of that commit even when a fetch has moved the
                branch since. The branch head now when None. The clone and
                the branch are checked either way.

        Returns:
            The policy bundle of ``head``, or of the branch head.

        Raises:
            BranchHeadNotFoundError: The branch cannot be a ref, or the clone
                does not have it.
            BranchHeadObjectMissingError: The clone has the branch's ref but
                not the commit it names.
            CloneNotPopulatedError: The clone is not served yet.
            ValueError: The clone no longer has ``head``'s commit (a force
                push and a repack since bundle_key read it).
        """
        if not self.branch_can_be_a_ref():
            # No fetch brings such a branch (x~1, stored before PUT refused
            # them), whatever the clone holds, or whether it exists at all.
            # The 409 of a missing branch, never a 503 to retry.
            msg = (
                "Could not find current branch head: "
                f"{self._remote}/{self._source.branch} cannot be a ref"
            )
            raise BranchHeadNotFoundError(msg)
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
            branch_head = self._get_current_branch_head()
            current_head_commit = repo.commit(branch_head if head is None else head)
            base_commit = diff_base_commit(repo, base_hash, current_head_commit)
            if base_commit is None:
                return bundle_maker.make_bundle(current_head_commit)
            return bundle_maker.make_diff_bundle(base_commit, current_head_commit)

    @staticmethod
    def repo_hash(url: str) -> str:
        """Return the sha256 of the URL, the part of a source id that names its repository.

        The part of a source id that names its repository for a source
        without credentials (or any source with
        SCOPES_GIT_CLONE_PER_CREDENTIALS off): the sha256 of the URL as the
        scope writes it.

        A source with credentials has its own (source_id).
        """
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    @staticmethod
    def repo_source_ids(url: str) -> list[str]:
        """Return the source ids of the clones of the repository at ``url``.

        The source ids of the clones of the repository at ``url`` that
        sources without credentials use (repo_hash): the one clone each
        repository has.
        """
        return [f"{GitPolicyFetcher.repo_hash(url)}-0"]

    @staticmethod
    def source_id(source: GitPolicyScopeSource) -> str:
        """Return the id of the clone ``source`` is fetched into.

        The id of the clone ``source`` is fetched into: its directory's name
        in git_sources, and the key of its fetch state and backoff.

        Sources on one URL share a clone only when their credentials are
        the same, or when they have none (_credentials_fingerprint), so
        no scope is served or fetches into a clone another scope's
        credentials made. An id of a source without credentials, or of
        any source with SCOPES_GIT_CLONE_PER_CREDENTIALS off, is the
        URL's alone, as in earlier releases. Every branch of a source is
        in its one clone, ``-0`` (an earlier release's libgit2 kept up to
        SCOPES_REPO_CLONES_SHARDS clones, ``-0``, ``-1``, and so on).
        """
        fingerprint = _credentials_fingerprint(source.url, source.auth)
        key = source.url if fingerprint is None else f"{source.url}\n{fingerprint}"
        return f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}-0"

    @staticmethod
    def base_dir(base_dir: Path) -> Path:
        """Return the directory of every scope clone under the scopes' ``base_dir``."""
        return base_dir / "git_sources"

    @staticmethod
    def repo_clone_path(base_dir: Path, source: GitPolicyScopeSource) -> Path:
        """Return the path of ``source``'s clone under the scopes' ``base_dir``."""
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
            except Exception as e:  # noqa: BLE001  # a test double's free(), say: GC releases it
                logger.warning(
                    "pygit2 Repository.free() failed for {}: {!r}; "
                    "relying on GC to release the handles",
                    path,
                    e,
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
        reason. ``fetch_failures`` is kept too: the leader's gauge and its
        recovery line count the preload's failures. ``source_trouble`` is
        not: it says how the last op of this very process went.

        ``failures_logged`` and ``missing_branches`` are cleared. This master
        never syncs again, so every worker forked from it, respawned ones
        too, would keep the preload's record for life: a worker that becomes
        the leader after another leader saw the source work again would log
        the source's next failure at DEBUG, and its outage would have no
        ERROR. The cost: a source the preload saw fail logs its ERROR once
        more, at the leader's first failed attempt.
        """
        for path in list(GitPolicyFetcher.repos):
            source_id = Path(path).name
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
        GitPolicyFetcher.failures_logged.clear()
        GitPolicyFetcher.missing_branches.clear()
        GitPolicyFetcher.history_checked.clear()
        GitPolicyFetcher.told_heads.clear()
        GitPolicyFetcher.compared_heads.clear()
        source_trouble.troubles.clear()


# --- the server user's known_hosts, for the log of a refused host key ----------


_SSH_PORT = 22
# A known_hosts line's fields from its host field on: hosts, key type, key data.
_KNOWN_HOSTS_KEY_FIELDS = 3
# The parts of a hashed known_hosts name, ``|1|salt|hash`` split on ``|``.
_HASHED_NAME_PARTS = 4


def _known_hosts_name(host: str, port: int) -> str:
    """How known_hosts names ``host`` on ``port``."""
    return host if port == _SSH_PORT else f"[{host}]:{port}"


@dataclass(frozen=True)
class _KnownHostsLine:
    """One line of a known_hosts file.

    One line of a known_hosts file: its marker (``@revoked``,
    ``@cert-authority`` or none), its host field and its key (type and
    data).
    """

    marker: str
    hosts: str
    key: str


def _known_hosts_lines(data: bytes) -> list[_KnownHostsLine]:
    """Return the lines of a known_hosts file that hold a key.

    The lines of a known_hosts file, whatever bytes it holds (names and keys
    are ASCII; a comment need not be); comments and lines with no key left
    out.
    """
    lines = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        marker = ""
        if fields[0].startswith("@"):
            marker, fields = fields[0], fields[1:]
        if len(fields) < _KNOWN_HOSTS_KEY_FIELDS:
            continue
        lines.append(_KnownHostsLine(marker, fields[0], f"{fields[1]} {fields[2]}"))
    return lines


def _host_pattern_matches(pattern: str, name: str) -> bool:
    regex = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(regex, name, re.DOTALL) is not None


def _field_names(field: str, name: str) -> bool:
    """Return whether a known_hosts host field names ``name``.

    Whether a known_hosts host field names ``name`` (a known_hosts name, in
    lower case), as ssh reads the field: a hashed name (``|1|salt|hash``), or
    comma-separated patterns in which ``*`` and ``?`` match, and a matching
    ``!pattern`` means no match.
    """
    if field.startswith("|"):
        parts = field.split("|")
        if len(parts) != _HASHED_NAME_PARTS or parts[1] != "1":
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


# --- the SSH host keys an earlier release's libgit2 fetch recorded --------------
#
# Release 0.10.0-rc.7 fetched some scope sources with libgit2, and recorded the SSH
# host keys those ops trusted on first use in one file of the clones' directory,
# for every host (scopes/orphans.py leaves it there).
_LIBGIT2_HOST_KEY_RECORD = (".libgit2-home", ".ssh", "recorded_known_hosts")


def carry_over_libgit2_host_keys(clones_dir: Path, host: str, port: int) -> bool:
    """Copy the host's lines of the libgit2 host key record into its git_cli record.

    Before a git command-line op on ``host`` and ``port`` when the host has no
    record (git_cli.host_key_record): copy the host's lines of the record an
    earlier release's libgit2 fetch kept into it, so that the key trusted then
    is still the only one taken, rather than whatever key the host offers
    first now. Whether lines were copied: none when the host has a record,
    or the libgit2 record names it not.

    Not for a host the server user's known_hosts lists keys for
    (git_cli.trusted_known_hosts): that release gave libgit2 those keys
    alone, and ssh would take a carried-over key beside them. Nor a key that
    file marks @revoked for the host.

    The copy is written whole beside the record and linked into place only
    where there is none: a record the op of another process made first is
    kept. Off the event loop.

    Raises:
        GitCliLocalError: the libgit2 record, the server user's known_hosts
            or the copy could not be read or written. The op does not run:
            trusted on first use, the host's record would take whatever key
            it offers in place of the one trusted then, for good.
    """
    record = host_key_record(clones_dir, host, port)
    if os.path.lexists(record):
        return False
    libgit2_record = Path(clones_dir).joinpath(*_LIBGIT2_HOST_KEY_RECORD)
    try:
        data = libgit2_record.read_bytes()
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as e:
        raise GitCliLocalError(
            128,
            f"fatal: cannot read {libgit2_record}, which holds the SSH host keys "
            f"an earlier release trusted: {e}",
        ) from None
    name = _known_hosts_name(host.lower(), port)
    trusted = _read_trusted_known_hosts()
    revoked: set[str] = set()
    if trusted is not None:
        if trusted.keys(name):
            return False
        revoked = trusted.revoked(name)
    lines = [
        f"{line.hosts} {line.key}\n"
        for line in _known_hosts_lines(data)
        if not line.marker and _field_names(line.hosts, name) and line.key not in revoked
    ]
    if not lines:
        return False
    copy = record.with_name(f"{record.name}.{secrets.token_hex(4)}")
    try:
        fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("".join(lines))
            os.link(copy, record)
        finally:
            copy.unlink(missing_ok=True)
    except FileExistsError:
        return False
    except OSError as e:
        raise GitCliLocalError(
            128,
            f"fatal: cannot write {record}, from the SSH host keys an earlier release trusted: {e}",
        ) from None
    return True


@dataclass(frozen=True)
class _TrustedKnownHosts:
    """The server user's known_hosts (git_cli.trusted_known_hosts) as it is now."""

    path: str
    lines: list[_KnownHostsLine]

    def revoked(self, name: str) -> set[str]:
        """The keys it marks @revoked for ``name`` (a known_hosts name, in lower case)."""
        return {
            line.key
            for line in self.lines
            if line.marker == "@revoked" and _field_names(line.hosts, name)
        }

    def keys(self, name: str) -> list[str]:
        """Return the keys it lists for ``name``, less those it revokes for it.

        The keys it lists for ``name`` (a known_hosts name, in lower case),
        less those it revokes for it; @cert-authority lines are left out.
        """
        revoked = self.revoked(name)
        return [
            line.key
            for line in self.lines
            if not line.marker and _field_names(line.hosts, name) and line.key not in revoked
        ]


def _read_trusted_known_hosts() -> _TrustedKnownHosts | None:
    """Return the server user's known_hosts as it is now, or None.

    The server user's known_hosts as it is now; None when there is none to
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


def _syncs_in_batch(source_id: str) -> int:
    """Return how many syncs wait in the clone's batch.

    How many syncs wait in the clone's batch (pending_branches), for the
    line of the fetch that takes it.
    """
    return sum(GitPolicyFetcher.pending_branches.get(source_id, {}).values())
