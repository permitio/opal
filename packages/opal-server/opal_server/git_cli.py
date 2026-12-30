"""Scope fetches and clones through the git command line.

The scopes fetcher runs ``git fetch`` and ``git clone`` as child processes,
which can be stopped: a call into a library on a thread runs until the remote
answers or the process ends. Each op runs in a process group of its own; at
its timeout the group gets SIGTERM, then SIGKILL, and the op is over only once
the group is gone and what it left in the clone has been cleaned up.

An op's first git gets a share of the timeout (SCOPES_GIT_FIRST_TRY_SHARE).
Past it, git is stopped as at the timeout, and the op, which keeps its clone's
lock, runs git once more, with the whole timeout: a connection that crawls
stays slow until it ends, and a new one is almost always fast.

``git ls-remote`` runs the same way (cli_list_branches), but once and in no clone: its
lock is one of its own, and what it lists goes to a file without a name.

Each op holds an flock on its clone (a lock file beside it), which git and the
git processes it starts inherit: while any of them is alive, in this process
or in one whose worker died, no other op, repack or cleanup touches that
clone. ssh, which an SSH source's git starts, closes the fds it inherits and
so does not hold the lock, but writes nothing in the clone either.
The group also ends itself when the process that started it dies: sh's stdin
is a pipe from this process, and a watchdog in the group kills it when that
pipe closes.

A clone made here has what the scopes fetcher reads with pygit2: the
source's remote and URL, its ``refs/remotes/<remote>/*`` and a FETCH_HEAD,
which only a fetch that succeeded rewrites. A clone an earlier release made
with libgit2 has the same, and git fetches into it as it is.

git reads neither the system's nor the user's git config, which would bring
hooks, credential helpers, headers and proxies to every op, and is given only
their safe.directory. git runs no hooks,
reads no ~/.netrc and speaks only http(s), ssh and git, and file only for a
source that may be local (scopes.source_url); with
SCOPES_GIT_ALLOWED_HOSTS set it follows no HTTP redirect. Credentials
never reach a command line. git hands the URL it fetches from to its remote
helper (git-remote-https) as an argument, so git is given the remote's URL
without the user and password in it, and, for a fetch, the refspecs to fetch
instead of the remote's name. The user and password go in through git's
environment, to a credential helper configured there (GIT_CONFIG_COUNT) that
answers only for the source's own host; an SSH key goes in a file only this
user can read, in a directory of its own, removed when the op ends.
"""

import asyncio
import base64
import dataclasses
import errno
import fcntl
import functools
import hashlib
import io
import ipaddress
import itertools
import json
import math
import os
import pwd
import re
import secrets
import shlex
import shutil
import signal
import ssl
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import (
    Awaitable,
    Callable,
    Container,
    Coroutine,
    Generator,
    Iterable,
    Sequence,
)
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import (
    Any,
    TypeIs,
    cast,
)
from urllib.parse import SplitResult, quote, unquote, urljoin, urlsplit, urlunsplit

import pygit2
from opal_common.confi.confi import FALSE_STRINGS, settings_reader
from opal_common.git_utils.kill_leftovers import (
    file_names,
    killed_by_signal,
    partial_downloads,
    remove_kill_leftovers,
)
from opal_common.git_utils.process_group import (
    EPERM_MEANS_NO_LIVE_MEMBER,
    SH,
    WATCHDOG_SCRIPT,
    live_members,
)
from opal_common.git_utils.ref_clash import REFS_NOT_WRITTEN, branches_to_log, folders_of
from opal_common.git_utils.url_credentials import (
    CREDENTIAL_ENV,
    CREDENTIAL_HELPER,
    stored_remote_url,
)
from opal_common.http_utils import is_sensitive_name, redact_sensitive_text, redact_url
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    SSHAuthData,
    UserPassAuthData,
)
from opal_server.config import opal_server_config
from opal_server.scopes.source_url import (
    HostLookupError,
    ResolvedHosts,
    ScopeSourceRefusedError,
    check_stored_source,
    checks_addresses,
    checks_redirects,
    connect_address,
    follow_no_redirects,
    local_source_allowed,
    pinned_http_addresses,
)
from opal_server.source_trouble import level_of_a_try, level_once_an_hour


class RepackMode(StrEnum):
    """How a repack merges a scope clone's packs: all into one, or the small ones only."""

    full = "full"
    geometric = "geometric"


class GitCliError(RuntimeError):
    """A git fetch or clone failed.

    ``returncode`` is git's exit status (128 for its fatal errors, 128 plus
    the signal for a git killed by one), or -1 when git's status never came
    back (the sh it ran under was killed first) or is not the op's outcome
    (sh could not be waited for: GitCliLocalError). ``stderr_tail`` is the
    end of what git wrote to stderr, credentials redacted.
    """

    def __init__(self, returncode: int, stderr_tail: str) -> None:
        message = f"git exited with status {returncode}"
        super().__init__(f"{message}: {stderr_tail}" if stderr_tail else message)
        self.returncode = returncode
        self.stderr_tail = stderr_tail


class GitCliHostKeyError(GitCliError):
    """Raised when ssh refuses the git host's key.

    The git host's key, refused by ssh: not the one recorded for the clone,
    or, with SCOPES_GIT_SSH_KNOWN_HOSTS set, not in that file.
    """


class GitCliLocalError(GitCliError):
    """Raised when an op fails on this machine, before or around git.

    An op failed on this machine, before or around git, saying nothing
    about the remote: no git on PATH (127), git could not be started (127),
    the sh git ran under could not be waited for (-1: git was killed, or
    had ended, and what it reported is not used), the clone or its remote
    is not there, its directory cannot be set up or put in place,
    SCOPES_GIT_SSH_KNOWN_HOSTS cannot be read, a host name could not be
    looked up (GitCliLookupError), or the URL is one git cannot be given
    safely (128).
    """


class GitCliLookupError(GitCliLocalError):
    """Raised when a host name of the source could not be looked up (HostLookupError).

    The one local failure that the remote can be the reason for: its name
    servers may be down with it.
    """


class GitCliBusyError(GitCliLocalError):
    """Raised when another op holds the clone's lock.

    Another op holds the clone's lock: a git op of another process, or one
    whose process died and whose git has not exited yet.

    Nothing was done; the clone is left to that op.
    """


class GitCliRefusedSourceError(GitCliLocalError):
    """Raised when the source's URL or credentials cannot be given to git safely.

    The source's URL or credentials cannot be given to git without a
    credential on its command line or in what it prints (a URL that does not
    parse, a password in an scp-like URL, a credential in the query string,
    the fragment or the path, a newline or a NUL in a user or password), or
    cannot be used at all (a user and password for a URL that is not
    http(s), an SSH username ssh would read as something else, an SSH URL
    whose host cannot be told). PUT /scopes refuses such a source first
    (source_refusal).

    Nothing ran; only a change of the source makes it work.
    """


class UnusableBranchListError(GitCliError):
    """Raised when a remote answered a request for its branches with no list that can be used.

    The list is over MAX_BRANCH_LIST_BYTES, breaks off in the middle of a line,
    or holds a line that is no branch. It says nothing of any branch.
    """


class _OpHeldError(GitCliError):
    """git ended with the status its op is held at (_Op.held_at): the op is not finished."""


class GitCliTimeoutError(TimeoutError):
    """A git fetch or clone ran past its timeout and was stopped."""


class LowDiskSpaceError(GitCliLocalError):
    """Raised when the scope clones' disk space or total size is past its limit.

    The filesystem of the scope clones has less free space than
    SCOPES_GIT_MIN_FREE_BYTES, or the scope clones take
    SCOPES_GIT_MAX_TOTAL_CLONE_BYTES or more: a clone or fetch was refused
    before it started, or stopped, leaving the clone as it was.
    """

    def __init__(self, problem: str) -> None:
        RuntimeError.__init__(self, problem)
        self.returncode = 128
        self.stderr_tail = problem


class CloneTooLargeError(RuntimeError):
    """Raised when a scope clone is past SCOPES_GIT_MAX_CLONE_BYTES.

    A scope clone is past SCOPES_GIT_MAX_CLONE_BYTES: with what git
    downloaded into it so far, while a clone or fetch ran (the op was stopped,
    leaving the clone as it was, and a new one not at all), or once one ended
    (the fetcher measures the clone then).

    Not a GitCliError: the source is too large, which says nothing of git or
    of this server.
    """


# How long OPAL waits for the group to be reaped after SIGKILL. Only a process
# in uninterruptible I/O outlives it, so an op returns at most the kill grace,
# plus this, plus the removal of what git left in the clone (which waits for a
# thread of the default executor) past its timeout; its on_gone can come
# later, once that process exits.
KILL_WAIT_SECONDS = 10.0
_DEFAULT_KILL_GRACE_SECONDS = 5.0
# How often the free space of the clones' filesystem and the op's objects
# directory are read while git runs (SCOPES_GIT_MIN_FREE_BYTES,
# SCOPES_GIT_MAX_TOTAL_CLONE_BYTES, SCOPES_GIT_MAX_CLONE_BYTES): at 100 MB/s,
# git writes about 50 MB between two reads.
_DISK_POLL_SECONDS = 0.5
# SCOPES_GIT_CLONE_TIMEOUT, when unset, is this many SCOPES_GIT_FETCH_TIMEOUTs.
_CLONE_TIMEOUT_FETCH_TIMEOUTS = 5
# The settings of the libgit2 fetch backend, which nothing reads any more; a
# start warns of a value that once changed something (_warn_removed_settings).
_REMOVED_FETCH_WITH_CLI = "OPAL_SCOPES_GIT_FETCH_WITH_CLI"
_REMOVED_CLONES_SHARDS = "OPAL_SCOPES_REPO_CLONES_SHARDS"
# How often a group whose pipes are closed is checked for members left, and a
# clone's lock for being free.
_GROUP_POLL_SECONDS = 0.05
_LOCK_POLL_SECONDS = 1.0
_STDERR_TAIL_CHARS = 2000
# GIT_CONFIG_GLOBAL needs 2.32.
MIN_GIT_VERSION = (2, 32)
# http.curloptResolve needs 2.37; an older git takes the key and ignores it.
PIN_GIT_VERSION = (2, 37)
# TCP keepalives for git's http(s) connections, as ssh has its own (_SSH_OPTIONS): one that
# the host has forgotten (it restarted, or a firewall between dropped it) ends after about 75
# seconds, with git's own error rather than at the op's timeout. A host that is alive and says
# nothing answers them, so only the timeout ends that. They need 2.50; an older git takes the
# keys and ignores them. The count also needs a git built with libcurl 8.9: without it the
# kernel's own applies (9 on Linux), and the connection ends after about 150 seconds.
_HTTP_KEEPALIVE = (
    ("http.keepAliveIdle", "15"),
    ("http.keepAliveInterval", "15"),
    ("http.keepAliveCount", "4"),
)
# git repack --geometric is older (2.32). This is the last release that fixed
# what a scope clone's repack depends on: 2.37 no longer corrupts a repository
# with a pack size limit, 2.39 no longer deletes a pack marked .keep when an
# operator's repack.packKeptObjects is on, and 2.42 lists the packs the same
# way throughout (one can land meanwhile) and removes an old pack's .idx before
# its .pack, so that a run killed in between leaves no index without its pack.
# Later fixes are for partial clones, alternates and multi-pack indexes, which
# no scope clone has.
GEOMETRIC_GIT_VERSION = (2, 42)
# The lowest SCOPES_GIT_REPACK_PACK_LIMIT for geometric repacks. A geometric
# repack leaves packs that each hold at least twice the objects of the next
# smaller one, so 32 of them would hold over four billion objects: a repack
# always ends below this many packs, and many fetches below the limit. With a
# lower limit it could end at the limit, and run again after every fetch.
GEOMETRIC_MIN_PACK_LIMIT = 32
# The only variables git inherits, as for the repack: OPAL's own secrets have no
# business in git's environment, and an inherited GIT_DIR or GIT_WORK_TREE
# would point git at some other repository. Proxy variables are dropped: a
# scope fetch goes straight to the source's host. HOME is not passed on (see
# _isolated_env). nss_wrapper's variables (LD_PRELOAD, which the server
# process has already loaded, and NSS_WRAPPER_*) are passed on: they give a
# uid with no passwd entry the user that ssh looks up before anything else.
_ENV_ALLOWLIST = ("PATH", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "LD_PRELOAD")
_ENV_ALLOWED_PREFIX = "NSS_WRAPPER_"
# Where OpenSSL looks for CA certificates (the image's trust store), and where
# git's own TLS library is told to.
_CA_ENV = (("SSL_CERT_FILE", "GIT_SSL_CAINFO"), ("SSL_CERT_DIR", "GIT_SSL_CAPATH"))
# The transports a scope source may use: no ext:: and no other git-remote-*
# helper. file (a local path or a file:// URL) only for a source that may be
# local (_allowed_protocols).
_REMOTE_PROTOCOLS = "http:https:ssh:git"
# git runs under sh, which prints git's exit status on its stdout once git is
# done. The status is read from there because waitpid cannot be trusted for it:
# the scope preload runs in the gunicorn master, whose SIGCHLD handler reaps
# every child with waitpid(-1), and subprocess reads 0 for a child that
# handler reaped first (_Reaper).
# git's own stdout goes to /dev/null, or to a file for an op that reads it
# (_list_script), so the status is all that sh's stdout carries, and no status
# at all means sh was killed before git's came back.
_REPORT_STATUS = '; s=$?; kill -KILL "$w" 2>/dev/null; wait "$w" 2>/dev/null; echo "$s"'
_STATUS_SCRIPT = WATCHDOG_SCRIPT + '"$@" >/dev/null' + _REPORT_STATUS
# The most a remote's list of its branches may take, a multiple of 512: about
# 100 bytes a branch.
MAX_BRANCH_LIST_BYTES = 64 * 1024 * 1024
# fetch.unpackLimit=1 keeps every object a fetch brings in a pack, which the
# repack trigger counts (SCOPES_GIT_REPACK_PACK_LIMIT). It holds for the smart
# transports only: over git's dumb HTTP transport a fetch writes each object it
# downloads as a loose object (or a whole pack of the server's), whatever it
# says, and the trigger counts those loose objects by git's own estimate of
# them (git_fetcher's _loose_objects_estimate). The advice would only fill the
# stderr that errors quote. protocol.version=2, git's default, pinned: a
# clone's own config, which git reads, could set another.
_GIT_CONFIG_ARGS = (
    "-c",
    "fetch.unpackLimit=1",
    "-c",
    "advice.fetchShowForcedUpdates=false",
    "-c",
    "protocol.version=2",
)
# --no-write-fetch-head: git empties FETCH_HEAD as it starts, before it has
# even connected, so a fetch that then fails or is stopped would look fresh to
# whatever reads FETCH_HEAD's age. It is rewritten only once git exited 0.
# --no-auto-maintenance: fetch would otherwise start `git
# maintenance run --auto` (a gc that detaches into a session of its own,
# outliving the op, and repacks beside OPAL's own repack).
# --no-show-forced-updates skips a check that only feeds git's progress output
# and costs time on a clone with many refs.
_FETCH_ARGS = (
    "fetch",
    "--quiet",
    "--no-tags",
    "--no-write-fetch-head",
    "--no-recurse-submodules",
    "--no-auto-maintenance",
    "--no-show-forced-updates",
)
# --heads asks for the branches alone, which a remote that speaks protocol v2
# then sends alone; --refs leaves out the names git makes up for what an
# annotated tag points at (<name>^{}).
_LIST_BRANCHES_ARGS = ("ls-remote", "--heads", "--refs")
# A line of what it prints.
_LISTED_BRANCH = re.compile(rb"([0-9a-f]{40}|[0-9a-f]{64})\trefs/heads/(.+)\n")
# git clone writes the remote's refs into packed-refs in one go, where a fetch
# into a new repository writes one file per ref (half a minute for 60,000
# branches). core.logAllRefUpdates=false, kept in the clone's config: no
# reflog for any ref the clone or a later fetch writes. Given to git as well,
# so that the init clone runs, which writes true when the setting is unset,
# leaves it alone: the clone's config holds it once. --template= copies no
# template, and so no hook, into the clone. --no-tags, as for a fetch.
_CLONE_ARGS = (
    "-c",
    "core.logAllRefUpdates=false",
    "clone",
    "--quiet",
    "--no-checkout",
    "--no-tags",
    "--template=",
    "-c",
    "core.logAllRefUpdates=false",
)
# The SSH client options for every op. -F /dev/null: neither the user's nor the
# system's ssh_config is read (no ProxyCommand, ControlMaster or IdentityFile
# from there).
# BatchMode: never prompt. IdentityFile=none, before any -i: no default key of
# ~/.ssh is ever tried, even when the op's own key file cannot be read.
# LogLevel=INFO, ssh's default: ssh says why it gave up (no algorithm in
# common with the server, a server gone silent, a connection closed or reset)
# at INFO, and that goes into the op's error.
# A connect that gets no answer fails after 30 s, and a link
# the server stays silent on (4 keepalives, 15 s apart, unanswered) after
# about a minute, with ssh's own error rather than at the op's timeout.
_SSH_OPTIONS = (
    "-F",
    "/dev/null",
    "-o",
    "BatchMode=yes",
    "-o",
    "IdentitiesOnly=yes",
    "-o",
    "IdentityFile=none",
    "-o",
    "LogLevel=INFO",
    "-o",
    "ConnectTimeout=30",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
)
# Host keys without SCOPES_GIT_SSH_KNOWN_HOSTS: trust on first use. The first
# ssh to a host and port records the host's key in its record (host_key_record,
# the UserKnownHostsFile of every clone of a source there), and a later one
# refuses another key. ssh records
# only the key of the type it negotiated, and adds no other (UpdateHostKeys=no),
# nor the host's address beside its name (CheckHostIP=no). A host the server
# user's known_hosts names (trusted_known_hosts, its GlobalKnownHostsFile,
# which ssh never writes) must have a key it lists, and is not recorded.
_SSH_HOST_KEYS_ON_FIRST_USE = (
    "-o",
    "StrictHostKeyChecking=accept-new",
    "-o",
    "UpdateHostKeys=no",
    "-o",
    "CheckHostIP=no",
)
# What ssh writes when it refuses a host key, whatever the reason.
_HOST_KEY_REFUSED = "Host key verification failed"
# What ssh says, at INFO, of a host key it records: that it added the key to
# the known hosts. It is no part of an error, so it is left out of the op's.
# ssh ends its lines with CRLF.
_SSH_HOST_KEY_ADDED = re.compile(
    r"^Warning: Permanently added .* to the list of known hosts\.\r?\n?",
    re.MULTILINE,
)
_HTTP_SCHEMES = ("http", "https")
_SSH_SCHEMES = ("ssh", "git+ssh", "ssh+git")
_SSH_PORT = 22
# The password of GitHub's https://<token>:x-oauth-basic@... URLs, whose user
# is the token.
_PASSWORD_OF_A_TOKEN_USER = "x-oauth-basic"  # noqa: S105  # GitHub's fixed, public marker, no secret
# What a clone's reflogs dir (logs/) is renamed to, plus a random suffix, by a
# repack that removes it once it has let go of the clone (git_fetcher).
REFLOGS_SET_ASIDE = "logs.removing-"
_REMOTE_NAME_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._-]*\Z")
_GIT_VERSION_RE = re.compile(r"git version ([0-9]+)\.([0-9]+)")
_GIT_FULL_VERSION_RE = re.compile(r"git version ([0-9]+)\.([0-9]+)(?:\.([0-9]+))?")
_CLONE_DIR_MARK = ".clone-"
# A clone's name in git_sources: git_fetcher.SOURCE_ID_RE, which this module
# cannot import (git_fetcher imports it).
_SOURCE_ID_RE = re.compile(r"\A[0-9a-f]{64}-[0-9]+\Z")
_LOCK_SUFFIX = ".lock"
# An op's lock fd is moved to at least this number, out of the way of the fd 3
# the status script uses.
_LOCK_FD_MIN = 10
_KEY_DIR_PREFIX = "opal-git-ssh-"
# An SSH key directory: the prefix, the pid of the process that made it (for
# whoever looks; whether it is still in use is told by its lock), and
# mkdtemp's random part.
_KEY_DIR_RE = re.compile(r"\Aopal-git-ssh-[0-9]+-")
_KEY_FILE = "id"
# How long a key directory that holds no key file yet is left alone by the
# sweep: an op makes its directory, then locks it, then writes the key, all
# within microseconds of each other.
_KEY_DIR_SETUP_SECONDS = 60.0
# Memory, not disk, for SSH key files where there is one to use.
_SHM = "/dev/shm"  # noqa: S108  # only the parent of tempfile.mkdtemp's private key directories

# Tasks that finish stopping an op whose caller is gone, kept referenced so that
# the event loop does not drop them half-way.
_background: set[asyncio.Task[None]] = set()
# Every clone-lock fd this process holds, and its lock file.
_lock_fds: dict[int, Path] = {}
# The processes that logged the removed settings the environment still sets
# (_warn_removed_settings): once each, a worker forked after the preload
# included.
_removed_settings_warned_pids: set[int] = set()
# (pid, line) of each line validate_git_cli_settings logged
# (_first_time_in_process): `opal-server run` with one worker checks the
# settings again in the worker, in the same process; a worker forked after
# the checks logs its own.
_start_lines_logged: set[tuple[int, str]] = set()


def background_ops() -> int:
    """Return how many ops are being stopped or waited for on tasks of their own.

    How many ops are being stopped, or wait for a group to be gone, on tasks
    of their own (see drain_git_ops).
    """
    return len(_background)


