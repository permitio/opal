import errno
import glob
import hashlib
import os
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple

import git
from git.objects import Commit
from opal_common.logger import logger
from opal_common.security.tarsafe import TarSafe

GIT_FOLDER = ".git"

# Passed to each git command run on the local repo: git runs no file system
# monitor and no hook, whatever the repo's config says.
GIT_COMMAND_CONFIG = ["core.fsmonitor=false", f"core.hooksPath={os.devnull}"]


def _names_git_folder(path: str) -> bool:
    """Whether a component of ``path`` is ``.git``, in any letter case.

    A file system that ignores case writes ``.GIT`` into ``.git``.
    """
    return any(part.lower() == GIT_FOLDER for part in PurePosixPath(path).parts)


def _in_git_folder(member: tarfile.TarInfo) -> bool:
    """Whether a bundle member is in a .git folder, or links into one."""
    if _names_git_folder(member.name):
        return True
    return (member.issym() or member.islnk()) and _names_git_folder(member.linkname)


def _paths_to_add(work_tree: str, pattern: str) -> List[str]:
    """The paths in ``work_tree`` that the add pattern matches, names that
    start with a dot included, but for ``.git``.

    GitPython's own expansion of a pattern skips the names that start
    with a dot, such as the .manifest at an OPA bundle's root.
    """
    matched = glob.glob(pattern, root_dir=work_tree, include_hidden=True)
    return [path for path in matched if not _names_git_folder(path)]


def _open_repo(path: str) -> git.Repo:
    repo = git.Repo(path)
    repo.git.set_persistent_git_options(c=GIT_COMMAND_CONFIG)
    return repo


def _remove_folder(path: str):
    try:
        shutil.rmtree(path)
    except OSError as error:
        logger.warning(
            "Could not remove the folder {path}: {error}", path=path, error=error
        )


def _update_folder_prefix(clone_path: str) -> str:
    """The name of each folder a bundle is extracted into, next to the clone,
    starts with this.

    It starts with a dot, so that it never matches the clone path's
    pattern (``<prefix>-*``).
    """
    return f".{os.path.basename(clone_path)}."


def _temp_folder_prefix(clone_path: str) -> str:
    """The name of each folder a bundle is extracted into in the system temp
    folder, used when the clone's parent cannot be written, starts with this.

    It names the clone's full path (hashed), so that clones of the same
    name elsewhere do not share it.
    """
    digest = hashlib.sha256(os.path.abspath(clone_path).encode()).hexdigest()[:12]
    return f".{os.path.basename(clone_path)}-{digest}."


def _make_staging_folder(clone_path: str) -> str:
    """A new folder to extract a bundle into: next to the clone or, when the
    clone's parent cannot be written, in the system temp folder."""
    parent = os.path.dirname(clone_path)
    try:
        return tempfile.mkdtemp(prefix=_update_folder_prefix(clone_path), dir=parent)
    except OSError as error:
        # A folder that is not writable, or on a read-only file system.
        if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        staging = tempfile.mkdtemp(prefix=_temp_folder_prefix(clone_path))
        logger.info(
            "{parent} cannot be written: extracting the policy bundle in {staging}",
            parent=parent,
            staging=staging,
        )
        return staging


def _remove_unfinished_update_folders(clone_path: str):
    """Removes the folders that updates of the clone left, next to it or in the
    system temp folder, when the process stopped before they finished."""
    places = [
        (os.path.dirname(clone_path), _update_folder_prefix(clone_path)),
        (tempfile.gettempdir(), _temp_folder_prefix(clone_path)),
    ]
    stale = []
    for folder, prefix in places:
        try:
            with os.scandir(folder) as entries:
                stale.extend(
                    entry.path
                    for entry in entries
                    if entry.name.startswith(prefix)
                    and entry.is_dir(follow_symlinks=False)
                )
        except OSError as error:
            logger.warning(
                "Could not look for unfinished policy bundle updates in {folder}: "
                "{error}",
                folder=folder,
                error=error,
            )
    for path in stale:
        logger.warning(
            "Removing {path}, left by a policy bundle update that did not finish",
            path=path,
        )
        _remove_folder(path)


def _remove_stale_index_lock(clone_path: str):
    """Removes the index lock a git process left in the clone when it was
    killed while it wrote the index; run at startup, before any update."""
    lock = os.path.join(clone_path, GIT_FOLDER, "index.lock")
    if os.path.lexists(lock):
        logger.warning(
            "Removing {lock}, left by a write of the policy repo's index that did "
            "not finish",
            lock=lock,
        )
        os.remove(lock)


