import os  # noqa: TC003  # inspect.signature evaluates annotations
from typing import override

from git import Repo
from opal_common.git_utils.branch_tracker import BranchTracker
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.git_utils.repo_cloner import RepoCloner
from opal_common.git_utils.url_credentials import stored_remote_url
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.sources.base_policy_source import BasePolicySource


class GitPolicySource(BasePolicySource):
    """Watches a git repository for changes.

    It can trigger callbacks when detecting new commits on the tracked branch.

    Checking for changes is done following a fetch of the tracked branch,
    which the clone then follows, a rewritten history included
    (BranchTracker.pull). The pull can be either triggered by a method
    (i.e: you can call it from a webhook) or can be triggered periodically
    by a polling task.

    Args:
        remote_source_url(str | None): the base address to request the policy from; the
            cloner refuses None with a ValueError
        local_clone_path(str):  path for the local git to manage policies
        branch_name(str):  name of remote branch in git to pull, default to master
        ssh_key (str, optional): private ssh key used to gain access to the cloned repo
        polling_interval(int):  how many seconds need to wait between polling
        request_timeout(int):  how many seconds need to wait until timeout
    """

    def __init__(
        self,
        remote_source_url: str | None,
        local_clone_path: str | os.PathLike[str],
        *,
        branch_name: str = "master",
        ssh_key: str | None = None,
        polling_interval: int = 0,
        request_timeout: int = 0,
    ) -> None:
        super().__init__(
            remote_source_url=remote_source_url,
            local_clone_path=local_clone_path,
            polling_interval=polling_interval,
        )
        self._ssh_key = ssh_key

        self._cloner = RepoCloner(
            remote_source_url,
            local_clone_path,
            branch_name=branch_name,
            ssh_key=self._ssh_key,
            clone_timeout=request_timeout,
        )
        self._branch_name = branch_name
        self._tracker: BranchTracker | None = None

    @override
    async def get_initial_policy_state_from_remote(self) -> None:
        """Init remote data to local repo."""
        try:
            try:
                # Check if path already contains valid repo
                repo = Repo(self._cloner.path)
            except BaseException:  # noqa: BLE001  # as the bare except was: any failure clones
                # If it doesn't - clone it
                result = await self._cloner.clone()
                repo = result.repo
            else:
                # If it does - validate remote url is correct and checkout required branch.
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
                            "Existing repo has wrong remote url: "
                            f"{[redact_url(u) for u in remote_urls]}"
                        )
                    )
                logger.info(
                    "SKIPPED cloning policy repo, found existing repo at '{path}' "
                    "with remotes: {remote_urls}",
                    path=self._cloner.path,
                    remote_urls=[redact_url(u) for u in remote_urls],
                )
        except GitFailedError as e:
            await self._on_git_failed(e)
            return

        try:
            self._tracker = BranchTracker(
                repo=repo,
                branch_name=self._branch_name,
                ssh_key=self._ssh_key,
                repo_url=self._cloner.url,
            )
        except GitFailedError as e:
            # The tracked branch cannot be checked out (logged by the
            # tracker): the watcher's failure path, as for a failed clone.
            await self._on_git_failed(e)

    @override
    async def check_for_changes(self) -> None:
        """Calling this method will bring the tracked branch to the remote's (BranchTracker.pull).

        If after the pull the watcher detects new commits, it will call
        the callbacks registered with _on_new_policy().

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
        logger.info(
            "Pulling changes from remote: '{remote}'",
            remote=tracker.tracked_remote.name,
        )
        has_changes, prev, latest = tracker.pull()
        if not has_changes:
            logger.info("No new commits: HEAD is at '{head}'", head=latest.hexsha)
        else:
            logger.info(
                "Found new commits: old HEAD was '{prev_head}', new HEAD is '{new_head}'",
                prev_head=prev.hexsha,
                new_head=latest.hexsha,
            )
            await self._on_new_policy(old=prev, new=latest)