async def wait_for_background_ops(
    timeout: float,  # noqa: ASYNC109  # tests and scopes/task.py pass it; False at the deadline
) -> bool:
    """Waits up to `timeout` seconds for background_ops() to reach 0.

    Returns:
        Whether it did.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(timeout, 0.0)
    while _background:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.wait(set(_background), timeout=remaining)
    return True


# SCOPES_GIT_MIN_FREE_BYTES when it is not set: the smaller of this and a
# tenth of the clones' filesystem, so that a small volume of their own is not
# refused clones with most of it free.
_DEFAULT_FLOOR_BYTES = 512 * 2**20


def floor_off() -> bool:
    """Return whether SCOPES_GIT_MIN_FREE_BYTES turns the free-space floor off.

    Whether SCOPES_GIT_MIN_FREE_BYTES turns the floor off: set to 0 or less
    (or to what is no number).
    """
    setting = opal_server_config.SCOPES_GIT_MIN_FREE_BYTES
    if setting is None:
        return False
    try:
        return int(setting) <= 0
    except TypeError, ValueError:
        return True


def min_free_bytes(clones_dir: Path) -> int:
    """Return the free space the filesystem of ``clones_dir`` keeps.

    The free space the filesystem of ``clones_dir`` keeps:
    SCOPES_GIT_MIN_FREE_BYTES when set (0, no floor, when it is 0 or less),
    else the smaller of 512 MiB and a tenth of the filesystem's size (512 MiB
    when that cannot be read).

    Off the event loop: it may read the filesystem.
    """
    if floor_off():
        return 0
    setting = opal_server_config.SCOPES_GIT_MIN_FREE_BYTES
    if setting is not None:
        return int(setting)
    try:
        return min(_DEFAULT_FLOOR_BYTES, filesystem_bytes(clones_dir) // 10)
    except OSError:
        return _DEFAULT_FLOOR_BYTES


def _absolute_path(path: str | os.PathLike[str]) -> str:
    """Return ``path`` made absolute and normalised, as ``os.path.abspath`` does.

    Relative to the working directory, with ``..`` collapsed, and without
    resolving symlinks (which ``Path.resolve`` would).
    """
    return os.path.normpath(Path(path).absolute())


def _existing(path: Path) -> Path:
    """``path``, or its nearest ancestor that exists."""
    path = Path(_absolute_path(path))
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def filesystem_bytes(path: Path) -> int:
    """The size of the filesystem of ``path``, or of its nearest ancestor that exists.

    Raises:
        OSError: the filesystem cannot be read.
    """
    usage = os.statvfs(_existing(path))
    return usage.f_blocks * usage.f_frsize


def free_bytes(path: Path) -> int:
    """Return the bytes an unprivileged process may still write on ``path``'s filesystem.

    The bytes an unprivileged process may still write on the filesystem of
    ``path``, or of its nearest ancestor that exists.

    Raises:
        OSError: the filesystem cannot be read.
    """
    usage = os.statvfs(_existing(path))
    return usage.f_bavail * usage.f_frsize


def low_disk_problem(clones_dir: Path, adding: int = 0) -> str | None:
    """Return why no clone or fetch may run into ``clones_dir`` for want of free space.

    Why no clone or fetch may run into ``clones_dir`` now: its filesystem,
    with ``adding`` more bytes on it, has less free space than
    SCOPES_GIT_MIN_FREE_BYTES; None when it has enough, the floor is off, or
    the free space cannot be read.
    """
    floor = min_free_bytes(clones_dir)
    if not floor:
        return None
    try:
        free = free_bytes(clones_dir)
    except OSError as e:
        logger.warning("Could not read the free space of {path}: {err!r}", path=clones_dir, err=e)
        return None
    if free - adding >= floor:
        return None
    left = f" ({free - adding} with {adding:+} in use)" if adding else ""
    return (
        f"the filesystem of {clones_dir} has {free} bytes free{left}, below "
        f"SCOPES_GIT_MIN_FREE_BYTES ({floor} bytes); free some space or lower "
        "OPAL_SCOPES_GIT_MIN_FREE_BYTES"
    )


def max_total_clone_bytes() -> int:
    """SCOPES_GIT_MAX_TOTAL_CLONE_BYTES when it is a positive number; 0 (no limit) otherwise."""
    try:
        limit = int(opal_server_config.SCOPES_GIT_MAX_TOTAL_CLONE_BYTES)
    except TypeError, ValueError:
        return 0
    return max(limit, 0)


def max_clone_bytes() -> int:
    """SCOPES_GIT_MAX_CLONE_BYTES when it is a positive number; 0 (no limit) otherwise."""
    try:
        limit = int(opal_server_config.SCOPES_GIT_MAX_CLONE_BYTES)
    except TypeError, ValueError:
        return 0
    return max(limit, 0)


@dataclass
class _ClonesSize:
    """Sizes on disk of the entries of one clones directory.

    What the entries of one clones directory take on disk (a clone, its lock
    file, a clone being made), by name, as last read, and when the whole
    directory was (time.monotonic()).
    """

    sizes: dict[str, int]
    read_at: float


# Per clones directory, for SCOPES_GIT_MAX_TOTAL_CLONE_BYTES: read whole on the
# first check of an op there, each clone again after an op on it, and whole
# again, at most every _RESCAN_SECONDS, before an op is refused or stopped
# (clones removed meanwhile, and other processes' ops). Per process.
_clone_sizes: dict[str, _ClonesSize] = {}
# What a clone's git directory (its absolute path) took on disk apart from its
# objects, when it was last read whole (measure_clone). With what its objects
# take, which is cheap to read, it is what the clone takes as its next op
# starts (_read_disk_watch): a clone of many refs takes long to walk, and is
# walked once for each op, after it. Per process.
_apart_from_objects: dict[str, int] = {}
# Guards both.
_clone_sizes_lock = threading.Lock()
# (pid, path) of each size that could not be read and was warned of
# (_warn_size_unread).
_unread_sizes_warned: set[tuple[int, str]] = set()
_RESCAN_SECONDS = 60.0


def _reinit_clone_sizes_lock() -> None:
    # A thread of the parent's may have held it at fork.
    reinit = getattr(_clone_sizes_lock, "_at_fork_reinit", None)
    if callable(reinit):
        reinit()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reinit_clone_sizes_lock)


def _disk_bytes(path: Path) -> int:
    """Return what ``path`` takes on disk.

    What ``path`` takes on disk (its blocks, as du counts them), all it
    holds included; 0 for one that is gone or cannot be read.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    total = info.st_blocks * 512
    if stat.S_ISDIR(info.st_mode):
        try:
            with os.scandir(path) as entries:
                names = [entry.name for entry in entries]
        except OSError:
            return total
        for name in names:
            total += _disk_bytes(Path(path) / name)
    return total


def _warn_size_unread(path: Path, err: OSError) -> None:
    """Warn once per path and process that ``path``'s size on disk could not be read.

    A WARNING, once per path and process, that what ``path`` takes on disk
    could not be read: the size limits, which fail open, count it as 0.
    """
    key = (os.getpid(), os.fspath(path))
    if key in _unread_sizes_warned:
        return
    _unread_sizes_warned.add(key)
    logger.warning(
        "Could not read what {path} takes on disk; the scope clone size limits "
        "count it as 0 bytes: {err!r}",
        path=path,
        err=err,
    )


def git_dir_bytes(git_dir: Path) -> int:
    """Return what a clone's git directory takes on disk.

    What a clone's git directory holds takes on disk (its entries' blocks,
    the directory's own left out), as SCOPES_GIT_MAX_CLONE_BYTES counts it; 0
    for one that is gone or cannot be read (_warn_size_unread).

    Not the reflogs a repack set aside for removal (REFLOGS_SET_ASIDE): OPAL's
    own leftovers, on their way out, and a file per ref, which every fetch
    would walk twice (250,000 of them added 3 s to a preload's fetch) and
    which could put a clone past the limit.

    Off the event loop: it walks the clone.
    """
    try:
        with os.scandir(git_dir) as entries:
            names = [entry.name for entry in entries]
    except FileNotFoundError:
        return 0
    except OSError as e:
        _warn_size_unread(git_dir, e)
        return 0
    return sum(
        _disk_bytes(Path(git_dir) / name)
        for name in names
        if not name.startswith(REFLOGS_SET_ASIDE)
    )


def _read_clones(clones_dir: Path) -> _ClonesSize:
    try:
        with os.scandir(clones_dir) as entries:
            names = [entry.name for entry in entries]
    except FileNotFoundError:
        names = []
    except OSError as e:
        _warn_size_unread(clones_dir, e)
        names = []
    sizes = {name: _disk_bytes(clones_dir / name) for name in names}
    return _ClonesSize(sizes, time.monotonic())


def clones_total(clones_dir: Path, *, again: bool = False) -> int:
    """Return what the clones in ``clones_dir`` take on disk together.

    What the clones in ``clones_dir`` take on disk together: read whole the
    first time (and with ``again``), else as each op left it (measure_clone).

    Off the event loop the first time: it walks every clone.
    """
    key = _absolute_path(clones_dir)
    with _clone_sizes_lock:
        known = _clone_sizes.get(key)
    if known is None or again:
        known = _read_clones(Path(key))
        with _clone_sizes_lock:
            _clone_sizes[key] = known
    with _clone_sizes_lock:
        return sum(known.sizes.values())


def measure_clone(repo_path: Path) -> int:
    """Read what the clone at ``repo_path`` takes on disk after an op on it, and note it.

    The one whole read of the clone that an op on it needs, for both size
    limits: the size it returns is held to SCOPES_GIT_MAX_CLONE_BYTES, and
    noted for where the clone's next op starts from (_read_disk_watch) and,
    once the clones were read, for clones_total.

    Args:
        repo_path: The clone.

    Returns:
        The size as git_dir_bytes counts it: 0 for a clone that is gone, and,
        with nothing read, when neither SCOPES_GIT_MAX_CLONE_BYTES nor
        SCOPES_GIT_MAX_TOTAL_CLONE_BYTES is set.

    Off the event loop: it walks the clone.
    """
    total_limit = max_total_clone_bytes()
    if not total_limit and not max_clone_bytes():
        return 0
    repo_path = Path(repo_path)
    git_dir = repo_path / ".git"
    size = git_dir_bytes(git_dir)
    apart = max(size - _objects_bytes(git_dir / "objects"), 0)
    with _clone_sizes_lock:
        if size:
            _apart_from_objects[_absolute_path(git_dir)] = apart
        else:
            _apart_from_objects.pop(_absolute_path(git_dir), None)
    if total_limit:
        _note_in_total(repo_path, size + _own_bytes(repo_path) + _own_bytes(git_dir))
    return size


def _own_bytes(directory: Path) -> int:
    """What ``directory`` itself takes on disk, without what it holds; 0 when it is gone."""
    try:
        return os.lstat(directory).st_blocks * 512
    except OSError:
        return 0


def _note_in_total(repo_path: Path, size: int) -> None:
    """Note the clone's ``size`` for clones_total; nothing before the clones were read once."""
    with _clone_sizes_lock:
        known = _clone_sizes.get(_absolute_path(repo_path.parent))
        if known is None:
            return
        if size:
            known.sizes[repo_path.name] = size
        else:
            known.sizes.pop(repo_path.name, None)


def forget_clone_size(repo_path: Path) -> None:
    """Forget what measure_clone noted of a clone that was removed.

    For the next op on it, and for clones_total once nothing of it is left: a clone made again
    at once has the room of the one it follows.

    Args:
        repo_path: The clone.
    """
    with _clone_sizes_lock:
        _apart_from_objects.pop(_absolute_path(Path(repo_path) / ".git"), None)
    if not os.path.lexists(repo_path):
        _note_in_total(Path(repo_path), 0)


def total_problem(clones_dir: Path, adding: int = 0) -> str | None:
    """Return why no clone or fetch may run into ``clones_dir`` for its total size.

    Why no clone or fetch may run, or go on, into ``clones_dir``: the clones
    there, with ``adding`` more bytes, take SCOPES_GIT_MAX_TOTAL_CLONE_BYTES or
    more (read whole again first when the last reading is older than
    _RESCAN_SECONDS); None when they take less, or there is no limit.

    Off the event loop.
    """
    limit = max_total_clone_bytes()
    if not limit:
        return None
    total = clones_total(clones_dir) + adding
    if total < limit:
        return None
    key = _absolute_path(clones_dir)
    with _clone_sizes_lock:
        known = _clone_sizes.get(key)
        stale = known is None or time.monotonic() - known.read_at >= _RESCAN_SECONDS
    if stale:
        total = clones_total(clones_dir, again=True) + adding
        if total < limit:
            return None
    return (
        f"the scope clones in {clones_dir} take {total} bytes, at or over "
        f"SCOPES_GIT_MAX_TOTAL_CLONE_BYTES ({limit} bytes); remove clones or raise "
        "OPAL_SCOPES_GIT_MAX_TOTAL_CLONE_BYTES"
    )


def no_room_beside(repo_path: Path) -> str | None:
    """Return why a second clone of the size of the one at ``repo_path`` has no room beside it.

    A limit that two of them would pass (SCOPES_GIT_MIN_FREE_BYTES,
    SCOPES_GIT_MAX_TOTAL_CLONE_BYTES); None when they pass neither. A damaged clone can be smaller
    than a new one of its source: what git downloads is held to the limits all the same
    (_DiskWatch).

    Off the event loop: it walks the clone.
    """
    return _limit_passed_with(repo_path, 1)


def no_room_without(repo_path: Path) -> str | None:
    """Return why no clone may run even with the one at ``repo_path`` gone; None when one may.

    Off the event loop: it walks the clone.
    """
    return _limit_passed_with(repo_path, -1)


def _limit_passed_with(repo_path: Path, more: int) -> str | None:
    """The limit on the clones' disk that is passed with ``more`` clones like this one, or None."""
    if floor_off() and not max_total_clone_bytes():
        return None
    clones_dir = Path(repo_path).parent
    adding = more * git_dir_bytes(Path(repo_path) / ".git")
    return low_disk_problem(clones_dir, adding) or total_problem(clones_dir, adding)


