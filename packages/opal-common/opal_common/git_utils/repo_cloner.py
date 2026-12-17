import asyncio
import os
import shutil
import uuid
from collections.abc import Generator  # noqa: TC003  # inspect.signature evaluates annotations
from functools import partial
from pathlib import Path
from typing import Any, ClassVar

from git import GitCommandError, GitError, Repo
from opal_common.git_utils.branch_tracker import record_fetch
from opal_common.git_utils.env import provide_git_ssh_environment
from opal_common.git_utils.exceptions import GitFailed
from opal_common.git_utils.url_credentials import (
    git_credential_env,
    remote_url_for_git,
)
from opal_common.http_utils import redact_url, redact_url_in_text
from opal_common.logger import logger
from opal_common.utils import get_filepaths_with_glob
from tenacity import RetryError, retry, stop, wait


class CloneResult:
    """Wraps a git.Repo instance.

    It knows if the repo was initialized with a url and cloned from a remote
    repo, or was initialed from a local `.git` repo.
    """

    def __init__(self, repo: Repo) -> None:
        self._repo = repo

    @property
    def repo(self) -> Repo:
        """The wrapped repo instance."""
        return self._repo


class RepoClonePathFinder:
    """We are cloning the policy repo into a unique random subdirectory of a base path.

    Args:
        base_clone_path (str): parent directory for the repository clone
        clone_subdirectory_prefix (str): the prefix for the randomized repository dir,
            or the dir name itself when `use_fixes_path=true`
        use_fixed_path (bool): if set, random suffix won't be added to
            `clone_subdirectory_prefix` (if the path already exists, it would be reused)

    This class knows how to such clones, so we can discard previous ones, but also so
    that siblings workers (who are not the master who decided where to clone) can also
    find the current clone by globing the base dir.
    """

    def __init__(
        self, base_clone_path: str, clone_subdirectory_prefix: str, *, use_fixed_path: bool
    ) -> None:
        if not base_clone_path:
            msg = "base_clone_path cannot be empty!"
            raise ValueError(msg)

        if not clone_subdirectory_prefix:
            msg = "clone_subdirectory_prefix cannot be empty!"
            raise ValueError(msg)

        # Path.expanduser raises where there is no home directory; os.path leaves the ~.
        self._base_clone_path = os.path.expanduser(base_clone_path)  # noqa: PTH111  # see above
        self._clone_subdirectory_prefix = clone_subdirectory_prefix
        self._use_fixed_path = use_fixed_path

    def _get_randomized_clone_subdirectories(self) -> Generator[str]:
        """A generator yielding all the randomized subdirectories of the base clone path.

        Those that are matching the clone pattern.

        Yields:
            the next subdirectory matching the pattern
        """
        folders_with_pattern = get_filepaths_with_glob(
            self._base_clone_path, f"{self._clone_subdirectory_prefix}-*"
        )
        yield from folders_with_pattern

    def _get_single_existing_random_clone_path(self) -> str | None:
        """Searches for the single randomly-suffixed clone subdirectory in existence.

        If found no such subdirectory or if found more than one (multiple matching
        subdirectories) - will return None.
        otherwise: will return the single and only clone.
        """
        subdirectories = list(self._get_randomized_clone_subdirectories())
        if len(subdirectories) != 1:
            return None
        return subdirectories[0]

    def _generate_randomized_clone_path(self) -> str:
        folder_name = f"{self._clone_subdirectory_prefix}-{uuid.uuid4().hex}"
        # os.path keeps the path as given; pathlib would normalize it (./, //).
        return os.path.join(self._base_clone_path, folder_name)  # noqa: PTH118  # see above

    def _get_fixed_clone_path(self) -> str:
        # os.path keeps the path as given; pathlib would normalize it (./, //, a trailing /).
        return os.path.join(  # noqa: PTH118  # see above
            self._base_clone_path, self._clone_subdirectory_prefix
        )

    def get_clone_path(self) -> str | None:
        """Get the clone path (fixed or randomized) if it exists."""
        if self._use_fixed_path:
            fixed_path = self._get_fixed_clone_path()
            # os.path reads a trailing slash as "a folder"; pathlib drops it.
            if os.path.exists(fixed_path):  # noqa: PTH110  # see above
                return fixed_path
            return None
        return self._get_single_existing_random_clone_path()

    def create_new_clone_path(self) -> str:
        """If using a fixed path - simply creates it.

        If using a randomized suffix -
            takes the base path from server config and create new folder with unique name
            for the local clone.
            The folder name is looks like /<base-path>/<folder-prefix>-<uuid>
            If such folders already exist they would be removed.
        """
        if self._use_fixed_path:
            # When using fixed path - just use old path without cleanup
            full_local_repo_path = self._get_fixed_clone_path()
        else:
            # Remove old randomized subdirectories
            for folder in self._get_randomized_clone_subdirectories():
                logger.warning(
                    "Found previous policy repo clone: {folder_name}, "
                    "removing it to avoid conflicts.",
                    folder_name=folder,
                )
                shutil.rmtree(folder)
            full_local_repo_path = self._generate_randomized_clone_path()

        Path(full_local_repo_path).mkdir(parents=True, exist_ok=True)
        return full_local_repo_path


