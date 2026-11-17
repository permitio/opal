import os
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from typing import Optional

import git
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


class TarFileToLocalGitExtractor:
    """This class takes tar file from remote api source and extract it to local
    git, so we could manage update to opal clients.

    No git hook runs, and nothing of a bundle that is in a .git folder, or
    links into one, is extracted.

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

    def commit_local_git(
        self, init_commit_msg: str = "Init", should_init: bool = False
    ):
        """
        Commit first version of bundle or the updates that come after
        Args:
            init_commit_msg(str):  text of the commit msg
            should_init(Path):  should it init the repo or it is existing repo
        """
        if should_init:
            git.Repo.init(self.local_clone_path).close()
        local_git = _open_repo(self.local_clone_path)
        prev_commit = None
        if len(local_git.index.repo.heads):
            prev_commit = local_git.index.repo.head.commit
        local_git.index.add(self.policy_bundle_git_add_pattern)
        new_commit = local_git.index.commit(init_commit_msg, skip_hooks=True)
        return local_git, prev_commit, new_commit

    def create_local_git(self):
        """Extract bundle create local git and commit this initial state."""

        self.extract_bundle_tar()
        local_git = TarFileToLocalGitExtractor.is_git_repo(self.local_clone_path)
        if not local_git or len(local_git.heads) == 0:
            local_git = self.commit_local_git(should_init=True)
        return local_git

    def extract_bundle_to_local_git(self, commit_msg: str):
        """
        Update local git with new bundle
        Args:
            commit_msg(str):  text of the commit msg
        """
        tmp_path = f"{self.local_clone_path}.bak"
        os.rename(self.local_clone_path, tmp_path)
        try:
            self.extract_bundle_tar()
            shutil.move(
                os.path.join(tmp_path, ".git"),
                os.path.join(self.local_clone_path, ".git"),
            )
        finally:
            shutil.rmtree(tmp_path)
        local_git, prev_commit, new_commit = self.commit_local_git(commit_msg)
        return local_git, prev_commit, new_commit

    def extract_bundle_tar(self, mode: str = "r:gz"):
        """Extracts the bundle at ``self.tmp_bundle_path`` into the local repo,
        leaving out the members in a .git folder or linking into one.

        Args:
            mode(str): mode for TarSafe default to r:gz that can open tar.gz files

        Raises:
            TarSafeException: a member, or a link target, is outside the local
                repo, or a member is a device; nothing is extracted.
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
            tar_file.extractall(path=self.local_clone_path, members=kept)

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
