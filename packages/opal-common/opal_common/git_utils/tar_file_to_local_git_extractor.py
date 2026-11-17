import os
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Optional, Tuple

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


class TarFileToLocalGitExtractor:
    """This class takes tar file from remote api source and extract it to local
    git, so we could manage update to opal clients.

    Each bundle is extracted into a new folder next to the local repo and
    committed from there; only then do its files replace the repo's. A
    bundle that is refused, or whose commit fails, leaves the repo as it
    was. No git hook runs, and nothing of a bundle that is in a .git folder,
    or links into one, is extracted.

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

    def create_local_git(self) -> git.Repo:
        """Extracts the bundle into the local repo, and commits it if the repo
        has no commit yet.

        A repo that has commits, as a restart finds it, keeps its last
        commit; only its files are replaced with the bundle's.
        """
        existing = TarFileToLocalGitExtractor.is_git_repo(self.local_clone_path)
        has_commits = existing is not None and len(existing.heads) > 0
        if existing is not None:
            existing.close()
        if not has_commits:
            git.Repo.init(self.local_clone_path).close()
        local_git, _, _ = self._apply_bundle(None if has_commits else "Init")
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
            ValueError: the bundle has no member outside a .git folder.
            Exception: the commit failed.
        """
        return self._apply_bundle(commit_msg)

    def _apply_bundle(
        self, commit_msg: Optional[str]
    ) -> Tuple[git.Repo, Optional[Commit], Optional[Commit]]:
        """Extracts the bundle into a new folder next to the local repo,
        commits it to the repo from there unless ``commit_msg`` is None, and
        then moves its files in place of the repo's.

        The folder's name starts with a dot, so that it never matches
        the clone path's pattern (``<prefix>-*``).
        """
        clone_path = os.path.abspath(self.local_clone_path)
        staging = tempfile.mkdtemp(
            prefix=f".{os.path.basename(clone_path)}.",
            dir=os.path.dirname(clone_path),
        )
        try:
            self.extract_bundle_tar(staging)
            prev_hash, new_hash = None, None
            if commit_msg is not None:
                prev_hash, new_hash = self._commit_from(
                    staging, os.path.join(clone_path, GIT_FOLDER), commit_msg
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
        self, work_tree: str, git_dir: str, commit_msg: str
    ) -> Tuple[Optional[str], str]:
        """Commits the files in ``work_tree`` that the add pattern matches to
        the repo of ``git_dir``, with no hook run.

        The commit holds exactly those files: the index starts empty, so a
        file the last commit has and ``work_tree`` lacks is left out.
        ``work_tree/.git`` becomes a link to ``git_dir``. The repo's index
        file is written once the commit is made, so a failed commit leaves
        the repo's last commit and index as they were.

        Returns:
            The hash of the repo's last commit before (None if it had none)
            and that of the new commit.
        """
        os.symlink(git_dir, os.path.join(work_tree, GIT_FOLDER))
        repo = _open_repo(work_tree)
        try:
            prev_hash = repo.head.commit.hexsha if len(repo.heads) > 0 else None
            index = repo.index
            index.entries.clear()
            index.add(self.policy_bundle_git_add_pattern, write=False)
            new_commit = index.commit(commit_msg, skip_hooks=True)
            index.write()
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
                    os.rename(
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