class RepoCloner:
    """Simple wrapper for git.Repo() to simplify other classes that need to clone a repo.

    It deals with the case where a repo must be cloned from url *only if* the
    repo does not already exists locally, and otherwise initialize the repo
    instance from the repo already existing on the filesystem.
    """

    # wait indefinitely until successful
    DEFAULT_RETRY_CONFIG: ClassVar[dict[str, Any]] = {
        "wait": wait.wait_random_exponential(multiplier=0.5, max=30),
    }

    def __init__(
        self,
        repo_url: str | None,
        clone_path: str | os.PathLike[str],
        *,
        branch_name: str = "master",
        retry_config: dict[str, Any] | None = None,
        ssh_key: str | None = None,
        ssh_key_file_path: str | None = None,  # noqa: ARG002  # kept for callers; unused
        clone_timeout: int = 0,
    ) -> None:
        """Inits the repo cloner.

        Args:
            repo_url (str | None): the url to the remote repo we want to clone; None is
                refused with a ValueError
            clone_path (str): the target local path in our file system we want the
                repo to be cloned to
            branch_name (str): the branch to clone
            retry_config (dict): Tenacity.retry config
                (@see https://tenacity.readthedocs.io/en/latest/api.html#retry-main-api)
            ssh_key (str, optional): private ssh key used to gain access to the cloned repo
            ssh_key_file_path (str, optional): local path to save the private ssh key contents
            clone_timeout (int): when above 0, the seconds after which this cloner
                stops retrying (it replaces the stop of retry_config); 0 keeps
                retry_config's stop, which by default retries until the clone succeeds
        """
        if repo_url is None:
            msg = "must provide repo url!"
            raise ValueError(msg)

        self.url = repo_url
        # Path.expanduser raises where there is no home directory; os.path leaves the ~.
        self.path = os.path.expanduser(clone_path)  # noqa: PTH111  # see above
        self.branch_name = branch_name
        self._ssh_key = ssh_key
        # A copy: the timeout below is this cloner's own, not the class
        # default's or the caller's config's.
        self._retry_config: dict[str, Any] = dict(
            retry_config if retry_config is not None else self.DEFAULT_RETRY_CONFIG
        )
        if clone_timeout > 0:
            self._retry_config.update({"stop": stop.stop_after_delay(clone_timeout)})

    async def clone(self) -> CloneResult:
        """Initializes a git.Repo and returns the clone result.

        It either:
        - does not found a cloned repo locally and clones from remote url
        - finds a cloned repo locally and does not clone from remote.
        """
        logger.info(
            "Cloning repo from '{url}' to '{to_path}' (branch: '{branch}')",
            url=redact_url(self.url),
            to_path=self.path,
            branch=self.branch_name,
        )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._attempt_clone_from_url)

    def _attempt_clone_from_url(self) -> CloneResult:
        """Clones the repo from url or throws GitFailed.

        git is given the URL without a user and password of an http(s)
        URL, and gets them from its environment (url_credentials), so that
        the clone's .git/config does not keep them.
        """
        try:
            env = provide_git_ssh_environment(self.url, self._ssh_key)
            env.update(git_credential_env(self.url))
        except ValueError as e:
            # The SSH host-key settings, or the URL's credentials: no try can
            # fix them. One line, no traceback: it could show the credentials.
            logger.error("cannot clone policy repo: {error}", error=str(e))  # noqa: TRY400
            raise GitFailed(e) from e
        _clone_func = partial(self._clone, env=env)
        _clone_with_retries = retry(**self._retry_config)(_clone_func)
        try:
            repo = _clone_with_retries()
        except (GitError, GitCommandError) as e:
            raise GitFailed(e) from e
        except RetryError as e:
            logger.exception(
                "cannot clone policy repo: {error}",
                error=redact_url_in_text(str(e), self.url),
            )
            raise GitFailed(e) from e
        else:
            logger.info("Clone succeeded", repo_path=self.path)
            # A clone is a fetch of every branch.
            record_fetch(repo.git_dir)
            return CloneResult(repo)

    def _clone(self, env: dict[str, str]) -> Repo:
        try:
            return Repo.clone_from(
                url=remote_url_for_git(self.url),
                to_path=self.path,
                branch=self.branch_name,
                env=env,
            )
        except (GitError, GitCommandError) as e:
            # One line, no traceback: GitPython's error holds the unredacted URL.
            logger.error(  # noqa: TRY400
                "cannot clone policy repo: {error}",
                error=redact_url_in_text(str(e), self.url),
            )
            raise
