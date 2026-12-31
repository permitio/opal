import asyncio
import datetime as dt
import itertools
import math
import os
import time
import weakref
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast, override

import git
from ddtrace.trace import tracer
from opal_common.async_utils import run_sync
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_common.paths import PathUtils
from opal_common.schemas.policy import PolicyUpdateMessage, PolicyUpdateMessageNotification
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.topics.publisher import ScopedServerSideTopicPublisher
from opal_common.topics.utils import policy_topics
from opal_server import source_trouble
from opal_server.backbone import FreezingPubSubEndpoint, PublishFrozenError
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    BranchState,
    ComparedBranch,
    GitConcurrencyLimitExceededError,
    GitPolicyFetcher,
    HostReserveSemaphore,
    PolicyFetcherCallbacks,
    emit_sources_in_backoff,
    fetch_mark_after,
    git_op_in_flight,
    remove_clone_dir_exclusive,
    share_host,
)
from opal_server.policy.watcher.callbacks import (
    create_policy_update,
    create_update_all_directories_in_repo,
    publications_of,
)
from opal_server.scopes.branches import TrackedBranches
from opal_server.scopes.owed import OwedScopes
from opal_server.scopes.owed_fetches import SEARCH_TIME, OwedFetches, WantedCommit
from opal_server.scopes.purge import (
    ScopePurgeCommand,
    confined_clone_path,
    find_scope_sharing_source,
)
from opal_server.scopes.readiness import required_clones, warn_unmatched_required_repos
from opal_server.scopes.record_encryption import ScopeRecordError
from opal_server.scopes.refused import RefusedScopes, can_be_served
from opal_server.scopes.scope_repository import (
    Scope,
    ScopeNotFoundError,
    ScopeRepository,
)
from opal_server.scopes.source_changes import filters_fingerprint
from opal_server.scopes.source_url import (
    ALLOW_PRIVATE_ADDRESSES_SETTING,
    ALLOWED_HOSTS_SETTING,
    source_host,
)
from opal_server.source_trouble import TroubleKind
from pydantic import BaseModel, Field, ValidationError, field_validator

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Collection,
        Generator,
        Iterable,
        Mapping,
        Sequence,
    )
    from contextlib import AbstractAsyncContextManager

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_common.git_utils.commit_viewer import VersionedFile
    from opal_common.schemas.policy import PolicyBundle
    from opal_server.scopes.policy_copies import PolicyCopies
    from opal_server.scopes.remote_check import CheckedClone, RemoteCheck
    from opal_server.scopes.source_changes import SourceChanges

# How many of one clone's scopes a sync pass, or a run of what is owed
# (tell_owed_scopes), syncs at once, in the clone's one slot. They take its
# lock_source one at a time, in the order of asking, so a fetch that waits for it
# lets through those in line before it and no more: while a clone is fetched
# again and again, this many of its scopes are told between two fetches. And a
# refresh waits for this many. Not a setting.
_SCOPES_IN_FLIGHT_PER_CLONE = 64

# How many of those read their records from the store at once. A leader runs at
# most a poll, a pass of every scope and a run of what is owed side by side, so
# the Redis connections that these reads take stay at about three times this many
# times SCOPES_GIT_MAX_WORKERS, the setting that bounds them.
_RECORDS_READ_AT_ONCE_PER_CLONE = 8

# The most scopes a branch may have for a fetch to have them told next to a pass of
# every scope that runs (_owe_scopes_behind).
_FEW_SCOPES = 8

# How many scopes' clients are told at once that there is a copy (_tell_of_copy).
_COPY_NOTICES_AT_ONCE = 8

# For a read that is not one of many.
_NO_LIMIT = nullcontext()

# How old the last read of every stored scope is when a periodic pass, which
# reads only the scopes it polls, makes one again. Every PUT and DELETE reaches
# each leader as a message, so this is for one that got lost: a scope that the
# leader does not know is polled from then on, the clients of one that changed
# are told, and what the leader keeps of a deleted one goes.
_READ_ALL_SECONDS = 600.0

# How many scopes are put on the owed list before the event loop gets a turn: one
# branch can have very many.
_OWED_AT_ONCE = 1000

# How many records that cannot be read _stored_scope_on passes over for a good one.
_BAD_RECORDS = 20

# Called once a sync pass has fetched every clone, as far as its host answered: with when
# the pass began (epoch seconds), and the branches that stored scopes are on, by source id.
type OnFetched = Callable[[float, Mapping[str, Collection[str]]], Awaitable[None]]


def _scope_hosts(scope: Scope) -> tuple[str, ...]:
    """The host a sync pass takes a scope's slot for.

    The host a sync pass takes a scope's slot for (share_host), before
    any lookup: its source's host name, or none.
    """
    host = share_host(scope.policy.url)
    return () if host is None else (host,)


def is_rego_source_file(f: VersionedFile, extensions: list[str] | None = None) -> bool:
    """Filters only rego files or data.json files.

    Args:
        f: The file to check.
        extensions: The file extensions of policy files; .rego and .json
            when None.

    Returns:
        Whether ``f`` has one of ``extensions``, and when it is a .json
        file, whether it is a data.json file.
    """
    rego_suffix = ".rego"
    json_suffix = ".json"
    opa_json = "data.json"

    if extensions is None:
        extensions = [rego_suffix, json_suffix]
    if json_suffix in extensions and f.path.suffix == json_suffix:
        return f.path.name == opa_json
    return f.path.suffix in extensions


# Change notifications are built on a pool of their own, of a few threads. On
# the loop's default executor a pass's builds (SCOPES_GIT_MAX_WORKERS clones at
# once) queued policy bundle requests behind them and took the GIL from them:
# in a cold pass of 2,000 scopes, bundles took p50 63-78 ms there against 28
# ms with the builds on the loop, and 32 ms with 2 threads of their own (62 ms
# with 20). The pool has a thread per CPU the process may run on, from 2 to 8.
# A clone's builds run one at a time (its scopes' syncs hold its lock_source
# while their notifications are built), so a clone whose builds are slow, a
# huge tree or diff, holds one of the threads; and the clones of one source
# host hold at most SCOPES_GIT_HOST_SHARE of them (_NotificationBuilds), so
# that slow builds of one host never keep every other scope's notification
# waiting.
_NOTIFICATION_BUILD_THREADS_MIN = 2
_NOTIFICATION_BUILD_THREADS_MAX = 8


def _notification_build_threads() -> int:
    """How many threads build change notifications.

    How many threads build change notifications: one per CPU this process
    may run on, at least 2 and at most 8.

    The CPUs are os.process_cpu_count's, which a container's CPU quota
    does not lower; PYTHON_CPU_COUNT sets them, for all of Python.
    """
    cpus = os.process_cpu_count() or 1
    return min(_NOTIFICATION_BUILD_THREADS_MAX, max(_NOTIFICATION_BUILD_THREADS_MIN, cpus))


def _notification_builds_per_host(threads: int) -> int:
    """How many of the ``threads`` one source host's builds may hold.

    How many of the ``threads`` one source host's builds may hold:
    SCOPES_GIT_HOST_SHARE of them, rounded down and at least 1, or all of
    them with a share that sets no limit per host (1 or more, 0 or less, nan
    or inf).
    """
    share = opal_server_config.SCOPES_GIT_HOST_SHARE
    if not 0 < share < 1:
        return threads
    return max(1, math.floor(share * threads))


class _NotificationBuilds:
    """One process's threads for change notification builds, and the slots that hand them out.

    One process's threads for change notification builds, and the slots
    that hand them out (a HostReserveSemaphore per event loop, of a slot per
    thread).

    A build takes a slot before it takes a thread. Once builds of more than
    one source host were asked, one host's builds hold at most
    _notification_builds_per_host of the threads; its further builds wait
    for a slot, holding no thread, and start in the order they asked,
    while the other hosts' builds take the threads left. Until then one
    host's builds may take every thread, as one host's git ops may take
    every git slot (SCOPES_GIT_MAX_WORKERS). A build counts for the host
    name its scope's clones and fetches count for (share_host), as a sync
    pass's slots do: POLICY_REPO_URL's and a local source's count for none,
    and are never held back.
    """

    def __init__(self) -> None:
        self.pid = os.getpid()
        self._threads = _notification_build_threads()
        self._per_host = _notification_builds_per_host(self._threads)
        self.pool = ThreadPoolExecutor(
            max_workers=self._threads, thread_name_prefix="scope-notification"
        )
        self._slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, HostReserveSemaphore] = (
            weakref.WeakKeyDictionary()
        )

    def slots(self) -> HostReserveSemaphore:
        """The running loop's slots for this pool's threads."""
        loop = asyncio.get_running_loop()
        slots = self._slots.get(loop)
        if slots is None:
            slots = HostReserveSemaphore(self._threads, per_host=self._per_host)
            self._slots[loop] = slots
        return slots


_notification_builds: _NotificationBuilds | None = None


def _notification_builds_of_process() -> _NotificationBuilds:
    """This process's threads for change notification builds.

    Made on first use in each process: a pool made before a fork has no
    threads in the child.
    """
    global _notification_builds  # noqa: PLW0603  # per-process state that tests set by name
    if _notification_builds is None or _notification_builds.pid != os.getpid():
        _notification_builds = _NotificationBuilds()
    return _notification_builds


async def _wait_out[T](work: asyncio.Future[T]) -> BaseException | None:
    """Wait until ``work`` is done, whatever cancels come, and return what it raised.

    Wait until ``work`` (on a thread, which no cancel stops) is done,
    whatever cancels come meanwhile, and return what it raised, if anything.
    """
    while not work.done():
        try:
            await asyncio.wait({work})
        except asyncio.CancelledError:
            continue
    return None if work.cancelled() else work.exception()


class NoticeNotSentError(Exception):
    """A scope's clients were not told of a change, or not all of them were."""

    def __init__(self, reason: str, cause: str) -> None:
        """Make the error.

        Args:
            reason: Why, in one word that is the same for every scope it keeps from being told:
                ``clone_unreadable``, ``build_failed``, ``frozen`` or ``publish_failed``.
            cause: What happened, for the log.
        """
        super().__init__(cause)
        self.reason = reason


class _Change(NamedTuple):
    """What a scope's notice is built from: scopes with the same change get the same notice.

    Whatever else the build comes to read of a scope's source (its directories, manifest or
    bundle_ignore) belongs here too: without it one scope's clients would be told of another's
    directories.
    """

    clone: Path
    # None for a notice of every directory of the new head.
    old_head: str | None
    head: str
    notify_all: bool
    extensions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Built:
    """A notice that was built; None when no tracked file changed, so there is nothing to tell."""

    notification: PolicyUpdateMessageNotification | None


class _RecentNotifications:
    """The notices built last, so that a push is compared once for all the scopes on its branch.

    A build that failed or was cancelled is not kept: the next scope's sync builds again. No lock:
    a clone's scopes are told one at a time, under its lock_source.
    """

    _KEPT = 64

    def __init__(self) -> None:
        self._built: OrderedDict[_Change, _Built] = OrderedDict()

    def get(self, change: _Change) -> _Built | None:
        built = self._built.get(change)
        if built is not None:
            self._built.move_to_end(change)
        return built

    def keep(self, change: _Change, built: _Built) -> None:
        self._built[change] = built
        if len(self._built) > self._KEPT:
            self._built.popitem(last=False)


class _KnownCommits:
    """The last commit of each branch that this server announced to the others, or heard of."""

    _KEPT = 4096

    def __init__(self) -> None:
        self._last: OrderedDict[tuple[str, str], str] = OrderedDict()

    def is_last(self, source_id: str, branch: str, commit: str) -> bool:
        """Whether a commit is the last one known of a clone's branch."""
        return self._last.get((source_id, branch)) == commit

    def add(self, source_id: str, branch: str, commit: str) -> bool:
        """Note a commit of a clone's branch; whether it was not the last one known."""
        known = self._last.pop((source_id, branch), None)
        self._last[source_id, branch] = commit
        if len(self._last) > self._KEPT:
            self._last.popitem(last=False)
        return known != commit


class _CommitAnnouncement(BaseModel):
    """A server's announcement of a commit to the others, as they read it.

    Clients may publish on its topic too, so what is no source id, branch or full commit hash is
    turned away before anything is looked up or kept by it.
    """

    source_id: str = Field(pattern=r"^[0-9a-f]{64}-[0-9]+$")
    branch: str
    hinted_hash: str = Field(pattern=r"^[0-9a-f]{40}$")
    # A scope on the branch when it was announced. It may be gone by now.
    scope_id: str

    @field_validator("branch")
    @classmethod
    def _can_be_fetched(cls, branch: str) -> str:
        if not GitPolicyFetcher.can_be_fetched(branch):
            msg = "no branch can have this name"
            raise ValueError(msg)
        return branch


