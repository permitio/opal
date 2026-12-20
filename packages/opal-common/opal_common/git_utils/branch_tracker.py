import os
import time
from functools import partial
from pathlib import Path
from typing import Any, ClassVar, cast

from git import GitCommandError, GitError, Head, Remote, Repo
from git.objects.commit import Commit  # noqa: TC002  # inspect.signature evaluates annotations
from opal_common.git_utils.clone_git import CloneGit, GitStoppedError, GitTimeoutError
from opal_common.git_utils.env import provide_git_ssh_environment
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.git_utils.ref_clash import REFS_NOT_WRITTEN, branches_to_log, refs_in_the_way
from opal_common.git_utils.url_credentials import (
    git_credential_env,
    remote_url_for_git,
    stored_remote_url,
)
from opal_common.http_utils import redact_url_in_text
from opal_common.logger import logger
from opal_common.monitoring import metrics
from tenacity import (
    retry,
    retry_if_not_exception_type,
    sleep_using_event,
    stop_after_attempt,
    wait_fixed,
)

# The fetch record of a policy repo clone: a file in its .git whose mtime is
# when its last successful fetch of the tracked branch (BranchTracker.pull),
# or the clone itself (RepoCloner), started: every commit on the branch by then
# is in the clone. Every worker of the server opens the clone on its own, so
# the record is a file any process can read.
FETCH_RECORD_NAME = "opal-last-fetch"
# What a second fetch gets once the first used up the time limit: 0 would be no limit.
_LEAST_FETCH_SECONDS = 0.1


def record_fetch(git_dir: str | os.PathLike[str], started: float) -> None:
    """Date the fetch record of the clone whose .git is ``git_dir``.

    The record is dated before it is renamed into place, so that nothing reads
    it with the time it was made. One that cannot be written is logged and
    left: the fetch itself succeeded, and the policy it brought is served all
    the same.

    Args:
        git_dir: The clone's .git.
        started: When the fetch started, in epoch seconds.
    """
    record = Path(git_dir) / FETCH_RECORD_NAME
    new = record.with_name(f"{FETCH_RECORD_NAME}.new")
    try:
        new.touch()
        os.utime(new, (started, started))
        new.replace(record)
    except OSError as e:
        logger.warning(
            "Could not record the policy repo clone's fetch in {record}: {error}; "
            "GET /policy takes its last fetch for an older one",
            record=str(record),
            error=str(e),
        )


def last_fetch_time(git_dir: str | os.PathLike[str]) -> float | None:
    """When the last successful fetch of the clone whose .git is ``git_dir`` started.

    In epoch seconds, as its fetch record says; None without a record that can
    be read (a clone an earlier release made, or one no BranchTracker or
    RepoCloner keeps).
    """
    try:
        return (Path(git_dir) / FETCH_RECORD_NAME).stat().st_mtime
    except OSError:
        return None


