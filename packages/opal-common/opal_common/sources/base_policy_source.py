import asyncio
import contextlib
import os
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Reference, Repo
from git.objects.commit import Commit
from opal_common.async_utils import run_sync
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.retry_waits import retry_wait

OnNewPolicyCallback = Callable[[Commit, Commit], Awaitable[object]]
OnPolicyFailureCallback = Callable[[Exception], Awaitable[object]]

# The clone's ref at the commit that the callbacks were last told of, which git
# keeps as long as the ref is there. The next source on the clone, in another
# worker or after a restart, reads it. It is no branch, and no fetch touches it.
_ANNOUNCED_REF = "refs/opal/announced"

# How long checks that fail for one reason go on before the log says so again.
_STILL_FAILING_SECONDS = 600
# The times and sizes in an error, which differ from one try to the next.
_MEASURES = re.compile(r"\d+(\.\d+)?(?= *(ms|milliseconds|s|seconds|bytes)\b)")


@dataclass
class _FailingChecks:
    """The checks that failed since the last one that worked."""

    since: str
    count: int = 0
    #: What the log last said at ERROR, and when on the event loop's clock.
    reason: str | None = None
    logged_at: float = 0


class BasePolicySource:
    """Base class to support git and api policy source.

    The source's clone has one user at a time: the first load, and each check,
    hold ``_update_lock`` from their first request to the callbacks.

    A source that runs makes up for what it missed. It checks once it has
    loaded, and after a check that failed it checks again until one succeeds,
    polling or not. A new policy counts as told once every callback returned:
    until then each check, and the next source on the clone, tells it again.

    Args:
        remote_source_url(str | None): the base address to request the policy from; None
            when it is unset
        local_clone_path(str):  path for the local git to manage policies
        polling_interval(int):  how many seconds need to wait between polling
    """

    def __init__(
        self,
        remote_source_url: str | None,
        local_clone_path: str | os.PathLike[str],
        polling_interval: int = 0,
    ) -> None:
        self._on_failure_callbacks: list[OnPolicyFailureCallback] = []
        self._on_new_policy_callbacks: list[OnNewPolicyCallback] = []
        self._polling_interval = polling_interval
        self._load_failed = False
        self._checking: asyncio.Task[None] | None = None
        # At most one check runs and one waits (check_for_changes).
        self._update_lock = asyncio.Lock()
        self._check_waiting = False
        self._failing: _FailingChecks | None = None
        self._check_ended = asyncio.Event()
        # The commit the callbacks were last told of, once it is read (_read_told).
        self._told: str | None = None
        self.remote_source_url = remote_source_url
        # Path.expanduser raises where there is no home directory; os.path leaves the ~.
        self.local_clone_path = os.path.expanduser(local_clone_path)  # noqa: PTH111  # see above

    def add_on_new_policy_callback(self, callback: OnNewPolicyCallback) -> None:
        """Register a callback that will be called when new policy are detected.

        That is on the monitored repo, after a pull. When a callback raises,
        all of them are called again by a later check.
        """
        self._on_new_policy_callbacks.append(callback)

    def add_on_failure_callback(self, callback: OnPolicyFailureCallback) -> None:
        """Register a callback that will be called when failure occurred."""
        self._on_failure_callbacks.append(callback)

    async def get_initial_policy_state_from_remote(self) -> None:
        """Init remote data to local repo."""
        raise NotImplementedError

    async def check_for_changes(self) -> None:
        """Check the remote for changes, once whatever uses the clone now is done.

        At most one check runs and one waits. A check asked for while one
        waits is served by that one, which starts after it was asked for, and
        returns at once: however many webhooks and polls come during a slow
        fetch, one more follows it.

        A check that fails raises its error, and a source that runs makes it
        again (_keep_checking). The first that fails is logged at ERROR, and
        again every 10 minutes while they fail, and at once when the reason
        changes. The first that works again is logged at INFO.
        """
        if self._check_waiting:
            logger.debug("A policy check is already waiting; this one joins it")
            return
        self._check_waiting = True
        try:
            await self._update_lock.acquire()
        finally:
            self._check_waiting = False
        try:
            await self._read_told()
            await self._check_for_changes()
        except Exception as error:
            self._log_failed_check(describe_error(error))
            raise
        else:
            if self._failing is not None:
                logger.info(
                    "The check for a new policy works again, after {count} that failed since "
                    "{since}",
                    count=self._failing.count,
                    since=self._failing.since,
                )
            self._failing = None
        finally:
            self._update_lock.release()
            self._check_ended.set()

    def _log_failed_check(self, error: str) -> None:
        now = asyncio.get_running_loop().time()
        if self._failing is None:
            since = datetime.now(UTC).astimezone().isoformat(sep=" ", timespec="seconds")
            self._failing = _FailingChecks(since)
        failing = self._failing
        failing.count += 1
        reason = _MEASURES.sub("", error)
        log = logger.debug
        if reason != failing.reason or now - failing.logged_at >= _STILL_FAILING_SECONDS:
            failing.reason, failing.logged_at = reason, now
            log = logger.error
        log(
            "The check for a new policy has failed since {since} (tries: {count}), and is made "
            "again until it works: {error}",
            since=failing.since,
            count=failing.count,
            error=error,
        )

    async def _check_for_changes(self) -> None:
        """One check of the remote, under ``_update_lock``.

        It brings the clone up to date, then calls _tell_of_new_policy.
        """
        raise NotImplementedError

    async def run(self) -> None:
        """Load the policy, then keep checking for changes until stop().

        A first load that failed has called the failure callbacks, and no
        check follows it.
        """
        # The load can move the head of a clone that an earlier release left.
        with contextlib.suppress(Exception):  # the first check fails on it too, and is logged
            await self._read_told()
        await self.get_initial_policy_state_from_remote()
        if self._load_failed:
            return

        if self._polling_interval > 0:
            logger.info(
                "Launching polling task, interval: {interval} seconds",
                interval=self._polling_interval,
            )
        else:
            logger.info("Polling task is off")
        self._checking = asyncio.create_task(self._keep_checking())

    async def stop(self) -> None:
        """Stops checking, and waits for the source's own check to end."""
        if self._checking is not None:
            self._checking.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._checking

    async def _keep_checking(self) -> None:
        """Check now, and whenever the next check is due after the last one, whoever asked for it.

        The check now is for a clone that a restart, or another worker, left:
        it holds the remote's branches of its last fetch.
        """
        wait: float | None = 0
        while True:
            self._check_ended.clear()
            try:
                async with asyncio.timeout(wait):
                    await self._check_ended.wait()
            except TimeoutError:
                with contextlib.suppress(Exception):  # logged, and made again
                    await self.check_for_changes()
            wait = self._seconds_to_the_next_check()

    def _seconds_to_the_next_check(self) -> float | None:
        """None when only a webhook asks for the next one."""
        polling = self._polling_interval if self._polling_interval > 0 else None
        if self._failing is None:
            return polling
        retry = retry_wait(self._failing.count - 1)
        return retry if polling is None else min(retry, polling)

    async def _read_told(self) -> None:
        """Read which commit the callbacks were last told of, before the clone moves on."""
        if self._told is None:
            self._told = await run_sync(_last_told, self.local_clone_path)

    async def _tell_of_new_policy(self) -> None:
        """Tell the callbacks of the clone's head, unless it is what they were last told of.

        It is the commit of this check, or one that was left untold: by a check
        that was cancelled, or whose callbacks failed, or by the source before
        this one. They are told what changed since the commit they know. The
        first commit of a clone changes nothing that the clients have.
        """
        head = await run_sync(_head, self.local_clone_path)
        if head is None:
            return
        with head.repo as repo:
            if head.hexsha == self._told:
                return
            if self._told is not None:
                logger.info(
                    "Telling the clients of the policy's change from commit {old} to {new}",
                    old=self._told,
                    new=head.hexsha,
                )
                told = await run_sync(repo.commit, self._told)
                await self._run_callbacks(self._on_new_policy_callbacks, told, head)
            self._told = head.hexsha
            await run_sync(_record_told, head)

    async def _run_callbacks(
        self,
        handlers: Iterable[Callable[..., Awaitable[object]]],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Triggers a list of callbacks."""
        await asyncio.gather(*(callback(*args, **kwargs) for callback in handlers))

    async def _on_git_failed(self, exc: Exception) -> None:
        """Will be triggered if the first load failed (i.e: repo does not exist, can't clone, etc).

        triggers callbacks registered with on_git_failed().
        """
        self._load_failed = True
        await self._run_callbacks(self._on_failure_callbacks, exc)


def _commit_at(repo: Repo, name: str) -> Commit | None:
    """The commit that ``name`` is at in the repo; None when it is at none."""
    try:
        commit = repo.git.rev_parse("--verify", "--quiet", f"{name}^{{commit}}")
    except GitCommandError as error:
        if error.status != 1:  # git failed: it did not find that there is none
            raise
        return None
    return repo.commit(commit)


def _head(clone: str) -> Commit | None:
    """The commit the clone is at, with its repo open; None for a clone with no commit."""
    repo = Repo(clone)
    head = None
    try:
        head = _commit_at(repo, "HEAD")
    finally:
        if head is None:
            repo.close()
    return head


def _last_told(clone: str) -> str | None:
    """The commit that the clone's _ANNOUNCED_REF is at; None without a clone, or a commit in it.

    A clone whose ref is missing (a new one, or an earlier release's) or names
    no commit (the machine lost power as it was written, say) gets it at its head.
    """
    try:
        head = _head(clone)
    except InvalidGitRepositoryError, NoSuchPathError:
        return None
    if head is None:
        return None
    with head.repo as repo:
        told = _commit_at(repo, _ANNOUNCED_REF)
        if told is None:
            _record_told(head)
            told = head
        return told.hexsha


def _record_told(commit: Commit) -> None:
    """Set the _ANNOUNCED_REF of the clone that ``commit`` is in to it."""
    try:
        # It renames a new file into place, whatever the ref held before.
        Reference(commit.repo, _ANNOUNCED_REF).set_reference(commit)
    except OSError as error:
        logger.warning(
            "Could not set {ref} in the policy repo to the commit the clients were told of, so "
            "the next leader tells them of it again: {error}",
            ref=_ANNOUNCED_REF,
            error=error,
        )