class TarFileToLocalGitExtractor:
    """This class takes tar file from remote api source and extract it to local
    git, so we could manage update to opal clients.

    Each bundle is extracted into a new folder next to the local repo and
    committed from there; only then do its files replace the repo's. A
    bundle that is refused, or whose commit fails, leaves the repo as it
    was. No git hook runs, and nothing of a bundle that is in a .git folder,
    or links into one, is extracted. The caller runs one update at a time:
    all of them extract the same ``tmp_bundle_path``.

    Args:
        local_clone_path(str):  path for the local git to manage policies
        tmp_bundle_path(Path):  path to download bundle from api source
    """

    def __init__(
        self,
        local_clone_path: str,
        tmp_bundle_path: Path,
        policy_bundle_git_add_pattern="*",
    ):
        self.local_clone_path = local_clone_path
        self.tmp_bundle_path = tmp_bundle_path
        self.policy_bundle_git_add_pattern = policy_bundle_git_add_pattern

    def create_local_git(self, commit_msg: str = "Init") -> git.Repo:
        """Commits the bundle to the local repo, which it creates if needed,
        and replaces the repo's files with the bundle's; run at startup.

        A repo that has commits, as a restart finds it, gets a commit only if
        the bundle's files differ from its last commit's. Folders that
        updates left next to the repo when the process stopped before they
        finished are removed first.

        Args:
            commit_msg(str): text of the commit msg

        Raises:
            The errors of ``extract_bundle_to_local_git``.
        """
        existing = TarFileToLocalGitExtractor.is_git_repo(self.local_clone_path)
        has_commits = existing is not None and len(existing.heads) > 0
        if existing is not None:
            existing.close()
        if not has_commits:
            git.Repo.init(self.local_clone_path).close()
        _remove_unfinished_update_folders(os.path.abspath(self.local_clone_path))
        _remove_stale_index_lock(os.path.abspath(self.local_clone_path))
        local_git, _, _ = self._apply_bundle(commit_msg, only_if_changed=has_commits)
        return local_git

    def extract_bundle_to_local_git(
        self, commit_msg: str
    ) -> Tuple[git.Repo, Optional[Commit], Commit]:
        """Commits the bundle to the local repo and replaces the repo's files
        with the bundle's.

        Args:
            commit_msg(str):  text of the commit msg

        Returns:
            The local repo, its last commit before the bundle's (None if it
            had none) and the bundle's commit.

        Raises:
            TarSafeException: the bundle has a member, or a link target,
                outside the folder it is extracted into, a device, or a hard
                link whose target is not a regular file extracted before it.
            ValueError: the bundle has no member outside a .git folder, or the
                add pattern matches nothing in it.
            Exception: the commit failed.
        """
        return self._apply_bundle(commit_msg)

    def _apply_bundle(
        self, commit_msg: str, only_if_changed: bool = False
    ) -> Tuple[git.Repo, Optional[Commit], Optional[Commit]]:
        """Extracts the bundle into a new folder next to the local repo (or in
        the system temp folder, when the repo's parent cannot be written),
        commits it to the repo from there, and then moves its files in place of
        the repo's.

        With ``only_if_changed``, no commit is made (and None is returned
        for it) when the bundle's files are those of the last commit.
        """
        clone_path = os.path.abspath(self.local_clone_path)
        staging = _make_staging_folder(clone_path)
        try:
            self.extract_bundle_tar(staging)
            prev_hash, new_hash = self._commit_from(
                staging,
                os.path.join(clone_path, GIT_FOLDER),
                commit_msg,
                only_if_changed,
            )
        except Exception:
            _remove_folder(staging)
            raise
        self._replace_files(clone_path, staging)
        local_git = _open_repo(clone_path)
        prev_commit = local_git.commit(prev_hash) if prev_hash else None
        new_commit = local_git.commit(new_hash) if new_hash else None
        return local_git, prev_commit, new_commit

    def _commit_from(
        self, work_tree: str, git_dir: str, commit_msg: str, only_if_changed: bool
    ) -> Tuple[Optional[str], Optional[str]]:
        """Commits the files in ``work_tree`` that the add pattern matches,
        names that start with a dot included, to the repo of ``git_dir``, with
        no hook run; ``.git`` is never committed.

        The commit holds exactly those files: the index starts empty, so a
        file the last commit has and ``work_tree`` lacks is left out.
        ``work_tree/.git`` becomes a link to ``git_dir``. The repo's index
        file is written once the commit is made, so a failed commit leaves
        the repo's last commit and index as they were; an index that cannot
        be written after the commit is made is logged at WARNING, and the
        commit, which the policy is served from, stands. With
        ``only_if_changed``, nothing is committed when those files are the
        last commit's.

        Returns:
            The hash of the repo's last commit before (None if it had none)
            and that of the new commit (None if none was made).

        Raises:
            ValueError: the add pattern matches nothing in ``work_tree``.
        """
        os.symlink(git_dir, os.path.join(work_tree, GIT_FOLDER))
        repo = _open_repo(work_tree)
        try:
            prev_commit = repo.head.commit if len(repo.heads) > 0 else None
            prev_hash = prev_commit.hexsha if prev_commit is not None else None
            paths = _paths_to_add(work_tree, self.policy_bundle_git_add_pattern)
            if not paths:
                raise ValueError(
                    "OPAL_POLICY_BUNDLE_GIT_ADD_PATTERN="
                    f"{self.policy_bundle_git_add_pattern!r} matches nothing in the "
                    "policy bundle; set it to a glob pattern, relative to the "
                    "bundle's root, that matches the bundle's files"
                )
            index = repo.index
            index.entries.clear()
            index.add(paths, write=False)
            if (
                only_if_changed
                and prev_commit is not None
                and index.write_tree() == prev_commit.tree
            ):
                return prev_hash, None
            new_commit = index.commit(commit_msg, skip_hooks=True)
            try:
                index.write()
            except OSError as error:
                logger.warning(
                    "Committed the policy bundle as {commit}, but could not write the "
                    "index of {repo}: {error}. The policy is served from the commit, "
                    "and the next update writes the index again",
                    commit=new_commit.hexsha,
                    repo=git_dir,
                    error=error,
                )
        finally:
            repo.close()
        return prev_hash, new_commit.hexsha

    @staticmethod
    def _replace_files(clone_path: str, staging: str):
        """Moves the files in ``staging`` in place of those of the local repo,
        whose .git folder stays.

        The policy is served from the repo's commits, not from these
        files: a failure here is logged, and the next bundle replaces
        them again.
        """
        try:
            for name in os.listdir(clone_path):
                path = os.path.join(clone_path, name)
                if name == GIT_FOLDER:
                    continue
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            for name in os.listdir(staging):
                if name != GIT_FOLDER:
                    # A rename, or a copy from the system temp folder on
                    # another file system.
                    shutil.move(
                        os.path.join(staging, name), os.path.join(clone_path, name)
                    )
        except OSError as error:
            logger.warning(
                "Could not replace the files in {path} with the policy bundle's; "
                "the policy is served from the repo's last commit: {error}",
                path=clone_path,
                error=error,
            )
        _remove_folder(staging)

    def extract_bundle_tar(self, path: str, mode: str = "r:gz"):
        """Extracts the bundle at ``self.tmp_bundle_path`` into ``path``,
        leaving out the members in a .git folder or linking into one.

        Args:
            path(str): the folder to extract into
            mode(str): mode for TarSafe default to r:gz that can open tar.gz files

        Raises:
            TarSafeException: a member, or a link target, is outside ``path``,
                a member is a device, or a hard link's target is not a regular
                file extracted before it; nothing is extracted.
            ValueError: the bundle has no member outside a .git folder.
        """
        with TarSafe.open(self.tmp_bundle_path, mode=mode) as tar_file:
            members = tar_file.getmembers()
            kept = [member for member in members if not _in_git_folder(member)]
            if not kept:
                raise ValueError(
                    "The policy bundle has no file outside a .git folder; "
                    "check what the bundle server serves"
                )
            if len(kept) < len(members):
                logger.warning(
                    "Leaving out {count} policy bundle member(s) in a .git folder "
                    "or linking into one",
                    count=len(members) - len(kept),
                )
            tar_file.extractall(path=path, members=kept)

    @staticmethod
    def is_git_repo(path) -> Optional[git.Repo]:
        """
        Checks is this path is a git repo if it is return Repo obj
        Return:
            Repo obj if it is a git repo if not returns None
        """
        try:
            local_git = _open_repo(path)
            _ = local_git.git_dir
            return local_git
        except Exception:
            return None
