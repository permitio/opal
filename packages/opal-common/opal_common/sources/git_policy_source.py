import os  # noqa: TC003  # inspect.signature evaluates annotations
import time
from functools import partial
from typing import override

from git import Repo
from git.objects.commit import Commit  # noqa: TC002  # module_annotations_test evaluates annotations
from opal_common.git_utils.branch_tracker import BranchTracker, last_fetch_time
from opal_common.git_utils.clone_git import CloneGit, GitStoppedError
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.git_utils.repo_cloner import TRY_TIMEOUT_FETCH_TIMEOUTS, RepoCloner
from opal_common.git_utils.url_credentials import stored_remote_url
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.sources.base_policy_source import BasePolicySource

#: Seconds a fetch gets, unless told otherwise.
DEFAULT_FETCH_TIMEOUT = 120.0


class GitPolicySource(BasePolicySource):
    """Watches a git repository for changes.

    It can trigger callbacks when detecting new commits on the tracked branch.

    Checking for changes is done following a fetch of the tracked branch,
    which the clone then follows, a rewritten history included
    (BranchTracker.pull). The pull can be either triggered by a method
    (i.e: you can call it from a webhook) or by the source itself, when it
    starts, periodically and after a pull that failed (BasePolicySource).

    git runs in a thread, off the event loop. A fetch that does not end in time
    is stopped, with every process git started, and the next check fetches
    again; so is whatever git runs when the source is stopped.

    Args:
        remote_source_url(str | None): the base address to request the policy from; the
            cloner refuses None with a ValueError
        local_clone_path(str):  path for the local git to manage policies
        branch_name(str):  name of remote branch in git to pull, default to master
        ssh_key (str, optional): private ssh key used to gain access to the cloned repo
        polling_interval(int):  how many seconds need to wait between polling
        request_timeout(float, optional):  the seconds the first clone gets, its
            retries included; 0 for no limit. By default the clone is retried until it
            succeeds, and each try gets 5 times ``fetch_timeout``
        fetch_timeout(float):  the seconds a fetch gets; 0 for no limit
    """

    def __init__(
        self,
        remote_source_url: str | None,
        local_clone_path: str | os.PathLike[str],
        *,
        branch_name: str = "master",
        ssh_key: str | None = None,
        polling_interval: int = 0,
        request_timeout: float | None = None,
        fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
    ) -> None:
        super().__init__(
            remote_source_url=remote_source_url,
            local_clone_path=local_clone_path,
            polling_interval=polling_interval,
        )
        self._ssh_key = ssh_key
        self._fetch_timeout = fetch_timeout

        self._git = CloneGit(self.local_clone_path)
        self._cloner = RepoCloner(
            remote_source_url,
            local_clone_path,
            branch_name=branch_name,
            ssh_key=self._ssh_key,
            clone_timeout=request_timeout if request_timeout is not None else 0,
            try_timeout=(
                TRY_TIMEOUT_FETCH_TIMEOUTS * fetch_timeout if request_timeout is None else 0
            ),
            git=self._git,
        )
        self._branch_name = branch_name
        self._tracker: BranchTracker | None = None
        # Whether commits came since the last repack of the clone, and whether one runs now.
        self._repack_due = False
        self._repacking = False

    @override
    async def get_initial_policy_state_from_remote(self) -> None:
        """Init remote data to local repo; a check waits until it is there."""
        async with self._update_lock:
            try:
                repo = await self._git.in_thread(self._open_existing_clone)
                if repo is None:
                    repo = (await self._cloner.clone()).repo
                # Fails when the tracked branch cannot be checked out (logged by
                # the tracker).
                self._tracker = await self._git.in_thread(
                    partial(
                        BranchTracker,
                        repo=repo,
                        branch_name=self._branch_name,
                        ssh_key=self._ssh_key,
                        repo_url=self._cloner.url,
                        git=self._git,
                        fetch_timeout=self._fetch_timeout,
                    )
                )
            except GitFailedError as e:
                await self._on_git_failed(e)

    def _open_existing_clone(self) -> Repo | None:
        """The clone that a restart finds, or None when there is none to open.

        Raises:
            GitFailedError: it is a clone of another repository.
        """
        self._git.remove_leftovers()
        try:
            repo = Repo(self._cloner.path)
        except Exception:  # noqa: BLE001  # whatever keeps it from being opened, the clone is made
            return None
        # The clone's remote keeps the URL without the user and password
        # of an http(s) URL; one an earlier release made, with them, which
        # may be older ones (a token rotated): the URLs are compared
        # without them (stored_remote_url).
        remote_urls = list(repo.remote().urls)
        expected = stored_remote_url(self._cloner.url)
        if all(stored_remote_url(u) != expected for u in remote_urls):
            # Don't bother with remove and reclone because this case shouldn't
            # happen on reasobable usage
            raise GitFailedError(
                RuntimeError(
                    f"Existing repo has wrong remote url: {[redact_url(u) for u in remote_urls]}"
                )
            )
        logger.info(
            "SKIPPED cloning policy repo, found existing repo at '{path}' "
            "with remotes: {remote_urls}",
            path=self._cloner.path,
            remote_urls=[redact_url(u) for u in remote_urls],
        )
        return repo

    @override
    async def stop(self) -> None:
        """Stops checking, then closes the clone, for which GitPython keeps a git running."""
        await super().stop()
        async with self._update_lock:  # a webhook's check that ends now still uses the clone
            if self._tracker is not None:
                self._tracker.repo.close()

    @override
    async def check_for_changes(self) -> None:
        """Check the remote for changes (BasePolicySource.check_for_changes).

        A repack of the clone does not hold it up: it is stopped, and made
        again after the check.
        """
        if self._repacking:
            self._git.stopping.set()
        await super().check_for_changes()

    @override
    async def _check_for_changes(self) -> None:
        """Bring the tracked branch to the remote's (BranchTracker.pull).

        The callbacks are then told of what they do not know yet, and after
        that the clone is repacked if it needs it (_repack).

        Raises:
            RuntimeError: no branch is tracked, as get_initial_policy_state_from_remote
                did not run or failed.
        """
        tracker = self._tracker
        if tracker is None:
            msg = (
                "The policy repo's branch is not tracked: "
                "get_initial_policy_state_from_remote did not run, or failed"
            )
            raise RuntimeError(msg)
        has_changes, prev, latest = await self._git.in_thread(partial(_pull, tracker))
        if has_changes:
            self._repack_due = True
            logger.info(
                "Found new commits: old HEAD was '{prev_head}', new HEAD is '{new_head}'",
                prev_head=prev.hexsha,
                new_head=latest.hexsha,
            )
        else:
            logger.info("No new commits: HEAD is at '{head}'", head=latest.hexsha)
        await self._tell_of_new_policy()
        # A check that waits for the clone repacks it after it.
        if self._repack_due and not self._check_waiting:
            await self._repack(tracker)

    async def _repack(self, tracker: BranchTracker) -> None:
        """Run BranchTracker.collect_garbage, until a check needs the clone (check_for_changes)."""
        self._repacking = True
        try:
            await self._git.in_thread(tracker.collect_garbage)
            self._repack_due = False
        except GitStoppedError:
            logger.info("Stopped the repack of the policy repo clone, for a check that came")
        finally:
            self._repacking = False


def _pull(tracker: BranchTracker) -> tuple[bool, Commit, Commit]:
    logger.info(
        "Pulling changes from remote: '{remote}'",
        remote=tracker.tracked_remote.name,
    )
    try:
        return tracker.pull()
    finally:
        # After a pull that failed too: the age then grows until one succeeds.
        fetched = last_fetch_time(tracker.repo.git_dir)
        if fetched is not None:
            metrics.gauge("opal_server.policy_repo.fetch_age_seconds", time.time() - fetched)