class NewCommitsCallbacks(PolicyFetcherCallbacks):
    """A scope sync's callbacks: tell the scope's clients of the changes its sync finds."""

    def __init__(
        self,
        base_dir: Path,
        scope_id: str,
        source: GitPolicyScopeSource,
        pubsub_endpoint: PubSubEndpoint,
        *,
        notify_all: bool = False,
        recent: _RecentNotifications | None = None,
        announce: Callable[[Mapping[str, str]], Awaitable[None]] | None = None,
        told_everything: Callable[[float], None] | None = None,
    ) -> None:
        self._recent = _RecentNotifications() if recent is None else recent
        self._scope_repo_dir = GitPolicyFetcher.repo_clone_path(base_dir, source)
        self._scope_id = scope_id
        self._source = source
        host = share_host(source.url)
        # What the notification build counts for in its host's share of the
        # build threads (_NotificationBuilds).
        self._hosts: tuple[str, ...] = () if host is None else (host,)
        self._pubsub_endpoint = pubsub_endpoint
        # A repoint's sync (see ScopesService.sync_scope): notify the scope's
        # clients of every directory even when the head has not moved.
        self._notify_all = notify_all
        # Given the branches a fetch moved, before the scope's clients are told.
        self._announce = announce
        # Called once the clients were told to fetch every directory, with the time
        # at which that notice was begun (epoch seconds).
        self._told_everything = told_everything
        # Set once on_update has told the scope's clients of the head, or
        # found nothing to tell them. It raises when it could do neither.
        self.told = False

    @override
    async def on_fetched(self, moved: Mapping[str, str]) -> None:
        """Announce the commits a fetch brought to the other servers."""
        if self._announce is not None:
            await self._announce(moved)

    @override
    async def on_update(self, old_head: str | None, head: str) -> None:
        """Tell the scope's clients of the change from ``old_head`` to ``head``.

        Args:
            old_head: The head the scope's branch was at in the clone, or
                None for a branch new to it.
            head: The head the branch is at now.

        Raises:
            NoticeNotSentError: The clients were not told, or not all of them.
        """
        self.told = False
        began = time.time()
        if old_head == head and not self._notify_all:
            logger.debug("scope '{}': No new commits, HEAD is at '{}'", self._scope_id, head)
            self.told = True
            return

        logger.debug(
            "scope '{}': Found new commits: old HEAD was '{}', new HEAD is '{}'",
            self._scope_id,
            old_head,
            head,
        )
        change = _Change(
            clone=self._scope_repo_dir,
            old_head=None if self._notify_all else old_head,
            head=head,
            notify_all=self._notify_all,
            extensions=tuple(self._source.extensions or ()),
        )
        built = self._recent.get(change)
        reused = built is not None
        if built is None:
            built = _Built(await self._build_on_a_thread(change))
            self._recent.keep(change, built)
        if built.notification is not None:
            await self.trigger_notification(built.notification, reused=reused)
            if change.old_head is None and self._told_everything is not None:
                self._told_everything(began)
        self.told = True

    async def _build_on_a_thread(self, change: _Change) -> PolicyUpdateMessageNotification | None:
        """Build the notification of ``change``, as _build_notification does, off the event loop."""
        # Built on a thread: building it reads the clone through git processes
        # (a diff of the two heads, or a walk of the head's whole tree) for as
        # long as the diff or the tree is large, and on the loop that would
        # stall every request this worker serves. The sync awaiting this holds
        # the clone's lock_source, which keeps this process's other git work
        # off the clone meanwhile: a cancel waits for the thread to be done
        # with the clone before it goes on, and so does the build's slot.
        builds = _notification_builds_of_process()
        async with builds.slots().held(self._hosts):
            build = asyncio.get_running_loop().run_in_executor(
                builds.pool,
                self._build_notification,
                change.old_head,
                change.head,
            )
            try:
                return await asyncio.shield(build)
            except asyncio.CancelledError:
                failed = await _wait_out(build)
                if failed is not None:
                    logger.warning(
                        "Could not build the change notification of scope "
                        "{scope_id}, whose sync was cancelled meanwhile: {err}",
                        scope_id=self._scope_id,
                        err=repr(failed),
                    )
                raise
            except NoticeNotSentError:
                raise
            except Exception as e:
                reason = "build_failed"
                raise NoticeNotSentError(reason, describe_error(e)) from e

    def _build_notification(
        self, previous_head: str | None, head: str
    ) -> PolicyUpdateMessageNotification | None:
        """Build the notification of the scope's change to ``head``; blocking.

        Returns None when no tracked file changed, so there is nothing to
        publish.

        Raises:
            NoticeNotSentError: The clone cannot be read.
        """
        reason = "clone_unreadable"
        if not self._scope_repo_dir.exists():
            raise NoticeNotSentError(reason, f"there is no clone at {self._scope_repo_dir}")
        try:
            repo = git.Repo(self._scope_repo_dir)
        except git.GitError as exc:
            cause = f"cannot read the clone at {self._scope_repo_dir}: {describe_error(exc)}"
            raise NoticeNotSentError(reason, cause) from exc

        notification: PolicyUpdateMessageNotification | None = None
        predicate = partial(is_rego_source_file, extensions=self._source.extensions)
        # Closed once the notification is built, as in make_bundle: an open
        # Repo's `git cat-file` processes would hold the packs they read open
        # until the garbage collector gets to it, a repack's deleted ones too.
        with repo:
            if previous_head is None or self._notify_all:
                notification = create_update_all_directories_in_repo(
                    repo.commit(head), repo.commit(head), predicate=predicate
                )
                if self._notify_all and not notification.topics:
                    # A repoint to a head with no policy files: no directory to
                    # name, but the clients must still drop the old repo's.
                    root = Path()
                    notification.topics = policy_topics([root])
                    notification.update.changed_directories = [str(root)]
            else:
                # "Found new commits" is DEBUG; this binds the scope to the
                # "no tracked files were affected" WARN, whose text has only the
                # hashes: the first of the scopes with this change, as the
                # build is made once for all of them. The scope lands in
                # record["extra"], so it shows only in serialized output
                # (OPAL_LOG_SERIALIZE or a serialized file sink), not in the
                # default plaintext format.
                with logger.contextualize(scope_id=self._scope_id):
                    notification = create_policy_update(
                        repo.commit(previous_head),
                        repo.commit(head),
                        self._source.extensions,
                        predicate=predicate,
                    )
        return notification

    async def trigger_notification(
        self, notification: PolicyUpdateMessageNotification, *, reused: bool = False
    ) -> None:
        """Publish ``notification`` to the scope's clients and wait until it went out.

        Args:
            notification: The change to tell the scope's clients of.
            reused: It was built, and logged, for another scope before: its lines are DEBUG, so
                that a push logs one line and not one for each scope on its branch.

        Raises:
            NoticeNotSentError: A publication of it did not go out. The others did.
        """
        await _publish_notice(self._pubsub_endpoint, self._scope_id, notification, reused=reused)
        GitPolicyFetcher.note_told(notification.update.new_policy_hash)


async def _publish_notice(
    endpoint: PubSubEndpoint,
    scope_id: str,
    notification: PolicyUpdateMessageNotification,
    *,
    reused: bool,
) -> None:
    """Publish a notice to one scope's clients, as NewCommitsCallbacks.trigger_notification says."""
    logger.opt(lazy=True).log(
        "DEBUG" if reused else "INFO",
        "Triggering policy update for scope {}: {}",
        lambda: scope_id,
        notification.model_dump,
    )
    publications = publications_of(
        notification, f"{scope_id}:", level="DEBUG" if reused else "WARNING"
    )
    publisher = ScopedServerSideTopicPublisher(endpoint, scope_id)
    results = await asyncio.gather(
        *(
            publisher.publish_and_wait(publication.topics, publication.update)
            for publication in publications
        ),
        return_exceptions=True,
    )
    for failure in results:
        if failure is not None:
            reason = "frozen" if isinstance(failure, PublishFrozenError) else "publish_failed"
            raise NoticeNotSentError(reason, describe_error(failure)) from failure


def _notice_of(bundle: PolicyBundle) -> PolicyUpdateMessageNotification:
    """The notice of every directory of a policy, which has a client fetch all of it."""
    files = [Path(path) for path in bundle.manifest]
    directories = PathUtils.intermediate_directories(files) or [Path()]
    return PolicyUpdateMessageNotification(
        topics=policy_topics(directories),
        update=PolicyUpdateMessage(
            old_policy_hash=bundle.hash,
            new_policy_hash=bundle.hash,
            changed_directories=[str(directory) for directory in directories],
        ),
    )


# Whether the start's count of the scopes on private addresses was made
# (_log_private_sources_at_start). The preload's, in gunicorn's master, is made
# before the fork, so the workers inherit it and do not log it again.
_private_sources_counted = False


def _log_private_sources_at_start(scopes_with_ids: list[tuple[Scope, str]]) -> None:
    """Log one ERROR with how many scopes are refused for a private address at the first pass.

    From the last clone or fetch of each source, the pass's own, or one before
    it that left the source in its backoff, whose checks looked the host names
    up side by side: nothing is looked up here. A source with a clone counts as
    well: the policy route may still serve what that clone holds. The line
    names no scope and no URL, only how many there are; the line logged for
    each refused source names one of its scopes.

    Args:
        scopes_with_ids: every stored scope, each with its source id.
    """
    global _private_sources_counted  # noqa: PLW0603  # module state that tests set by name
    if _private_sources_counted:
        return
    _private_sources_counted = True
    refused = GitPolicyFetcher.private_sources
    count = sum(source_id in refused for _, source_id in scopes_with_ids)
    if count:
        logger.error(
            "{count} of {total} stored scopes are not cloned or fetched: their git "
            "source is on a private network address, or on one of this server's own, "
            "which OPAL refuses by default. They are not served, or keep an old "
            "policy. If these are git servers of yours, set "
            "{allow_setting}=true, or list every host your scopes use in "
            "{hosts_setting}",
            count=count,
            total=len(scopes_with_ids),
            allow_setting=ALLOW_PRIVATE_ADDRESSES_SETTING,
            hosts_setting=ALLOWED_HOSTS_SETTING,
        )


def _log_refused_sync(
    scope_id: str, err: GitConcurrencyLimitExceededError, *, notify_all: bool, asked_for: bool
) -> None:
    """Log a scope sync the zombie cap refused: a pass skips it, or its next sync does it.

    At DEBUG for a try again that nobody ``asked_for``: the cap refuses each for as long as it
    lasts.
    """
    if GitPolicyFetcher.current_pass_started() is not None:
        logger.warning(
            "Skipping scope {scope_id} this pass: {err}",
            scope_id=scope_id,
            err=err,
        )
    else:
        owed = (
            ", and tells the scope's clients to load its whole "
            "policy unless this leader stops first"
            if notify_all
            else ""
        )
        logger.log(
            "WARNING" if asked_for else "DEBUG",
            "Did not sync scope {scope_id}: {err}; the scope's next sync does it{owed}",
            scope_id=scope_id,
            err=err,
            owed=owed,
        )


def _log_failed_sync(scope: Scope, fetcher: GitPolicyFetcher, err: Exception) -> None:
    """Log a scope's sync that raised, called from its except block.

    Without the traceback: with a broken tail of dozens of sources this line
    is emitted per source per pass, and the ~40-line traceback that used to
    ride along rotated the container log (10 MiB) within minutes of a boot —
    the boot markers were gone before anyone could read them, and those
    tracebacks were the bulk of the server's log output. The traceback is
    still there at DEBUG for anyone chasing a specific source; the source,
    scope and reason are in the line, and what the source's metrics call it.
    At ERROR, but at DEBUG for a failed fetch of a source whose failure was
    logged at ERROR less than an hour ago for the same reason and that has not
    worked since: opal_server.scopes.git_op_failures counts every one.
    """
    logger.log(
        "DEBUG" if fetcher.repeats_logged_failure(err) else "ERROR",
        "Could not fetch policy for scope {scope_id} (remote: {url}): {etype}: {err} {note}",
        scope_id=scope.scope_id,
        url=redact_url(scope.policy.url),
        etype=type(err).__name__,
        err=err,
        note=fetcher.failures_note(),
    )
    logger.opt(exception=True).debug(
        "traceback for the failed sync of scope {scope_id}",
        scope_id=scope.scope_id,
    )


async def _remove_deleted_scope_clone(safe_path: str, scope_id: str) -> None:
    """Remove the clone dir of a deleted scope's source, logging a removal that fails."""
    try:
        # Under the pod's repack lock: the leader, another
        # process, may be repacking this very clone, and an
        # rmtree beside it fails half-way.
        removed = await remove_clone_dir_exclusive(safe_path)
    except FileNotFoundError:
        pass  # never cloned (or already gone) — nothing to clean
    except OSError as e:
        logger.warning(
            "Failed to remove clone dir {} of deleted scope {}: {!r}",
            safe_path,
            scope_id,
            e,
        )
    else:
        if not removed:
            logger.warning(
                "Not removing clone dir {} of deleted "
                "scope {}: a repack or a git op in this "
                "pod still holds its lock; the dir stays",
                safe_path,
                scope_id,
            )


async def _in_time[T](read: Awaitable[T]) -> T:
    """A read of the store, bounded by SCOPES_STORE_READ_TIMEOUT (0 or less: no bound).

    Raises:
        TimeoutError: it took longer.
    """
    timeout = opal_server_config.SCOPES_STORE_READ_TIMEOUT
    if timeout <= 0:
        return await read
    try:
        return await asyncio.wait_for(read, timeout=timeout)
    except TimeoutError:
        msg = f"reading the scopes took more than {timeout:g}s"
        raise TimeoutError(msg) from None


class _ToldAs(NamedTuple):
    """What a scope's clients were told of: the head of a branch, as these filters show it."""

    source_id: str
    branch: str
    filters: str


# What ScopesService keeps per scope of what its clients were told: a number
# no other record of the service has, so that a sync can tell whether another
# sync recorded since it read the record, and what they were told of, or None
# while a notification of every directory is owed.
_Told = tuple[int, _ToldAs | None]