class BranchTracker:
    """Tracks the state of a git branch (hash at branch HEAD).

    can also bring the branch to the remote's (pull) and detect if the
    hash changed.
    """

    DEFAULT_RETRY_CONFIG: ClassVar[dict[str, Any]] = {
        "wait": wait_fixed(3),
        "stop": stop_after_attempt(2),
        "reraise": True,
    }

    def __init__(
        self,
        repo: Repo,
        branch_name: str = "master",
        remote_name: str = "origin",
        retry_config: dict[str, Any] | None = None,
        ssh_key: str | None = None,
        *,
        repo_url: str | None = None,
        git: CloneGit | None = None,
        fetch_timeout: float = 0,
    ) -> None:
        """Check the branch out, fetched first if the clone lacks it; blocking, as git is.

        Args:
            repo (Repo): a git repo in which we want to track the latest commit of a branch
            branch_name (str): the branch we want to track
            remote_name (str): the remote in which the branch upstream is located
            retry_config (dict): Tenacity.retry config
                (@see https://tenacity.readthedocs.io/en/latest/api.html#retry-main-api)
            ssh_key (str, optional): private ssh key used to gain access to the repo
            repo_url (str, optional): the repository's URL, with the user and
                password of an http(s) URL that git fetches with
                (url_credentials); by default, the remote's URL as the
                first fetch finds it in the clone's config. When given, the
                remote's URL loses any user and password an earlier
                release's clone keeps in it now, not at the first fetch.
            git (CloneGit, optional): what runs git in the clone, to stop it
                with; by default, one of the tracker's own
            fetch_timeout (float): seconds after which a fetch is stopped; 0
                sets no limit

        Raises:
            GitFailedError: the branch cannot be fetched or checked out
                (checkout), or ``repo_url`` is given and the clone has no such
                remote.
            GitStoppedError: the server is stopping.
        """
        self._repo = repo
        self._branch_name = branch_name
        self._remote_name = remote_name
        self._ssh_key = ssh_key
        self._repo_url = repo_url
        self._git = git if git is not None else CloneGit(repo.working_dir)
        self._fetch_timeout = fetch_timeout
        self._gc_failed = False
        self._retry_config: dict[str, Any] = {
            # A fetch that timed out is tried again by the next check, not
            # here, which would double the time the clone is held.
            "retry": retry_if_not_exception_type((GitTimeoutError, GitStoppedError)),
            "sleep": sleep_using_event(self._git.stopping),
            **(retry_config if retry_config is not None else self.DEFAULT_RETRY_CONFIG),
        }

        self.checkout()
        self._save_latest_commit_as_prev_commit()
        if repo_url is not None:
            self._forget_url_credentials(self.tracked_remote, repo_url)

    @property
    def repo(self) -> Repo:
        """The repo we are tracking."""
        return self._repo

    def pull(self) -> tuple[bool, Commit, Commit]:
        """Brings the tracked branch to the remote's.

        It fetches it, then resets the branch and the working tree to the
        commit the remote's branch is at.

        The branch follows the remote's even when its history was rewritten
        (a force push), which a merge cannot do; the clone holds no work of
        its own. A rewrite, where the remote's branch no longer holds the
        last known commit, is logged at WARNING and counted
        (``opal_server.policy_repo.history_rewritten``).

        Once the branch is the remote's, the clone's fetch record
        (record_fetch) is dated by the start of the fetch: GET /policy reads
        it to tell how recently the clone saw the remote's branch.

        A pull that is stopped, at any point, leaves a clone that the next one
        brings to the remote's. The branch moves only once all of the commit
        is in the clone, so what reads the clone by commit, as GET /policy
        does, never finds half of an update.

        Returns:
            pull_result (bool, Commit, Commit): a tuple consisting of:
                has_changes (bool): whether the tracked branch moved
                prev (Commit): the previous (before the pull) top-most commit on the tracked branch
                latest (Commit): the new top-most (latest) commit on the tracked branch

        Raises:
            GitFailedError: the clone has no such remote or branch, or git
                cannot be given the SSH settings or the URL's user and
                password (a newline or NUL in them, or a GIT_CONFIG_COUNT
                in the environment that is not a count).
            GitTimeoutError: the fetch ran past ``fetch_timeout`` and was stopped.
            GitCommandError: the fetch failed on its last try (the branch
                is gone from the remote, say), which leaves the clone as it
                was, or the reset failed.
        """
        started = time.time()
        remote_head = self._fetch()
        if remote_head.hexsha != self.latest_commit.hexsha:
            self._git.run("reset", "--quiet", "--hard", remote_head.hexsha)
        record_fetch(self._repo.git_dir, started)

        prev = self._prev_commit
        if prev.hexsha == self.latest_commit.hexsha:
            return False, prev, prev
        if not self._repo.is_ancestor(prev, self.latest_commit):
            self._report_rewrite(prev, self.latest_commit)
        self._save_latest_commit_as_prev_commit()
        return True, prev, self.latest_commit

    def _fetch(self) -> Commit:
        """Fetches the tracked branch from the tracked remote; the commit the remote's branch is at.

        The fetch has retries, and is forced, so that a rewritten history
        replaces the old one. Branches the clone holds that the remote deleted
        do not stop it (_fetch_once).

        git gets the user and password of the repository's http(s) URL
        from its environment (url_credentials). A remote whose URL in
        the clone's config holds them, as in a clone an earlier release
        made, is given the URL without them first.
        """
        remote = self.tracked_remote
        if self._repo_url is None:
            self._repo_url = remote.url
        repo_url = self._repo_url

        try:
            env = provide_git_ssh_environment(remote.url, self._ssh_key)
            env.update(git_credential_env(repo_url))
        except ValueError as e:
            # The SSH host-key settings, or the URL's credentials: no try can
            # fix them. One line, no traceback: it could show the credentials.
            logger.error("cannot fetch the policy repo: {error}", error=str(e))  # noqa: TRY400
            raise GitFailedError(e) from e
        self._forget_url_credentials(remote, repo_url)

        retry(**self._retry_config)(self._fetch_once)(env)
        return self._repo.commit(self._remote_ref)

    def _fetch_once(self, env: dict[str, str]) -> None:
        """One try of the fetch, with a second git when a branch of the clone is in the way.

        git cannot hold ``release`` beside ``release/1.0``: once the remote has
        deleted one and made the other, a clone that holds the old one cannot
        take the new one. The second fetch is made without the old one, in what
        the first left of the time limit.
        """
        fetch = partial(
            self._git.run,
            "fetch",
            "--quiet",
            # The gc that fetch starts detaches, and would outlive a stop and
            # this server (collect_garbage runs it instead).
            "--no-auto-gc",
            # Nothing here reads a tag, and one that clashes with a tag the
            # clone holds, as branches do, would fail every fetch.
            "--no-tags",
            "--",
            self._remote_name,
            f"+refs/heads/{self._branch_name}:{self._remote_ref}",
            env=env,
            timeout_setting="OPAL_POLICY_REPO_FETCH_TIMEOUT",
        )
        started = time.monotonic()
        try:
            fetch(timeout=self._fetch_timeout)
        except GitCommandError as e:
            if e.status != REFS_NOT_WRITTEN or not self._remove_branches_in_the_way():
                raise
        else:
            return
        left = self._fetch_timeout
        if left > 0:
            left = max(started + left - time.monotonic(), _LEAST_FETCH_SECONDS)
        fetch(timeout=left)

    def _remove_branches_in_the_way(self) -> bool:
        """Remove the remote's branches that git cannot hold beside the tracked one; whether any.

        For after a fetch that ended with REFS_NOT_WRITTEN. git had found the
        tracked branch on the remote by then, so the remote, which cannot hold
        them beside it either, has deleted them.
        """
        in_the_way = refs_in_the_way(self._remote_ref, self._refs())
        if not in_the_way:
            return False
        names = [ref.removeprefix("refs/remotes/") for ref in in_the_way]
        self._git.run("branch", "--quiet", "--delete", "--force", "--remotes", "--", *names)
        prefix = f"{self._remote_name}/"
        logger.warning(
            "Removed from the policy repo clone {path} the branches its remote deleted and "
            "whose names clash with the branch '{branch}' it has now (git cannot hold release "
            "beside release/1.0): {branches}. The fetch they made fail is made once more",
            path=str(self._git.path),
            branch=self._branch_name,
            branches=branches_to_log([name.removeprefix(prefix) for name in names]),
        )
        return True

    @property
    def _remote_ref(self) -> str:
        """The clone's ref of the remote's branch."""
        return f"refs/remotes/{self._remote_name}/{self._branch_name}"

    def _refs(self) -> list[str]:
        """The names of the clone's refs."""
        return str(self._repo.git.for_each_ref("--format=%(refname)")).splitlines()

    def collect_garbage(self) -> None:
        """Run ``git gc --auto``, which repacks the clone once it holds enough loose objects.

        For after the pulls that brought commits. It has the time limit of a
        fetch. One that fails is logged, and not run again by this tracker:
        the clone serves all the same.
        """
        if self._gc_failed:
            return
        try:
            self._git.run(
                "gc",
                "--auto",
                "--quiet",
                # It would outlive a stop, and this server.
                config=("gc.autoDetach=false",),
                timeout=self._fetch_timeout,
                timeout_setting="OPAL_POLICY_REPO_FETCH_TIMEOUT",
            )
        except GitStoppedError:
            raise
        except (GitError, OSError) as e:
            self._gc_failed = True
            logger.warning(
                "Could not repack the policy repo clone; it is not tried again until the "
                "server restarts, and the clone takes more disk meanwhile: {error}",
                error=str(e),
            )

    def _forget_url_credentials(self, remote: Remote, repo_url: str) -> None:
        """Give ``remote`` the URL ``repo_url`` without the user and password of an http(s) URL.

        That is remote_url_for_git, when its URL in the clone's config is the
        repository's with a user or password in it: these, or older ones (a
        token rotated since an earlier release made the clone). A config that
        cannot be written is logged and left; the next fetch tries again.
        """
        url = remote_url_for_git(repo_url)
        if remote.url == url or stored_remote_url(remote.url) != url:
            return
        try:
            remote.set_url(url)
        except GitCommandError as e:
            logger.warning(
                "Could not take the credentials out of the policy repo clone's remote URL: {error}",
                error=redact_url_in_text(str(e), repo_url),
            )

    def _report_rewrite(self, prev: Commit, latest: Commit) -> None:
        logger.warning(
            "The history of branch '{branch}' on remote '{remote}' was rewritten "
            "(a force push): its head {latest} does not follow {prev}, the head "
            "OPAL had; the clone now follows the remote's history",
            branch=self._branch_name,
            remote=self._remote_name,
            latest=latest.hexsha,
            prev=prev.hexsha,
        )
        metrics.increment("opal_server.policy_repo.history_rewritten")

    def checkout(self) -> None:
        """Checkouts the desired branch, which a clone that lacks it gets first (_add_branch).

        It replaces what is in the working tree, which can be half of a
        checkout that was stopped: the clone holds no work of its own.

        Raises:
            GitFailedError: the branch name is not one git takes for a branch
                (_check_branch_name), or the fetch or the checkout failed.
            GitStoppedError: the server is stopping.
        """
        self._check_branch_name()
        self._add_branch()
        try:
            # "--": the name is the branch's, never a path to restore.
            retry(**self._retry_config)(self._git.run)(
                "checkout", "--quiet", "--force", self._branch_name, "--"
            )
        except GitCommandError as e:
            branches = [{"name": head.name, "path": head.path} for head in self._repo.heads]
            # One line, no traceback: git's error can carry the URL's credentials.
            logger.error(  # noqa: TRY400
                "did not find main branch: {branch_name}, instead found: {branches_found}, "
                "got error: {error}",
                branch_name=self._branch_name,
                branches_found=branches,
                error=str(e),
            )
            raise GitFailedError(e) from e

    def _add_branch(self) -> None:
        """Make the tracked branch in a clone that has none of that name, from the remote's.

        A clone holds the remote's branches of the day it was made. One that
        is kept can be told to track a branch that is newer, which is fetched,
        and whose name can clash with that of the branch tracked before.

        Raises:
            GitFailedError: git failed, or the clone has no such remote.
            GitStoppedError: the server is stopping.
        """
        branch = f"refs/heads/{self._branch_name}"
        try:
            refs = self._refs()
            if branch in refs:
                return
            if self._remote_ref not in refs:
                self._fetch()
            in_the_way = [r.removeprefix("refs/heads/") for r in refs_in_the_way(branch, refs)]
            if in_the_way:
                # git deletes no branch that is checked out. HEAD names a commit
                # all along, for the workers that read the clone meanwhile.
                self._git.run("checkout", "--quiet", "--force", "--detach", self._remote_ref, "--")
                self._git.run("branch", "--quiet", "--delete", "--force", "--", *in_the_way)
            # Not left to checkout, which prefers a tag of that name.
            self._git.run("branch", "--quiet", "--track", "--", self._branch_name, self._remote_ref)
        except GitStoppedError:
            raise
        except (GitError, OSError) as e:
            # One line, no traceback: git's error can carry the URL's credentials.
            logger.error(  # noqa: TRY400
                "The policy repo clone {path} does not hold the branch '{branch}' "
                "(OPAL_POLICY_REPO_MAIN_BRANCH), and could not get it: {error}",
                path=str(self._git.path),
                branch=self._branch_name,
                error=redact_url_in_text(str(e), self._repo_url or ""),
            )
            raise GitFailedError(e) from e

    def _check_branch_name(self) -> None:
        """Refuse a branch name ``git check-ref-format --branch`` does not take as it is.

        That is one starting with ``-`` (which git checkout would read as an
        option), a revision expression (``x~1``, ``@{-1}``), ``HEAD``, an empty
        name.

        Raises:
            GitFailedError: the name is not a branch name.
        """
        name = self._branch_name
        reason = None
        if not name or name.startswith("-"):
            reason = "it is empty or starts with -"
        else:
            try:
                normalized = self._repo.git.check_ref_format("--branch", name)
            except GitCommandError:
                reason = "git check-ref-format --branch refuses it"
            else:
                if normalized != name:
                    reason = f"git reads it as the branch {normalized!r}"
        if reason is not None:
            error = ValueError(f"{name!r} is not a branch name: {reason}")
            logger.error("Not checking out the policy branch: {error}", error=str(error))
            raise GitFailedError(error) from error

    def _save_latest_commit_as_prev_commit(self) -> None:
        """Saves the top of the branch as a last known commit (HEAD).

        in the next pull, we can then compare the new branch HEAD to the
        previous _prev_commit.
        """
        self._prev_commit = self.latest_commit

    @property
    def latest_commit(self) -> Commit:
        """The top commit (HEAD) of the tracked branch."""
        # GitPython builds Head.commit with property(), which leaves it untyped.
        return cast("Commit", self.tracked_branch.commit)

    @property
    def prev_commit(self) -> Commit:
        """The last previously known HEAD of the tracked branch."""
        return self._prev_commit

    @property
    def tracked_branch(self) -> Head:
        """Returns the tracked branch object (of type git.HEAD).

        Throws if such branch does not exist on the repo.

        Looked up by name, not as an attribute: ``repo.heads`` is a list,
        so ``getattr`` takes a branch named ``index`` or ``count`` for the
        list's method.
        """
        try:
            return self._repo.heads[self._branch_name]
        except IndexError as e:
            branches = [{"name": head.name, "path": head.path} for head in self._repo.heads]
            logger.exception(
                "did not find main branch: {error}, instead found: {branches_found}",
                error=e,
                branches_found=branches,
            )
            raise GitFailedError(e) from e

    @property
    def tracked_remote(self) -> Remote:
        """Returns the tracked remote object (of type git.Remote).

        Throws if such remote does not exist on the repo.

        Looked up by name, as the branch is (tracked_branch).
        """
        try:
            # GitPython's IterableList leaves the item it gives untyped.
            return cast("Remote", self._repo.remotes[self._remote_name])
        except IndexError as e:
            remotes = [remote.name for remote in self._repo.remotes]
            logger.exception(
                "did not find remote: {error}, instead found: {remotes_found}",
                error=e,
                remotes_found=remotes,
            )
            raise GitFailedError(e) from e