def _files_bytes(directory: str) -> int:
    """What the files directly in ``directory`` take on disk; 0 when it cannot be listed.

    A file renamed or removed while it is read (a download git moves into place) is left out.
    """
    total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_blocks * 512
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _objects_bytes(objects_dir: Path | None) -> int:
    """Return what a download has put in ``objects_dir`` takes on disk.

    What a download has put in ``objects_dir`` (a git directory's objects)
    takes on disk: the files directly in it and in its directories (objects/
    pack, where a smart fetch's pack goes, and the loose objects' 00 to ff,
    where git's dumb HTTP transport writes every object); 0 for none, or for
    one that cannot be read (_warn_size_unread).

    A clone fetched over git's smart transport keeps no loose object
    (fetch.unpackLimit=1), so this reads a few directories; one fetched over
    the dumb HTTP transport keeps every object it downloaded loose, and this
    then reads each of them.
    """
    if objects_dir is None:
        return 0
    directories = []
    total = 0
    try:
        with os.scandir(objects_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_blocks * 512
                except OSError:
                    continue
    except FileNotFoundError:
        return 0
    except OSError as e:
        _warn_size_unread(objects_dir, e)
        return 0
    return total + sum(_files_bytes(directory) for directory in directories)


def refuse_low_disk(clones_dir: Path) -> None:
    """Raise LowDiskSpaceError when low_disk_problem or total_problem says so.

    Off the event loop: it reads the filesystem.
    """
    problem = low_disk_problem(clones_dir) or total_problem(clones_dir)
    if problem is not None:
        raise LowDiskSpaceError(problem)


def kill_grace_seconds() -> float:
    """Return SCOPES_GIT_CLI_KILL_GRACE as a finite number >= 0, else 5.

    SCOPES_GIT_CLI_KILL_GRACE as a finite number >= 0, else 5 (which
    validate_git_cli_settings refuses at startup).
    """
    try:
        grace = float(opal_server_config.SCOPES_GIT_CLI_KILL_GRACE)
    except TypeError, ValueError:
        return _DEFAULT_KILL_GRACE_SECONDS
    if not math.isfinite(grace) or grace < 0:
        return _DEFAULT_KILL_GRACE_SECONDS
    return grace


def known_hosts_file() -> str | None:
    """Return SCOPES_GIT_SSH_KNOWN_HOSTS as an absolute path, or None.

    SCOPES_GIT_SSH_KNOWN_HOSTS as an absolute path (a relative one is the
    server's working directory's), or None when it is unset or empty: host keys
    are then trusted on first use.
    """
    path = opal_server_config.SCOPES_GIT_SSH_KNOWN_HOSTS
    if path is None or path == "":
        return None
    return _absolute_path(path)


def known_hosts_problem() -> str | None:
    """Why SCOPES_GIT_SSH_KNOWN_HOSTS cannot be used now, or None (it can, or it is unset)."""
    path = known_hosts_file()
    return None if path is None else _known_hosts_problem(path)


def host_key_record(clones_dir: Path, host: str, port: int) -> Path:
    """Return the file of SSH host keys recorded for ``host`` on ``port``.

    The SSH host keys the git command line recorded for ``host`` on ``port``
    (trust on first use): one file per host and port in the clones' directory,
    for every clone of a source there. A new clone of a source, such as the one
    a rotated key or token makes, keeps the host's record.

    Named by a hash of the host's known_hosts name, in lower case as ssh
    compares it: no host name can make it a path ssh would misread.
    Absolute, as ssh reads it from git's working directory, which for a
    fetch is the clone.
    """
    name = (host if port == _SSH_PORT else f"[{host}]:{port}").lower()
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
    return Path(_absolute_path(clones_dir)) / f".host-{digest}.known_hosts"


def ssh_host_port(url: str) -> tuple[str, int] | None:
    """Return the host and port an SSH source's URL names.

    The host, as the URL writes it (ssh looks it up that way), and the
    port an SSH source's URL names (ssh://, git+ssh://, ssh+git:// or git's
    scp-like ``[user@]host:path``); None for another URL, or one with no
    host.
    """
    scheme, sep, _ = url.partition("://")
    if sep:
        return _ssh_url_host_port(url, scheme)
    return _scp_like_host_port(url)


def _ssh_url_host_port(url: str, scheme: str) -> tuple[str, int] | None:
    """ssh_host_port for a URL with a scheme (``scheme``): None unless an SSH one."""
    if scheme.lower() not in _SSH_SCHEMES:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port or _SSH_PORT
    except ValueError:
        return None
    written = parts.netloc.rpartition("@")[2]
    host = written[1 : written.find("]")] if written.startswith("[") else written.split(":", 1)[0]
    return (host, port) if host else None


def _scp_like_host_port(url: str) -> tuple[str, int] | None:
    """ssh_host_port for a URL with no scheme: git's scp-like ``[user@]host:path``."""
    colon, slash, bracket = url.find(":"), url.find("/"), url.find("[")
    if bracket != -1 and bracket < colon:
        # [user@][IPv6 address]:path
        end = url.find("]", bracket)
        if end == -1 or url[end + 1 : end + 2] != ":":
            return None
        return (url[bracket + 1 : end], _SSH_PORT)
    if colon <= 0 or (slash != -1 and slash < colon):
        return None
    host = url[:colon].rpartition("@")[2]
    return (host, _SSH_PORT) if host else None


def _user_known_hosts_path() -> str:
    # Path.expanduser raises RuntimeError where no home can be found (a uid
    # with no entry in the user database, and no HOME); this returns the path
    # as it is, which trusted_known_hosts refuses as not absolute.
    return os.path.expanduser("~/.ssh/known_hosts")  # noqa: PTH111  # Path's raises with no home


def trusted_known_hosts() -> str | None:
    """Return the server user's ~/.ssh/known_hosts when ssh can read it as one file.

    The server user's ~/.ssh/known_hosts, when it is a readable file whose
    path ssh reads as one file: with host keys trusted on first use, a host it
    names must have a key it lists (the server's image lists GitHub's there),
    and is not recorded; other hosts are trusted on first use. Never written.
    None otherwise, and with SCOPES_GIT_SSH_KNOWN_HOSTS set.
    """
    if known_hosts_file() is not None:
        return None
    path = _user_known_hosts_path()
    if not Path(path).is_absolute() or _ssh_path_problem(path) is not None:
        return None
    if not Path(path).is_file() or not os.access(path, os.R_OK):
        return None
    return path


def scope_clones_dir() -> str:
    """Return the directory of the scope clones, as an absolute path.

    Where GitPolicyFetcher.base_dir puts the scope clones and their recorded
    host keys: BASE_DIR's git_sources, as an absolute path.
    """
    return str(Path(_absolute_path(opal_server_config.BASE_DIR)) / "git_sources")


def clone_timeout() -> float:
    """Return the timeout of a git command-line clone.

    The timeout of a git command-line clone: SCOPES_GIT_CLONE_TIMEOUT, or,
    when it is unset, 5 times SCOPES_GIT_FETCH_TIMEOUT.

    Read as SCOPES_GIT_FETCH_TIMEOUT is: 0 or less, or not finite, means
    no limit; a fetch timeout that is no limit is the clone's as it is.
    """
    timeout = opal_server_config.SCOPES_GIT_CLONE_TIMEOUT
    if timeout is None:
        fetch_timeout = float(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
        if _timeout_or_none(fetch_timeout) is None:
            return fetch_timeout
        return _CLONE_TIMEOUT_FETCH_TIMEOUTS * fetch_timeout
    return float(timeout)


def first_try_seconds(timeout: float) -> float | None:
    """Return how long the first git of an op with ``timeout`` gets before a second one runs.

    SCOPES_GIT_FIRST_TRY_SHARE of ``timeout``. None when the op runs git once: the share is
    0, or ``timeout`` is no limit (0 or less, or not finite).
    """
    limit = _timeout_or_none(timeout)
    share = opal_server_config.SCOPES_GIT_FIRST_TRY_SHARE
    if limit is None or not 0 < share < 1:
        return None
    return limit * share


def validate_git_cli_settings() -> None:
    """Check, at startup, the settings of the scope clones and what the scope git ops need.

    Without SCOPES it checks nothing: a server without scopes runs no scope
    git op, and needs no git. A uid with no entry in the user database,
    which ssh refuses to run under, is logged as an ERROR: only SSH sources
    fail. SCOPES_GIT_CLONE_PER_CREDENTIALS off, SCOPES_GIT_FETCH_TIMEOUT not
    positive, a SCOPES_GIT_REPACK_MODE this server cannot follow
    (_check_repack_mode) and a setting of the libgit2 backend the environment
    still sets (_warn_removed_settings) are logged at WARNING. Each line is logged once
    per process; every refusal is raised on every call.

    Raises:
        ValueError: in scopes mode: there is no git on PATH, or one older
            than 2.32, or no executable /bin/sh;
            SCOPES_GIT_SSH_KNOWN_HOSTS names no readable file, or its path
            holds whitespace (which ssh would read as a list of files), % or
            $, a quote or a backslash; SCOPES_GIT_CLI_KILL_GRACE is not a
            finite number >= 0; SCOPES_GIT_FIRST_TRY_SHARE is not a number
            >= 0 and below 1; SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES is
            negative; SCOPES_GIT_CLONE_TIMEOUT is below
            SCOPES_GIT_FETCH_TIMEOUT, no limit counting as the highest (a
            clone timeout while fetches have none is refused too); BASE_DIR's
            git_sources path, where a
            clone's recorded host keys are, holds what the known_hosts path
            may not; or the directory SSH key files go to has % or $ in its
            path (ssh expands both, in a known_hosts path and in a key's).
    """
    if not opal_server_config.SCOPES:
        return
    _warn_removed_settings()
    per_credentials = opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS
    if not per_credentials and _first_time_in_process("clone per credentials off"):
        logger.warning(
            "SCOPES_GIT_CLONE_PER_CREDENTIALS is off: scopes whose sources have "
            "the same URL share one clone whatever their credentials, so a scope "
            "stored with another scope's URL is served the clone that scope's "
            "credentials fetched. Turn it on unless something reads the clone "
            "directories by the hash of their URL alone"
        )
    _check_kill_grace()
    _check_first_try_share()
    narrow_max = opal_server_config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES
    if narrow_max < 0:
        msg = (
            f"SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES={narrow_max}: must be 0 "
            "(every fetch fetches every branch) or more"
        )
        raise ValueError(msg)
    _check_git_version()
    _check_git_pins()
    _check_repack_mode()
    if not os.access(SH, os.X_OK):
        msg = f"{SH} is not executable: git runs under it, and scope sources are fetched with git"
        raise ValueError(msg)
    fetch_limit = _timeout_or_none(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
    if fetch_limit is None and _first_time_in_process("no fetch timeout"):
        logger.warning(
            "SCOPES_GIT_FETCH_TIMEOUT is not positive: scope git ops have no "
            "time limit, and a hung one is never stopped"
        )
    _check_clone_timeout(fetch_limit, _timeout_or_none(clone_timeout()))
    _check_ssh_paths()
    _check_user_entry()


def _check_first_try_share() -> None:
    """Refuse a SCOPES_GIT_FIRST_TRY_SHARE that is not a number, 0 or more and below 1.

    Raises:
        ValueError: it is not.
    """
    share = opal_server_config.SCOPES_GIT_FIRST_TRY_SHARE
    try:
        valid = 0 <= float(share) < 1
    except TypeError, ValueError:
        valid = False
    if not valid:
        msg = f"SCOPES_GIT_FIRST_TRY_SHARE={share!r}: must be a number from 0 up to, not with, 1"
        raise ValueError(msg)


def _check_kill_grace() -> None:
    """Refuse a SCOPES_GIT_CLI_KILL_GRACE that is not a finite number of seconds, 0 or more.

    Raises:
        ValueError: it is not.
    """
    grace = opal_server_config.SCOPES_GIT_CLI_KILL_GRACE
    try:
        valid_grace = math.isfinite(float(grace)) and float(grace) >= 0
    except TypeError, ValueError:
        valid_grace = False
    if not valid_grace:
        msg = f"SCOPES_GIT_CLI_KILL_GRACE={grace!r}: must be a finite number of seconds, 0 or more"
        raise ValueError(msg)


def _check_ssh_paths() -> None:
    """Refuse the paths ssh is given when it would not read them as they are.

    Raises:
        ValueError: SCOPES_GIT_SSH_KNOWN_HOSTS cannot be used
            (known_hosts_problem); without it, the path of the recorded host
            keys holds what a known_hosts path may not; or the directory SSH
            key files go to holds % or $.
    """
    problem = known_hosts_problem()
    if problem is not None:
        raise ValueError(problem)
    if known_hosts_file() is None:
        clones_dir = scope_clones_dir()
        record = host_key_record(Path(clones_dir), "host.example", _SSH_PORT)
        problem = _ssh_path_problem(str(record))
        if problem is not None:
            msg = (
                f"BASE_DIR={opal_server_config.BASE_DIR!r}: git records SSH host "
                f"keys in {clones_dir!r}, whose path {problem}; use another "
                "BASE_DIR, or set SCOPES_GIT_SSH_KNOWN_HOSTS"
            )
            raise ValueError(msg)
    key_dir_parent = _key_dir_parent()
    if _ssh_expands(key_dir_parent):
        msg = (
            f"SSH key files go to {key_dir_parent!r}, whose path holds % or $, "
            f"which ssh would expand; point TMPDIR elsewhere, or make {_SHM} "
            "writable"
        )
        raise ValueError(msg)


def _check_clone_timeout(fetch_limit: float | None, clone_limit: float | None) -> None:
    """Refuse a clone timeout below the fetch timeout, no limit counting as the highest.

    Raises:
        ValueError: ``clone_limit`` is below ``fetch_limit``, or sets a limit
            where ``fetch_limit`` sets none.
    """
    if clone_limit is None:
        return
    clone_setting = opal_server_config.SCOPES_GIT_CLONE_TIMEOUT
    fetch_setting = opal_server_config.SCOPES_GIT_FETCH_TIMEOUT
    if fetch_limit is None:
        msg = (
            f"SCOPES_GIT_CLONE_TIMEOUT={clone_setting!r} sets a limit, but "
            f"SCOPES_GIT_FETCH_TIMEOUT={fetch_setting!r} sets none: a clone gets "
            "at least a fetch's time; set SCOPES_GIT_CLONE_TIMEOUT to 0 or unset "
            "it, or give fetches a timeout"
        )
        raise ValueError(msg)
    if clone_limit < fetch_limit:
        msg = (
            f"SCOPES_GIT_CLONE_TIMEOUT={clone_setting!r} is below "
            f"SCOPES_GIT_FETCH_TIMEOUT={fetch_setting!r}: a clone downloads the "
            "whole repository, so it gets at least a fetch's time; raise it, or "
            "unset it for 5 times the fetch timeout"
        )
        raise ValueError(msg)


def _warn_removed_settings() -> None:
    """Warn once per process about removed libgit2 backend settings still set.

    A WARNING, once per process, naming the settings of the libgit2 fetch
    backend that the environment (or the settings file) still sets to a value
    that once changed something: OPAL_SCOPES_GIT_FETCH_WITH_CLI to a false
    value, and OPAL_SCOPES_REPO_CLONES_SHARDS above 1. Nothing reads either
    any more: scope sources are fetched with git, one clone per
    repository.
    """
    if os.getpid() in _removed_settings_warned_pids:
        return
    named = []
    fetch_with_cli = settings_reader()(_REMOVED_FETCH_WITH_CLI, default=None)
    if isinstance(fetch_with_cli, str) and fetch_with_cli.strip().lower() in FALSE_STRINGS:
        named.append(f"{_REMOVED_FETCH_WITH_CLI}={fetch_with_cli.strip()}")
    shards = settings_reader()(_REMOVED_CLONES_SHARDS, default=None)
    try:
        shard_count = int(shards) if isinstance(shards, str) else 0
    except ValueError:
        shard_count = 0
    if shard_count > 1:
        named.append(f"{_REMOVED_CLONES_SHARDS}={shard_count}")
    if not named:
        return
    _removed_settings_warned_pids.add(os.getpid())
    several = len(named) > 1
    logger.warning(
        "{settings} {verb} no longer read: scope sources are fetched with git, "
        "with one clone per repository. Remove {them}",
        settings=" and ".join(named),
        verb="are" if several else "is",
        them="them" if several else "it",
    )


def _first_time_in_process(line: str) -> bool:
    """Return whether this process has not logged ``line`` yet, and mark it logged.

    Whether this process has not logged ``line`` of
    validate_git_cli_settings yet; from now on it has.
    """
    key = (os.getpid(), line)
    if key in _start_lines_logged:
        return False
    _start_lines_logged.add(key)
    return True


def _check_user_entry() -> None:
    """Log an ERROR, once per process, when this process's uid has no entry in the user database.

    ssh looks its own user up before anything else and exits without
    one.
    """
    try:
        pwd.getpwuid(os.getuid())
    except KeyError:
        if not _first_time_in_process("no user entry"):
            return
        logger.exception(
            "uid {uid} has no entry in the user database (/etc/passwd): ssh, "
            "which scope sources over SSH are fetched with, does not run without "
            "one, so every "
            "scope source fetched over SSH fails (HTTP sources are not "
            "affected). Add an entry for the uid, or use nss_wrapper "
            "(LD_PRELOAD, NSS_WRAPPER_PASSWD, NSS_WRAPPER_GROUP), whose "
            "variables git and ssh are given",
            uid=os.getuid(),
        )


def _check_git_version() -> None:
    problem = _git_problem()
    if problem is not None:
        msg = f"Scope sources are fetched with git, but {problem}"
        raise ValueError(msg)


def _check_git_pins() -> None:
    """Warn when the git on PATH is older than PIN_GIT_VERSION.

    In scopes mode, while the addresses of scope sources are checked
    (checks_addresses): log a WARNING (once, see _git_pins) when the git on
    PATH is older than PIN_GIT_VERSION.
    """
    if opal_server_config.SCOPES and checks_addresses():
        _git_pins()


_pin_warned = False


def _git_pins() -> bool:
    """Return whether the git on PATH connects to the addresses it is given.

    Whether the git on PATH connects to the addresses it is given in
    http.curloptResolve: git PIN_GIT_VERSION or later.

    The first time it does not, a WARNING says so. False with no git on
    PATH (its ops fail).
    """
    global _pin_warned  # noqa: PLW0603  # module state the tests set by name
    git = shutil.which("git")
    if git is None:
        return False
    version = _git_version(git)
    if version is not None and version >= PIN_GIT_VERSION:
        return True
    if not _pin_warned:
        _pin_warned = True
        logger.warning(
            "{git} is git {version}, which ignores http.curloptResolve (git "
            "{needed} or later takes it): scope sources over http(s) fetched "
            "with git are fetched from the addresses their names resolve to "
            "when git connects, not from the ones checked against "
            "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES and "
            "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES. Use git {needed} or later",
            git=git,
            version=(
                ".".join(map(str, version))
                if version is not None and version != ()
                else "of an unknown version"
            ),
            needed=".".join(map(str, PIN_GIT_VERSION)),
        )
    return False


def repack_mode() -> RepackMode:
    """SCOPES_GIT_REPACK_MODE, which the settings load reads as one of the modes."""
    return RepackMode(opal_server_config.SCOPES_GIT_REPACK_MODE)


def geometric_repack_problem() -> str | None:
    """Return why this server cannot repack geometrically, None when it can.

    SCOPES_GIT_REPACK_PACK_LIMIT is below GEOMETRIC_MIN_PACK_LIMIT, or the git on
    PATH is older than GEOMETRIC_GIT_VERSION or does not say its version.

    Blocking: the first call for a git runs ``git --version``.
    """
    limit = opal_server_config.SCOPES_GIT_REPACK_PACK_LIMIT
    if limit < GEOMETRIC_MIN_PACK_LIMIT:
        return (
            f"it needs SCOPES_GIT_REPACK_PACK_LIMIT at {GEOMETRIC_MIN_PACK_LIMIT} or more, "
            f"and it is {limit}"
        )
    git = shutil.which("git")
    if git is None:
        return "there is no git on PATH"
    version = _git_version(git)
    if version is None or version < GEOMETRIC_GIT_VERSION:
        found = ".".join(map(str, version)) if version is not None else "of an unknown version"
        needed = ".".join(map(str, GEOMETRIC_GIT_VERSION))
        return f"it needs git {needed} or later, and {git} is git {found}"
    return None


def _check_repack_mode() -> None:
    """Warn, once per process, when geometric repacks are asked for and cannot run.

    Not with SCOPES_GIT_REPACK_PACK_LIMIT at 0 or less: nothing is repacked then.
    """
    if repack_mode() is not RepackMode.geometric or (
        opal_server_config.SCOPES_GIT_REPACK_PACK_LIMIT <= 0
    ):
        return
    problem = geometric_repack_problem()
    if problem is not None and _first_time_in_process("no geometric repacks"):
        logger.warning(
            "SCOPES_GIT_REPACK_MODE=geometric has no effect: {problem}. Every repack of a "
            "scope clone is a full one",
            problem=problem,
        )


@functools.lru_cache(maxsize=8)
def _git_version(git: str) -> tuple[int, ...] | None:
    """Return the version of the git at ``git``.

    The version ``git --version`` gives for the git at ``git``, as (major,
    minor, patch); None when it does not run or does not say.
    """
    try:
        out = subprocess.run(  # noqa: S603  # the git on PATH, fixed arguments, no shell
            [git, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_isolated_env(),
            check=False,
        ).stdout
    except OSError, subprocess.SubprocessError:
        return None
    match = _GIT_FULL_VERSION_RE.search(out)
    if match is None:
        return None
    return tuple(int(n) for n in match.groups() if n is not None)


def _git_problem() -> str | None:
    """Return why the git on PATH cannot run the scope git ops.

    Why the git on PATH cannot run the scope git ops: "there is no git on
    PATH", or it is older than MIN_GIT_VERSION or does not say its version;
    None when it can.
    """
    git = shutil.which("git")
    if git is None:
        return "there is no git on PATH"
    try:
        out = subprocess.run(  # noqa: S603  # the git on PATH, fixed arguments, no shell
            [git, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_isolated_env(),
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return f"{git} --version failed: {e}"
    match = _GIT_VERSION_RE.search(out)
    found = tuple(int(n) for n in match.groups()) if match else None
    if found is None or found < MIN_GIT_VERSION:
        needed = ".".join(map(str, MIN_GIT_VERSION))
        return f"{git} is {out.strip() or 'of an unknown version'}; it needs git {needed} or later"
    return None


def _ssh_path_problem(path: str) -> str | None:
    """Return what keeps ssh from reading ``path`` as one known_hosts file.

    What keeps ssh from reading ``path`` as one known_hosts file, given as
    UserKnownHostsFile: "holds ...", or None.
    """
    if any(c.isspace() for c in path):
        return "holds whitespace, which ssh would read as more than one file"
    if _ssh_expands(path):
        return "holds % or $, which ssh would expand (%h to the host, ${VAR} to a variable)"
    if any(c in path for c in "'\"\\"):
        return (
            "holds a quote or a backslash, which ssh would read as quoting (another file, or none)"
        )
    return None


def _known_hosts_problem(path: str) -> str | None:
    problem = _ssh_path_problem(path)
    if problem is not None:
        return f"SCOPES_GIT_SSH_KNOWN_HOSTS={path!r}: the path {problem}"
    if not Path(path).is_file() or not os.access(path, os.R_OK):
        return f"SCOPES_GIT_SSH_KNOWN_HOSTS={path!r}: no readable file there"
    return None


def _ssh_expands(path: str) -> bool:
    """Return whether ssh would read ``path`` as another path.

    Whether ssh would read ``path``, given as UserKnownHostsFile or -i,
    as another path: it expands % tokens and ${VAR} in both.
    """
    return "%" in path or "$" in path


def _timeout_or_none(timeout: float) -> float | None:
    """Return ``timeout`` for asyncio.wait: None unless positive and finite.

    ``timeout`` for asyncio.wait: None (no limit) unless positive and
    finite, as run_in_git_executor reads it.
    """
    try:
        timeout = float(timeout)
    except TypeError, ValueError:
        return None
    return timeout if math.isfinite(timeout) and timeout > 0 else None


# --- the clone lock -----------------------------------------------------------


def clone_lock_path(repo_path: Path) -> Path:
    """Return the lock file of a clone.

    The lock file of a clone: beside it, named so that nothing listing the
    clones' directory for source ids takes it for one.
    """
    repo_path = Path(repo_path)
    return repo_path.parent / f".{repo_path.name}{_LOCK_SUFFIX}"


def take_clone_lock(repo_path: Path) -> int | None:
    """Take the clone's lock: an fd holding it, or None while another fd holds it.

    An fd holding the clone's lock (an flock on its lock file), or None
    while another fd holds it, in this process or any other (git of an op whose
    process died included).

    Never blocks. The fd is close-on-exec; hand it to a child with
    pass_fds to have the child hold the lock as well. Raises OSError when
    the lock file cannot be opened.

    No at-fork handler closes it in a child forked without exec: a
    process start that forks and runs the at-fork handlers (uvloop's, any
    os.fork) would close it before pass_fds hands it on. The one process
    that forks without exec, the gunicorn master, closes any left once its
    preload is over (close_leftover_lock_fds).

    The pre-fork sweep and the orphan sweep remove the lock file of a clone
    that is gone, and the orphan sweep and a scope's delete that of a clone
    they remove, each while it holds the lock. An op that opened the file
    before that gets the flock once that holder lets go, on a file no path
    names any more: the file is opened once more then, and a second such
    miss is the busy answer.
    """
    path = clone_lock_path(repo_path)
    for _ in range(2):
        raw = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fd = fcntl.fcntl(raw, fcntl.F_DUPFD_CLOEXEC, _LOCK_FD_MIN)
        finally:
            os.close(raw)
        _lock_fds[fd] = path
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if _locks_the_file_at(fd, path):
                return fd
        except BlockingIOError:
            drop_clone_lock(fd)
            return None
        except BaseException:
            drop_clone_lock(fd)
            raise
        drop_clone_lock(fd)
    return None


def _locks_the_file_at(fd: int, path: Path) -> bool:
    """Return whether ``fd`` is open on the file at ``path``.

    Whether ``fd`` is open on the file at ``path``, not on one removed from
    there since it was opened.
    """
    held = os.fstat(fd)
    try:
        named = path.stat()
    except FileNotFoundError:
        return False
    return (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)


def drop_clone_lock(fd: int) -> None:
    """Close this process's fd on a clone lock; never raises.

    Closed, not unlocked: a child that inherited the fd keeps the lock
    until it exits.
    """
    _lock_fds.pop(fd, None)
    try:
        os.close(fd)
    except OSError as e:
        logger.warning("Could not close clone lock fd {fd}: {err!r}", fd=fd, err=e)


def close_leftover_lock_fds() -> int:
    """Close every clone-lock fd this process still holds and return how many.

    Close every clone-lock fd this process still holds, each logged as an
    ERROR; how many there were.

    For the gunicorn master once its preload is over, before it forks the
    workers: an fd left open there would hold a clone's lock in every
    worker for as long as it lives.
    """
    left = list(_lock_fds.items())
    for fd, path in left:
        logger.error(
            "A git op's lock on {path} was still open in the preload's process "
            "(fd {fd}); closing it before the workers are forked",
            path=path,
            fd=fd,
        )
        drop_clone_lock(fd)
    return len(left)


# The pid of an op (a git command-line op here, or a scope clone's repack) is
# written into its clone's lock file while the op runs, and removed when it is
# over. A lock file with content, found by whoever takes the lock next, is an op
# whose process died first: what its git left in the clone is removed before
# anything else runs there.


def mark_op_started(fd: int) -> bool:
    """Record this op in the lock file; whether the one before it never finished.

    Written over the record there, then cut to its length: a write that
    fails (a full disk) does not leave the file empty, so the op before
    stays recorded.
    """
    unfinished = os.fstat(fd).st_size > 0
    record = f"{os.getpid()}\n".encode()
    os.pwrite(fd, record, 0)
    os.ftruncate(fd, len(record))
    return unfinished


def mark_op_finished(fd: int) -> None:
    """Clear the op's record from the lock file ``fd`` holds; a failure is logged, not raised."""
    try:
        os.ftruncate(fd, 0)
    except OSError as e:
        logger.warning(
            "Could not clear a finished git op from its clone's lock file: {err!r}",
            err=e,
        )


def _take_and_record(repo_path: Path) -> tuple[int | None, bool]:
    """Take the clone's lock and record the op in the lock file.

    take_clone_lock, then the op recorded in the lock file: the fd (None
    while another holds the lock) and whether the op before never finished.
    Blocking; for an executor thread.

    Raises:
        GitCliLocalError: the lock file cannot be opened or written.
    """
    try:
        fd = take_clone_lock(repo_path)
    except OSError as e:
        raise GitCliLocalError(128, f"fatal: cannot lock {repo_path}: {e}") from None
    if fd is None:
        return None, False
    try:
        return fd, mark_op_started(fd)
    except OSError as e:
        drop_clone_lock(fd)
        raise GitCliLocalError(
            128, f"fatal: cannot record the op in its clone's lock: {e}"
        ) from None


def _unrecord_and_drop(fd: int) -> None:
    mark_op_finished(fd)
    drop_clone_lock(fd)


def sweep_clone_leftovers(clones_dir: Path) -> None:
    """Remove what git ops whose process died left behind in ``clones_dir``.

    Remove what git ops whose process died left behind, for every clone in
    ``clones_dir`` (git_sources), and the SSH key directories of dead processes
    of this user.

    For the pre-fork preload, before its sync: locks, partial packs and
    fetch ``.keep`` files of every clone, and every directory a clone was being made in, each under
    the clone's lock (a clone whose lock is held is left alone). A dead
    op's record stays in the clone's lock file until all of that is gone.
    The lock file of a clone that is gone, with nothing of it left (a
    delete of a scope never cloned takes the lock too), is removed under
    its lock: nothing else runs then, and nothing else removes one whose
    clone never existed. A clone is a real directory named by its source
    id: a symlink named like one is logged and left, and any other name is
    not swept. A clone that cannot be read, or a lock that cannot be taken
    (flock failing), is logged and left; never raises.
    """
    remove_dead_key_dirs()
    try:
        with os.scandir(clones_dir) as entries:
            names = [e.name for e in entries]
    except FileNotFoundError:
        return  # no clones (a new pod)
    except OSError as e:
        logger.warning("Not sweeping {path}: {err!r}", path=clones_dir, err=e)
        return
    # A clone is named by its source id; a directory a clone was being made in
    # is ".<source id>.clone-<random>", and a clone's lock file
    # ".<source id>.lock". Any other name (lost+found, a stray ".lock", a
    # repository someone put there) names no clone.
    candidates = set(names)
    candidates |= {
        n[1:].split(_CLONE_DIR_MARK, 1)[0]
        for n in names
        if n.startswith(".") and _CLONE_DIR_MARK in n
    }
    candidates |= {
        n[1 : -len(_LOCK_SUFFIX)] for n in names if n.startswith(".") and n.endswith(_LOCK_SUFFIX)
    }
    targets = {n for n in candidates if _SOURCE_ID_RE.match(n)}
    removed_locks = 0
    for name in sorted(targets):
        repo_path = Path(clones_dir) / name
        try:
            removed_locks += _sweep_clone(repo_path)
        except OSError as e:
            logger.warning("Not sweeping {path}: {err!r}", path=repo_path, err=e)
    if removed_locks:
        logger.info(
            "Removed {count} lock files of clones no longer in {path}",
            count=removed_locks,
            path=clones_dir,
        )


def _sweep_clone(repo_path: Path) -> bool:
    """Sweep one clone and return whether its lock file was removed.

    Sweep one clone (see sweep_clone_leftovers); whether its lock file was
    removed, the clone being gone.
    """
    fd = take_clone_lock(repo_path)
    if fd is None:
        logger.warning(
            "Not sweeping {path}: a git op of another process holds it",
            path=repo_path,
        )
        return False
    try:
        if _is_not_a_directory(repo_path):
            # A symlink would lead the removals out of the clones directory.
            logger.warning("Not sweeping {path}: it is not a directory", path=repo_path)
            return False
        # A record of a dead op stays until what it left is all gone.
        if not remove_dead_op_leftovers(repo_path):
            return False
        mark_op_finished(fd)
        if os.path.lexists(repo_path):
            return False
        return _remove_held_lock_file(repo_path)
    finally:
        drop_clone_lock(fd)


def _is_not_a_directory(path: Path) -> bool:
    """Whether ``path`` is there as something other than a directory, a symlink to one included."""
    try:
        return not stat.S_ISDIR(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _remove_held_lock_file(repo_path: Path) -> bool:
    """Remove the lock file of a clone that is gone, its lock held by the caller; whether it went.

    An op that opened the file meanwhile finds, once it has the flock,
    that no path names its file any more (take_clone_lock).
    """
    lock = clone_lock_path(repo_path)
    try:
        lock.unlink()
    except OSError as e:
        logger.warning(
            "Could not remove the lock file {path} of a clone that is gone: {err!r}",
            path=lock,
            err=e,
        )
        return False
    return True


def remove_dead_op_leftovers(repo_path: Path) -> bool:
    """Remove what any git op of ``repo_path`` whose process died can have left.

    Remove what any git op of ``repo_path`` whose process died can have
    left: what a killed fetch leaves in the clone (remove_kill_leftovers)
    and the directories its clones were being made in (_remove_clone_dirs);
    whether all of it is gone. For the holder of the clone's lock.

    A git dir that cannot be looked at (EACCES, EIO) counts as not all
    gone, so that the dead op stays recorded: os.path.isdir() and
    Path.is_dir() say there is none then.
    """
    git_dir = repo_path / ".git"
    complete = True
    try:
        has_git_dir = stat.S_ISDIR(git_dir.stat().st_mode)
    except FileNotFoundError, NotADirectoryError:
        has_git_dir = False
    except OSError as e:
        logger.warning("Could not look at {path}: {err!r}", path=git_dir, err=e)
        has_git_dir = complete = False
    if has_git_dir:
        complete = remove_kill_leftovers(repo_path)
    return _remove_clone_dirs(repo_path) and complete


def clone_under_way(repo_path: Path) -> bool:
    """Return whether a directory a clone of ``repo_path`` is being made in sits beside it.

    Whether a directory a clone of ``repo_path`` is being made in sits
    beside it: a git command-line clone, renamed to ``repo_path`` once
    complete, or what one whose process died left (until the next op on the
    clone, or the preload, removes it).

    Read from disk, so that every worker gives the same answer; False when
    the directory cannot be listed.
    """
    prefix = f".{repo_path.name}{_CLONE_DIR_MARK}"
    try:
        with os.scandir(repo_path.parent) as entries:
            return any(
                e.name.startswith(prefix) and e.is_dir(follow_symlinks=False) for e in entries
            )
    except OSError:
        return False


def _remove_clone_dirs(repo_path: Path) -> bool:
    """Remove every directory a clone of ``repo_path`` was being made in.

    Remove every directory a clone of ``repo_path`` was being made in; for a
    holder of the clone's lock, under which no clone of it is under way.

    Whether all of them are gone.
    """
    prefix = f".{repo_path.name}{_CLONE_DIR_MARK}"
    try:
        with os.scandir(repo_path.parent) as entries:
            names = [e.name for e in entries if e.name.startswith(prefix)]
    except FileNotFoundError:
        return True
    except OSError as e:
        logger.warning("Could not list {path}: {err!r}", path=repo_path.parent, err=e)
        return False
    complete = True
    for name in names:
        path = repo_path.parent / name
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                continue
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning("Could not look at {path}: {err!r}", path=path, err=e)
            complete = False
            continue
        logger.info("Removing {path}, left by a clone that never finished", path=path)
        complete = remove_tree(path) and complete
    return complete


# --- the ops ------------------------------------------------------------------


# How an op ended, as its on_gone is told: True, it succeeded; False, it failed
# or was stopped, its process group is gone and what it left in the clone has
# been removed (when some of it could not be, the op stays recorded in the
# clone's lock file, for the next op to try again); None, the event loop ended
# while it was being stopped: its group got SIGKILL there and then, and what it
# left is for the next op on the clone to remove (the op stays recorded in the
# clone's lock file).
OnGone = Callable[[bool | None], None]


def _direct_refs(repo_path: Path) -> dict[str, str]:
    """Return what each ref of the clone names, by its name, without the symbolic ones (HEAD)."""
    repo = pygit2.Repository(os.fspath(repo_path))
    try:
        return {
            ref.name: str(ref.target)
            for ref in repo.references.iterator()
            if ref.type == pygit2.enums.ReferenceType.DIRECT
        }
    finally:
        repo.free()


def _folder_refspecs(asked: Sequence[str], refs: Container[str]) -> list[str]:
    """Return the refspecs of the refs in ``refs`` that are a folder of one ``asked`` writes.

    Where ``refs/heads/release/1.0*`` is asked for and the clone holds the
    branch ``release``, the pattern ``refs/heads/release*``. Not one that is
    in ``asked`` already.
    """
    found = []
    for refspec in asked:
        source, _, destination = refspec.removeprefix("+").partition(":")
        sources, destinations = folders_of(source), folders_of(destination)
        for above, folder in zip(sources, destinations, strict=False):
            wider = f"+{above}*:{folder}*"
            if folder in refs and wider not in asked and wider not in found:
                found.append(wider)
    return found


@dataclass
class _RefClash:
    """The refs of a clone that keep a fetch from writing its own, and the fetch past them.

    git cannot hold a ref ``release`` beside a ref ``release/1.0``. Once the
    remote has deleted one and made the other, every fetch that brings the new
    one into a clone that holds the old one ends with REFS_NOT_WRITTEN. Only
    the remote knows which branches it deleted, so a second fetch removes their
    refs, with git's own --prune: before it writes the new refs, and never a
    ref whose branch the remote still has.

    --prune removes the ref of every deleted branch that the fetch's patterns
    match, though, and without SCOPES_GIT_FETCH_PRUNE a scope is served such a
    branch's last head: ``settle`` puts back those that no new ref took the
    place of.
    """

    repo_path: Path
    remote: str
    # The remote's URL as a log line gives it.
    url: str
    # SCOPES_GIT_FETCH_PRUNE: the first fetch pruned too, and what the second
    # one prunes stays away.
    prune: bool
    # What the second fetch can prune, as it was before it.
    before: dict[str, str] = field(default_factory=dict)

    def second_refspecs(self, asked: Sequence[str]) -> list[str]:
        """Return what to fetch, pruned, after a fetch of ``asked`` did not write every ref.

        ``asked``, and the patterns of the clone's refs that are a folder of
        one it asks for, which its own patterns do not match. Empty when the
        clone holds no ref that could be in the way, or the first fetch has
        pruned every one that could.
        """
        try:
            refs = _direct_refs(self.repo_path)
        except (OSError, pygit2.GitError) as e:
            logger.warning("Could not read the refs of {path}: {err!r}", path=self.repo_path, err=e)
            return []
        folders = _folder_refspecs(asked, refs)
        if self.prune and not folders:
            return []
        refspecs = [*asked, *folders]
        destinations = (refspec.partition(":")[2] for refspec in refspecs)
        stems = tuple(name.removesuffix("*") for name in destinations if name)
        self.before = {name: target for name, target in refs.items() if name.startswith(stems)}
        return refspecs if self.before else []

    def settle(self) -> None:
        """Put back what the second fetch pruned without need; log and count what was in the way.

        For the holder of the clone's lock, once that fetch is over, however
        it ended: one that failed before it wrote the new refs leaves the
        clone's as they were. Nothing to do when there was none. Never raises.
        """
        before, self.before = self.before, {}
        if not before:
            return
        try:
            repo = pygit2.Repository(os.fspath(self.repo_path))
            try:
                replaced = self._put_back_unreplaced(repo, before)
            finally:
                repo.free()
        except (OSError, pygit2.GitError) as e:
            logger.warning(
                "Could not read the refs of {path} after a pruned fetch: {err!r}",
                path=self.repo_path,
                err=e,
            )
            return
        if not replaced:
            return
        metrics.increment("opal_server.scopes.git_ref_clashes_healed")
        prefix = f"refs/remotes/{self.remote}/"
        logger.warning(
            "Healed the scope clone {path} of {url}, whose fetch failed: removed the "
            "branches its remote deleted and whose names clash with a branch it has now "
            "(git cannot hold release beside release/1.0): {branches}. A scope that still "
            "names one of them finds its branch missing",
            path=self.repo_path,
            url=self.url,
            branches=branches_to_log([name.removeprefix(prefix) for name in replaced]),
        )

    def _put_back_unreplaced(self, repo: pygit2.Repository, before: dict[str, str]) -> list[str]:
        """Return the refs of ``before`` that a new ref took the place of; put back the others."""
        now = set(repo.listall_references())
        folders = {folder for name in now for folder in folders_of(name)}
        replaced = []
        for name in sorted(before.keys() - now):
            if name in folders or not now.isdisjoint(folders_of(name)):
                replaced.append(name)
                continue
            if self.prune:
                continue
            try:
                repo.references.create(name, before[name])
            except (OSError, ValueError, pygit2.GitError) as e:
                logger.warning(
                    "Could not put back {ref} of {path}, pruned while the clone was "
                    "healed: {err!r}",
                    ref=name,
                    path=self.repo_path,
                    err=e,
                )
        return replaced


async def _fetch_past_a_clash(
    op: _Op,
    clash: _RefClash,
    fetch: Callable[..., Awaitable[None]],
    *,
    asked: Sequence[str],
    tips: Sequence[str],
    timeout: float,  # noqa: ASYNC109  # for both fetches; handed on to what stops git at it
    on_started: Callable[[], None] | None,
) -> None:
    """Fetch the refspecs ``asked``, and once more when refs of the clone can be in the way.

    ``fetch`` runs git for ``op``: it takes the refspecs, the negotiation
    tips, whether to prune, its timeout and what to call as git starts. The
    second fetch gets what the first left of ``timeout``, counted from its
    git's start.

    Returns once git exited 0, with the op still to finish; any other end
    finishes it, and raises as _run_op does.
    """
    started = 0.0

    def _git_starts() -> None:
        nonlocal started
        started = asyncio.get_running_loop().time()
        if on_started is not None:
            on_started()

    op.held_at = REFS_NOT_WRITTEN
    try:
        await fetch(asked, tips, prune=clash.prune, timeout=timeout, on_started=_git_starts)
    except _OpHeldError as e:
        failed = e
    else:
        return
    op.held_at = None
    try:
        refspecs = await _off_loop(clash.second_refspecs, asked)
        left = _time_left(timeout, started, f"git {op.what}") if refspecs else 0.0
    except BaseException:
        await op.finish(succeeded=False, status=failed.returncode)
        raise
    if not refspecs:
        await op.finish(succeeded=False, status=failed.returncode)
        raise GitCliError(failed.returncode, failed.stderr_tail)
    logger.info(
        "git could not write every ref a fetch brought to {path}, so it fetches once more "
        "and removes the refs whose branches the remote deleted: {err}",
        path=op.repo_path,
        err=failed.stderr_tail,
    )
    # What the first git left goes even when the second never starts.
    op.on_unstarted = functools.partial(op.clean_up, failed.returncode)
    # This fetch is the op's last, within what is left of its timeout.
    op.clean_to_start_over = None
    # A tip must name a ref the clone has, and a first fetch that pruned can
    # have removed one.
    tips = [tip for tip in tips if tip in clash.before]
    await fetch(refspecs, tips, prune=True, timeout=left)


def _empty_fetch_head(repo_path: Path) -> None:
    fetch_head = repo_path / ".git" / "FETCH_HEAD"
    try:
        fetch_head.write_bytes(b"")
    except OSError as e:
        # git fetched; only the mark of when it did is missing. What
        # reads FETCH_HEAD's age (a liveness probe) notices a disk that
        # stays full.
        logger.error(  # noqa: TRY400  # repeats at each fetch while the disk is full: one line
            "Could not rewrite {path} after a fetch that succeeded: {err!r}",
            path=fetch_head,
            err=e,
        )


async def cli_fetch(
    repo_path: Path,
    remote: str,
    source: GitPolicyScopeSource,
    *,
    prune: bool,
    timeout: float,  # noqa: ASYNC109  # git is stopped at it (SIGTERM, then SIGKILL)
    on_gone: OnGone | None = None,
    resolved: ResolvedHosts | None = None,
    check_hop: CheckHop | None = None,
    refspecs: Sequence[str] | None = None,
    negotiation_tips: Sequence[str] = (),
    on_started: Callable[[], None] | None = None,
) -> None:
    """Fetch ``remote`` into the clone at ``repo_path`` with ``git fetch``.

    The remote's URL is read from the clone's config, and so are the
    refspecs unless ``refspecs`` is given. Tags are
    not fetched. FETCH_HEAD is rewritten
    (empty) only once git exited 0; a fetch that fails or is
    stopped leaves it as it was. A FETCH_HEAD that cannot be written then (a
    full disk) is logged at ERROR, and the fetch still counts as one that
    succeeded. A fetch that git ends with an error of its own (a full disk,
    a cut connection) leaves none of the temp files it made of what it was
    downloading, the dumb HTTP transport's included, nor a .keep without its
    pack.

    A fetch that could not write every ref, because a branch became a folder
    of branches (``release``, then ``release/1.0``) or the other way round, is
    made once more, as the same op and within the same ``timeout``, and
    removes the refs in the way whatever ``prune`` says (_RefClash). How the
    second one ends is how the op ends.

    Args:
        repo_path: The clone (non-bare; its git dir is ``repo_path/.git``).
        remote: The remote's name in the clone's config.
        source: The scope source the clone belongs to, for its credentials.
        prune: Remove the refs the refspecs map to whose branch is gone on
            the remote (--prune).
        timeout: Seconds before git is stopped, counted from git's start
            (what the op does before git starts, the read of the clone's
            size included, is not counted; following the source's redirects
            is, see _run_op), a second fetch past a clash included; 0 or
            less, or not finite, means no limit. A git not done within its
            first try (first_try_seconds) is stopped and started once more,
            and ``timeout`` counts from there again.
        on_gone: Called exactly once, however the op ends (see OnGone),
            once nothing of the op is left: its process group gone, what it
            left in the clone removed and the clone's lock released. That
            can be after this returns or raises (a stop under way, a
            process that outlived SIGKILL).
        resolved: What the check before the op resolved the source's host
            names to (check_stored_source), for git to connect to; without
            it, the name is resolved again here.
        check_hop: How a redirect's URL is checked before it is followed
            (checks_redirects): as a stored source's, POLICY_REPO_URL
            included, for the time left; without it, check_stored_source off
            the event loop.
        refspecs: The refspecs to fetch instead of the configured ones.
        negotiation_tips: Refs of the clone whose commits alone git tells
            the remote it has (``--negotiation-tip``); none: every ref. Each
            must name a ref the clone has: git 2.39 fails the fetch on one
            that does not, where later versions ignore it.
        on_started: Called on the event loop as git starts, which ``timeout``
            counts from, and again as it starts over after its first try;
            never for an op that ends before git starts (a busy clone, a
            refused source, a cancel). What runs the op counts its own view
            of ``timeout`` from the last call.

    Raises:
        GitCliTimeoutError: git ran past ``timeout`` and was stopped (SIGTERM
            to its process group, SIGKILL SCOPES_GIT_CLI_KILL_GRACE seconds
            later). A TimeoutError.
        GitCliBusyError: another op holds the clone's lock.
        GitCliLocalError: the op failed locally (see that class).
        CloneTooLargeError: the clone, with what git downloaded into it so
            far, passed SCOPES_GIT_MAX_CLONE_BYTES, and git was stopped; the
            clone is as it was.
        GitCliError: git exited non-zero.
        ValueError: ``remote`` cannot be given to git, or ``refspecs`` is
            empty (git would fetch no ref).
    """
    if refspecs is not None and not refspecs:
        msg = f"no refspec to fetch into {repo_path}"
        raise ValueError(msg)
    repo_path = Path(repo_path)
    # The objects' leftovers as the op starts, under its lock: none of them is
    # this op's to remove.
    pack_leftovers_before: frozenset[Path] = frozenset()
    clash = _RefClash(repo_path, remote, redact_url(source.url), prune)

    def _clean_up(status: int | None) -> bool:
        if killed_by_signal(status):
            complete = remove_kill_leftovers(
                repo_path, level=level_of_a_try(repo_path.name, "INFO")
            )
        else:
            # git's own error exit (a full disk, a cut connection) rolls back
            # its locks, not the temp files of what it was downloading, which
            # would keep the disk full; the dumb HTTP transport keeps them on
            # purpose, to resume them, which a server that ignores ranges
            # turns into a corrupt download.
            complete = _remove_new_pack_leftovers(repo_path, pack_leftovers_before)
        # Last: a ref whose lock a killed git left cannot be put back.
        clash.settle()
        return complete

    op = _Op(
        f"fetch of {repo_path}",
        repo_path,
        on_gone,
        clean_up=_clean_up,
        objects_dir=repo_path / ".git" / "objects",
        clean_to_start_over=functools.partial(_clean_up, None),
    )
    try:
        _check_remote(remote)
        url, configured = await _run_local(_remote_config, repo_path, remote)
        if url == stored_remote_url(source.url):
            # The clone keeps no credential; the source has them.
            url = source.url
        remote_for_git = _remote_for_git(url, source)
        await op.start()
        pack_leftovers_before = await _run_local(_pack_leftovers, repo_path)
    except BaseException:
        await op.not_started()
        raise

    async def _fetch(
        refspecs: Sequence[str],
        tips: Sequence[str],
        *,
        prune: bool,
        timeout: float,  # noqa: ASYNC109  # handed to _run_op, which stops git at it
        on_started: Callable[[], None] | None = None,
    ) -> None:
        args = [
            "-C",
            os.fspath(repo_path),
            *_GIT_CONFIG_ARGS,
            *_FETCH_ARGS,
            "--prune" if prune else "--no-prune",
            *(f"--negotiation-tip={tip}" for tip in tips),
            # Ends git's options: neither the URL nor a refspec can be taken for one.
            "--",
            remote_for_git.url,
            *refspecs,
        ]
        await _run_op(
            op,
            args,
            source,
            remote_for_git,
            timeout,
            resolved=resolved,
            check_hop=check_hop,
            on_started=on_started,
        )

    await _fetch_past_a_clash(
        op,
        clash,
        _fetch,
        asked=configured if refspecs is None else refspecs,
        tips=negotiation_tips,
        timeout=timeout,
        on_started=on_started,
    )

    def _succeeded() -> None:
        clash.settle()
        _empty_fetch_head(repo_path)

    await op.finish(succeeded=True, then=_succeeded)


async def cli_clone(
    url: str,
    repo_path: Path,
    source: GitPolicyScopeSource,
    *,
    remote: str,
    timeout: float,  # noqa: ASYNC109  # git is stopped at it (SIGTERM, then SIGKILL)
    on_gone: OnGone | None = None,
    resolved: ResolvedHosts | None = None,
    check_hop: CheckHop | None = None,
    on_started: Callable[[], None] | None = None,
    replace: bool = False,
) -> None:
    """Clone ``url`` to ``repo_path`` with ``git clone``.

    Clone ``url`` to ``repo_path`` with ``git clone``, into a directory
    beside ``repo_path`` that is renamed to it once complete.

    git is given ``url`` without its user and password; the clone's remote
    then gets ``url`` itself (the fetcher checks it against the source's
    URL). The clone has no checkout, which the scopes fetcher does not
    read, and an empty FETCH_HEAD. Directories left beside ``repo_path`` by clones whose
    process died are removed first, and the new one is removed whatever
    keeps the clone from being put in place.

    Args:
        url: The remote's URL.
        repo_path: Where the clone goes. It must not exist, or be empty, without ``replace``.
        source: The scope source, for its credentials.
        remote: The remote's name in the clone.
        timeout: As for cli_fetch.
        on_gone: As for cli_fetch.
        resolved: As for cli_fetch.
        check_hop: As for cli_fetch.
        on_started: As for cli_fetch.
        replace: Whether there is a clone at ``repo_path``. It stays as it is until the new one
            is complete, then makes room for it and is removed; a clone that fails leaves it.

    Raises:
        GitCliTimeoutError: git ran past ``timeout`` and was stopped; the
            new directory is removed once git's process group is gone. A
            TimeoutError.
        GitCliBusyError: another op holds the clone's lock.
        GitCliLocalError: the op failed locally, ``repo_path`` exists and
            is not empty included, without ``replace``.
        CloneTooLargeError: what git downloaded passed
            SCOPES_GIT_MAX_CLONE_BYTES, and git was stopped, or, with
            ``replace``, the complete clone is past it; the new directory
            is removed.
        GitCliError: git exited non-zero; the new directory is removed.
        ValueError: ``remote`` cannot be given to git.
    """
    repo_path = Path(repo_path)
    new_dir = _name_beside(repo_path)
    make_dir = new_dir.mkdir if replace else functools.partial(_make_clone_dir, repo_path, new_dir)
    op = _Op(
        f"clone into {repo_path}",
        repo_path,
        on_gone,
        clean_up=lambda _status: remove_tree(new_dir),
        on_unstarted=lambda: remove_tree(new_dir),
        objects_dir=new_dir / ".git" / "objects",
        clean_to_start_over=functools.partial(_empty_dir, new_dir),
    )
    try:
        _check_remote(remote)
        remote_for_git = _remote_for_git(url, source)
        await _run_local(_make_parent, repo_path)
        await op.start()
        await op.make_ready(make_dir)
    except BaseException:
        await op.not_started()
        raise
    args = [
        *_GIT_CONFIG_ARGS,
        *_CLONE_ARGS,
        "--origin",
        remote,
        "--",
        remote_for_git.url,
        os.fspath(new_dir),
    ]
    await _run_op(
        op,
        args,
        source,
        remote_for_git,
        timeout,
        resolved=resolved,
        check_hop=check_hop,
        on_started=on_started,
    )

    def _put_in_place() -> None:
        replaced = _place_clone(new_dir, repo_path, remote, url, op.remove_left, replace=replace)
        if replaced is not None and not remove_tree(replaced):
            op.left_behind = True

    await op.finish(succeeded=True, then=_put_in_place)


class _ListFile:
    """The file git writes a remote's branches to.

    It has no name, so nothing is left of it once it is closed and git is gone,
    whatever ended either. Used off the event loop.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._file: io.FileIO | None = None
        # Whether the file had reached its limit when it was closed.
        self.full = False

    def open(self) -> int:
        """Make the file and return its fd, which git gets as its stdout (_list_script).

        Raises:
            OSError: it cannot be made.
        """
        with tempfile.TemporaryFile(dir=self._directory, buffering=0) as made:
            # Not one of the low numbers, which sh uses itself.
            fd = fcntl.fcntl(made.fileno(), fcntl.F_DUPFD_CLOEXEC, _LOCK_FD_MIN)
        self._file = io.FileIO(fd, "r+b")
        return fd

    def close(self) -> bool:
        """Close the file; True, as nothing of it is left."""
        if self._file is not None and not self._file.closed:
            self.full = self._size(self._file) >= MAX_BRANCH_LIST_BYTES
            self._file.close()
        return True

    def _size(self, file: io.FileIO) -> int:
        return os.fstat(file.fileno()).st_size

    def read(self) -> dict[str, str]:
        """Return the commit of each branch git listed, and close the file.

        Raises:
            UnusableBranchListError: as that class says.
            OSError: the file cannot be read.
        """
        if self._file is None:
            msg = "a list of branches was read before git was given a file to write it to"
            raise AssertionError(msg)
        try:
            if self._size(self._file) >= MAX_BRANCH_LIST_BYTES:
                raise _too_many_branches(0)
            self._file.seek(0)
            with io.BufferedReader(self._file) as lines:
                return _listed_branches(lines)
        finally:
            self.close()


def _too_many_branches(status: int) -> UnusableBranchListError:
    return UnusableBranchListError(
        status, f"fatal: the remote lists more than {MAX_BRANCH_LIST_BYTES} bytes of branches"
    )


def _listed_branches(lines: Iterable[bytes]) -> dict[str, str]:
    """Return the commit of each branch in the ``lines`` git ls-remote printed.

    Raises:
        UnusableBranchListError: a line is no branch, or is not whole.
    """
    branches: dict[str, str] = {}
    for line in lines:
        listed = _LISTED_BRANCH.fullmatch(line)
        if listed is None:
            raise UnusableBranchListError(
                0,
                "fatal: the list of the remote's branches breaks off or holds a line that is "
                f"no branch, after {len(branches)} branches",
            )
        commit, name = listed.groups()
        branches[name.decode("utf-8", "surrogateescape")] = commit.decode("ascii")
    return branches


async def cli_list_branches(
    source: GitPolicyScopeSource,
    lane: Path,
    *,
    timeout: float,  # noqa: ASYNC109  # git is stopped at it (SIGTERM, then SIGKILL)
    on_gone: OnGone | None = None,
    resolved: ResolvedHosts | None = None,
    check_hop: CheckHop | None = None,
    on_started: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Return the branches of ``source``'s remote and the commit of each, asked with git.

    It needs no clone, and takes no clone's lock: a fetch, a clone or a repack
    of the same source can run beside it. Only a list that git finished (exit
    status 0) and that was read to its end is returned, so a branch that is not
    in it is not on the remote; an empty one is a remote without branches.

    Args:
        source: The scope source, for its URL and credentials.
        lane: A path in the clones' directory where nothing is: the op holds the
            lock a clone there would have. Lists with different ones can run
            beside each other.
        timeout: As for cli_fetch, but git runs once: a first try that hangs would only
            put off the answer that the remote gives none.
        on_gone: As for cli_fetch.
        resolved: As for cli_fetch.
        check_hop: As for cli_fetch.
        on_started: As for cli_fetch.

    Raises:
        GitCliTimeoutError: git ran past ``timeout`` and was stopped. A
            TimeoutError.
        GitCliBusyError: another op holds the lane's lock.
        GitCliLocalError: the op failed locally (see that class).
        UnusableBranchListError: the remote answered with no list that can be
            used (see that class).
        GitCliError: git exited non-zero.
    """
    listed = _ListFile(lane.parent)
    op = _Op(
        f"list of the branches of {redact_url(source.url)}",
        lane,
        on_gone,
        clean_up=lambda _status: listed.close(),
        on_unstarted=listed.close,
        quiet_stop=True,
    )

    def _make_file() -> None:
        op.stdout_fd = listed.open()

    try:
        remote_for_git = _remote_for_git(source.url, source)
        await _run_local(_make_parent, lane)
        await op.start()
        await op.make_ready(_make_file)
    except BaseException:
        await op.not_started()
        raise
    args = [
        "-C",
        os.fspath(lane.parent),
        *_GIT_CONFIG_ARGS,
        *_LIST_BRANCHES_ARGS,
        "--",
        remote_for_git.url,
    ]
    try:
        await _run_op(
            op,
            args,
            source,
            remote_for_git,
            timeout,
            resolved=resolved,
            check_hop=check_hop,
            on_started=on_started,
        )
    except GitCliError as e:
        if type(e) is GitCliError and listed.full:
            raise _too_many_branches(e.returncode) from None
        raise
    branches: dict[str, str] = {}

    def _read() -> None:
        branches.update(listed.read())

    await op.finish(succeeded=True, then=_read)
    return branches


def _off_loop[T](func: Callable[..., T], *args: Any) -> asyncio.Future[T]:
    """Run ``func(*args)`` on the event loop's executor, or on its thread once that is shut down.

    ``func(*args)`` on the event loop's executor; once that is shut down, as
    the loop ends (asyncio.run shuts it down before it closes the loop), on the
    loop's own thread, so that an op the end overtakes is still finished.
    """
    loop = asyncio.get_running_loop()
    try:
        return loop.run_in_executor(None, func, *args)
    except RuntimeError:  # the executor is shut down
        done = cast("asyncio.Future[T]", loop.create_future())
        try:
            done.set_result(func(*args))
        except Exception as e:  # noqa: BLE001  # handed to the future, as run_in_executor does
            done.set_exception(e)
        return done


async def _run_local[T](func: Callable[..., T], *args: Any) -> T:
    """Run ``func(*args)`` off the event loop, turning its local errors into GitCliLocalError.

    ``func(*args)`` off the event loop (_off_loop), with an OSError or a
    pygit2 error out of it turned into GitCliLocalError.
    """
    try:
        return await _off_loop(func, *args)
    except GitCliError:
        raise
    except (OSError, pygit2.GitError) as e:
        raise GitCliLocalError(128, f"fatal: {e}") from None


def _make_parent(repo_path: Path) -> None:
    repo_path.parent.mkdir(parents=True, exist_ok=True)


def _name_beside(repo_path: Path) -> Path:
    """A new name for a directory of the clone at ``repo_path``, which a sweep removes.

    _remove_clone_dirs finds it, should this process die.
    """
    return repo_path.parent / f".{repo_path.name}{_CLONE_DIR_MARK}{secrets.token_hex(8)}"


def _make_clone_dir(repo_path: Path, new_dir: Path) -> None:
    """Make the directory a clone into ``repo_path`` goes in, for the holder of its lock.

    Raises:
        GitCliLocalError: ``repo_path`` exists and is not empty.
    """
    if _exists_and_not_empty(repo_path):
        raise GitCliLocalError(
            128,
            f"fatal: destination path '{repo_path}' already exists and is not an empty directory.",
        )
    new_dir.mkdir()


async def _run_op(
    op: _Op,
    args: list[str],
    source: GitPolicyScopeSource,
    remote: _Remote,
    timeout: float,  # noqa: ASYNC109  # handed to _run_git, which stops git at it
    *,
    resolved: ResolvedHosts | None = None,
    check_hop: CheckHop | None = None,
    on_started: Callable[[], None] | None = None,
) -> None:
    """Run git for ``op``, which holds its clone's lock.

    Run git for ``op``, which holds its clone's lock; return once git exited
    0, with the op still to finish (see _run_git, which calls ``on_started``).

    For an op whose source
    was checked (``resolved``), the redirects of an http(s) source that
    checks_redirects says OPAL follows are followed first
    (_follow_redirects, each checked with ``check_hop``), within
    ``timeout``, and git fetches from where they led.
    """
    running = False
    try:
        pin_url = source.url
        redirects_followed = False
        if (
            resolved is not None
            and remote.url.partition("://")[0].lower() in _HTTP_SCHEMES
            and checks_redirects(source.url)
        ):
            hop_check = check_hop or _check_hop_here
            started = asyncio.get_running_loop().time()
            final, resolved, credential_kept = await _follow_redirects(
                remote, resolved, timeout, hop_check
            )
            if not credential_kept:
                # Plain http after https: git is not given it there either.
                remote = dataclasses.replace(remote, credential=None)
            args = [final if arg == remote.url else arg for arg in args]
            pin_url, redirects_followed = final, True
            timeout = _time_left(timeout, started)
        pinned = await _run_local(pinned_resolve, pin_url, resolved)
        address = await _run_local(pinned_connect, source.url, resolved)
        if address is not None and not remote.is_ssh:
            # git:// has no TLS or host key to check the name against: git
            # is given the checked address in the URL, the clone keeps the
            # source's.
            at_address = _at_address(remote.url, address[2])
            args = [at_address if arg == remote.url else arg for arg in args]
        ssh_address = address if remote.is_ssh else None
        with _git_env(
            source,
            remote,
            op.repo_path,
            pinned,
            ssh_address=ssh_address,
            redirects_followed=redirects_followed,
        ) as (env, redact):
            running = True
            await _run_git(
                args,
                env=env,
                timeout=timeout,
                redact=redact,
                op=op,
                on_started=on_started,
            )
    except GitCliError as e:
        if not running:
            await op.not_started()
            raise
        if type(e) is GitCliError and remote.is_ssh and _refused_a_host_key(e):
            raise GitCliHostKeyError(e.returncode, e.stderr_tail) from None
        raise
    except BaseException:
        if not running:  # git's environment could not be set up
            await op.not_started()
        raise


# A check of a redirect's URL (checks_redirects), given the URL and, as
# ``timeout``, the time left: what it resolved, and what is left after it.
CheckHop = Callable[..., Awaitable[tuple[ResolvedHosts, float]]]
# The most redirects of a scope source's URL OPAL follows before git runs.
MAX_REDIRECTS = 5
# What git asks for first, below a remote's URL; a redirect of it must keep it.
_INFO_REFS = "/info/refs?service=git-upload-pack"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_tls_context: ssl.SSLContext | None = None


async def _check_hop_here(
    url: str,
    *,
    timeout: float,  # noqa: ASYNC109  # CheckHop's argument: the time left, given back
) -> tuple[ResolvedHosts, float]:
    return await _run_local(functools.partial(check_stored_source, url, redirected=True)), timeout


def _time_left(
    timeout: float, started: float, what: str = "following the redirects of the source's URL"
) -> float:
    """Return what is left of ``timeout`` since ``started``.

    What is left of ``timeout`` (all of it when it sets no limit) since the
    event loop's ``started``.

    Raises:
        GitCliTimeoutError: nothing is; it says ``what`` took that long.
    """
    limit = _timeout_or_none(timeout)
    if limit is None:
        return timeout
    left = limit - (asyncio.get_running_loop().time() - started)
    if left <= 0:
        msg = f"{what} exceeded {limit}s"
        raise GitCliTimeoutError(msg)
    return left


async def _follow_redirects(
    remote: _Remote,
    resolved: ResolvedHosts,
    timeout: float,  # noqa: ASYNC109  # the redirects' time, ended by GitCliTimeoutError
    check_hop: CheckHop,
) -> tuple[str, ResolvedHosts, bool]:
    """Follow the redirects of an http(s) remote to the URL git is to fetch.

    Where the redirects of an http(s) remote lead, followed by OPAL: the URL
    git is to fetch, without a user or password, what its host name was checked
    at, and whether git may be given the remote's credential there (not over
    plain http once the chain went over https).

    OPAL asks for the remote's refs as git does first, with redirects
    off, connected to the address its name was checked at, and with no
    credential: only an answer of 401 gets one request more with it, and
    only where git's credential helper gives it (the source's own host and
    port, over its own scheme, or https for an http source), never over
    plain http after https. A redirect's URL goes through
    ``check_hop`` (a stored source's check, a fresh lookup included)
    before it is asked; at most MAX_REDIRECTS are followed. An answer
    that cannot be had (no connection, TLS that does not verify) ends the
    chain there: git, which follows no redirect, then fails on its own if
    there was one.

    Raises:
        GitCliRefusedSourceError: a redirect is refused: its URL is not
            http(s), does not keep the path git asked for, or fails the
            check; or it is one past MAX_REDIRECTS.
        GitCliLookupError: a redirect's host name could not be looked up
            (HostLookupError).
        GitCliTimeoutError: it all took longer than ``timeout``.
    """
    started = asyncio.get_running_loop().time()
    url = remote.url
    went_over_https = False
    for hops in range(MAX_REDIRECTS + 1):
        left = _time_left(timeout, started)
        plain_after_https = went_over_https and url.lower().startswith("http:")
        location = await _redirect_of(
            url,
            remote,
            resolved,
            _timeout_or_none(left),
            credential=not plain_after_https,
        )
        went_over_https = went_over_https or url.lower().startswith("https:")
        if location is None:
            return url, resolved, not plain_after_https
        if hops == MAX_REDIRECTS:
            raise GitCliRefusedSourceError(
                128,
                f"fatal: the source's URL redirects more than {MAX_REDIRECTS} times",
            )
        url, host = _redirect_target(url, location)
        try:
            resolved, _ = await check_hop(url, timeout=_time_left(timeout, started))
        except ScopeSourceRefusedError as e:
            raise GitCliRefusedSourceError(
                128,
                f"fatal: the source's URL redirects to {host}, which is refused: {e}",
            ) from e
        except HostLookupError as e:
            raise GitCliLookupError(
                128, f"fatal: the source's URL redirects to {host}, and {e}"
            ) from None
    msg = "unreachable"
    raise AssertionError(msg)  # pragma: no cover


def _redirect_target(url: str, location: str) -> tuple[str, str]:
    """Return the URL and host a redirect of ``url``'s refs to ``location`` makes the remote's.

    The URL a redirect of ``url``'s refs to ``location`` makes the remote's,
    without a user or password, and its host.

    Raises:
        GitCliRefusedSourceError: it is not http(s), or does not keep the
            path git asked for, as git requires.
    """
    target = urljoin(url.rstrip("/") + _INFO_REFS, location.strip())
    try:
        parts = urlsplit(target)
        host = parts.hostname or ""
        _ = parts.port  # raises ValueError for a port that is not one
    except ValueError:
        raise GitCliRefusedSourceError(
            128, "fatal: the source's URL redirects to a URL that does not parse"
        ) from None
    if parts.scheme.lower() not in _HTTP_SCHEMES:
        raise GitCliRefusedSourceError(
            128,
            f"fatal: the source's URL redirects to {host or 'a URL'} over another "
            "scheme than http(s)",
        )
    if not target.endswith(_INFO_REFS):
        raise GitCliRefusedSourceError(
            128,
            f"fatal: the source's URL redirects to {host} at a URL that is no "
            "repository's (git asks for its refs below the URL)",
        )
    netloc = parts.netloc.rpartition("@")[2]
    base = urlunsplit(parts._replace(netloc=netloc))[: -len(_INFO_REFS)]
    return base, host


async def _redirect_of(
    url: str,
    remote: _Remote,
    resolved: ResolvedHosts,
    limit: float | None,
    *,
    credential: bool,
) -> str | None:
    """Return the Location of the answer to git's first request of ``url``, when a redirect.

    The Location of the answer to git's first request of the http(s)
    ``url``, when it is a redirect; None otherwise, or when no answer could be
    had. The request carries no credential; an answer of 401 gets one request
    more with the remote's, when ``credential`` allows it and git's credential
    helper would give it there (_credential_for).

    Raises:
        GitCliTimeoutError: no answer came within ``limit`` seconds.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    port = parts.port or (443 if scheme == "https" else 80)
    netloc = parts.netloc.rpartition("@")[2]
    headers = [
        f"GET {parts.path.rstrip('/')}{_INFO_REFS} HTTP/1.1",
        f"Host: {netloc}",
        "User-Agent: git/opal",
        "Accept: */*",
        "Git-Protocol: version=2",
        "Connection: close",
    ]
    may_send = (
        credential and remote.credential is not None and _credential_for(remote, scheme, netloc)
    )
    started = asyncio.get_running_loop().time()
    status, lines = await _asked_for_refs(
        host, port, scheme, resolved, headers=headers, limit=limit
    )
    if status == HTTPStatus.UNAUTHORIZED and may_send:
        _, _, user, secret = remote.credential
        basic = base64.b64encode(f"{user}:{secret}".encode()).decode()
        left = None if limit is None else limit - (asyncio.get_running_loop().time() - started)
        if left is not None and left <= 0:
            msg = f"the source's host {host} gave no answer within {limit}s"
            raise GitCliTimeoutError(msg)
        status, lines = await _asked_for_refs(
            host,
            port,
            scheme,
            resolved,
            headers=[*headers, f"Authorization: Basic {basic}"],
            limit=left,
        )
    if status not in _REDIRECT_STATUSES:
        return None
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "location" and value.strip():
            return value.strip()
    return None


async def _asked_for_refs(
    host: str,
    port: int,
    scheme: str,
    resolved: ResolvedHosts,
    *,
    headers: list[str],
    limit: float | None,
) -> tuple[int | None, list[str]]:
    """Return the status and header lines of the answer to a request with ``headers``.

    The status and header lines of the answer to a request with ``headers``;
    no status when no answer could be had.

    Raises:
        GitCliTimeoutError: no answer came within ``limit`` seconds.
    """
    request = ("\r\n".join(headers) + "\r\n\r\n").encode()
    try:
        head = await asyncio.wait_for(
            _ask(_connect_targets(host, resolved), port, host, scheme, request), limit
        )
    except TimeoutError:
        msg = f"the source's host {host} gave no answer within {limit}s"
        raise GitCliTimeoutError(msg) from None
    except (
        OSError,
        ValueError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        return None, []
    lines = head.decode("latin-1").split("\r\n")
    try:
        return int(lines[0].split()[1]), lines
    except IndexError, ValueError:
        return None, []


def _credential_for(remote: _Remote, scheme: str, netloc: str) -> bool:
    """Return whether git's credential helper gives the remote's credential to a request.

    Whether git's credential helper gives the remote's credential to a
    request over ``scheme`` to ``netloc`` (host[:port]): the source's own
    protocol, host and port, or, for an http source, https.
    """
    protocol, host, _, _ = cast("tuple[str, str, str, str]", remote.credential)
    return netloc.lower() == host.lower() and (
        scheme == protocol or (scheme, protocol) == ("https", "http")
    )


def _connect_targets(host: str, resolved: ResolvedHosts) -> list[str]:
    """Return the addresses to ask ``host`` at.

    The addresses to ask ``host`` at: its own, for an address; else those
    its name was checked at. A lookup of the name that could not be done
    failed its check already (HostLookupError).

    Raises:
        GitCliRefusedSourceError: the name has no address, or was not
            checked.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return [host]
    checked = resolved.addresses.get(host.rstrip(".").lower())
    if checked is None or not checked:
        raise GitCliRefusedSourceError(
            128,
            f"fatal: the source's host name {host} does not resolve, or was not "
            "checked, so nothing was fetched",
        )
    return list(checked)


async def _ask(addresses: list[str], port: int, host: str, scheme: str, request: bytes) -> bytes:
    """Send ``request`` to the first of ``addresses`` that takes a connection.

    Send ``request`` to the first of ``addresses`` that takes a connection
    (over TLS checked against ``host`` for https), and return the answer's
    status line and headers.

    Raises:
        OSError: no address took a connection, or the answer broke off.
    """
    global _tls_context  # noqa: PLW0603  # module state the tests set by name
    tls: ssl.SSLContext | None = None
    if scheme == "https":
        if _tls_context is None:
            _tls_context = ssl.create_default_context()
        tls = _tls_context
    failure: OSError | None = None
    for address in addresses:
        try:
            reader, writer = await asyncio.open_connection(
                address, port, ssl=tls, server_hostname=host if tls else None
            )
        except OSError as e:
            failure = e
            continue
        try:
            writer.write(request)
            await writer.drain()
            return await reader.readuntil(b"\r\n\r\n")
        finally:
            writer.close()
    raise failure or OSError("no address to connect to")


def pinned_resolve(
    url: str, resolved: ResolvedHosts | None = None
) -> tuple[str, int, list[str]] | None:
    """Return the addresses git is to connect to for an http(s) source, or None.

    scopes.source_url.pinned_http_addresses for the git command line: the
    addresses an http(s) source's name resolved to when its op checked it
    (``resolved``), or resolves to now without it, for git to connect to; None,
    though the name was checked, when git cannot take them (older than
    PIN_GIT_VERSION, see _git_pins). Off the event loop: it may resolve the
    name, and looks for git on PATH.

    Raises:
        GitCliRefusedSourceError: the name resolves to a refused address, or to
            none.
        GitCliLookupError: the name could not be looked up (HostLookupError).
    """
    try:
        pinned = pinned_http_addresses(url, resolved)
    except ScopeSourceRefusedError as e:
        raise GitCliRefusedSourceError(128, f"fatal: {e}") from None
    except HostLookupError as e:
        raise GitCliLookupError(128, f"fatal: {e}") from None
    if pinned is None or not _git_pins():
        return None
    return pinned


def pinned_connect(url: str, resolved: ResolvedHosts | None = None) -> tuple[str, int, str] | None:
    """Return the host, port and checked address an ssh or git:// source's git connects to.

    scopes.source_url.connect_address for the git command line: the host,
    port and checked address an ssh or git:// source's git connects to. Off
    the event loop: it may resolve the name.

    Raises:
        GitCliRefusedSourceError: the name resolves to a refused address, or to
            none.
        GitCliLookupError: the name could not be looked up (HostLookupError).
    """
    try:
        return connect_address(url, resolved)
    except ScopeSourceRefusedError as e:
        raise GitCliRefusedSourceError(128, f"fatal: {e}") from None
    except HostLookupError as e:
        raise GitCliLookupError(128, f"fatal: {e}") from None


def _at_address(url: str, address: str) -> str:
    """``url`` with its host replaced by ``address``, its user and port kept."""
    parts = urlsplit(url)
    userinfo, at, _ = parts.netloc.rpartition("@")
    host = f"[{address}]" if ":" in address else address
    port = f":{parts.port}" if parts.port is not None else ""
    return urlunsplit(parts._replace(netloc=f"{userinfo}{at}{host}{port}"))


def _refused_a_host_key(error: GitCliError) -> bool:
    """Return whether ssh itself refused the host's key.

    Whether ssh itself refused the host's key: its own line, not a line of
    the remote's (``remote: ...``) or one git quotes.
    """
    return any(line.startswith(_HOST_KEY_REFUSED) for line in error.stderr_tail.splitlines())


async def _take_clone_lock_off_loop(repo_path: Path) -> int | None:
    """take_clone_lock off the event loop (_off_loop).

    A caller cancelled meanwhile
    leaves no fd behind: the one the thread took is dropped once it is
    there.
    """
    work = _off_loop(take_clone_lock, repo_path)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        work.add_done_callback(_drop_taken_lock)
        raise


def _drop_taken_lock(work: asyncio.Future[int | None]) -> None:
    if work.cancelled() or work.exception() is not None:
        return
    fd = work.result()
    if fd is not None:
        drop_clone_lock(fd)


def _nothing_left() -> bool:
    return True


@dataclass
class _Op:
    """One op's hold on its clone's lock.

    One op's hold on its clone: the clone's lock, taken in ``start`` and
    released in ``finish`` (or ``not_started``), which also removes what the op
    left when it needs to and calls ``on_gone``, exactly once.

    The op stays recorded in the lock file, for the next op on the clone
    to try again, when anything it or a dead op before it left could not
    all be removed. Every file it touches, the lock's included, is
    touched off the event loop (_off_loop).
    """

    what: str
    repo_path: Path
    on_gone: OnGone | None
    # What to remove, under the lock, after a git that did not succeed (by its
    # exit status, None for a stopped one); whether all of it is gone.
    clean_up: Callable[[int | None], bool]
    # The same when git never ran.
    on_unstarted: Callable[[], bool] = _nothing_left
    # Where git writes what it downloads, the objects of the git directory it
    # writes in (SCOPES_GIT_MAX_TOTAL_CLONE_BYTES, SCOPES_GIT_MAX_CLONE_BYTES).
    objects_dir: Path | None = None
    # An exit status of git's that leaves the op, and so its clone's lock, with
    # its caller (_OpHeldError), which runs git again or finishes it.
    held_at: int | None = None
    # What removes what a first git that ran past its first try left, for a second
    # one to start in its place; whether all of it is gone. None: git runs once.
    clean_to_start_over: Callable[[], bool] | None = None
    # That removal, on its thread: the lock is held until it is over (abandon).
    removal: asyncio.Future[bool] | None = None
    # Set while a git is stopped for another to start (_stop_to_start_over): the
    # stop then leaves the op, and so its clone's lock, with its caller.
    starting_over: bool = False
    # How long the first git got, once another runs after it.
    first_try: float | None = None
    # A file for git's stdout, MAX_BRANCH_LIST_BYTES at most (_list_script);
    # None: git's stdout goes to /dev/null.
    stdout_fd: int | None = None
    # Whether how its git was stopped is no news: whoever runs the op tries it again
    # and again, and logs what came of it (cli_list_branches).
    quiet_stop: bool = False
    lock_fd: int | None = None
    _done: bool = False
    # The work before git starts, on its thread, which not_started waits for.
    _starting: asyncio.Future[Any] | None = None
    left_behind: bool = False

    def level(self, level: str) -> str:
        """Return ``level`` for a line about the op's stop, or DEBUG where it would repeat."""
        # A scope clone's directory is named by its source's id.
        return "DEBUG" if self.quiet_stop else level_of_a_try(self.repo_path.name, level)

    async def start(self) -> None:
        """Take the clone's lock, and record the op in it.

        When the last op recorded there never finished (its process died), first remove what it
        left.

        Raises:
            GitCliBusyError: another op holds the lock.
            GitCliLocalError: the lock file cannot be opened or written.
        """
        self._starting = _off_loop(self._take_lock)
        if not await asyncio.shield(self._starting):
            raise GitCliBusyError(
                128,
                f"fatal: another git op holds {self.repo_path}: one of another "
                "process, or one whose process died and whose git has not exited",
            )

    async def make_ready(self, ready: Callable[[], None]) -> None:
        """Run ``ready`` off the event loop, under the lock, which is held until it is over.

        Raises:
            GitCliLocalError: it failed with an OSError, or as it says itself.
        """
        self._starting = _off_loop(ready)
        try:
            await asyncio.shield(self._starting)
        except OSError as e:
            raise GitCliLocalError(128, f"fatal: {e}") from None

    def _take_lock(self) -> bool:
        fd, unfinished = _take_and_record(self.repo_path)
        if fd is None:
            return False
        self.lock_fd = fd
        if unfinished:
            logger.warning(
                "The last git op on {path} never finished (its process died): "
                "removing what it left",
                path=self.repo_path,
            )
            if not remove_dead_op_leftovers(self.repo_path):
                self.left_behind = True
        return True

    def remove_left(self, status: int | None) -> None:
        """``clean_up``, noting what it could not remove."""
        if not self.clean_up(status):
            self.left_behind = True

    def _end_hold(self, fd: int) -> None:
        """Drop the lock fd.

        Drop the lock fd; the op's record in the lock file goes with it
        unless something left in the clone could not be removed.
        """
        if not self.left_behind:
            _unrecord_and_drop(fd)
            return
        logger.warning(
            "Leaving the git op on {path} recorded in its lock file: what was "
            "left in the clone could not all be removed, and the next op on it "
            "tries again",
            path=self.repo_path,
        )
        drop_clone_lock(fd)

    async def not_started(self) -> None:
        """Clean up after an op whose git did not run.

        Git did not run: once the work of ``start`` or ``make_ready`` is over, remove what
        ``on_unstarted`` names and release the lock if it is held, then tell
        the caller. Seen through even when the caller is cancelled
        meanwhile.
        """
        if self._done:
            return
        self._done = True
        work = _keep(self._release_unstarted())
        work.add_done_callback(lambda _work: self._call_on_gone(how=False))
        await asyncio.shield(work)

    async def _release_unstarted(self) -> None:
        if self._starting is not None:
            # Done or not, start's work sets lock_fd (or not) before it ends, and
            # make_ready's has made what on_unstarted removes.
            await asyncio.wait({self._starting})
        fd, self.lock_fd = self.lock_fd, None
        if fd is not None:
            await _off_loop(self._unstarted_clean_up, fd)

    def _unstarted_clean_up(self, fd: int) -> None:
        try:
            if not self.on_unstarted():
                self.left_behind = True
        finally:
            self._end_hold(fd)

    async def finish(
        self,
        *,
        succeeded: bool,
        status: int | None = None,
        then: Callable[[], None] | None = None,
    ) -> None:
        """Finish an op whose git ran and whose group is gone.

        Git ran and its group is gone: remove what it left when it did not
        succeed (``clean_up`` decides by ``status``, which is None for a
        stopped git, or one whose status never came back), run ``then``,
        release the lock, then call on_gone. The work runs off the event loop
        (_off_loop) and is seen through even when the caller is cancelled
        meanwhile.

        Raises:
            GitCliLocalError: ``then`` failed with an OSError.
        """
        if self._done:
            return
        self._done = True
        work = _off_loop(
            functools.partial(self._release, succeeded=succeeded, status=status, then=then)
        )
        work.add_done_callback(
            lambda f: self._call_on_gone(
                how=succeeded and not f.cancelled() and f.exception() is None
            )
        )
        try:
            await asyncio.shield(work)
        except OSError as e:
            raise GitCliLocalError(128, f"fatal: {e}") from None

    def _release(
        self, *, succeeded: bool, status: int | None, then: Callable[[], None] | None
    ) -> None:
        try:
            if not succeeded:
                self.remove_left(status)
            if then is not None:
                then()
        finally:
            fd, self.lock_fd = self.lock_fd, None
            if fd is not None:
                self._end_hold(fd)

    def abandon(self) -> None:
        """Let go of the op as the event loop ends.

        The event loop is ending: close the lock fd (git, if still alive,
        holds its own copy), and leave the op recorded in the lock file, so
        that the next op on the clone removes what this one left. A removal still
        on its thread keeps the lock until it is over, so that it touches nothing of
        the next op's. on_gone is told None: nothing says the group is gone.
        """
        if self._done:
            return
        fd, self.lock_fd = self.lock_fd, None
        if fd is not None:
            if self.removal is None or self.removal.done():
                drop_clone_lock(fd)
            else:
                self.removal.add_done_callback(lambda _removal: drop_clone_lock(fd))
        self._call_on_gone(how=None)

    async def finish_once_unlocked(self) -> None:
        """Finish an op whose group is not known.

        Finish an op whose group is not known (its start was cancelled, or
        failed once sh may have been running).

        Closes this process's fd on the lock, waits until no process
        holds it any more, then finishes under a lock of its own. Another
        process can take the lock meanwhile, record its op in place of this
        one's and die, leaving more than this op's ``clean_up`` removes (a
        clone half made): what any dead op can leave goes as well
        (remove_dead_op_leftovers), and the record stays while some of it
        does not.
        """
        if self._done:
            return
        if self.lock_fd is not None:
            drop_clone_lock(self.lock_fd)
            self.lock_fd = None
        interval = _GROUP_POLL_SECONDS
        waited = 0.0
        try:
            while True:
                fd = await _take_clone_lock_off_loop(self.repo_path)
                if fd is not None:
                    break
                await asyncio.sleep(interval)
                waited += interval
                if waited >= KILL_WAIT_SECONDS:
                    interval = _LOCK_POLL_SECONDS
        except asyncio.CancelledError:
            self._call_on_gone(how=None)
            raise
        except Exception as e:
            # Nothing else will ever end this op: on_gone is called here, and
            # the op stays recorded in the lock file for the next op to clean
            # up after.
            logger.exception(
                "Could not lock {path} to clean up after a git op whose start "
                "was given up on: {err!r}",
                path=self.repo_path,
                err=e,
            )
            self._call_on_gone(how=False)
            return
        self.lock_fd = fd
        await self.finish(succeeded=False, status=None, then=self._remove_dead_op_leftovers)

    def _remove_dead_op_leftovers(self) -> None:
        """remove_dead_op_leftovers, noting what it could not remove."""
        if not remove_dead_op_leftovers(self.repo_path):
            self.left_behind = True

    def _call_on_gone(self, *, how: bool | None) -> None:
        self._done = True
        on_gone, self.on_gone = self.on_gone, None
        if on_gone is None:
            return
        try:
            on_gone(how)
        except Exception as e:
            logger.exception("on_gone of git {what} raised: {err!r}", what=self.what, err=e)


def _check_remote(remote: str) -> None:
    if not _REMOTE_NAME_RE.match(remote):
        msg = f"not a remote name git can be given: {remote!r}"
        raise ValueError(msg)


def _remote_config(repo_path: Path, remote: str) -> tuple[str, list[str]]:
    """Return the URL and fetch refspecs of ``remote`` in the clone's config.

    The URL and fetch refspecs of ``remote`` in the clone's config (its
    default refspec when it has none).
    """
    try:
        repo = pygit2.Repository(os.fspath(repo_path))
    except pygit2.GitError as e:
        raise GitCliLocalError(128, f"fatal: not a git repository: {e}") from None
    try:
        try:
            configured = repo.remotes[remote]
        except KeyError:
            raise GitCliLocalError(
                128, f"fatal: '{remote}' is not a remote of {repo_path}"
            ) from None
        url = configured.url
        refspecs = list(configured.fetch_refspecs) or [f"+refs/heads/*:refs/remotes/{remote}/*"]
    finally:
        repo.free()
    if url is None or url == "":
        raise GitCliLocalError(128, f"fatal: remote '{remote}' has no URL")
    return url, refspecs


# The file in each scope clone's git directory that says how the clone's id,
# its directory's name, was derived. Earlier releases named the clone of every
# source of a URL by the URL alone, whatever its credentials, which is the id
# a source without credentials has in this release too: a clone with no such
# file may hold what another scope's credentials fetched.
CLONE_ID_MARKER = "opal-clone-id.json"
# How a clone's id is derived: from the URL and the source's credentials
# (SCOPES_GIT_CLONE_PER_CREDENTIALS on), or from the URL alone.
_CLONE_ID_PER_CREDENTIALS = "url-and-credentials-1"
_CLONE_ID_URL_ONLY = "url-1"


def _clone_id_scheme() -> str:
    if opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS:
        return _CLONE_ID_PER_CREDENTIALS
    return _CLONE_ID_URL_ONLY


def write_clone_id_marker(git_dir: Path, source_id: str) -> None:
    """Write the CLONE_ID_MARKER into ``git_dir``.

    Write the CLONE_ID_MARKER into ``git_dir``, the git directory of the
    clone ``source_id`` names, as it is made: that id and how it was derived.

    Raises:
        OSError: it could not be written.
    """
    marker = Path(git_dir) / CLONE_ID_MARKER
    new = marker.with_name(f"{marker.name}.{secrets.token_hex(4)}")
    new.write_text(json.dumps({"id_scheme": _clone_id_scheme(), "source_id": source_id}))
    new.replace(marker)


def clone_id_problem(repo_path: Path) -> str | None:
    """Return why the clone at ``repo_path`` may hold what another scope's credentials fetched.

    Why the clone at ``repo_path`` may hold what another scope's credentials
    fetched, so that it is neither served nor fetched into; None when it is
    this source's.

    With SCOPES_GIT_CLONE_PER_CREDENTIALS on, a clone is this source's
    when its CLONE_ID_MARKER names its id and says the id was derived
    from the URL and the credentials. With it off, clones are shared
    whatever the credentials, as in earlier releases, so one with no
    marker is taken too. A ``.git`` that is a file holds no marker.

    A marker that is a directory, or not UTF-8, is a problem of the clone.

    Raises:
        OSError: the marker could not be read for a reason of the server's
            own side (too many open files, a permission, an I/O error),
            which says nothing of the clone: a sync keeps the clone for the
            next one rather than deleting it and cloning it again.
    """
    marker = Path(repo_path) / ".git" / CLONE_ID_MARKER
    try:
        text = marker.read_text(encoding="utf-8")
    except FileNotFoundError, NotADirectoryError:
        if not opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS:
            return None
        return (
            f"it has no {CLONE_ID_MARKER}: an earlier release made it, when "
            "the clones of one URL were shared whatever the credentials"
        )
    except (IsADirectoryError, UnicodeDecodeError) as e:
        return f"its {CLONE_ID_MARKER} cannot be read: {e!r}"
    try:
        written = json.loads(text)
    except ValueError:
        written = None
    if not isinstance(written, dict) or written.get("source_id") != Path(repo_path).name:
        return f"its {CLONE_ID_MARKER} is not one this clone was made with"
    if (
        opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS
        and written.get("id_scheme") != _CLONE_ID_PER_CREDENTIALS
    ):
        return (
            "it was made with SCOPES_GIT_CLONE_PER_CREDENTIALS off, when the "
            "clones of one URL were shared whatever the credentials"
        )
    return None


def _exists_and_not_empty(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            return any(True for _ in entries)
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        return True


def _place_clone(
    new_dir: Path,
    repo_path: Path,
    remote: str,
    url: str,
    remove: Callable[[int | None], None],
    *,
    replace: bool = False,
) -> Path | None:
    """Put the filled clone in place with its remote's URL and its markers.

    Give the filled clone its remote's URL (stored_remote_url: no
    credential), an empty FETCH_HEAD and its CLONE_ID_MARKER, and rename it
    into place; on failure, ``remove`` it.

    Returns:
        With ``replace``, where the clone that was there is now (_swap_in); else None.

    Raises:
        GitCliLocalError: it could not be put in place.
        CloneTooLargeError: with ``replace``, it is past SCOPES_GIT_MAX_CLONE_BYTES. Without, the
            caller finds out: there is no other clone to keep in its place.
    """
    limit = max_clone_bytes() if replace else 0
    if limit and (size := git_dir_bytes(new_dir / ".git")) > limit:
        remove(None)
        msg = f"the new clone takes {size} bytes, past SCOPES_GIT_MAX_CLONE_BYTES ({limit} bytes)"
        raise CloneTooLargeError(msg)
    try:
        repo = pygit2.Repository(os.fspath(new_dir))
        try:
            repo.remotes.set_url(remote, stored_remote_url(url))
        finally:
            repo.free()
        (new_dir / ".git" / "FETCH_HEAD").touch()
        write_clone_id_marker(new_dir / ".git", repo_path.name)
        if replace:
            return _swap_in(new_dir, repo_path)
        new_dir.rename(repo_path)
    except (OSError, pygit2.GitError) as e:
        remove(None)
        raise GitCliLocalError(
            128, f"fatal: could not put the clone in place at '{repo_path}': {e}"
        ) from None
    return None


def _swap_in(new_dir: Path, repo_path: Path) -> Path | None:
    """Rename ``new_dir`` to ``repo_path``, and the clone there out of its way; return where to.

    None when no clone was there any more.

    That name is one of a clone being made: a policy request that comes between the two renames is
    held as for any clone under way (clone_under_way), and the sweep removes the old clone if this
    process dies.

    Raises:
        OSError: one of them could not be renamed; the clone that was there is there again.
    """
    replaced = _name_beside(repo_path)
    try:
        repo_path.rename(replaced)
    except FileNotFoundError:
        new_dir.rename(repo_path)
        return None
    try:
        new_dir.rename(repo_path)
    except OSError:
        replaced.rename(repo_path)
        raise
    return replaced


def remove_tree(path: Path) -> bool:
    """``shutil.rmtree(path)``; whether ``path`` is gone.

    Logged, never raised.
    """
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("Could not remove {path}: {err!r}", path=path, err=e)
        return False
    return True


def _empty_dir(path: Path) -> bool:
    """Remove what is in the directory ``path``, and keep it; whether it is there and empty.

    Logged, never raised.
    """
    try:
        with os.scandir(path) as entries:
            left = [(Path(e.path), e.is_dir(follow_symlinks=False)) for e in entries]
        for entry, is_dir in left:
            if not is_dir:
                entry.unlink()
            elif not remove_tree(entry):
                return False
    except OSError as e:
        logger.warning("Could not empty {path}: {err!r}", path=path, err=e)
        return False
    return True


def _pack_leftovers(repo_path: Path) -> frozenset[Path]:
    """Return the files a fetch can leave behind in the clone's objects.

    The files a fetch can leave behind in the clone's objects: what it had
    not finished downloading (partial_downloads: a smart fetch's partial
    pack, and what git's dumb HTTP transport keeps of a download to resume
    it), and the ``.keep`` files of packs.

    Raises:
        OSError: a directory of them could not be listed (logged).
    """
    objects_dir = repo_path / ".git" / "objects"
    downloads, listed = partial_downloads(objects_dir)
    if not listed:
        msg = f"could not list every directory of {objects_dir}"
        raise OSError(msg)
    pack_dir = objects_dir / "pack"
    names = file_names(pack_dir)
    if names is None:
        msg = f"could not list {pack_dir}"
        raise OSError(msg)
    keeps = {
        pack_dir / name for name in names if name.startswith("pack-") and name.endswith(".keep")
    }
    return frozenset(downloads).union(keeps)


def _remove_new_pack_leftovers(repo_path: Path, before: frozenset[Path]) -> bool:
    """Remove the objects' leftovers not in ``before``.

    Remove the objects' leftovers (_pack_leftovers) not in ``before``;
    whether all of them are gone.

    They are those of an op that git ended with an error of its own. A
    ``.keep`` stays with a pack that is complete (its .pack and .idx in
    place). For the holder of the clone's lock, once the op's group is
    gone.
    """
    try:
        left = _pack_leftovers(repo_path) - before
    except OSError:
        return False
    complete = True
    for path in sorted(left):
        name = path.name
        if name.startswith("pack-") and name.endswith(".keep"):
            stem = name[: -len(".keep")]
            if (path.parent / f"{stem}.pack").exists() and (path.parent / f"{stem}.idx").exists():
                continue
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning(
                "Could not remove {path}, left by a git fetch that failed: {err!r}",
                path=path,
                err=e,
            )
            complete = False
            continue
        logger.log(
            level_of_a_try(repo_path.name, "INFO"),
            "Removed {path}, left by a git fetch that failed",
            path=path,
        )
    return complete


@dataclass
class _Remote:
    """How git is pointed at a remote, and the secrets to redact from what it prints.

    How git is pointed at a remote: the URL it is given, without the user
    and password; the protocol, host[:port], user and password the credential
    helper gives for an HTTP remote that has them; every secret to redact
    from what git prints; the users that are secrets only as words of their
    own (word_secrets); and the text that holds no credential (kept: the URL,
    its host and its port).
    """

    url: str
    credential: tuple[str, str, str, str] | None = field(default=None, repr=False)
    secrets: list[str] = field(default_factory=list, repr=False)
    word_secrets: list[str] = field(default_factory=list, repr=False)
    kept: list[str] = field(default_factory=list, repr=False)

    @property
    def is_ssh(self) -> bool:
        """Whether git reaches this remote through ssh (_is_ssh_url)."""
        return _is_ssh_url(self.url)

    def redact(self, text: str) -> str:
        """Return ``text`` with every place a secret is replaced by ***.

        ``text`` with every place a secret is replaced by ***, places that
        touch or overlap as one, so that no part of a secret is left.

        Not a place that lies within the URL git is given, its host or
        its port, which hold no credential however much a password reads
        like part of them (``127`` in ``127.0.0.1``); nor a word secret's
        place in the middle of a longer word (a user ``ci`` in
        ``circuit``).
        """
        kept = [
            m.span() for span in set(self.kept) if span for m in re.finditer(re.escape(span), text)
        ]
        places = [p for s in set(self.secrets) if s for p in _places(s, text)]
        places += [
            p
            for s in set(self.word_secrets)
            if s
            for p in _places(s, text)
            if _stands_alone(text, *p)
        ]
        hidden = [False] * len(text)
        for start, end in places:
            if not any(a <= start and end <= b for a, b in kept):
                hidden[start:end] = [True] * (end - start)
        return "".join(
            "***" if hide else "".join(c for _, c in run)
            for hide, run in itertools.groupby(zip(hidden, text, strict=False), key=lambda p: p[0])
        )


def _places(secret: str, text: str) -> list[tuple[int, int]]:
    """Where ``secret`` is in ``text``, overlapping places included."""
    places = []
    start = text.find(secret)
    while start != -1:
        places.append((start, start + len(secret)))
        start = text.find(secret, start + 1)
    return places


def _stands_alone(text: str, start: int, end: int) -> bool:
    """Return whether ``text[start:end]`` is not the middle of a longer word.

    Whether ``text[start:end]`` is not the middle of a longer word: no
    letter or digit runs on into it from either side.
    """
    joined_before = start > 0 and text[start - 1].isalnum() and text[start].isalnum()
    joined_after = end < len(text) and text[end].isalnum() and text[end - 1].isalnum()
    return not joined_before and not joined_after


def _carries_a_credential(component: str) -> bool:
    """Return whether a URL's query string or fragment carries a credential.

    Whether a URL's query string or fragment has a parameter with a value
    whose name is one OPAL's redaction masks (``is_sensitive_name``: GitLab's
    private_token, a name that ends in a secret word such as client_secret or
    X-Amz-Signature, and the like).

    git would hand such a value to its remote helper on its command line,
    send it on every request and print it in its errors. Parameters are
    split on ``&`` and ``;``, as OPAL's redaction splits them.
    """
    for pair in re.split(r"[&;]", component):
        name, _, value = pair.partition("=")
        if value and is_sensitive_name(name):
            return True
    return False


def _path_carries_a_credential(path: str) -> bool:
    """Return whether a URL's path has a ``;name=value`` parameter carrying a credential.

    Whether a URL's path has a ``;name=value`` parameter with a value whose
    name is one OPAL's redaction masks there (redact_url: a name with no
    ``/`` in it); git would treat it as _carries_a_credential says.
    """
    for pair in path.split(";")[1:]:
        name, _, value = pair.partition("=")
        if value and "/" not in name and is_sensitive_name(name):
            return True
    return False


def _is_ssh_url(url: str) -> bool:
    """Return whether git reaches ``url`` through ssh.

    Whether git reaches ``url`` through ssh: an ssh:// URL, or git's
    scp-like ``[user@]host:path`` (a colon before any slash).
    """
    scheme, sep, _ = url.partition("://")
    if sep:
        return scheme.lower() in _SSH_SCHEMES
    colon, slash = url.find(":"), url.find("/")
    return colon > 0 and (slash == -1 or colon < slash)


def _names_a_user(url: str) -> bool:
    """Whether ``url`` names a user (not an empty one).

    An ssh:// URL that does not parse names none: its own check refuses
    it.
    """
    if "://" in url:
        try:
            return bool(urlsplit(url).username)
        except ValueError:
            return False
    return bool(url.partition(":")[0].rpartition("@")[0])


def source_auth_problem(url: str, auth: object) -> str | None:
    """Why ``auth``, a source's auth, cannot be used for ``url``; None when it can.

    A user and password (userpass) only go with an http(s) URL. A token
    (github_token) cannot go with an SSH URL: ssh is given no token, and no
    key either (IdentityFile=none), so such a source never connects. An SSH
    username is used only for an SSH URL that names no user (the URL's user
    wins), and cannot be one ssh, or git, would read as something else: one
    that starts with ``-`` (an option), or holds ``:`` or ``/`` (a host or
    path), ``[`` (git reads the host in brackets after a leading ``[`` or an
    ``@[``, connect.c's host_end), whitespace (more than one word) or a
    character that is not printable.

    An SSH key for a URL that is not an SSH one is not refused, though it is
    not used (ssh_key_unused): such a source syncs a repository that needs no
    key.
    """
    if isinstance(auth, UserPassAuthData):
        scheme, sep, _ = url.partition("://")
        if not (sep and scheme.lower() in _HTTP_SCHEMES):
            return "userpass auth needs an http(s) URL"
        return None
    if isinstance(auth, GitHubTokenAuthData):
        return "github_token auth needs an http(s) URL" if _is_ssh_url(url) else None
    if isinstance(auth, SSHAuthData):
        return _ssh_username_problem(url, auth.username)
    return None


def _ssh_username_problem(url: str, user: str) -> str | None:
    """source_auth_problem for an SSH key whose username is ``user``."""
    if not user or not _is_ssh_url(url) or _names_a_user(url):
        return None
    if user.startswith("-") or any(c in ":/[" or c.isspace() or not c.isprintable() for c in user):
        return (
            "the source's SSH username cannot be given to ssh as it is; "
            "name the user in the URL instead"
        )
    return None


def ssh_key_unused(url: str, auth: object) -> bool:
    """Return whether ``auth`` is an SSH key that ``url`` does not use.

    Whether ``auth``, a source's auth, is an SSH key that ``url`` does not
    use: git reaches a URL that is not an SSH one (_is_ssh_url) without ssh.
    """
    return isinstance(auth, SSHAuthData) and not _is_ssh_url(url)


def source_refusal(source: GitPolicyScopeSource) -> str | None:
    """Why no clone or fetch of ``source`` can ever run; None when one can.

    The checks every clone and fetch makes of the source alone before git
    runs, which no setting and nothing on the network changes: the auth
    suits the URL (source_auth_problem), git can be given the URL without a
    credential on its command line (_remote_for_git: no password in an
    scp-like URL, no credential in the query string, the fragment or a path
    parameter, and a password of a URL that is not http(s) that can be taken
    out of it), no user, password or token holds a newline or a NUL
    (_check_credential), and an SSH URL names a host ssh's host key can be
    recorded under (_check_ssh_host). Each op then refuses the source with
    GitCliRefusedSourceError and the same reason.

    Args:
        source: A scope's policy source.

    Returns:
        Why, as the op's error says it without ``fatal:``; it names no part
        of the URL. None when the source passes these checks.
    """
    try:
        remote = _remote_for_git(source.url, source)
        _check_credential(remote)
        _check_ssh_host(remote)
    except GitCliRefusedSourceError as e:
        return e.stderr_tail.removeprefix("fatal: ")
    return None


def _with_ssh_user(url: str, user: str) -> str:
    """Return ``url``, an SSH one, with ``user`` in it when it names no user.

    ``url``, an SSH one, with ``user`` in it when it names no user (and
    ``user`` is not empty); source_auth_problem refuses a user ssh would read
    as something else first.

    The URL's own user wins. The user goes into the URL, not to ssh's
    ``-l``, which ssh would take over a user the URL names. git
    percent-decodes an ssh:// URL's user, not an scp-like one's.
    """
    if not user or _names_a_user(url):
        return url
    if "://" not in url:
        host, colon, path = url.partition(":")
        return f"{user}@{host.rpartition('@')[2]}{colon}{path}"
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{quote(user, safe='')}@{host}"))


def _remote_for_git(url: str, source: GitPolicyScopeSource) -> _Remote:
    """Split the credentials off ``url`` for git.

    Split the credentials off ``url``: a user and password in an HTTP URL
    first, else the source's token as user ``git`` or its user and password, else the URL's user
    alone with an empty password. An SSH URL that names no user is given the
    source's SSH username.

    The password and the token are secrets to redact, and so is the user of
    an HTTP URL whose password is ``x-oauth-basic`` (the user is then the
    token). The user of an HTTP URL with no password, which can be a token,
    is redacted where it is a word of its own. Not the user of a URL with
    another password, nor ``git``, nor the source's own user.

    Raises:
        GitCliRefusedSourceError: a URL git cannot be given without a
            credential on its command line: one that does not parse, an
            scp-like one with a password, one with a credential in its
            query string, fragment or path, or a non-HTTP one whose user, which
            stays in it, holds the password. Or a source whose auth cannot
            be used: a user and password for a URL that is not http(s), a
            token for an SSH URL, or an SSH username ssh would read as
            something else.
    """
    parts, port_number = _url_for_git(url, source)
    remote = _Remote(url)
    scheme = parts.scheme.lower()
    host = parts.netloc.rpartition("@")[2]
    username_password = _take_url_credential(remote, parts, scheme, host)
    if username_password is None and scheme in _HTTP_SCHEMES:
        username_password = _http_credential(remote, source, parts.username)
    if username_password is not None:
        # Basic credentials, should a server echo the header back.
        encoded = base64.b64encode(":".join(username_password).encode()).decode()
        remote.secrets.append(encoded)
        username, secret = username_password
        remote.credential = (scheme, host, username, secret)
    if isinstance(source.auth, SSHAuthData) and remote.is_ssh:
        remote.url = _with_ssh_user(remote.url, source.auth.username)
    port = str(port_number) if port_number is not None else ""
    remote.kept = [remote.url, host, parts.hostname or "", port]
    return remote


def _url_for_git(url: str, source: GitPolicyScopeSource) -> tuple[SplitResult, int | None]:
    """Return ``url`` split, and its port, once it is one git may be given (_remote_for_git).

    Raises:
        GitCliRefusedSourceError: as _remote_for_git says.
    """
    problem = source_auth_problem(url, source.auth)
    if problem is not None:
        raise GitCliRefusedSourceError(128, f"fatal: {problem}")
    if "://" not in url and "@" in url:
        userinfo = url.split("@", 1)[0]
        if ":" in userinfo and "/" not in userinfo:
            raise GitCliRefusedSourceError(
                128,
                "fatal: an scp-like URL with a password cannot be given to git; use an SSH key",
            )
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise GitCliRefusedSourceError(128, "fatal: the source's URL does not parse") from None
    if (
        _path_carries_a_credential(parts.path)
        or _carries_a_credential(parts.query)
        or _carries_a_credential(parts.fragment)
    ):
        raise GitCliRefusedSourceError(
            128,
            "fatal: the source's URL carries a credential in its query string, "
            "fragment or path; use the source's token auth instead",
        )
    return parts, port


def _given(value: str | None) -> TypeIs[str]:
    """Whether a URL's user or password is there and not empty."""
    return value is not None and value != ""


def _take_url_credential(
    remote: _Remote, parts: SplitResult, scheme: str, host: str
) -> tuple[str, str] | None:
    """Take the user and password out of the URL of ``remote`` (_remote_for_git).

    The secrets among them are added to the remote's. Returns the user and
    password for the credential helper: an http(s) URL's, when it has a
    password; None otherwise.

    Raises:
        GitCliRefusedSourceError: a URL that is not http(s) whose user holds
            the password.
    """
    user, password = parts.username, parts.password
    if user is None and password is None:
        return None
    passwords = {password, unquote(password)} if _given(password) else set()
    remote.secrets += passwords
    if scheme in _HTTP_SCHEMES and _given(user) and unquote(user) != "git":
        users = {user, unquote(user)}
        if not _given(password):
            remote.word_secrets += users
        elif unquote(password).lower() == _PASSWORD_OF_A_TOKEN_USER:
            remote.secrets += users
    if scheme in _HTTP_SCHEMES:
        remote.url = urlunsplit(parts._replace(netloc=host))
        if password is not None:
            return (unquote(user or ""), unquote(password))
        return None
    if password is not None:
        # An SSH URL's password is no use to ssh: keep only the user,
        # unless it holds the password.
        netloc = f"{user}@{host}" if _given(user) else host
        remote.url = urlunsplit(parts._replace(netloc=netloc))
        users = {user, unquote(user)} if _given(user) else set()
        if any(p in u for p in passwords for u in users):
            raise GitCliRefusedSourceError(
                128,
                "fatal: the password cannot be taken out of the source's URL, as its user "
                "holds it: remove the password, which git does not use for a URL that is "
                "not http(s)",
            )
    return None


def _http_credential(
    remote: _Remote, source: GitPolicyScopeSource, user: str | None
) -> tuple[str, str] | None:
    """Return the user and password for an http(s) URL that has no password.

    The source's token (as user ``git``) or its user and password, whose
    secret is added to the remote's; else the URL's ``user`` alone (a token
    as the user, say), sent with an empty password; None without either.
    """
    if isinstance(source.auth, GitHubTokenAuthData):
        credential = ("git", source.auth.token)
    elif isinstance(source.auth, UserPassAuthData):
        credential = (source.auth.username, source.auth.password)
    elif user is not None:
        return (unquote(user), "")
    else:
        return None
    remote.secrets.append(credential[1])
    return credential


def _ssh_host_key_options(remote: _Remote, record: Path) -> list[str]:
    """Return the host-key options of ssh.

    The host-key options of ssh: verified against SCOPES_GIT_SSH_KNOWN_HOSTS
    when it is set (and never written to), else trusted on first use, with
    ``record`` (the host's host_key_record) as the known hosts, and the
    keys trusted_known_hosts lists as given.

    Raises:
        GitCliLocalError: the known_hosts file cannot be read, for an SSH
            remote.
    """
    path = known_hosts_file()
    if path is None:
        trusted = trusted_known_hosts() or os.devnull
        return [
            *_SSH_HOST_KEYS_ON_FIRST_USE,
            "-o",
            f"GlobalKnownHostsFile={trusted}",
            "-o",
            f"UserKnownHostsFile={record}",
        ]
    if remote.is_ssh:
        problem = _known_hosts_problem(path)
        if problem is not None:
            raise GitCliLocalError(128, f"fatal: {problem}")
    return [
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={path}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "UpdateHostKeys=no",
    ]


def _record_for(remote: _Remote, repo_path: Path) -> Path:
    """Return the host_key_record ssh is given for an op on the clone at ``repo_path``.

    The host_key_record ssh is given for an op on the clone at ``repo_path``
    through ``remote`` (whose URL git connects to); /dev/null for a remote git
    does not reach through ssh.

    Raises:
        GitCliRefusedSourceError: git would reach the remote through ssh,
            but its URL names no host this can tell.
    """
    _check_ssh_host(remote)
    host_port = ssh_host_port(remote.url)
    if host_port is None:
        return Path(os.devnull)
    return host_key_record(Path(repo_path).parent, *host_port)


def _check_ssh_host(remote: _Remote) -> None:
    """Refuse a remote git reaches through ssh whose host ssh_host_port cannot tell.

    Its host key could be recorded under no host (host_key_record).

    Raises:
        GitCliRefusedSourceError: git would reach the remote through ssh,
            but its URL names no host this can tell.
    """
    if remote.is_ssh and ssh_host_port(remote.url) is None:
        raise GitCliRefusedSourceError(
            128,
            "fatal: the SSH host of the source's URL cannot be told: write it as "
            "ssh://[user@]host[:port]/path or [user@]host:path",
        )


def _safe_directories() -> list[str]:
    """Return safe.directory in the system, XDG and global git config.

    safe.directory in the system, XDG and global git config, in that order,
    as pygit2 reads them for its own check of a clone's owner (its search
    paths: /etc, ~/.config/git and ~).

    git here reads none of those configs, so these values are given to
    it with the op's own config, where git 2.38 and later honour them. A
    config that is not there or cannot be read gives none.
    """
    found: list[str] = []
    for open_config in (
        pygit2.Config.get_system_config,
        pygit2.Config.get_xdg_config,
        pygit2.Config.get_global_config,
    ):
        try:
            values = open_config().get_multivar("safe.directory")
            # pygit2 gives None for a safe.directory with no value, which git
            # reads as an empty one: it clears the values before it.
            found += [value or "" for value in values]
        except OSError, pygit2.GitError:
            continue
    return found


def _allowed_protocols(source: GitPolicyScopeSource) -> str:
    """Return GIT_ALLOW_PROTOCOL for an op on ``source``.

    GIT_ALLOW_PROTOCOL for an op on ``source``: the remote transports, and
    file only for a source that may be local (SCOPES_GIT_ALLOW_LOCAL_SOURCES
    on, or POLICY_REPO_URL's default scope).
    """
    if local_source_allowed(source.url):
        return f"{_REMOTE_PROTOCOLS}:file"
    return _REMOTE_PROTOCOLS


def _isolated_env() -> dict[str, str]:
    """Return the environment git gets whatever the op.

    The environment git gets whatever the op: no system or global git
    config (they would bring hooks, helpers, headers and proxies to every
    op; their safe.directory is given to git in _git_env), only the
    transports of _REMOTE_PROTOCOLS (file too, which _git_env adds for a
    source that may be local), the CA settings OpenSSL would use,
    nss_wrapper's variables, and no prompt.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k in _ENV_ALLOWLIST or k.startswith(_ENV_ALLOWED_PREFIX)
    }
    for openssl, git in _CA_ENV:
        value = os.environ.get(openssl, "")
        if git not in env and value:
            env[git] = value
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    # A HOME with nothing in it: libcurl, under git's HTTP transport, would
    # send the credentials ~/.netrc has for the host. ssh takes its home from
    # the user database, not from HOME, and its known_hosts and config here
    # come from settings or flags.
    env["HOME"] = os.devnull
    env["GIT_ALLOW_PROTOCOL"] = _REMOTE_PROTOCOLS
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = shutil.which("false", path=env.get("PATH")) or "/bin/false"
    env["LC_ALL"] = "C"
    return env


@contextmanager
def _git_env(
    source: GitPolicyScopeSource,
    remote: _Remote,
    repo_path: Path,
    pinned: tuple[str, int, list[str]] | None = None,
    *,
    ssh_address: tuple[str, int, str] | None = None,
    redirects_followed: bool = False,
) -> Generator[tuple[dict[str, str], Callable[[str], str]]]:
    """Return the environment of git for one op, and a function that redacts its credentials.

    The environment of git for one op on the clone at ``repo_path``, and a
    function that redacts the op's credentials from text. ``pinned``: the host,
    port and addresses an http(s) source's name was checked at
    (pinned_resolve), which git connects to. ``ssh_address``: the host, port
    and address an ssh source's name was checked at (pinned_connect), which ssh
    connects to, checking the host's key under its name and port.
    ``redirects_followed``: OPAL followed the source's redirects itself
    (_follow_redirects), so git follows none.

    The SSH key file, in a directory of its own, is removed on the way
    out, whatever happened.

    Raises:
        GitCliLocalError: SCOPES_GIT_SSH_KNOWN_HOSTS cannot be read, or the
            key file cannot be written.
        GitCliRefusedSourceError: a user or password holds a newline, which
            git's credential protocol cannot carry, or a NUL, which no
            environment variable can.
    """
    env = _isolated_env()
    env["GIT_ALLOW_PROTOCOL"] = _allowed_protocols(source)
    # A git that runs in no clone (cli_list_branches) would read the config of a
    # repository around the clones' directory.
    env["GIT_CEILING_DIRECTORIES"] = os.fspath(repo_path.parent.parent.absolute())
    config = _git_config(source, remote, pinned, redirects_followed=redirects_followed)
    if remote.credential is not None:
        env.update(zip(CREDENTIAL_ENV, remote.credential, strict=False))
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for i, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value

    def redact(text: str) -> str:
        return redact_sensitive_text(remote.redact(text), source.url)

    ssh = _ssh_command(remote, repo_path, ssh_address)
    key_dir: str | None = None
    key_lock: int | None = None
    try:
        if isinstance(source.auth, SSHAuthData):
            try:
                key_dir, key_lock = _make_key_dir()
                ssh += ["-i", _write_key(key_dir, source.auth.private_key)]
            except OSError as e:
                raise GitCliLocalError(128, f"fatal: cannot write the SSH key file: {e}") from None
        env["GIT_SSH_COMMAND"] = shlex.join(ssh)
        yield env, redact
    finally:
        if key_dir is not None:
            _remove_key_dir(Path(key_dir))
        if key_lock is not None:
            os.close(key_lock)


def _git_config(
    source: GitPolicyScopeSource,
    remote: _Remote,
    pinned: tuple[str, int, list[str]] | None,
    *,
    redirects_followed: bool,
) -> list[tuple[str, str]]:
    """Return the config git is given for one op (_git_env), as (key, value) pairs in order.

    Raises:
        GitCliRefusedSourceError: a user or password holds a newline or a
            NUL.
    """
    # An empty credential.helper first drops every helper of the clone's own
    # config (the system's and the user's are not read): the op's credentials
    # come only from OPAL's own helper. No hook runs, whatever the clone's
    # config says.
    config = [
        ("credential.helper", ""),
        ("credential.useHttpPath", "false"),
        ("core.hooksPath", os.devnull),
        *_HTTP_KEEPALIVE,
    ]
    config += [("safe.directory", path) for path in _safe_directories()]
    if redirects_followed or follow_no_redirects(source.url):
        # The host a redirect leads to need not be in SCOPES_GIT_ALLOWED_HOSTS,
        # nor resolve to an address the check takes.
        config.append(("http.followRedirects", "false"))
    if pinned is not None:
        # The addresses checked, not what the name resolves to when git
        # connects (pinned_resolve gives none to a git that ignores the key).
        host, port, addresses = pinned
        written = ",".join(f"[{a}]" if ":" in a else a for a in addresses)
        config.append(("http.curloptResolve", f"{host}:{port}:{written}"))
    if remote.credential is not None:
        _check_credential(remote)
        config.append(("credential.helper", CREDENTIAL_HELPER))
    return config


def _check_credential(remote: _Remote) -> None:
    """Refuse a credential of ``remote`` that git's credential helper cannot be given.

    git's credential protocol cannot carry a newline, and no environment
    variable can hold a NUL.

    Raises:
        GitCliRefusedSourceError: a user or password holds a newline or a
            NUL.
    """
    if remote.credential is None:
        return
    if any("\n" in part or "\0" in part for part in remote.credential):
        raise GitCliRefusedSourceError(
            128,
            "fatal: a user, password or token with a newline or a NUL cannot be given "
            "to git: take it out of the source's URL or auth",
        )


def _ssh_command(
    remote: _Remote, repo_path: Path, ssh_address: tuple[str, int, str] | None
) -> list[str]:
    """Return the ssh command git runs for an op on the clone at ``repo_path`` (_git_env).

    Raises:
        GitCliLocalError: SCOPES_GIT_SSH_KNOWN_HOSTS cannot be read, for an
            SSH remote.
        GitCliRefusedSourceError: the remote's SSH host cannot be told.
    """
    ssh = [
        "ssh",
        *_SSH_OPTIONS,
        *_ssh_host_key_options(remote, _record_for(remote, repo_path)),
    ]
    if ssh_address is not None:
        host, port, address = ssh_address
        # The name ssh records and looks the host's key up under without
        # HostName: lowercased, with a port other than 22 in brackets.
        alias = host if port == _SSH_PORT else f"[{host}]:{port}"
        ssh += [
            "-o",
            f"HostName={address}",
            "-o",
            f"HostKeyAlias={alias}",
            "-o",
            "CheckHostIP=no",
        ]
    return ssh


def _make_key_dir() -> tuple[str, int]:
    """Make a directory for one op's SSH key file, locked.

    A new directory for one op's SSH key file, and an fd holding an flock on
    it, to be closed once the directory is removed: remove_dead_key_dirs
    removes only a key directory whose lock it can take.

    Raises:
        OSError: the directory cannot be made or locked.
    """
    path = tempfile.mkdtemp(prefix=f"{_KEY_DIR_PREFIX}{os.getpid()}-", dir=_key_dir_parent())
    try:
        return path, _lock_key_dir(path)
    except BaseException:
        _remove_key_dir(Path(path))
        raise


def _lock_key_dir(path: str) -> int:
    """An fd holding an flock on the key directory ``path``.

    Raises:
        BlockingIOError: another fd holds it, in this process or any
            other.
        OSError: it cannot be opened or locked.
    """
    flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _key_dir_parent() -> str:
    """Return where SSH key files go.

    Where SSH key files go: /dev/shm (memory) where it is a writable
    directory, else the temp dir.
    """
    if Path(_SHM).is_dir() and os.access(_SHM, os.W_OK | os.X_OK):
        return _SHM
    return tempfile.gettempdir()


def _remove_key_dir(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.error(  # noqa: TRY400  # can repeat at each op of an SSH source: one line
            "Could not remove {path}, which holds SSH key material: {err!r}",
            path=path,
            err=e,
        )


def remove_dead_key_dirs() -> None:
    """Remove the SSH key directories this user's dead processes left.

    Remove the SSH key directories of this user's processes that died before
    removing them: those whose lock (_make_key_dir) no process holds.

    The lock, not the pid in the name, says whether one is in use: after
    a container restart in the same pod, /dev/shm is still there and the
    new container's processes have the old ones' pids, and a container
    that shares /dev/shm cannot see this one's pids. A directory that
    holds no key file yet and is younger than _KEY_DIR_SETUP_SECONDS is
    left alone, lock or no lock: its op may not have taken the lock yet,
    and the sweep would take it first and remove the directory under the
    op. With no key in it, nothing secret waits for a later sweep. Never
    raises.
    """
    for parent in {_SHM, tempfile.gettempdir()}:
        try:
            with os.scandir(parent) as entries:
                found = [
                    e.path
                    for e in entries
                    if _KEY_DIR_RE.match(e.name)
                    and e.is_dir(follow_symlinks=False)
                    and e.stat(follow_symlinks=False).st_uid == os.getuid()
                ]
        except OSError:
            continue
        for path in found:
            if _key_dir_being_set_up(path):
                continue
            try:
                fd = _lock_key_dir(path)
            except BlockingIOError, FileNotFoundError:
                continue  # an op under way holds it, or it is gone meanwhile
            except OSError as e:
                logger.warning(
                    "Could not lock {path} to tell whether a live process uses "
                    "it; leaving it: {err!r}",
                    path=path,
                    err=e,
                )
                continue
            try:
                _remove_key_dir(Path(path))
            finally:
                os.close(fd)


def _key_dir_being_set_up(path: str) -> bool:
    """Return whether the key directory ``path`` is still being set up.

    Whether the key directory ``path`` holds no key file and was made less
    than _KEY_DIR_SETUP_SECONDS ago (False once it is gone).
    """
    try:
        made = os.lstat(path).st_mtime
    except OSError:
        return False
    if os.path.lexists(Path(path) / _KEY_FILE):
        return False
    return time.time() - made < _KEY_DIR_SETUP_SECONDS


def _write_key(key_dir: str, private_key: str) -> str:
    """Write ``private_key`` to a new 0600 file in ``key_dir``; its path.

    OpenSSH refuses a key whose last line has no newline, which a stored
    key may lack, so one is added.
    """
    path = str(Path(key_dir) / _KEY_FILE)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(private_key if private_key.endswith("\n") else private_key + "\n")
    return path


# --- git's process group ------------------------------------------------------


class _PipeReader:
    """Reads one of sh's pipes to its end on the event loop.

    The read end (``fd``, this module's own) is the reader's once it is
    made (the caller's still, should making it raise), and is closed once
    read, or by ``close``; ``done`` then holds what was read, only its last
    ``keep`` bytes when given (``trimmed``: some came before them).
    """

    def __init__(self, fd: int, keep: int | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        self._fd: int | None = fd
        self._keep = keep
        self._data = bytearray()
        self.trimmed = False
        self.done: asyncio.Future[bytes] = self._loop.create_future()
        os.set_blocking(fd, False)
        self._loop.add_reader(fd, self._read)

    def _read(self) -> None:
        if self._fd is None:
            msg = "a pipe reader read after it was closed"
            raise AssertionError(msg)
        try:
            chunk = os.read(self._fd, 65536)
        except BlockingIOError, InterruptedError:
            return
        except OSError as e:
            logger.warning("Could not read from the sh git runs under: {err!r}", err=e)
            chunk = b""
        if not chunk:
            self.close()
            return
        self._data += chunk
        if self._keep is not None and len(self._data) > self._keep:
            del self._data[: -self._keep]
            self.trimmed = True

    def close(self) -> None:
        """Stop reading and close the fd.

        Stop reading and close the fd; ``done`` gets what was read so far,
        whatever the close raises.
        """
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            self._loop.remove_reader(fd)
            os.close(fd)
        finally:
            if not self.done.done():
                self.done.set_result(bytes(self._data))


class _Group:
    """One op's git, run under sh in a process group of its own.

    One op's git, run under sh in a process group of its own, with what
    reads sh's pipes and reaps it.

    The group is gone once sh is reaped (or the wait for it failed, and the
    group was killed), both of its pipes are closed, and no member that is
    not a zombie is left: a member can close stderr and run on (the pipes
    alone would miss it), and a zombie keeps its group id in use while it
    waits for pid 1 to reap it (the group alone would wait for that).
    """

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        reaper: _Reaper,
        stdin: int,
        status: _PipeReader,
        stderr: _PipeReader,
    ) -> None:
        self._proc = proc
        self._stdin: int | None = stdin
        self._status = status
        self._stderr = stderr
        self._reaper = reaper
        # Done once sh is reaped, or once the wait for it failed.
        self._reaped = reaper.reaped
        self._empty = False

    @property
    def pid(self) -> int:
        return self._proc.pid

    def wait_error(self) -> BaseException | None:
        """What the reaper's wait for sh failed with; None while it waits, and once sh is reaped."""
        if not self._reaped.done():
            return None
        return self._reaped.result()

    async def wait(
        self,
        timeout: float | None,  # noqa: ASYNC109  # False at the deadline, the group left as it is
    ) -> bool:
        """Wait up to ``timeout`` seconds (None: no limit); whether the group is gone."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        def _left() -> float | None:
            return None if deadline is None else max(0.0, deadline - loop.time())

        done, _ = await asyncio.wait({self._reaped}, timeout=_left())
        if not done:
            return False
        if self.wait_error() is not None:
            # sh could not be waited for, so whether it and git are done is
            # not known: what is left of the group, sh included, is killed
            # here. sh's watchdog would not do for it: on macOS its kill
            # reaches neither sh, which is older than the watchdog, nor a git
            # that sh has yet to start. sh is not reaped, so its pid still
            # names the group.
            self.signal(signal.SIGKILL)
        # sh is reaped only once git is done (it outlives a stop's SIGTERM),
        # unless something killed sh alone. Its watchdog then kills what is
        # left of the group as its stdin closes. Not before: a member that
        # outlives sh holds sh's stderr, whose end would not come while the
        # watchdog lives.
        self.close_stdin()
        _, pending = await asyncio.wait({self._status.done, self._stderr.done}, timeout=_left())
        if pending:
            return False
        while not self._empty:
            if not live_members(self._proc.pid):
                self._empty = True
                break
            if deadline is not None and loop.time() >= deadline:
                return False
            await asyncio.sleep(_GROUP_POLL_SECONDS)
        return True

    def signal(self, sig: int) -> None:
        # The group's id is sh's pid, and its session's (start_new_session):
        # the kernel does not hand that id out again while any process of the
        # session is left, so until the group is seen empty it names this
        # group only.
        if self._empty:
            return
        try:
            os.killpg(self._proc.pid, sig)
        except ProcessLookupError:
            self._empty = True
        except PermissionError as e:
            if EPERM_MEANS_NO_LIVE_MEMBER:
                self._empty = True
                return
            # A member this process may not signal: the wait for the group
            # goes on by /proc (live_members).
            logger.warning(
                "Could not signal git's process group {pgid}: {err!r}",
                pgid=self._proc.pid,
                err=e,
            )

    def close_stdin(self) -> None:
        """Close sh's stdin: its watchdog, if it is still there, kills the group."""
        stdin, self._stdin = self._stdin, None
        if stdin is not None:
            os.close(stdin)

    def abandon(self) -> None:
        """Let go of sh's pipes and stop watching sh as the event loop ends.

        The event loop is ending: close sh's pipes, and stop watching sh,
        while the loop still runs. Left to the garbage collector, their
        readers would be removed from a closed loop, which raises. sh is
        reaped all the same (_Reaper.abandon).
        """
        self.close_stdin()
        self._status.close()
        self._stderr.close()
        self._reaper.abandon()

    def status(self) -> int | None:
        """Return the exit status of git as sh reported it.

        The exit status of git as sh reported it; None when sh reported none
        (it was killed first).
        """
        try:
            return int(self._status.done.result().strip())
        except asyncio.CancelledError, asyncio.InvalidStateError, ValueError:
            return None

    def stderr_tail(self, redact: Callable[[str], str]) -> str:
        """Return the end of git's stderr, redacted.

        The end of git's stderr, ``redact``-ed before it is cut, so that no
        part of a secret the cut goes through is left, and without ssh's note
        of a host key it recorded.
        """
        try:
            raw = self._stderr.done.result()
        except asyncio.CancelledError, asyncio.InvalidStateError:
            return ""
        text = redact(raw.decode("utf-8", "replace"))
        if self._stderr.trimmed:
            # What was kept starts in the middle of a line, maybe of a secret
            # (git is given none with a newline): that line goes.
            text = text.partition("\n")[2]
        text = _SSH_HOST_KEY_ADDED.sub("", text)
        return text.strip()[-_STDERR_TAIL_CHARS:]


def _readers(status_read: int, stderr_read: int) -> tuple[_PipeReader, _PipeReader]:
    """Return readers of sh's stdout and stderr.

    Readers of sh's stdout (git's status, as sh reports it) and stderr;
    should either fail to be made, both fds are closed.
    """
    try:
        status = _PipeReader(status_read)
    except BaseException:
        os.close(status_read)
        os.close(stderr_read)
        raise
    try:
        return status, _PipeReader(stderr_read, keep=_STDERR_TAIL_CHARS * 4)
    except BaseException:
        status.close()
        os.close(stderr_read)
        raise


async def _run_git(
    args: list[str],
    *,
    env: dict[str, str],
    timeout: float,  # noqa: ASYNC109  # git's group is stopped at it; tests stub this
    redact: Callable[[str], str],
    op: _Op,
    on_started: Callable[[], None] | None = None,
) -> None:
    """Run ``git <args>`` in a process group of its own that holds the op's clone lock.

    Run ``git <args>`` in a process group of its own that holds the op's
    clone lock; return once git exited 0 and the group is gone, with the op
    still to finish. ``on_started`` is called as git's group starts, which
    ``timeout`` counts from; one that raises stops it. A git that can start
    over (_Op.clean_to_start_over) and is not done within its first try
    (first_try_seconds) is stopped, and git runs once more, with the whole
    ``timeout``.

    Every other outcome, but the status the op is held at (_Op.held_at),
    finishes the op (removes what git left, releases the lock, calls
    on_gone) once the group is gone, which for a stop (timeout,
    cancellation) or a member that outlives SIGKILL can be after this
    raised. The stop runs to its end even when the caller is cancelled
    again meanwhile.
    """
    git = shutil.which("git", path=env.get("PATH"))
    if git is None:
        await op.not_started()
        raise GitCliLocalError(127, "git not found on PATH")
    if op.lock_fd is None:
        msg = f"git {op.what} started without its clone's lock"
        raise AssertionError(msg)
    # Read before git starts, however long the read takes: git never runs
    # without its timeout or the watch, and the op's lock keeps the clone as
    # it is meanwhile.
    try:
        watch = await _read_disk_watch(op)
    except BaseException:
        await op.not_started()
        raise
    start = functools.partial(
        _start_group, [git, *args], env=env, redact=redact, op=op, lock_fd=op.lock_fd
    )
    wait = functools.partial(_wait_for_group, op=op, watch=watch, on_started=on_started)
    group = await start()
    first_try = None if op.clean_to_start_over is None else first_try_seconds(timeout)
    if first_try is not None:
        if await wait(group, limit=first_try, start_over=True):
            await _end_git_op(group, op, redact)
            return
        logger.log(
            op.level("INFO"),
            "git {what} was not done after {first_try:g}s, its first try: stopped, and starting "
            "over on a new connection, with {timeout:g}s",
            what=op.what,
            first_try=first_try,
            timeout=timeout,
        )
        metrics.increment(
            "opal_server.scopes.git_ops_started_over", tags={"op": op.what.partition(" ")[0]}
        )
        op.first_try = first_try
        started = time.monotonic()
        group = await start()
        await wait(group, limit=_timeout_or_none(timeout))
        await _end_git_op(group, op, redact)
        logger.info(
            "git {what} was done {seconds:.1f}s after it started over",
            what=op.what,
            seconds=time.monotonic() - started,
        )
        return
    await wait(group, limit=_timeout_or_none(timeout))
    await _end_git_op(group, op, redact)


def _sh_pipes() -> list[int]:
    """Return the ends of sh's three pipes: stdin's, stdout's and stderr's, read end first.

    Raises:
        OSError: a pipe could not be made; the ends made are closed.
    """
    fds: list[int] = []
    try:
        for _ in range(3):
            fds.extend(os.pipe())
    except OSError:
        for fd in fds:
            os.close(fd)
        raise
    return fds


def _list_script(fd: int) -> str:
    """_STATUS_SCRIPT with git's stdout going to ``fd``, a file sh is handed.

    /dev/fd, as sh takes no fd over 9 after ``>&``. git's write past
    MAX_BRANCH_LIST_BYTES fails, and git with it: ulimit sets the limit, and the
    ignored SIGXFSZ keeps it from killing git with a core dump, whose memory
    holds the credentials. A shell whose ulimit counts in blocks of 1024 bytes
    allows twice as much, which the reader refuses (_ListFile.read).
    """
    return (
        f"{WATCHDOG_SCRIPT}trap '' XFSZ; ulimit -f {MAX_BRANCH_LIST_BYTES // 512}; "
        f'"$@" >/dev/fd/{fd}{_REPORT_STATUS}'
    )


async def _start_group(
    command: list[str],
    *,
    env: dict[str, str],
    redact: Callable[[str], str],
    op: _Op,
    lock_fd: int,
) -> _Group:
    """Start ``command`` (git and its args) under sh, in a process group of its own (_run_git).

    sh is handed ``lock_fd``, the op's clone lock, and the op's file for git's
    stdout if it has one. A start that fails before
    sh runs tells the op it never started; one that fails once sh may run
    finishes the op once the lock is free (_Op.finish_once_unlocked).

    Raises:
        GitCliLocalError: a pipe, sh, or what reaps sh could not be made.
    """
    # sh's pipes are this module's own: sh is started with subprocess.Popen
    # (see below), which is given their ends as they are.
    try:
        fds = _sh_pipes()
    except OSError as e:
        await op.not_started()
        raise GitCliLocalError(127, f"could not start git: {e}") from None
    watched, watching, status_read, status_write, stderr_read, stderr_write = fds
    script, handed = _STATUS_SCRIPT, (lock_fd,)
    if op.stdout_fd is not None:
        script, handed = _list_script(op.stdout_fd), (lock_fd, op.stdout_fd)
    # sh's pipes are read from before sh starts: nothing is left to fail
    # between its start and its group's stop.
    try:
        status, stderr = _readers(status_read, stderr_read)
    except BaseException as e:
        for fd in (watched, watching, status_write, stderr_write):
            os.close(fd)
        await op.not_started()
        if isinstance(e, OSError):
            raise GitCliLocalError(127, f"could not start git: {e}") from None
        raise
    # sh is started with subprocess.Popen, on the loop's thread and not with
    # the event loop's subprocess_exec: CPython starts it with vfork (Linux),
    # whose cost does not grow with the memory the worker holds, and runs no
    # at-fork hook (there is no preexec_fn). uvloop's subprocess_exec, which
    # the server's workers run, forks the whole worker and runs every at-fork
    # hook of the process with the loop held (an APM tracer's stop and
    # restart of its threads, a metrics client's flush): 20-50 ms per op in
    # a worker of 1-2 GiB. _Reaper reaps sh.
    #
    # Should the start fail once sh runs (nothing can reap it), the clone's
    # lock, which every member that can write in the clone holds (all but
    # ssh), says when the group is gone: sh's watchdog kills it as its stdin
    # closes, and sh is reaped then.
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(  # noqa: ASYNC220, S603  # on purpose, see above; no shell
            [SH, "-c", script, "sh", *command],
            stdin=watched,
            stdout=status_write,
            stderr=stderr_write,
            env=env,
            start_new_session=True,
            pass_fds=handed,
        )
        reaper = _Reaper(proc)
    except BaseException as e:
        os.close(watching)
        status.close()
        stderr.close()
        _keep(op.finish_once_unlocked())
        if proc is not None:
            _keep(_reap_once_gone(proc))
        if isinstance(e, OSError):
            raise GitCliLocalError(127, redact(f"could not start git: {e}")) from None
        raise
    finally:
        for fd in (watched, status_write, stderr_write):
            os.close(fd)
    return _Group(proc, reaper, watching, status, stderr)


async def _wait_for_group(
    group: _Group,
    op: _Op,
    *,
    limit: float | None,
    watch: _DiskWatch | None,
    on_started: Callable[[], None] | None,
    start_over: bool = False,
) -> bool:
    """Wait for git's group to finish within ``limit`` seconds and the disk limits (_run_git).

    ``on_started`` is called first. Any other end than a finish stops the
    group on a task of its own (_background_stop).

    Returns:
        True once the group finished. False, with ``start_over`` alone, when it ran past
        ``limit`` and the op is ready for another git (_stop_to_start_over).

    Raises:
        GitCliTimeoutError: the group ran past ``limit``.
        CloneTooLargeError: as _DiskWatch.problem says.
        LowDiskSpaceError: as _DiskWatch.problem says.
    """
    try:
        if on_started is not None:
            on_started()
        finished, past_a_limit = await _wait_within_disk_limits(group, limit, watch)
    except BaseException:
        await asyncio.shield(_background_stop(group, op))
        raise
    if past_a_limit is not None:
        await asyncio.shield(_background_stop(group, op))
        raise past_a_limit
    if finished:
        return True
    if not start_over:
        await asyncio.shield(_background_stop(group, op))
    elif await _stop_to_start_over(group, op):
        return False
    earlier = "" if op.first_try is None else f", after a first try of {op.first_try:g}s"
    msg = f"git {op.what} exceeded {limit}s{earlier}"
    raise GitCliTimeoutError(msg)


async def _stop_to_start_over(group: _Group, op: _Op) -> bool:
    """Stop the group and remove what it left; whether another git of the same op may start.

    The op keeps its clone's lock. False when
    the group outlived SIGKILL (it holds the op's lock as another git would, so
    the lock keeps neither from the other), its stop failed, or some of what git
    left could not be removed: the op then ends as at its timeout. Cancelled, the
    stop goes on, and finishes the op.
    """
    op.starting_over = True
    stopped = _background_stop(group, op)
    try:
        return await asyncio.shield(stopped)
    except BaseException:
        # The stop was over, and had left the op here, as the cancel came.
        if stopped.done() and not stopped.cancelled() and stopped.result():
            await op.finish(succeeded=False, status=None)
        raise
    finally:
        op.starting_over = False


async def _end_git_op(group: _Group, op: _Op, redact: Callable[[str], str]) -> None:
    """Return once git exited 0; else finish the op and raise how git ended (_run_git).

    Raises:
        _OpHeldError: git exited with the status the op is held at; the op is
            not finished.
        GitCliLocalError: sh could not be waited for.
        GitCliError: git exited non-zero, or sh was killed before it said.
    """
    wait_error = group.wait_error()
    if wait_error is not None:
        # The group was killed once sh could not be waited for. Whether git
        # had ended by itself before that, and whether sh lived to report it,
        # is down to the order things happened in: what sh reported is not
        # the op's outcome.
        await op.finish(succeeded=False, status=None)
        raise GitCliLocalError(
            -1,
            f"could not wait for the sh git ran under ({wait_error!r}); what "
            "was left of its process group was killed",
        )
    status = group.status()
    if status == 0:
        return
    if status is not None and status == op.held_at:
        raise _OpHeldError(status, group.stderr_tail(redact))
    # A git killed by a signal OPAL did not send (an OOM kill), or whose sh
    # was, removed none of its locks: they are removed before the lock goes.
    await op.finish(succeeded=False, status=status)
    if status is None:
        raise GitCliError(
            -1,
            "the sh git ran under was killed before it reported git's exit "
            f"status. {group.stderr_tail(redact)}".strip(),
        )
    raise GitCliError(status, group.stderr_tail(redact))


@dataclass
class _DiskWatch:
    """What an op's download is held to while git runs.

    What an op's download is held to while git runs
    (_wait_within_disk_limits), with what the clone held before git started.
    """

    clones_dir: Path
    objects_dir: Path | None
    # SCOPES_GIT_MAX_CLONE_BYTES, and what the clone took on disk before git
    # started (0 without that limit).
    clone_limit: int
    clone_before: int
    # What objects_dir held before git started.
    objects_before: int
    # clone_before comes from the read after the clone's last op, and not from
    # one of its own. What was removed since (a repack removes a file per ref)
    # is still in it.
    before_is_noted: bool = False

    def problem(self) -> Exception | None:
        """Return why the op must be stopped now, or None.

        Why the op must be stopped now: its clone, with what git downloaded
        into objects_dir so far, is past SCOPES_GIT_MAX_CLONE_BYTES
        (CloneTooLargeError), or the clones' filesystem has less free space
        than SCOPES_GIT_MIN_FREE_BYTES, or the clones with that download take
        SCOPES_GIT_MAX_TOTAL_CLONE_BYTES (LowDiskSpaceError); None otherwise.

        Off the event loop: it reads the filesystem.
        """
        grown = max(_objects_bytes(self.objects_dir) - self.objects_before, 0)
        if self._past_clone_limit(grown):
            return CloneTooLargeError(
                f"the clone takes {self.clone_before + grown} bytes with what git "
                "downloaded into it so far, past SCOPES_GIT_MAX_CLONE_BYTES "
                f"({self.clone_limit} bytes); git was stopped"
            )
        problem = low_disk_problem(self.clones_dir) or (
            total_problem(self.clones_dir, grown) if grown else None
        )
        return None if problem is None else LowDiskSpaceError(problem)

    def _past_clone_limit(self, grown: int) -> bool:
        """Whether the clone, ``grown`` by that much, is past SCOPES_GIT_MAX_CLONE_BYTES.

        Git is never stopped for a noted size alone: the clone is read whole first, once.
        """
        if not self.clone_limit or self.clone_before + grown <= self.clone_limit:
            return False
        if self.before_is_noted and self.objects_dir is not None:
            self.clone_before = max(git_dir_bytes(self.objects_dir.parent) - grown, 0)
            self.before_is_noted = False
        return self.clone_before + grown > self.clone_limit


async def _read_disk_watch(op: _Op) -> _DiskWatch | None:
    """Return the op's _DiskWatch, read before git starts.

    The op's _DiskWatch, read before git starts, under the clone's lock: what
    git writes is then all counted, and once. None when there is nothing to
    watch: SCOPES_GIT_MIN_FREE_BYTES off, and neither
    SCOPES_GIT_MAX_TOTAL_CLONE_BYTES nor SCOPES_GIT_MAX_CLONE_BYTES set.

    The clone is read whole here only when no op of this process measured it
    before (measure_clone): otherwise its objects are, and the rest is as
    noted then.
    """
    clone_limit = max_clone_bytes()
    if floor_off() and not max_total_clone_bytes() and not clone_limit:
        return None
    objects_before = await _off_loop(_objects_bytes, op.objects_dir)
    clone_before = 0
    noted = None
    if clone_limit and op.objects_dir is not None:
        git_dir = op.objects_dir.parent
        with _clone_sizes_lock:
            noted = _apart_from_objects.get(_absolute_path(git_dir))
        if noted is None:
            clone_before = await _off_loop(git_dir_bytes, git_dir)
        else:
            clone_before = noted + objects_before
    return _DiskWatch(
        clones_dir=op.repo_path.parent,
        objects_dir=op.objects_dir,
        clone_limit=clone_limit,
        clone_before=clone_before,
        objects_before=objects_before,
        before_is_noted=noted is not None,
    )


async def _wait_within_disk_limits(
    group: _Group, limit: float | None, watch: _DiskWatch | None
) -> tuple[bool, Exception | None]:
    """Wait for the group until it finishes or ``watch`` finds a problem.

    ``group.wait(limit)``, given up once ``watch`` finds a problem (read
    every _DISK_POLL_SECONDS; _DiskWatch.problem): whether the group
    finished, and the error to stop the op with, if the wait was given up.
    """
    if watch is None:
        return await group.wait(limit), None
    waiting = asyncio.ensure_future(group.wait(limit))
    try:
        while True:
            done, _ = await asyncio.wait({waiting}, timeout=_DISK_POLL_SECONDS)
            if done:
                return waiting.result(), None
            problem = await _off_loop(watch.problem)
            if problem is not None:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
                return False, problem
    except BaseException:
        waiting.cancel()
        raise


class _Reaper:
    """Reaps sh and tells the event loop once it has (``reaped``).

    Where the kernel gives a pidfd (Linux), the loop watches sh's: it
    costs the loop nothing until sh exits, and sh is then reaped with a
    waitpid that does not block. Elsewhere (macOS), or where pidfd_open
    fails, a thread of its own waits for sh. A start of that thread can
    hold the loop's thread for tens of milliseconds while other threads
    hold the GIL.

    sh is reaped whatever becomes of the event loop: once the loop ends
    (abandon), a thread waits for it. A child that another reaper took
    first (the gunicorn master's SIGCHLD handler) reads 0, which is why
    git's status is read from sh's stdout. A wait (or a pidfd's poll) that
    fails is logged and ends the wait all the same, ``reaped`` holding its
    error: the op then kills what is left of sh's group and fails as a
    local failure, whatever sh reported (_Group.wait, _run_git).

    Raises:
        OSError: no pidfd could be watched and no thread started (EAGAIN).
    """

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._loop = asyncio.get_running_loop()
        # Done once sh is reaped (None), or once the wait for it failed (the
        # error).
        self.reaped: asyncio.Future[BaseException | None] = self._loop.create_future()
        self._pidfd: int | None = None
        if not self._watch():
            self._wait_on_a_thread()

    def _watch(self) -> bool:
        """Watch sh's pidfd on the loop; whether it is watched (or found reaped already)."""
        pidfd_open = getattr(os, "pidfd_open", None)
        if pidfd_open is None:
            return False
        try:
            pidfd = pidfd_open(self._proc.pid)
        except ProcessLookupError:
            # Gone already: another reaper took it (it reads 0).
            _, error = self._poll()
            self._done(error)
            return True
        except OSError:  # ENOSYS, EPERM (a seccomp filter): a thread instead
            return False
        try:
            self._loop.add_reader(pidfd, self._readable)
        except OSError:  # a loop that cannot poll a pidfd: a thread instead
            os.close(pidfd)
            return False
        except BaseException:
            os.close(pidfd)
            raise
        self._pidfd = pidfd
        return True

    def _readable(self) -> None:
        reaped, error = self._poll()
        if not reaped:
            return
        self._stop_watching()
        self._done(error)

    def _poll(self) -> tuple[bool, Exception | None]:
        """Reap sh if it has exited.

        Reap sh if it has exited: whether it is reaped, or taken for reaped
        as the poll failed (with the error, logged).
        """
        try:
            return self._proc.poll() is not None, None
        except Exception as e:
            logger.exception(
                "Could not reap the sh of git (pid {pid}): {err!r}",
                pid=self._proc.pid,
                err=e,
            )
            return True, e

    def _stop_watching(self) -> None:
        pidfd, self._pidfd = self._pidfd, None
        if pidfd is not None:
            self._loop.remove_reader(pidfd)
            os.close(pidfd)

    def _done(self, error: BaseException | None) -> None:
        if not self.reaped.done():
            self.reaped.set_result(error)

    def _wait_on_a_thread(self) -> None:
        try:
            threading.Thread(
                target=self._wait, name=f"git-sh-{self._proc.pid}", daemon=True
            ).start()
        except RuntimeError as e:  # no thread can be started
            raise OSError(errno.EAGAIN, f"cannot start a thread to reap sh: {e}") from None

    def _wait(self) -> None:
        error: BaseException | None = None
        try:
            self._proc.wait()
        except BaseException as e:
            logger.exception(
                "Could not wait for the sh of git (pid {pid}): {err!r}",
                pid=self._proc.pid,
                err=e,
            )
            error = e
        with suppress(RuntimeError):  # the loop is closed: nothing waits for it
            self._loop.call_soon_threadsafe(self._done, error)

    def abandon(self) -> None:
        """Stop watching sh as the event loop ends, and reap it on a thread.

        The event loop is ending: stop watching sh on it, and have a thread
        reap sh once it exits. Nothing waits for its status any more.
        """
        if self._pidfd is None:
            return
        self._stop_watching()
        reaped, _ = self._poll()
        if not reaped:
            # No thread: sh is left to subprocess's own clean-up at a later start.
            with suppress(OSError):
                self._wait_on_a_thread()


async def _reap_once_gone(proc: subprocess.Popen[bytes]) -> None:
    """Reap a sh whose start was given up on, once its group has ended.

    Reap a sh whose start was given up on, once its watchdog has ended its
    group (as its stdin closes).
    """
    while proc.poll() is None:  # noqa: ASYNC110  # a Popen's exit sets no event to wait on
        await asyncio.sleep(_GROUP_POLL_SECONDS)


def _background_stop(group: _Group, op: _Op) -> asyncio.Future[bool]:
    """Stop the group on a task of its own.

    Stop the group on a task of its own, referenced until it is done; a
    future done once the op is finished (False), or left to start over
    (_Op.starting_over) with what git left removed (True), or once the stop
    is over with a member that outlived SIGKILL (False), when the task
    finishes the op after it exits. Cancelled when the event loop ends first.
    """
    stopped = cast("asyncio.Future[bool]", asyncio.get_running_loop().create_future())

    def _over(stop: asyncio.Task[None]) -> None:
        # Here and not in the task, which the end of the loop can cancel before its
        # first step.
        if not stop.cancelled():
            return
        # The event loop is ending, and will not run the stop to its end: no
        # waiting, then. SIGKILL now, and leave the op recorded in its lock
        # file for the next op on the clone to clean up after.
        group.signal(signal.SIGKILL)
        group.abandon()
        op.abandon()
        if not stopped.done():
            stopped.cancel()

    _keep(_stop_then_finish(group, op, stopped)).add_done_callback(_over)
    return stopped


def _keep(coro: Coroutine[object, object, None]) -> asyncio.Task[None]:
    task = asyncio.ensure_future(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def _left_to_start_over(op: _Op) -> bool:
    """Remove what a stopped git left when another is to start; whether one still may.

    None may once the op was cancelled meanwhile, or when some of what git left could
    not be removed: the op then ends.
    """
    if op.clean_to_start_over is None or not op.starting_over:
        return False
    op.removal = _off_loop(op.clean_to_start_over)
    if not await asyncio.shield(op.removal):
        op.left_behind = True
    return op.starting_over and not op.left_behind


async def _stop_then_finish(group: _Group, op: _Op, stopped: asyncio.Future[bool]) -> None:
    try:
        gone = await _stop(group, op, kill_grace_seconds())
        if gone and await _left_to_start_over(op):
            stopped.set_result(True)
            return
        if not gone:
            stopped.set_result(False)
            await group.wait(None)
            logger.warning("git {what} (pid {pid}) has exited at last", what=op.what, pid=group.pid)
        try:
            await op.finish(succeeded=False, status=None)
        finally:
            if not stopped.done():
                stopped.set_result(False)
    except Exception as e:
        # Anything that broke the stop would leave the op, its clone's
        # lock and its caller waiting for good: SIGKILL the group (and close
        # sh's stdin, which nothing else closes now) and finish the op
        # without waiting for the group.
        logger.exception(
            "Stopping git {what} (pid {pid}) failed: {err!r}; sending SIGKILL "
            "and finishing the op without waiting for its process group",
            what=op.what,
            pid=group.pid,
            err=e,
        )
        try:
            group.signal(signal.SIGKILL)
            group.close_stdin()
            await op.finish(succeeded=False, status=None)
        finally:
            if not stopped.done():
                stopped.set_result(False)


async def _stop(group: _Group, op: _Op, grace: float) -> bool:
    """SIGTERM the group, then SIGKILL it if it is still there after ``grace`` seconds.

    SIGTERM the group, then SIGKILL it if it is still there after ``grace``
    seconds (``grace`` 0: SIGKILL at once); whether it is gone within
    KILL_WAIT_SECONDS of the SIGKILL.
    """
    if grace > 0:
        group.signal(signal.SIGTERM)
        if await group.wait(grace):
            logger.log(
                op.level("INFO"),
                "Stopped git {what} (pid {pid}): SIGTERM was enough",
                what=op.what,
                pid=group.pid,
            )
            return True
        logger.log(
            "DEBUG"
            if op.quiet_stop
            else level_once_an_hour(op.repo_path.name, "SIGKILL", "WARNING"),
            "git {what} (pid {pid}) still running {grace}s after SIGTERM; sending SIGKILL",
            what=op.what,
            pid=group.pid,
            grace=grace,
        )
    group.signal(signal.SIGKILL)
    if await group.wait(KILL_WAIT_SECONDS):
        logger.log(
            op.level("INFO"),
            "Stopped git {what} (pid {pid}) with SIGKILL",
            what=op.what,
            pid=group.pid,
        )
        return True
    logger.error(
        "git {what} (pid {pid}) still running {secs}s after SIGKILL (stuck in "
        "uninterruptible I/O?); its clone is left alone until it exits",
        what=op.what,
        pid=group.pid,
        secs=KILL_WAIT_SECONDS,
    )
    return False