class ScopesService:
    """Syncs the scopes' policy sources and tells the scopes' clients of their changes."""

    def __init__(
        self,
        base_dir: Path,
        scopes: ScopeRepository,
        pubsub_endpoint: PubSubEndpoint | None,
        *,
        source_changes: SourceChanges | None = None,
    ) -> None:
        """Hold what the syncs need; nothing is synced yet.

        Args:
            base_dir: BASE_DIR, where the scopes' clones are.
            scopes: The store of the scopes.
            pubsub_endpoint: Tells the scopes' clients; None only for a service that never does.
            source_changes: The store of when the scopes' filters changed. Without it a delete
                and a change of the filters this service finds are not stored there.
        """
        self._base_dir = base_dir
        self._scopes = scopes
        self._pubsub_endpoint = pubsub_endpoint
        self._source_changes = source_changes
        # Strong refs to the best-effort local clone purges delete_scope spawns
        # (create_task results are otherwise GC-able); discarded on completion.
        self._local_purges: set[asyncio.Task[None]] = set()
        # Per stored scope this service synced, its last record of what the
        # scope's clients were told (_Told; see sync_scope).
        self._told: dict[str, _Told] = {}
        self._told_numbers = itertools.count(1)
        # The notices built last, which a clone's scopes share.
        self._recent = _RecentNotifications()
        # The clone and branch of every scope, known before any Git work.
        self.branches = TrackedBranches()
        # When (the event loop's time) the last read of every stored scope began.
        self._read_all_at: float | None = None
        # Sync passes that are running their syncs, and those of every scope among them.
        self._passes = 0
        self._full_passes = 0
        # The clones that _owe_scopes_behind left a branch of to such a pass, each with its
        # source's URL.
        self._left_to_pass: dict[str, str] = {}
        # The scopes whose clients were not told of a change, which
        # tell_owed_scopes tries again.
        self.owed = OwedScopes()
        # The clones that are to be fetched again, which fetch_owed_clones does.
        self.fetches = OwedFetches()
        # The leader's check of the repositories' branch lists; None while it is off.
        self.remote_check: RemoteCheck | None = None
        # The leader's copies of lost branches' policies; None while there are none.
        self.copies: PolicyCopies | None = None
        # The scopes whose clients were refused their policy, which
        # tell_refused_scopes has told once it can be served.
        self.refused = RefusedScopes()
        # Whether the last notice of a copy did not go out, which is logged once.
        self._copy_notices_fail = False
        self._known_commits = _KnownCommits()
        # (source id, NoticeNotSentError.reason) of what kept notices from
        # going out and was logged, until no scope is owed one.
        self._logged_not_sent: set[tuple[str, str]] = set()

    def _record_told(self, scope_id: str, told: _ToldAs | None) -> _Told:
        record = (next(self._told_numbers), told)
        self._told[scope_id] = record
        return record

    def forget_scope(self, scope_id: str) -> None:
        """Drop what this service keeps for a deleted scope.

        A sync pass drops it for every scope no longer stored too; the
        leader calls this when a scope's delete reaches it, since by
        default a pass runs only at start, after a backbone gap, and on
        POST /scopes/refresh.
        """
        self._told.pop(scope_id, None)
        left = self.branches.place_of(scope_id)
        self.branches.forget(scope_id)
        self.refused.forget(scope_id)
        if left is not None:
            self._forget_place(scope_id, *left)

    def _forget_place(self, scope_id: str, source_id: str, branch: str) -> None:
        """Drop what is kept of a scope on the clone and the branch it left.

        Looks at these two only: a clone can have tens of thousands of branches, and as many
        scopes can go at once.
        """
        if self.branches.source_of(scope_id) != source_id:
            GitPolicyFetcher.forget_scope(source_id, scope_id)
        if not self.branches.has(source_id, branch):
            GitPolicyFetcher.forget_branch(source_id, branch)

    async def _note_changed_filters(self, scope_id: str, told_as: _ToldAs) -> _ToldAs:
        """Store that the scope's filters changed, when its clients were last told of other ones.

        The PUT that changed them stored it already, unless a server without this stored the
        scope. Told without it, a client that holds the head would get an empty difference.

        Args:
            scope_id: The scope being synced.
            told_as: What this sync tells the scope's clients of.

        Returns:
            What to record as told: ``told_as``, or with the filters told before when the change
            could not be stored, so that the scope's next sync stores it and tells them again.
        """
        _, held = self._told.get(scope_id, (0, None))
        if self._source_changes is None or held is None or held.filters == told_as.filters:
            return told_as
        try:
            await self._source_changes.note_filter_change(scope_id)
        except Exception as error:  # noqa: BLE001  # the sync goes on, the next one tries again (logged)
            logger.warning(
                "Could not store that the filters of scope {scope_id} changed: {error}. Its "
                "clients are told of the change after the scope's next sync that can",
                scope_id=scope_id,
                error=describe_error(error),
            )
            return told_as._replace(filters=held.filters)
        return told_as

    async def sync_scope(
        self,
        *,
        scope_id: str | None = None,
        scope: Scope | None = None,
        hinted_hash: str | None = None,
        force_fetch: bool = False,
        notify_on_changes: bool = True,
        req_time: dt.datetime | None = None,
        honor_backoff: bool = False,
        notify_all: bool = False,
        expected_source_id: str | None = None,
        fresh_within: float | None = None,
        also_branches: Collection[str] = (),
        counts_in_backoff: bool = True,
        only_tells: bool = False,
        reads: AbstractAsyncContextManager[object] = _NO_LIMIT,
    ) -> str | None:
        """Sync one scope's policy source.

        ``fresh_within`` is set by the sync a policy bundle request with no
        base_hash, with one this server's clone has not reached, or of a scope
        that was just moved to its branch, asks for,
        to that request's wait in seconds (see
        GitPolicyFetcher.fetch_and_notify_on_changes).

        ``notify_all`` is set by a repoint (PUT /scopes that changes the source,
        its branch or its filters: the directories, extensions, manifest and
        bundle_ignore): once the sync has the head, the scope's clients are told
        to fetch every directory, even when the head equals what this clone last
        recorded for the scope. Without it a move back to a repository the scope
        used before, a stale PUT followed by the corrective one, or a change of
        the filters alone notifies nobody, and a client that fetched before it
        keeps that policy until the next commit.

        The flag reaches only the sync the repoint's refresh starts, so the
        service also keeps, per scope, the source, branch and filters whose
        policy it last told the scope's clients of. A later sync notifies every
        directory too when one of them has changed since (a repoint whose own
        sync was refused, gave up, or never ran because its refresh was published
        during a backbone gap), and when a sync that was to do so did not get
        to tell them. A sync that is to do so records the notification as
        owed when it starts, and a sync records what it told only while no
        other sync of the scope recorded since it started: a sync of the
        scope's old source that is still running when the repoint's sync
        starts ends without recording. Kept in this process's memory: a new
        leader starts without it.

        A sync whose notice did not go out puts the scope on the ``owed``
        list, and tell_owed_scopes syncs it again until its clients were told.
        One outside a pass whose fetch failed, for a reason that may pass by
        itself, puts its clone on the ``fetches`` list, and fetch_owed_clones
        fetches it again until that works. One that cannot read its scope from
        the store goes on a list too (_owe_unread), and raises.

        ``also_branches`` and ``counts_in_backoff`` are set by such a try
        again: the other branches its fetch asks for, and whether a failure
        counts towards the source's backoff (see GitPolicyFetcher). The next
        try of an owed notice does not count there either.

        ``only_tells`` is set by tell_owed_scopes. Its sync clones or fetches
        only a source whose last clone or fetch worked: a failed one is tried
        again for all of the source's scopes at once, by fetch_owed_clones.

        ``reads`` is held while the scope's record is read: a run over many
        scopes bounds with it how many of them read the store at once.

        ``honor_backoff`` marks this call as pass-originated, or as the sync
        a bundle request asked for because the scope's branch was missing from
        its clone, letting the fetcher skip a source that keeps failing (see
        SCOPES_GIT_BACKOFF_BASE_SECONDS). It defaults to False so the explicit
        callers — POST /scopes/{id}/refresh and PUT /scopes, both of which
        arrive here through the watcher's ``trigger`` — always attempt the
        source: a customer who has just repaired credentials must not be told
        200 OK and then wait out hours or days of backoff.

        ``expected_source_id`` is set by a sync pass: the clone the pass
        listed the scope under. A scope that points at another source by now
        (a PUT repointed it after the pass read the scopes) is not synced
        here: the repoint's own sync handles it, and synced here it would
        work on another clone in the slot of this one.

        Returns the source id of the scope's git source, whether or not its
        fetch succeeded, so that the trigger can repack the clone this sync
        may have left due; None for a scope that is not on git, or one
        skipped because it moved.
        """
        scope = scope or await self._scope_to_sync(
            scope_id, owes=not only_tells, repointed=notify_all, reads=reads
        )

        with tracer.trace("scopes_service.sync_scope", resource=scope.scope_id):
            source = scope.policy
            source_id = self._source_id_to_sync(scope, expected_source_id)
            if source_id is None:
                return None

            logger.debug(
                "Sync scope: {} (remote: {}, branch: {}, req_time: {})",
                scope.scope_id,
                redact_url(source.url),
                source.branch,
                req_time,
            )

            self._note_read(scope)
            told_as = _ToldAs(source_id, source.branch, filters_fingerprint(source))
            # When the fetch a policy request asked for fails, a later one brings the commit.
            self.owed.first([scope.scope_id] if fresh_within is not None else ())
            owed_number = self.owed.number(scope.scope_id)
            callbacks = PolicyFetcherCallbacks()
            record: _Told | None = None
            if notify_on_changes:
                told_as = await self._note_changed_filters(scope.scope_id, told_as)
                record = self._told.get(scope.scope_id)
                notify_all = notify_all or (record is not None and record[1] != told_as)
                if notify_all:
                    record = self._record_told(scope.scope_id, None)
                callbacks = NewCommitsCallbacks(
                    base_dir=self._base_dir,
                    scope_id=scope.scope_id,
                    source=source,
                    pubsub_endpoint=self._pubsub_endpoint,  # ty: ignore[invalid-argument-type]  # None only in the preload's service, which never notifies
                    notify_all=notify_all,
                    recent=self._recent,
                    announce=partial(
                        self._announce, scope, source_id, tries_again=bool(also_branches)
                    ),
                    told_everything=partial(self.refused.told, scope.scope_id),
                )

            fetcher = GitPolicyFetcher(
                self._base_dir,
                scope.scope_id,
                source,
                callbacks=callbacks,
                liveness_probe=self._liveness_probe(scope.scope_id, source_id),
                also_branches=also_branches,
                counts_in_backoff=counts_in_backoff,
                only_tells=only_tells,
            )

            try:
                await fetcher.fetch_and_notify_on_changes(
                    hinted_hash=hinted_hash,
                    force_fetch=force_fetch,
                    req_time=req_time,
                    honor_backoff=honor_backoff,
                    fresh_within=fresh_within,
                )
            except NoticeNotSentError as e:
                self._note_not_sent(scope, source_id, e)
            except GitConcurrencyLimitExceededError as e:
                # Expected backpressure, not a fault: the zombie cap
                # (SCOPES_GIT_MAX_ZOMBIES) is refusing new git ops because too
                # many are stuck on unreachable remotes. Log it cleanly at
                # warning — a full stack trace per refused scope per pass would
                # bury the one cap-reached signal under noise during an outage.
                # Outside a pass (a PUT, a refresh, a webhook, the sync a policy
                # bundle request asks for) no pass retries it: the clone goes on
                # the fetches list, and the scope's next sync tells what this
                # one owed (self._told).
                _log_refused_sync(
                    scope.scope_id, e, notify_all=notify_all, asked_for=counts_in_backoff
                )
            except Exception as e:  # noqa: BLE001  # one scope's failure is logged, traceback at DEBUG
                _log_failed_sync(scope, fetcher, e)
            finally:
                told = isinstance(callbacks, NewCommitsCallbacks) and callbacks.told
                # A record another sync of the scope made since this one
                # started (a repoint's) is newer than what this one told, and
                # stands. An owed record this sync made stays until it tells.
                if told and self._told.get(scope.scope_id) == record:
                    self._record_told(scope.scope_id, told_as)
                if told or fetcher.branch_missing:
                    self._note_told(scope.scope_id, source_id, owed_number)
            if notify_on_changes:
                await self._follow_up(source, source_id, fetcher, hinted_hash, also_branches)
            return source_id

    @staticmethod
    def _source_id_to_sync(scope: Scope, expected_source_id: str | None) -> str | None:
        """The source id of the clone to sync a scope in; None when sync_scope is to skip it."""
        if not isinstance(scope.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
            logger.warning("Non-git scopes are currently not supported!")
            return None
        source_id = GitPolicyFetcher.source_id(scope.policy)
        if expected_source_id is not None and source_id != expected_source_id:
            logger.debug(
                "Skipping scope {scope_id} in this sync pass: it moved to "
                "another source after the pass listed it, and the sync of "
                "its repoint handles it",
                scope_id=scope.scope_id,
            )
            return None
        return source_id

    async def _follow_up(
        self,
        source: GitPolicyScopeSource,
        source_id: str,
        fetcher: GitPolicyFetcher,
        hinted_hash: str | None,
        also_branches: Collection[str],
    ) -> None:
        """Do what a sync's fetch means for more than the sync's own scope.

        One that worked has the other scopes on its branches told, and settles what was owed for
        them, and those looked at that were refused their policy. One that did not, or that did
        not bring the commit it was for, is tried again.
        """
        host = source_host(source.url) or source_id
        if fetcher.fetched != frozenset():
            asked = None if fetcher.fetched is None else fetcher.fetched.union(also_branches)
            refreshed = self.fetches.brought(source_id, host, asked)
            if fetcher.ended_trouble and asked is not None:
                self._fetch_for_moves(source_id, source.url, asked)
            self.refused.fetched(source_id, asked)
            await self._tell_after_fetch(source_id, source.url, asked, refreshed)
            # Last: it reads the clone, and an error there must not keep a scope from being told.
            await self._stop_looking(source_id)
        if fetcher.trouble is TroubleKind.NO_ACCESS:
            # A sync that was skipped only repeats why the source was backed off. A fetch that
            # failed since for a reason that may pass is still to be tried again.
            if fetcher.fetch_failed:
                self.fetches.drop(source_id)
        elif fetcher.trouble is not None and GitPolicyFetcher.current_pass_started() is None:
            for_a_pass = bool(also_branches) and self.fetches.only_a_pass_asked(
                source_id, source.branch
            )
            self._owe_fetch(source_id, source.url, [source.branch], refreshed=not for_a_pass)
        if fetcher.hint_unmet and hinted_hash is not None:
            await self._look_for(source_id, source, hinted_hash)
        self._tell_remote_check(source_id, fetcher)

    def _fetch_for_moves(self, source_id: str, url: str, fetched: Collection[str]) -> None:
        """Have the branches fetched that scopes moved to while the remote could not be read.

        A fetch that worked again has the scopes told on the branches it asked for. A refused
        key took the others off the ``fetches`` list.
        """
        moved = dict.fromkeys(self._branches_owed_a_move(source_id).difference(fetched), True)
        if moved and self.fetches.behind(
            source_id, source_host(url) or source_id, moved, due_now=True
        ):
            logger.info(
                "The remote of {url} can be read again: fetching {count} more of its branches, "
                "to which scopes moved meanwhile",
                url=redact_url(url),
                count=len(moved),
            )

    def _branches_owed_a_move(self, source_id: str) -> set[str]:
        """The branches of a clone with a scope whose clients are still to be told that it moved.

        Its branch may not have changed since. One that no fetch can ask for is left out.
        """
        return {
            branch
            for branch, scope_ids in self.branches.on(source_id).items()
            if GitPolicyFetcher.can_be_fetched(branch)
            and any(self._owes_every_directory(scope_id) for scope_id in tuple(scope_ids))
        }

    def _tell_remote_check(self, source_id: str, fetcher: GitPolicyFetcher) -> None:
        """Tell the remote check of a sync's fetch, if the source is to be checked for it.

        After a failed one it is checked at once, which shows whether the remote answers at all.
        But only after the first of a source that somebody has to repair: the check has a pace of
        its own for such a source.
        """
        if self.remote_check is None:
            return
        if fetcher.fetched != frozenset():
            self.remote_check.fetched(source_id)
            return
        trouble = source_trouble.troubles.get(source_id)
        if (
            fetcher.fetch_failed
            and trouble is not None
            and (trouble.kind is TroubleKind.UNREACHABLE or trouble.failures == 1)
        ):
            self.remote_check.hurry(source_id)

    def _owe_fetch(
        self, source_id: str, url: str, branches: Iterable[str], *, refreshed: bool
    ) -> None:
        """Have a clone fetched again whose fetch failed, for the branches that fetch was for.

        Args:
            source_id: The clone's.
            url: Its source's URL.
            branches: The branches. One that no fetch can ask for is left out.
            refreshed: Something asked for them, and not only a sync pass.
        """
        wanted = [branch for branch in branches if GitPolicyFetcher.can_be_fetched(branch)]
        host = source_host(url) or source_id
        if wanted and self.fetches.failed(source_id, host, wanted, refreshed=refreshed):
            logger.log(
                source_trouble.level_once_an_hour(source_id, "tried again", "INFO"),
                "Could not fetch {url}, trying again until it works; further failures for the "
                "same reason are logged at DEBUG, and at ERROR once an hour",
                url=redact_url(url),
            )

    async def _look_for(self, source_id: str, source: GitPolicyScopeSource, commit: str) -> None:
        """Have a commit looked for that a sync was asked for, unless its branch has it by now."""
        state = await self._branch_state(source_id, source.branch, commit)
        if state.head is None or state.has_commit:
            return
        host = source_host(source.url) or source_id
        if self.fetches.want(source_id, host, WantedCommit(source.branch, commit, state.head)):
            logger.log(
                source_trouble.level_of_a_try(source_id, "INFO"),
                "Commit {commit} of branch {branch} is not on {url} yet, looking for it again "
                "for {minutes:.0f} minutes",
                commit=commit,
                branch=source.branch,
                url=redact_url(source.url),
                minutes=SEARCH_TIME / 60,
            )

    async def _stop_looking(self, source_id: str) -> None:
        """Settle which of the commits looked for in a clone its last fetch brought.

        One whose branch moved to another head is not looked for any more either: that head was
        told, and the commit may have been replaced by it.
        """
        for wanted in self.fetches.wanted(source_id):
            state = await self._branch_state(source_id, wanted.branch, wanted.commit)
            if state.has_commit or state.head != wanted.head:
                self.fetches.found(source_id, wanted)

    async def _branch_state(self, source_id: str, branch: str, commit: str) -> BranchState:
        clone = confined_clone_path(self._base_dir, source_id)
        if clone is None:
            return BranchState(None, has_commit=False)
        return await GitPolicyFetcher.branch_state(Path(clone), branch, commit)

    async def _announce(
        self, scope: Scope, source_id: str, moved: Mapping[str, str], *, tries_again: bool
    ) -> None:
        """Announce to the other servers the commits that a fetch for a sync brought, each once.

        A server whose own fetch failed, or that the refresh never reached, fetches them then
        (``catch_up``). A client that hears of a commit from one server and asks another one for
        it gets it there after a moment, instead of the policy before it.

        The message has the form of a scope refresh with a commit hint, which is what an older
        server takes it for.

        Args:
            scope: The scope whose sync fetched.
            source_id: Its clone's.
            moved: The branches that syncs waited for and the fetch moved, each with its new head.
            tries_again: The fetch was a failed one's next try. What only a sync pass asked for
                is not announced: every server runs its own passes.
        """
        if self._pubsub_endpoint is None:
            return
        tracked = self.branches.on(source_id)
        for branch, commit in moved.items():
            on_branch = next(iter(tracked.get(branch, ())), None)
            if branch == scope.policy.branch:
                on_branch = scope.scope_id
            if (
                on_branch is None
                or (tries_again and self.fetches.only_a_pass_asked(source_id, branch))
                or not self._known_commits.add(source_id, branch, commit)
            ):
                continue
            announcement = {
                "scope_id": on_branch,
                "hinted_hash": commit,
                "force_fetch": False,
                "announced": True,
                "source_id": source_id,
                "branch": branch,
            }
            try:
                await self._pubsub_endpoint.publish(
                    [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC], announcement
                )
            except Exception as e:  # noqa: BLE001  # logged: this server's own clients are told all the same
                logger.warning(
                    "Could not announce commit {commit} of branch {branch} ({url}) to the other "
                    "servers; one that lacks it gets it with its next refresh or sync pass: {err}",
                    commit=commit,
                    branch=branch,
                    url=redact_url(scope.policy.url),
                    err=describe_error(e),
                )
            else:
                metrics.increment("opal_server.scopes.commit_announcements", tags={"kind": "sent"})

    async def catch_up(self, data: object) -> str | None:
        """Fetch a commit that another server announced, unless its branch has it here.

        It is announced once. So when the clone or the store can't be read, the clone goes on the
        ``fetches`` list, and its branch is fetched once they can.

        Args:
            data: The announcement (see _announce). The commit is the branch's head on that server.

        Returns:
            The source id of the clone, when a sync looked for the commit; None when there was
            nothing to do, or the message is no announcement.
        """
        try:
            announced = _CommitAnnouncement.model_validate(data)
        except ValidationError as e:
            logger.warning(
                "Ignored an announcement of a commit that this version cannot read: {err}",
                err=describe_error(e),
            )
            return None
        source_id, branch, commit = announced.source_id, announced.branch, announced.hinted_hash
        if self._known_commits.is_last(source_id, branch, commit):
            return None
        try:
            if (await self._branch_state(source_id, branch, commit)).has_commit:
                self._known_commits.add(source_id, branch, commit)
                return None
            scope = await self._stored_scope_on(source_id, [branch], or_else=announced.scope_id)
        except Exception:
            if branch in self.branches.on(source_id):
                self._known_commits.add(source_id, branch, commit)
                # Its host is not known here: that is in the record.
                self.fetches.need(source_id, source_id, branch)
            raise
        if scope is None or not self._known_commits.add(source_id, branch, commit):
            return None
        metrics.increment("opal_server.scopes.commit_announcements", tags={"kind": "missing"})
        return await self.sync_scope(
            scope=scope, hinted_hash=commit, req_time=dt.datetime.now(dt.UTC)
        )

    async def _stored_scope_on(
        self, source_id: str, branches: Collection[str] | None, *, or_else: str | None = None
    ) -> Scope | None:
        """Read a stored scope that is on one of some branches of a clone, the first ones first.

        A scope the index has there may have been deleted or moved since: the index is corrected,
        and the next one read. So it is after a record that is no scope, or does not open.

        Args:
            source_id: The clone's.
            branches: The branches; None for any.
            or_else: A scope that may be on them although the index does not know it.

        Raises:
            ScopeRecordError, ValidationError: none was found, and this was the first record that
                could not be read. Raised at once after _BAD_RECORDS of them: with a wrong key
                every record is one.
        """
        bad: list[Exception] = []
        tracked = self.branches.on(source_id)
        among = tracked if branches is None else branches
        known = itertools.chain.from_iterable(tuple(tracked.get(b, ())) for b in among)
        for scope_id in itertools.chain(known, () if or_else is None else (or_else,)):
            try:
                scope = await self._scopes.get(scope_id)
            except ScopeNotFoundError:
                self.forget_scope(scope_id)
                continue
            except (ScopeRecordError, ValidationError) as e:
                bad.append(e)
                if len(bad) == _BAD_RECORDS:
                    break
                continue
            if self._note_read(scope) == source_id and (
                branches is None or scope.policy.branch in branches
            ):
                return scope
        if bad:
            raise bad[0]
        return None

    def _note_read(self, scope: Scope) -> str:
        """Have the index say what a scope's record, just read, says; the source id it is on."""
        source = scope.policy
        source_id = GitPolicyFetcher.source_id(source)
        before = self.branches.place_of(scope.scope_id)
        self.branches.note(
            scope.scope_id,
            source_id,
            source.branch,
            filters_fingerprint(source),
            polled=source.poll_updates,
        )
        if before is not None and before != (source_id, source.branch):
            self._forget_place(scope.scope_id, *before)
        return source_id

    def source_ids(self) -> Collection[str]:
        """The source id of every clone that stored scopes are on, by the index.

        This and the next four are what the remote check asks (StoredClones).
        """
        return self.branches.source_ids()

    def branches_of(self, source_id: str) -> Collection[str]:
        """The branches of a clone that stored scopes are on, by the index."""
        return self.branches.on(source_id).keys()

    async def open_clone(self, source_id: str) -> GitPolicyFetcher | None:
        """Read the record of a scope on a clone, for the source and credentials it has now."""
        scope = await _in_time(self._stored_scope_on(source_id, None))
        if scope is None:
            return None
        return GitPolicyFetcher(self._base_dir, scope.scope_id, scope.policy)

    async def still_named(self, source_id: str, branches: Collection[str]) -> Collection[str]:
        """Those of some branches of a clone that a scope is on by its record, read now.

        One scope of each branch is read at a time, and another one only where that one is gone or
        moved, which corrects the index.
        """
        tracked = self.branches.on(source_id)
        unread = {branch: iter(tuple(tracked.get(branch, ()))) for branch in branches}
        named: set[str] = set()
        while unread:
            asked = {branch: next(scope_ids, None) for branch, scope_ids in unread.items()}
            scope_ids = [scope_id for scope_id in asked.values() if scope_id is not None]
            stored = await _in_time(self._scopes.get_many(scope_ids)) if scope_ids else {}
            for branch, scope_id in asked.items():
                scope = None if scope_id is None else stored.get(scope_id)
                if scope is not None:
                    if self._note_read(scope) == source_id and scope.policy.branch == branch:
                        named.add(branch)
                elif scope_id is not None:
                    self.forget_scope(scope_id)
                if scope_id is None or branch in named:
                    del unread[branch]
        return named

    def note_answer(
        self, source_id: str, clone: CheckedClone, behind: Collection[str], *, again: bool
    ) -> None:
        """Act on a good list of a remote's branches: clear old trouble, fetch what is behind.

        A clone whose fetches fail although its remote answers keeps their pace: that of the
        ``fetches`` list, or, when somebody has to repair it, that of the source's backoff.

        Args:
            source_id: The clone's.
            clone: The clone.
            behind: The branches whose commit on the remote the clone does not have, if any.
            again: The remote answers again: what failed because it did not is due now.
        """
        if again or not (behind or source_id in self.fetches):
            clone.note_remote_answers()
        elif (
            source_trouble.kind_of(source_id) is TroubleKind.NO_ACCESS
            and GitPolicyFetcher.backoff_left(source_id) > 0
        ):
            return
        wanted = {b: False for b in behind if GitPolicyFetcher.can_be_fetched(b)}
        if again:
            wanted |= dict.fromkeys(self._branches_owed_a_move(source_id), True)
        host = source_host(clone.source.url) or source_id
        if self.fetches.behind(source_id, host, wanted, due_now=again) and behind:
            logger.log(
                source_trouble.level_of_a_try(source_id, "INFO"),
                "The remote of {url} has other commits than this server's clone on {count} of "
                "the branches that stored scopes name: fetching them",
                url=redact_url(clone.source.url),
                count=len(behind),
            )

    def _check_awaits(self, source_id: str) -> bool:
        """Whether a clone's remote did not answer its last fetch, nor the remote check since."""
        return (
            self.remote_check is not None
            and source_trouble.kind_of(source_id) is TroubleKind.UNREACHABLE
            and self.remote_check.awaits_answer(source_id)
        )

    def required_failing(self) -> dict[str, dt.datetime]:
        """The clones of SCOPES_READY_REQUIRED_REPOS that cannot be brought up to date now.

        Those that stored scopes use, as the remote check says (RemoteCheck.required_failing);
        with it off, those whose fetches failed twice in a row or more.

        Returns:
            Their source ids, each with when the first of the failures was.
        """
        if self.remote_check is None:
            failing: Mapping[str, dt.datetime] = source_trouble.required_failing()
        else:
            failing = self.remote_check.required_failing()
        used = set(self.branches.source_ids())
        return {source_id: since for source_id, since in failing.items() if source_id in used}

    async def fetch_owed_clones(self) -> None:
        """Fetch the clones on the ``fetches`` list as they come due, until cancelled.

        The leader runs it next to its sync passes.
        """
        await self._run_as_due(self.fetches.next_clone, self._fetch_owed_clone)

    async def _fetch_owed_clone(self, source_id: str) -> None:
        """One clone's run: one fetch, of every branch that is owed there.

        Its failures do not count towards the source's backoff, which would keep the next refresh
        waiting for long after the host is back. After RETRY_TIME they do, and the backoff says
        when the next one is. So do those of a source whose last one somebody has to repair: the
        remote check has it tried again, as far apart as the backoff says (note_answer).

        While the remote check waits for a remote that did not answer, the clone is only put off:
        a fetch would be a second git that waits for the same host. The check has it fetched at
        once when the remote answers again.
        """
        counts = (
            self.fetches.past_retry_time(source_id)
            or source_trouble.kind_of(source_id) is TroubleKind.NO_ACCESS
        )
        try:
            if self._check_awaits(source_id):
                return
            owed = self.fetches.asks(source_id, self.branches.on(source_id))
            scope = await self._stored_scope_on(source_id, owed)
            if scope is None:
                self.fetches.drop(source_id)
                return
            await self.sync_scope(
                scope=scope,
                force_fetch=True,
                req_time=dt.datetime.now(dt.UTC),
                also_branches=owed,
                counts_in_backoff=counts,
            )
        except Exception as e:  # noqa: BLE001  # logged, and the clone stays on the list
            logger.warning(
                "Could not try the fetch of clone {source_id} again: {err}",
                source_id=source_id,
                err=describe_error(e),
            )
        finally:
            wait = GitPolicyFetcher.backoff_left(source_id) if counts else 0.0
            for given_up in self.fetches.run_ended(source_id, wait=wait):
                logger.log(
                    source_trouble.level_of_a_try(source_id, "INFO"),
                    "Not looking for commit {commit} of branch {branch} any more: no fetch of "
                    "clone {source_id} brought it in {minutes:.0f} minutes",
                    commit=given_up.commit,
                    branch=given_up.branch,
                    source_id=source_id,
                    minutes=SEARCH_TIME / 60,
                )
        await GitPolicyFetcher.run_due_repack(source_id, wait_for_lock=True)

    async def _tell_after_fetch(
        self, source_id: str, url: str, asked: frozenset[str] | None, refreshed: frozenset[str]
    ) -> None:
        """Have the other scopes told whose branches a sync's fetch moved.

        A pass looks at its clones once, at its end.

        Args:
            source_id: The clone that was fetched.
            url: Its source's URL.
            asked: The branches the fetch asked for: None for every branch.
            refreshed: Those that a failed refresh had asked for. Their scopes are looked at
                also when the branch did not move: one that moved there may not have been told.
        """
        if self._passes:
            await self._owe_first_behind(source_id, url)
        if GitPolicyFetcher.current_pass_started() is not None:
            asked = refreshed
        await self._owe_scopes_behind(
            source_id,
            url,
            asked=asked,
            unless=refreshed,
            line="Telling {count} more scopes on {branches} branches of {url}: "
            "a fetch for another scope brought new commits",
        )

    async def _follow_up_pass(
        self, urls: Mapping[str, str], *, unreached: Collection[str], every_scope: bool
    ) -> None:
        """Have the scopes told that a pass left behind the heads of their branches.

        A pass's fetch moves the branch of scopes it does not poll, too. And a clone whose fetch
        failed, or was not tried, may hold commits that a server stopped before it told them.
        After a pass of every scope such a clone is fetched again until that works; what tries a
        poll's again is the next poll.

        Args:
            urls: The source ids of the clones the pass synced, each with its source's URL.
            unreached: Those the pass could not fetch, for a reason that may pass by itself.
            every_scope: The pass was one of every scope: compare every branch, moved or not.
        """
        if every_scope:
            # A clone made since the pass read the scopes is not among its own.
            urls = {**self._left_to_pass, **urls}
            self._left_to_pass.clear()
        for source_id, url in urls.items():
            if every_scope and source_id in unreached:
                self._owe_fetch(source_id, url, self.branches.on(source_id), refreshed=False)
            await self._owe_scopes_behind(
                source_id,
                url,
                only_moved=not every_scope,
                line="Telling {count} scopes on {branches} branches of {url} of commits that "
                "the sync pass found in the clone and did not tell them",
            )

    async def _owe_scopes_behind(
        self,
        source_id: str,
        url: str,
        *,
        line: str,
        asked: frozenset[str] | None = None,
        only_moved: bool = True,
        unless: Collection[str] = (),
    ) -> None:
        """Put the scopes on the owed list whose clients were not told their branch's head.

        They are due at once, those on the branches with the fewest scopes first. While a pass of
        every scope runs, a branch with more than _FEW_SCOPES is left to it: the pass is telling
        them, and looks at every branch at its end. The few scopes of a smaller branch don't wait
        for that.
        """
        tracked = self.branches.on(source_id, asked)
        if self._full_passes:
            small = {
                branch: scope_ids
                for branch, scope_ids in tracked.items()
                if len(scope_ids) <= _FEW_SCOPES
            }
            if len(small) < len(tracked):
                self._left_to_pass[source_id] = url
            tracked = small
        clone = confined_clone_path(self._base_dir, source_id)
        if not tracked or clone is None:
            return
        # Taken before the clone is read: when it is made again meanwhile, what was
        # found in the old one is not noted for the new one (GitPolicyFetcher._clone).
        compared_heads = GitPolicyFetcher.compared_heads.setdefault(source_id, {})
        compared = await self._compare(
            Path(clone), url, tracked, only_moved=only_moved, unless=unless
        )
        # Not the scopes that are on the list already: those were logged as they came on it.
        found = [sum(scope_id not in self.owed for scope_id in c.behind) for c in compared]
        if count := sum(found):
            branches = sum(more > 0 for more in found)
            logger.info(line, count=count, branches=branches, url=redact_url(url))
            metrics.increment("opal_server.scopes.siblings_told", value=count)
        for branch, head, scope_ids, complete in compared:
            await self._owe(source_id, scope_ids)
            if complete:
                compared_heads[branch] = head

    async def _owe_first_behind(self, source_id: str, url: str) -> None:
        """Put the scopes that come first on the owed list, if a fetch in a pass left them behind.

        The pass tells the scopes in an order of its own, and has them compared at its end.
        """
        first: dict[str, list[str]] = defaultdict(list)
        for scope_id in self.owed.coming_first():
            place = self.branches.place_of(scope_id)
            if place is not None and place[0] == source_id:
                first[place[1]].append(scope_id)
        clone = confined_clone_path(self._base_dir, source_id)
        if not first or clone is None:
            return
        for branch in await self._compare(Path(clone), url, first, only_moved=False):
            await self._owe(source_id, branch.behind)

    async def _compare(
        self,
        clone: Path,
        url: str,
        tracked: Mapping[str, Collection[str]],
        *,
        only_moved: bool,
        unless: Collection[str] = (),
    ) -> list[ComparedBranch]:
        """Compare scopes with the heads of their branches (GitPolicyFetcher.scopes_behind).

        Returns:
            The compared branches. It is empty when that fails: every scope is on the owed list
            then, and its own sync finds out.
        """
        try:
            return await GitPolicyFetcher.scopes_behind(
                clone,
                tracked,
                owes=self._owes_every_directory,
                only_moved=only_moved,
                unless=unless,
            )
        except Exception as e:  # noqa: BLE001  # logged; each scope's own sync finds out instead
            scope_ids = [s for on_branch in tracked.values() for s in on_branch]
            logger.warning(
                "Could not find which scopes of {url} were not told of its new commits, "
                "looking at each of the {count} by itself: {err}",
                url=redact_url(url),
                count=len(scope_ids),
                err=describe_error(e),
            )
            await self._owe(clone.name, scope_ids)
            return []

    async def _owe(self, source_id: str, scope_ids: Iterable[str]) -> None:
        """Put scopes of a clone on the owed list, due at once, in lots the event loop can bear."""
        for lot in itertools.batched(scope_ids, _OWED_AT_ONCE, strict=False):
            for scope_id in lot:
                self.owed.owe(scope_id, source_id, rank=self.branches.rank(scope_id))
            await asyncio.sleep(0)

    def note_answered_early(self, source_id: str, scope_ids: Collection[str]) -> None:
        """Have scopes told before the others whose clients got a policy that a fetch may replace.

        That is once the fetch they asked for has them on the owed list, or at once when it did
        already. A fetch that brings nothing puts none there, and nobody is told.

        During a pass, whose fetch may be over, they go on the list whether behind or not. One
        that there is nothing new for leaves it, and its clients are told nothing.

        Args:
            source_id: The scopes' clone.
            scope_ids: The scopes.
        """
        self.owed.first(scope_ids)
        if not self._passes:
            return
        for scope_id in scope_ids:
            if self.branches.source_of(scope_id) == source_id:
                self.owed.owe(scope_id, source_id, rank=self.branches.rank(scope_id))

    def _owes_every_directory(self, scope_id: str) -> bool:
        """Whether a scope's clients are owed a repoint's notice of every directory (_told)."""
        record = self._told.get(scope_id)
        return record is not None and record[1] is None

    def _note_told(self, scope_id: str, source_id: str, owed_number: int | None) -> None:
        """Take a scope off the owed list: its sync told its clients, or found no branch to tell of.

        Args:
            scope_id: The scope.
            source_id: The source its sync was of.
            owed_number: The scope's number on the list as the sync started.
        """
        self.owed.told(scope_id, source_id, owed_number)
        if not self.owed:
            self._logged_not_sent.clear()

    def _note_not_sent(self, scope: Scope, source_id: str, err: NoticeNotSentError) -> None:
        """Put a scope whose clients were not told of a change on the owed list, and log it.

        Logged above DEBUG once for each clone and reason: what keeps one scope's notice from
        going out mostly keeps every scope's on the clone, at every try.
        """
        self.owed.failed(scope.scope_id, source_id, rank=self.branches.rank(scope.scope_id))
        case = (source_id, err.reason)
        if case in self._logged_not_sent:
            level = "DEBUG"
        elif err.reason in {"clone_unreadable", "build_failed"}:
            level = "ERROR"
        else:
            level = "WARNING"
        self._logged_not_sent.add(case)
        logger.log(
            level,
            "Could not tell the clients of scope {scope_id} of a change (remote: {url}): "
            "{reason}: {err}. It is tried again until they were told, and logged at DEBUG "
            "meanwhile, as is every other scope of this clone",
            scope_id=scope.scope_id,
            url=redact_url(scope.policy.url),
            reason=err.reason,
            err=err,
        )
        logger.opt(exception=err).debug(
            "traceback for the notice of scope {scope_id} that did not go out",
            scope_id=scope.scope_id,
        )

    async def tell_owed_scopes(self) -> None:
        """Sync the scopes on the owed list as they come due, until cancelled.

        The leader runs it next to its sync passes. A clone's due scopes are synced in one run,
        as many at once as a pass syncs of a clone.
        """
        await self._run_as_due(self.owed.next_clone, self._tell_owed_scopes_of)

    async def _run_as_due(
        self, next_clone: Callable[[], Awaitable[str]], run: Callable[[str], Awaitable[None]]
    ) -> None:
        """Do the runs of a list's clones as they come due, until cancelled.

        SCOPES_GIT_MAX_WORKERS clones at once.

        Args:
            next_clone: Waits for the next one, and gives its source id.
            run: One clone's run.
        """
        slots = asyncio.Semaphore(max(1, opal_server_config.SCOPES_GIT_MAX_WORKERS))

        async def run_one(source_id: str) -> None:
            try:
                await run(source_id)
            except Exception:
                # Raised, it would end every other clone's run, and this loop.
                logger.exception("A run over what is owed for a scope clone failed")
            finally:
                slots.release()

        async with asyncio.TaskGroup() as runs:
            while True:
                await slots.acquire()
                runs.create_task(run_one(await next_clone()))

    async def _tell_owed_scopes_of(self, source_id: str) -> None:
        """One clone's run: sync its due scopes until none is left, or nobody can be told."""
        started = time.monotonic()
        told = 0
        running = 1
        reads = asyncio.Semaphore(_RECORDS_READ_AT_ONCE_PER_CLONE)

        async def lane() -> None:
            nonlocal told, running
            while (scope_id := self.owed.next_on(source_id)) is not None:
                # As long as there are more: scopes come on the list during the run too, and one
                # that began with a single scope may have the many of a shared branch to tell.
                if running < _SCOPES_IN_FLIGHT_PER_CLONE:
                    running += 1
                    lanes.create_task(lane())
                if await self._sync_owed_scope(scope_id, source_id, reads):
                    told += 1
            running -= 1

        frozen = self._freezes_notices()
        try:
            if not frozen:
                async with asyncio.TaskGroup() as lanes:
                    lanes.create_task(lane())
        finally:
            self.owed.run_ended(source_id, nobody_reached=frozen)
        if told:
            logger.info(
                "Told the clients of {count} owed scope(s) in {seconds:.1f}s",
                count=told,
                seconds=time.monotonic() - started,
            )

    async def _sync_owed_scope(
        self, scope_id: str, source_id: str, reads: asyncio.Semaphore
    ) -> bool:
        """Sync one scope of a clone's run; whether it is told, and off the list.

        On whichever source the scope is stored by now: a repoint's sync may have been the one
        that did not tell its clients. When the clone lacks the scope's branch, a fetch that
        asked for it since this sync began stands in for its own: one serves all in line.
        """
        try:
            await self.sync_scope(
                scope_id=scope_id,
                req_time=dt.datetime.now(dt.UTC),
                only_tells=True,
                counts_in_backoff=False,
                reads=reads,
            )
        except ScopeNotFoundError:
            self.owed.drop(scope_id)
            self.forget_scope(scope_id)
            return False
        except Exception as e:  # noqa: BLE001  # logged, and the scope stays on the list
            logger.warning(
                "Could not sync scope {scope_id}, whose clients are to be told of a change: {err}",
                scope_id=scope_id,
                err=describe_error(e),
            )
        return self.owed.tried(scope_id, source_id)

    async def tell_refused_scopes(self) -> None:
        """Have the scopes told that were refused their policy, once it can be served.

        Until cancelled. The leader runs it next to its sync passes. It looks at a branch when a
        worker's note names it, after each fetch of it that worked, and once there is a copy.
        """
        while True:
            source_id, branch = await self.refused.next_branch()
            try:
                await self._look_at_refused(source_id, branch)
            except Exception as e:  # noqa: BLE001  # logged; the branch is looked at again later
                logger.warning(
                    "Could not find out whether clone {source_id} can serve branch {branch} to "
                    "the scopes it was refused to, looking again after its next fetch or "
                    "refusal: {err}",
                    source_id=source_id,
                    branch=branch,
                    err=describe_error(e),
                )

    async def _look_at_refused(self, source_id: str, branch: str) -> None:
        """Have the refused scopes on a branch told that can be served now, or the branch fetched.

        They go on the owed list, for a notice of every directory. The commit may be one they
        were told of before, and their clients have no policy. While the clone lacks the branch,
        those are told that there is a copy for.
        """
        clone = confined_clone_path(self._base_dir, source_id)
        if clone is None:
            self.refused.drop(source_id, branch)
            return
        met = {
            since
            for since in self.refused.needs(source_id, branch)
            if await can_be_served(Path(clone), branch, fetched_since=since)
        }
        on_branch = self.branches.on(source_id).get(branch, ())
        scope_ids = self.refused.take(source_id, branch, met=met, on_branch=on_branch)
        if scope_ids:
            logger.info(
                "Clone {source_id} can serve branch {branch} now: telling the clients of {count} "
                "scope(s) that were refused it to fetch their policy",
                source_id=source_id,
                branch=branch,
                count=len(scope_ids),
            )
        for lot in itertools.batched(scope_ids, _OWED_AT_ONCE, strict=False):
            for scope_id in lot:
                self._record_told(scope_id, None)
                self.owed.owe(scope_id, source_id, rank=self.branches.rank(scope_id))
            await asyncio.sleep(0)
        since = self.refused.waits_since(source_id, branch)
        if since is None:
            return
        if self.copies is not None and not await can_be_served(Path(clone), branch):
            await self._look_for_copies(self.copies, source_id, branch)
            since = self.refused.waits_since(source_id, branch)
            # With copies a scope whose clone is missing is on the list too. Its sync makes the
            # clone, at a pace of its own.
            if since is None or not await run_sync(Path(clone).is_dir):
                return
        if await run_sync(fetch_mark_after, Path(clone), branch, since) is None:
            await self._need_fetch(source_id, branch)

    async def _look_for_copies(self, copies: PolicyCopies, source_id: str, branch: str) -> None:
        """Have the scopes told that were refused a branch, and that there is a copy for now.

        Each copy is read as for a policy request: what only the index says is there would have a
        client told, and refused again. A scope is told of a copy once. One whose clients are
        refused after that waits for the next copy, or for the branch.

        They don't go on the owed list: the sync of a scope tells nobody of a branch that the
        clone lacks.
        """
        if self._freezes_notices():
            return
        await self._read_refused(source_id, branch)
        for filters, scope_ids in self.branches.by_filters(source_id, branch).items():
            if not self.refused.wait_for_copy(source_id, branch, scope_ids):
                continue
            copy = await copies.read(source_id, branch, filters)
            if copy.bundle is None:
                continue
            waiting = self.refused.wait_for_copy(source_id, branch, scope_ids, copy=copy.mark)
            told = await self._tell_of_copy(waiting, _notice_of(copy.bundle), copy.mark)
            if told:
                logger.info(
                    "There is a copy of the policy of branch {branch}, which clone {source_id} "
                    "lacks: told the clients of {count} scope(s) that were refused it to fetch it",
                    branch=branch,
                    source_id=source_id,
                    count=told,
                )

    async def _read_refused(self, source_id: str, branch: str) -> None:
        """Read the scopes that were refused a branch on which the index does not have them.

        The PUT that stored one may not have reached this server. One that is not on the branch by
        now is forgotten.
        """
        known = self.branches.on(source_id).get(branch, ())
        for scope_id in self.refused.named_but_not_in(source_id, branch, known):
            try:
                scope = await self._scopes.get(scope_id)
            except ScopeNotFoundError:
                self.forget_scope(scope_id)
                continue
            if self._note_read(scope) != source_id or scope.policy.branch != branch:
                self.refused.forget(scope_id)

    async def _tell_of_copy(
        self, scope_ids: Sequence[str], notice: PolicyUpdateMessageNotification, mark: bytes
    ) -> int:
        """Tell the clients of some scopes to fetch the policy that there is a copy of.

        A scope whose notice does not go out stays on the list, and is looked at again with the
        next look for copies.

        Returns:
            How many scopes were told.
        """
        endpoint = cast("PubSubEndpoint", self._pubsub_endpoint)
        failed: NoticeNotSentError | None = None
        told = 0

        async def tell(scope_id: str) -> None:
            nonlocal failed, told
            began = time.time()
            try:
                await _publish_notice(endpoint, scope_id, notice, reused=True)
            except NoticeNotSentError as e:
                failed = e
                return
            told += 1
            self.refused.told_of_copy(scope_id, began, mark)
            # Once the branch is back, its head is told as a change of the whole policy.
            self._record_told(scope_id, None)

        for lot in itertools.batched(scope_ids, _COPY_NOTICES_AT_ONCE, strict=False):
            await asyncio.gather(*(tell(scope_id) for scope_id in lot))
        if failed is not None:
            logger.log(
                "DEBUG" if self._copy_notices_fail else "WARNING",
                "Could not tell the clients of {count} scope(s) that there is a copy of the "
                "policy they were refused: {err}. It is tried again within seconds (logged at "
                "DEBUG until it works)",
                count=len(scope_ids) - told,
                err=failed,
            )
        if scope_ids:
            self._copy_notices_fail = failed is not None
        return told

    async def _need_fetch(self, source_id: str, branch: str) -> None:
        """Have a branch fetched that was refused to a scope, with no fetch of it since.

        One that failed since is on the ``fetches`` list, or in its source's backoff.
        """
        scope = await self._stored_scope_on(
            source_id, [branch], or_else=self.refused.named_on(source_id, branch)
        )
        if scope is None:
            self.refused.drop(source_id, branch)
        elif GitPolicyFetcher.can_be_fetched(branch):
            host = source_host(scope.policy.url) or source_id
            self.fetches.need(source_id, host, branch)

    def _freezes_notices(self) -> bool:
        """Whether a backbone gap would freeze a notice to clients published now."""
        endpoint = self._pubsub_endpoint
        return isinstance(endpoint, FreezingPubSubEndpoint) and endpoint.would_freeze(
            policy_topics([Path()])
        )

    async def _scope_to_sync(
        self,
        scope_id: str | None,
        *,
        owes: bool,
        repointed: bool,
        reads: AbstractAsyncContextManager[object],
    ) -> Scope:
        """The stored scope ``scope_id`` names, for sync_scope called without a scope.

        Args:
            scope_id: The scope's id.
            owes: Nothing else tries the sync again when the store cannot be read now.
            repointed: The sync is a repoint's (sync_scope's ``notify_all``).
            reads: Held while the record is read.
        """
        if scope_id is None or scope_id == "":
            msg = "scope_id not set for sync_scope"
            raise AssertionError(ValueError(msg))
        try:
            async with reads:
                return await self._scopes.get(scope_id)
        except ScopeNotFoundError, ScopeRecordError, ValidationError:
            # The store answered: it says the same the next time.
            raise
        except Exception:
            if owes:
                self._owe_unread(scope_id, repointed=repointed)
            raise

    def _owe_unread(self, scope_id: str, *, repointed: bool) -> None:
        """Make good a sync that could not read its scope, by where the index has the scope.

        Its branch is fetched once the store can be read, and the scopes on it are told. A scope
        that was repointed may have left that branch: it goes on the owed list, whose sync reads
        the new record, for a notice of every directory. Nothing is done for a scope that the
        index does not know.
        """
        place = self.branches.place_of(scope_id)
        if place is None:
            return
        source_id, branch = place
        if repointed:
            self._record_told(scope_id, None)
            self.owed.owe(scope_id, source_id, rank=self.branches.rank(scope_id))
        elif GitPolicyFetcher.can_be_fetched(branch):
            # Its host is not known here: that is in the record.
            self.fetches.need(source_id, source_id, branch)

    def _liveness_probe(self, scope_id: str, source_id: str) -> Callable[[], Awaitable[bool]]:
        """The probe a scope's fetcher asks whether the scope is still stored on ``source_id``."""

        async def _scope_still_exists() -> bool:
            # Also confirms the scope still points at the source this
            # fetcher is syncing: after a repoint the old source was
            # already purged, so cloning it again would strand a dir that
            # nothing reclaims (no later purge names that source).
            # Bounded as a whole: the fetcher asks under the clone's
            # lock_source, and the Redis client's own timeouts bound only
            # each connect and each reply (the URL can change them; a
            # connection error is retried once). A TimeoutError fails open
            # there, as any other error of the read does.
            timeout = opal_server_config.SCOPES_STORE_READ_TIMEOUT
            read = self._scopes.get(scope_id)
            try:
                fresh = await (asyncio.wait_for(read, timeout=timeout) if timeout > 0 else read)
            except ScopeNotFoundError:
                return False
            if not isinstance(fresh.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
                return False
            return GitPolicyFetcher.source_id(fresh.policy) == source_id

        return _scope_still_exists

    async def delete_scope(self, scope_id: str) -> None:
        """Delete the scope, and purge its clone unless another scope shares it.

        A record that cannot be read is deleted too, and its clone left to the orphan sweep: which
        one it is, only the record says.

        Args:
            scope_id: The scope to delete.

        Raises:
            ScopeNotFoundError: No scope ``scope_id`` is stored.
        """
        with tracer.trace("scopes_service.delete_scope", resource=scope_id):
            logger.info("Delete scope: {}", scope_id)
            try:
                scope = await self._scopes.get(scope_id)
            except (ScopeRecordError, ValidationError) as e:
                logger.warning(
                    "Deleting the stored record of scope {scope_id}, which cannot be read: "
                    "{error}. Its clone stays until the orphan sweep removes it",
                    scope_id=scope_id,
                    error=describe_error(e),
                )
                if self._source_changes is not None:
                    # For the reason given below: its clients may hold a policy of before.
                    await self._source_changes.note_filter_change(scope_id)
                await self._scopes.delete(scope_id)
                return

            if not isinstance(scope.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
                # Mirrors sync_scope: only git sources have a clone dir and
                # fetcher caches to clean up.
                logger.warning(
                    "Scope {} has a non-git policy source, deleting the scope record only",
                    scope_id,
                )
                await self._scopes.delete(scope_id)
                return

            deleted_source_id = GitPolicyFetcher.source_id(scope.policy)
            scope_dir = GitPolicyFetcher.repo_clone_path(self._base_dir, scope.policy)

            if self._source_changes is not None:
                # The scope may be stored again with other filters, while its clients still hold
                # the policy of these: nothing else would tell that PUT, which finds no record,
                # from a new scope's.
                await self._source_changes.note_filter_change(scope_id)
            try:
                await self._scopes.delete(scope_id)
            finally:
                # The publish must stay reachable even when the record delete
                # raises an ambiguous outcome (committed server-side, error
                # surfaced to the client): the retry is a 204 no-op
                # (ScopeNotFoundError), so a publish gated on a clean delete
                # would orphan the purge permanently. Over-publishing
                # self-heals: the leader's sibling-check sees a still-live
                # record and keeps everything. Memory entries (all workers,
                # this one included) drop when the leader's confirmation
                # broadcast arrives.
                # FLOOR, not the primary path. The publish above is the fleet-
                # wide purge, but it is droppable at shipped defaults: a DELETE
                # usually lands on a non-leader worker (SERVER_WORKER_COUNT
                # defaults to the core count) and must traverse the broadcaster,
                # while a NON-LEADER worker only has a broadcaster reader if it
                # has a connected client or STATISTICS_ENABLED (default False).
                # (The LEADER always has one: its watcher enters a listening
                # context unconditionally — policy/watcher/task.py — so the
                # earlier claim that the leader could be deaf was backwards.)
                # A backbone outage still loses the message for everyone. If it
                # never arrives, nothing removes the dir — and on master
                # delete_scope removed it INLINE here, with no broadcast
                # involved, so without this the lost-broadcast case is a
                # regression against the merge base rather than parity with it.
                #
                # Backgrounded because DELETE's latency is bounded by contract
                # and this takes lock_source, which a sync holds across a whole
                # clone/fetch (unbounded when SCOPES_GIT_FETCH_TIMEOUT is 0).
                #
                # LOAD-BEARING ORDER: scheduled BEFORE the publish below, never
                # after it. publish() can raise a broadcaster error (see
                # LeaderScopePurger._purge_and_log), and SCOPES_PURGE_CHANNEL is
                # freeze-exempt, so during a backbone gap it is attempted and
                # fails rather than being deferred. Scheduling after it would
                # therefore skip the floor in precisely the degraded case the
                # floor exists to cover. create_task only schedules — the floor
                # cannot delay the publish or the response.
                #
                # It is a floor, not a guarantee: master serialized the record
                # delete and the sibling check under one lock, so the LAST of
                # two concurrent sibling deleters always saw no sharer. Here the
                # record delete is outside the lock, so an unlucky interleaving
                # can have both deleters see the other as still-live and both
                # skip. The leader's sibling-checked purge is the authoritative
                # path; this only guarantees that a delete reclaims at least the
                # serving pod's copy regardless of broadcaster state.
                task = asyncio.create_task(
                    self._purge_local_clone_best_effort(deleted_source_id, scope_dir, scope_id)
                )
                self._local_purges.add(task)
                task.add_done_callback(self._local_purges.discard)
                if self._pubsub_endpoint is not None:
                    await self._pubsub_endpoint.publish(
                        [opal_server_config.SCOPES_PURGE_CHANNEL],
                        ScopePurgeCommand(
                            source_id=deleted_source_id,
                            clone_path=str(scope_dir),
                            scope_id=scope_id,
                            reason="delete",
                        ).model_dump(),
                    )

    async def _purge_local_clone_best_effort(
        self, deleted_source_id: str, scope_dir: Path, scope_id: str
    ) -> None:
        """Remove THIS process's clone dir and fetcher cache entries for a deleted scope's source.

        Remove THIS process's clone dir + fetcher cache entries for a
        deleted scope's source, unless a surviving scope still shares them.

        Restores the floor master had (``_purge_source_cache_if_unshared``),
        with two changes master did not have:

        - the store read is bounded by SCOPES_STORE_READ_TIMEOUT, because it is
          taken under ``lock_source`` and the Redis client's own timeouts bound
          only each connect and each reply, of which a read of every scope
          makes many;
        - the removal is skipped while a git op is in flight for the source.
          Master freed the handle unconditionally; freeing one a lingering
          timed-out call still holds on a pool thread is the
          use-after-free class 89e090be fixed. Only the orphan sweep owns that
          case: the leader's purge does no disk work and the
          deferred retry was cut, so a delete whose remote is hung leaves the
          dir until the sweep reclaims it.
        """
        # Every other destructive path in this series derives its target from
        # source_id via confined_clone_path and refuses a malformed id; this one
        # took the caller's Path. It is not wire-controlled (it comes from the
        # stored record, not a pub/sub message), so this is consistency rather
        # than a live hole — but "the one rmtree that skips the check" is not a
        # sentence worth leaving in a series about unsafe deletes.
        safe_path = confined_clone_path(self._base_dir, deleted_source_id)
        if safe_path is None or safe_path != str(scope_dir):
            logger.warning(
                "Skipping the local clone purge for scope {}: derived "
                "path {!r} does not match {!r}",
                scope_id,
                safe_path,
                str(scope_dir),
            )
            return
        try:
            async with GitPolicyFetcher.lock_source(deleted_source_id):
                # I4: drain the entry lock_source minted on every exit that
                # abandons this source — the early returns below included, which
                # previously leaked one each. NOT on the live-sibling path: that
                # source is still in use, and the bed asserts the entry survives
                # a sibling delete. Same rule and same lock-identity guard as
                # LeaderScopePurger.purge_source_if_unshared.
                minted = GitPolicyFetcher.repo_locks.get(deleted_source_id)
                try:
                    try:
                        timeout = opal_server_config.SCOPES_STORE_READ_TIMEOUT
                        check = find_scope_sharing_source(self._scopes, deleted_source_id)
                        sharer = await (
                            asyncio.wait_for(check, timeout=timeout) if timeout > 0 else check
                        )
                    except Exception as e:  # noqa: BLE001  # any failure keeps the clone (logged)
                        # KEEP the clone, unlike master. Master purged defensively
                        # on any scan failure, reasoning that over-purging
                        # self-heals. It does not self-heal cheaply here: if a
                        # sibling scope does share this source, deleting its clone
                        # takes a LIVE tenant's policy offline until the re-clone
                        # completes — and the trigger is a transient store blip.
                        # The cost of keeping is an orphan dir, the orphan
                        # sweep's to reclaim: disk against availability, and this
                        # is a best-effort floor, so it takes the conservative
                        # branch when it cannot tell.
                        logger.warning(
                            "Local sibling check for {} failed "
                            "after deleting scope {}; keeping this "
                            "worker's clone (it stays until the orphan sweep "
                            "reclaims it): {}",
                            deleted_source_id,
                            scope_id,
                            describe_error(e),
                        )
                        return
                    if sharer is not None:
                        logger.info(
                            "Scope {} still shares source {}, keeping this worker's clone",
                            sharer,
                            deleted_source_id,
                        )
                        minted = None  # live source — leave its lock alone
                        return
                    if git_op_in_flight(deleted_source_id):
                        logger.info(
                            "Skipping the local clone purge for "
                            "{}: a git operation is still in "
                            "flight; the dir stays until the orphan sweep "
                            "reclaims it",
                            deleted_source_id,
                        )
                        return
                    GitPolicyFetcher.forget_repo(safe_path)
                    GitPolicyFetcher.forget_fetches(deleted_source_id)
                    # Same reason as the fetches: no live scope on this
                    # worker points at the source any more, so an entry kept
                    # here is counted in the sources_in_backoff gauge for the
                    # life of the process — and would suppress the first sync
                    # of a scope later re-created against the same URL, on the
                    # strength of a deleted scope's failure history.
                    GitPolicyFetcher.forget_source_backoff(deleted_source_id)
                    GitPolicyFetcher.forget_repack_due(deleted_source_id)
                    await _remove_deleted_scope_clone(safe_path, scope_id)
                finally:
                    if (
                        minted is not None
                        and GitPolicyFetcher.repo_locks.get(deleted_source_id) is minted
                    ):
                        # Popped while the lock is held: lock_source waiters
                        # re-check the dict entry after acquiring and retry on the
                        # freshly-minted lock.
                        GitPolicyFetcher.repo_locks.pop(deleted_source_id, None)
        except Exception:
            # Detached background task: without this an unexpected failure
            # surfaces only as asyncio's unretrieved-exception noise.
            logger.exception(
                "Best-effort local clone purge for source {} (scope {}) failed",
                deleted_source_id,
                scope_id,
            )

    async def stop(self) -> None:
        """Await the best-effort local clone purges delete_scope spawned.

        Without this a DELETE that returns 204 and is followed by SIGTERM loses
        its floor: the task is detached, nothing else references it, and the
        clone dir it was about to remove survives until the orphan sweep, when
        on, reclaims it.

        Best-effort and expected to be bounded by the caller: each task takes
        lock_source, which a sync can hold across a whole clone/fetch. The
        watcher calls this after cancelling its tasks and under a wait_for, the
        same discipline LeaderScopePurger.stop() already gets.
        """
        if self._local_purges:
            await asyncio.gather(*list(self._local_purges), return_exceptions=True)

    def _forget_unstored_scopes(self) -> None:
        """Drop what this process keeps of every scope that is not stored any more.

        Drop the _told record of a deleted scope and what the ``refused`` list
        keeps of it, and the
        GitPolicyFetcher.scope_branches and told_heads entries of a scope
        that is not stored on that source: a deleted scope, and a repointed
        scope under its old clone.

        forget_fetches drops a whole source, and only once no scope uses it,
        so without this a deleted scope that shared its clone kept its entry
        for the life of the process. Called once the ``branches`` index took
        over a read of every scope: a scope stored or repointed while that
        read ran is in the index, and keeps its entries.
        """
        for scope_id in [s for s in self._told if self.branches.source_of(s) is None]:
            del self._told[scope_id]
        for scope_id in self.refused.scope_ids():
            if self.branches.source_of(scope_id) is None:
                self.refused.forget(scope_id)
        for kept in (GitPolicyFetcher.scope_branches, GitPolicyFetcher.told_heads):
            for src_id, by_scope in list(kept.items()):
                for scope_id in [s for s in by_scope if self.branches.source_of(s) != src_id]:
                    del by_scope[scope_id]
                if not by_scope:
                    del kept[src_id]

    def _due_to_read_all(self) -> bool:
        """Whether the last read of every stored scope is _READ_ALL_SECONDS old, or was none."""
        read_at = self._read_all_at
        return read_at is None or asyncio.get_running_loop().time() - read_at >= _READ_ALL_SECONDS

    async def _read_every_scope(self) -> list[tuple[Scope, str]]:
        """Read every stored scope for a pass, and drop what is kept of those that are gone.

        Only here: a pass that reads some of the scopes can't tell of another one that it is gone.

        Returns:
            Each scope with its source id.
        """
        read_at = asyncio.get_running_loop().time()
        before_the_read = self.branches.mark()
        scopes = await self._scopes.all()
        warn_unmatched_required_repos(scopes)
        scopes_with_ids = self._index_read(scopes, since=before_the_read)
        self._forget_unstored_scopes()
        # The clones readiness waits for (SCOPES_READY_REQUIRED_REPOS): a
        # URL alone does not name the clone of a source with credentials.
        required_clones.note_stored_sources(scopes_with_ids)
        self._read_all_at = read_at
        return scopes_with_ids

    async def _read_polled_scopes(self) -> list[tuple[Scope, str]]:
        """Read the scopes with ``poll_updates`` alone, by the index.

        One that is stored no more leaves the index.

        Returns:
            Each scope with its source id.
        """
        polled = self.branches.polled()
        if not polled:
            return []
        before_the_read = self.branches.mark()
        scopes = await self._scopes.all_of(polled)
        return self._index_read(scopes, since=before_the_read, asked=polled)

    async def _read_for_poll(self) -> tuple[list[tuple[Scope, str]], bool]:
        """Read the scopes for a periodic pass: every one when that is due, or those that poll.

        A read of every scope raises for a single record that does not parse. The scopes known to
        poll are read all the same, and the next periodic pass tries to read every one again.

        Returns:
            Each scope with its source id, and whether every stored scope was read.
        """
        if self._due_to_read_all():
            try:
                return await self._read_every_scope(), True
            except Exception as e:
                if not self.branches.polled():
                    raise
                logger.error(  # noqa: TRY400  # one line: every poll says it until it is put right
                    "Could not read every stored scope, polling the scopes known to have "
                    "poll_updates: {err}",
                    err=describe_error(e),
                )
        return await self._read_polled_scopes(), False

    def _index_read(
        self, scopes: Iterable[Scope], *, since: int, asked: Collection[str] | None = None
    ) -> list[tuple[Scope, str]]:
        """Have the index take over a read of the store (TrackedBranches.replace).

        Returns:
            Each scope with its source id, computed once.
        """
        scopes_with_ids = [(scope, GitPolicyFetcher.source_id(scope.policy)) for scope in scopes]
        self.branches.replace(
            (
                (
                    scope.scope_id,
                    src_id,
                    scope.policy.branch,
                    filters_fingerprint(scope.policy),
                    scope.policy.poll_updates,
                )
                for scope, src_id in scopes_with_ids
            ),
            since=since,
            asked=asked,
        )
        return scopes_with_ids

    def _changed_since_told(self, scope: Scope, source_id: str) -> bool:
        """Whether a scope is on another source, branch or filters than its clients were told of.

        A PUT changed it whose message did not reach this server, or whose sync could not tell them.
        """
        source = scope.policy
        record = self._told.get(scope.scope_id)
        return record is not None and record[1] != _ToldAs(
            source_id, source.branch, filters_fingerprint(source)
        )

    async def sync_scopes(
        self,
        *,
        only_poll_updates: bool = False,
        notify_on_changes: bool = True,
        honor_backoff: bool = True,
        run_due_repacks: bool = True,
        on_fetched: OnFetched | None = None,
    ) -> None:
        """Sync every scope, in two phases, then repack the due clones.

        ``honor_backoff`` defaults to True because a whole-fleet pass is what
        the per-source backoff exists for: the periodic poll and the pre-fork
        boot preload both land here, and both re-attempt every source they
        know about. Honouring it in BOTH phases is what collapses the
        duplicate storm — phase 2 visits every scope that merely reuses a
        source, and for a source with no local clone each of those goes
        straight to a clone of its own, so one dead repo shared by N scopes
        costs N attempts per pass without it.

        The refresh-all endpoint passes False: see ScopesPolicyWatcherTask.

        The clones whose fetches left them at SCOPES_GIT_REPACK_PACK_LIMIT
        (in this pass or since the last one) are repacked last, once every
        notification of the pass is out; see GitPolicyFetcher.run_due_repacks.
        The pre-fork preload passes ``run_due_repacks=False``: there a repack
        would delay the start of every worker, and the forked leader's first
        pass runs what the preload marked.

        With ``only_poll_updates`` the pass reads the records of the scopes
        with ``poll_updates`` alone, and every scope's when the last such read
        is _READ_ALL_SECONDS old (_read_for_poll).

        ``on_fetched``, which only the preload passes, is awaited between the two phases:
        the second one looks at every scope, which may take long.
        """
        with tracer.trace("scopes_service.sync_scopes"):
            if only_poll_updates:
                scopes_with_ids, every_scope_read = await self._read_for_poll()
            else:
                scopes_with_ids, every_scope_read = await self._read_every_scope(), True
            # From the index, in every pass: always the true total rather than
            # flapping with what the pass reads.
            metrics.gauge("opal_server.scopes.count", self.branches.count())
            # By the index, and from before the filter below: a git
            # command-line fetch of the pass asks for every branch the clone's
            # scopes track, so that phase 2, and the scopes this pass does not
            # poll, find theirs fetched. A scope this pass does not poll is
            # alive all the same, and so is the repack a refresh of it marked
            # due.
            source_ids = (
                self.source_ids() if every_scope_read else {src_id for _, src_id in scopes_with_ids}
            )
            tracked_branches = {
                src_id: frozenset(self.branches_of(src_id)) for src_id in source_ids
            }
            # Once per pass as well as on transitions: a DogStatsD gauge is
            # NO DATA between sends, and the steady state the backoff creates
            # (dead sources parked for the cap) has almost no transitions.
            emit_sources_in_backoff()
            if only_poll_updates:
                # Only sync scopes that have polling enabled (in a periodic check), and those
                # that a read of every scope shows to have changed without a sync of theirs.
                scopes_with_ids = [
                    (scope, src_id)
                    for scope, src_id in scopes_with_ids
                    if scope.policy.poll_updates or self._changed_since_told(scope, src_id)
                ]

            logger.info(
                "OPAL Scopes: syncing {} scopes in the background (polling updates: {})",
                len(scopes_with_ids),
                only_poll_updates,
            )

            # Partition into distinct repos (cloned/fetched once, with priority
            # so every repo is pulled asap) and the scopes that merely reuse an
            # already-handled repo (checked for changes only), grouped by the
            # clone they reuse.
            unique_scopes = []
            duplicate_scopes: dict[str, list[Scope]] = defaultdict(list)
            seen_source_ids = set()
            for scope, src_id in scopes_with_ids:
                if src_id in seen_source_ids:
                    duplicate_scopes[src_id].append(scope)
                else:
                    seen_source_ids.add(src_id)
                    unique_scopes.append(scope)

            # In flight until both phases are done, so that no repack starts
            # meanwhile (see GitPolicyFetcher.sync_pass), this pass's own
            # included.
            started = time.monotonic()
            with (
                self._pass_running(every_scope=not only_poll_updates),
                GitPolicyFetcher.sync_pass(
                    tracked_branches, complete=every_scope_read
                ) as sync_pass,
            ):
                # Phase 1 clones/fetches every distinct repo; phase 2 then checks the
                # duplicates against those now-present repos.
                #
                # The two phases have different cost profiles, so they get separate
                # bounds. Phase 1 does the network clone/fetch, so it is capped at
                # SCOPES_GIT_MAX_WORKERS: one unreachable repo then only stalls its
                # own slot, not the whole pass. Its scope holds that slot until
                # its sync returns: up to the fetch timeout for a fetch, and up
                # to the clone timeout for a clone, whose git op gives its live
                # slot back at the fetch timeout but not this one, so more
                # stalled clones than slots make the pass move on in rounds of
                # the clone timeout. A scope
                # takes its slot here before its git op asks for a live one, so
                # these slots keep the live slots' reserve for other hosts too:
                # otherwise one host's scopes first in line would take them all,
                # and the other hosts' scopes would wait for them as before.
                pass_hosts = {host for s in unique_scopes for host in _scope_hosts(s)}
                git_semaphore = HostReserveSemaphore(
                    opal_server_config.SCOPES_GIT_MAX_WORKERS,
                    several_hosts=len(pass_hosts) > 1,
                )
                await self._sync_scopes_concurrently(
                    [[scope] for scope in unique_scopes],
                    git_semaphore,
                    hosts_of=_scope_hosts,
                    force_fetch=True,
                    notify_on_changes=notify_on_changes,
                    honor_backoff=honor_backoff,
                )
                # Every stored source is checked by now; a poll's pass, which
                # leaves scopes out, does not count them.
                if not only_poll_updates:
                    _log_private_sources_at_start(scopes_with_ids)
                if on_fetched is not None:
                    await on_fetched(sync_pass.started.timestamp(), tracked_branches)

                # Phase 2 is local-only in the common case: the repos were just
                # handled in phase 1, so _should_fetch returns False and no network
                # fetch happens (only a disk open + change-check + notify), also
                # for a scope whose branch the remote lacks, since its clone was
                # fetched after this pass started (current_pass_started).
                # It shares the loop's default executor (the same pool that serves
                # policy bundles), so bound it by the SAME SCOPES_GIT_MAX_WORKERS
                # knob as phase 1 rather than a hard-coded floor: an operator who
                # lowers the knob to protect a small pod must be able to lower phase
                # 2 too, and over-subscribing that ~min(32, cpu+4)-thread pool only
                # queues work and contends with bundle serving. (The earlier
                # max(..., 32) made 32 a floor the knob could never reduce below.)
                # A clone's scopes share one slot (_SCOPES_IN_FLIGHT_PER_CLONE of
                # them at once in it): as tasks of their own they took their
                # slots before waiting for the clone's lock_source, so one clone
                # whose sync was slow filled every slot and no other clone's
                # scope ran until it was done.
                local_concurrency = max(1, opal_server_config.SCOPES_GIT_MAX_WORKERS)
                local_semaphore = asyncio.Semaphore(local_concurrency)
                await self._sync_scopes_concurrently(
                    duplicate_scopes.values(),
                    local_semaphore,
                    force_fetch=False,
                    notify_on_changes=notify_on_changes,
                    honor_backoff=honor_backoff,
                )

            # Only a push that more than one scope was told of: a single one's
            # line ("Triggering policy update") says it all.
            told, commits = sync_pass.told.total(), len(sync_pass.told)
            if told > commits:
                logger.info(
                    "Told {count} scopes of {commits} new commits in {seconds:.1f}s",
                    count=told,
                    commits=commits,
                    seconds=time.monotonic() - started,
                )

            if notify_on_changes:
                await self._follow_up_pass(
                    {src_id: scope.policy.url for scope, src_id in scopes_with_ids},
                    unreached=sync_pass.unreached,
                    every_scope=not only_poll_updates,
                )

            # Last, after both phases' notifications: a repack holds its
            # clone's lock_source for seconds to minutes, and run inside the
            # fetching sync in phase 1 it held up every phase-2 scope.
            if run_due_repacks:
                await GitPolicyFetcher.run_due_repacks(
                    tracked_branches.keys() if every_scope_read else None
                )

    async def clone_for_start(
        self, to_clone: Sequence[Scope], stored: Sequence[tuple[Scope, str]]
    ) -> None:
        """Make the clones a server that starts from its disk waits for, and tell nobody.

        Stands in for the pre-fork preload's sync pass then. It looks at no other scope: the
        leader's first pass does.

        Args:
            to_clone: One scope for each clone to make.
            stored: Every stored scope, each with its source id.
        """
        warn_unmatched_required_repos([scope for scope, _ in stored])
        required_clones.note_stored_sources(stored)
        tracked_branches: dict[str, set[str]] = defaultdict(set)
        for scope, source_id in stored:
            tracked_branches[source_id].add(scope.policy.branch)
        hosts = {host for scope in to_clone for host in _scope_hosts(scope)}
        slots = HostReserveSemaphore(
            opal_server_config.SCOPES_GIT_MAX_WORKERS, several_hosts=len(hosts) > 1
        )
        with GitPolicyFetcher.sync_pass(tracked_branches):
            await self._sync_scopes_concurrently(
                [[scope] for scope in to_clone],
                slots,
                hosts_of=_scope_hosts,
                force_fetch=True,
                notify_on_changes=False,
                honor_backoff=True,
            )

    @contextmanager
    def _pass_running(self, *, every_scope: bool) -> Generator[None]:
        """Count a pass as running, and one of every scope as such (_owe_scopes_behind)."""
        self._passes += 1
        self._full_passes += every_scope
        try:
            yield
        finally:
            self._passes -= 1
            self._full_passes -= every_scope

    async def _sync_scopes_concurrently(
        self,
        scope_groups: Iterable[list[Scope]],
        semaphore: AbstractAsyncContextManager[object] | HostReserveSemaphore,
        *,
        force_fetch: bool,
        notify_on_changes: bool,
        honor_backoff: bool = False,
        hosts_of: Callable[[Scope], tuple[str, ...]] | None = None,
    ) -> None:
        """Sync the groups concurrently, each holding one slot of ``semaphore`` while it runs.

        Sync the groups concurrently, each holding one slot of ``semaphore``
        while it runs and syncing up to _SCOPES_IN_FLIGHT_PER_CLONE of its
        scopes at once in it, of which _RECORDS_READ_AT_ONCE_PER_CLONE read
        their records. A group is the scopes of one clone. With
        ``hosts_of``, ``semaphore`` is a HostReserveSemaphore, and a group
        takes its slot for the hosts ``hosts_of`` gives for its first scope.

        Each scope's failure is logged and isolated so one bad repo
        never fails the whole pass.

        Passes scope_id (not the snapshot object) so sync_scope re-gets
        fresh state right before use — a delete that landed after the
        snapshot surfaces as ScopeNotFoundError instead of re-cloning a
        dead scope's repo and re-populating the fetcher caches for it.
        """

        async def _sync_one(scope: Scope, reads: asyncio.Semaphore) -> None:
            try:
                await self.sync_scope(
                    scope_id=scope.scope_id,
                    force_fetch=force_fetch,
                    notify_on_changes=notify_on_changes,
                    honor_backoff=honor_backoff,
                    expected_source_id=GitPolicyFetcher.source_id(scope.policy),
                    reads=reads,
                )
            except ScopeNotFoundError:
                logger.info("scope {} was deleted while sync was queued, skipping", scope.scope_id)
                # Again: the pass noted it from a record it had read before the delete.
                self.forget_scope(scope.scope_id)
            except Exception as e:  # noqa: BLE001  # one scope's failure is logged, traceback at DEBUG
                # sync_scope already logs its own git failures without a
                # traceback (see there); this catches anything that escaped
                # it. Same rule: one ERROR line, traceback at DEBUG.
                logger.error(  # noqa: TRY400  # retried every pass: one line per try, traceback at DEBUG
                    "sync_scope failed for {scope_id}: {etype}: {err}",
                    scope_id=scope.scope_id,
                    etype=type(e).__name__,
                    err=e,
                )
                logger.opt(exception=True).debug(
                    "traceback for the failed sync of scope {scope_id}",
                    scope_id=scope.scope_id,
                )

        async def _sync_group(group: list[Scope]) -> None:
            slot = (
                cast("AbstractAsyncContextManager[object]", semaphore)
                if hosts_of is None
                else cast("HostReserveSemaphore", semaphore).held(hosts_of(group[0]))
            )
            async with slot:
                pending = iter(group)
                reads = asyncio.Semaphore(_RECORDS_READ_AT_ONCE_PER_CLONE)

                async def lane() -> None:
                    for scope in pending:
                        await _sync_one(scope, reads)

                lanes = min(_SCOPES_IN_FLIGHT_PER_CLONE, len(group))
                await asyncio.gather(*(lane() for _ in range(lanes)))

        await asyncio.gather(*(_sync_group(group) for group in scope_groups))
