import errno
import glob
import hashlib
import os
import shutil
import tarfile  # noqa: TC003  # inspect.signature evaluates annotations
import tempfile
from pathlib import Path, PurePosixPath
from typing import cast, override

import git
from git.db import IStream  # noqa: TC002  # inspect.signature evaluates annotations
from git.objects import Commit  # noqa: TC002  # inspect.signature evaluates annotations
from opal_common.logger import logger
from opal_common.security.bundle_limits import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_UNPACKED_BYTES,
    LimitedBundle,
)
from opal_common.security.tarsafe import TarSafe

# The paths here stay str, handled with os.path: pathlib would normalize them
# (a trailing slash, "./"), Path.resolve follows links where os.path.abspath
# does not, and an OSError of a Path-taking call, logged, shows the Path's repr.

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


def _paths_to_add(work_tree: str, pattern: str) -> list[str]:
    """The paths in ``work_tree`` that the add pattern matches.

    Names that start with a dot included, but for ``.git``.

    GitPython's own expansion of a pattern skips the names that start
    with a dot, such as the .manifest at an OPA bundle's root.
    """
    # Path.glob takes neither root_dir nor include_hidden.
    matched = glob.glob(pattern, root_dir=work_tree, include_hidden=True)  # noqa: PTH207  # see above
    return [path for path in matched if not _names_git_folder(path)]


class _InProcessStore(git.GitCmdObjectDB):
    """Writes each object in this process, as GitPython writes trees. git reads them.

    GitPython's default store starts a git process for each file.
    """

    @override
    def store(self, istream: IStream) -> IStream:
        # gitdb has no type hints.
        return cast("IStream", super(git.GitCmdObjectDB, self).store(istream))


def _open_repo(path: str, odbt: type[git.GitCmdObjectDB] = git.GitCmdObjectDB) -> git.Repo:
    repo = git.Repo(path, odbt=odbt)
    repo.git.set_persistent_git_options(c=GIT_COMMAND_CONFIG)
    return repo


def _remove_folder(path: str) -> None:
    try:
        shutil.rmtree(path)
    except OSError as error:
        logger.warning("Could not remove the folder {path}: {error}", path=path, error=error)


def _update_folder_prefix(clone_path: str) -> str:
    """The name of each folder a bundle is extracted into, next to the clone, starts with this.

    It starts with a dot, so that it never matches the clone path's
    pattern (``<prefix>-*``).
    """
    return f".{os.path.basename(clone_path)}."  # noqa: PTH119  # str paths: see above


def _temp_folder_prefix(clone_path: str) -> str:
    """The start of the name of each folder a bundle is extracted into in the system temp folder.

    Such a folder is used when the clone's parent cannot be written.

    It names the clone's full path (hashed), so that clones of the same
    name elsewhere do not share it.
    """
    full_path = os.path.abspath(clone_path)  # noqa: PTH100  # str paths: see above
    digest = hashlib.sha256(full_path.encode()).hexdigest()[:12]
    return f".{os.path.basename(clone_path)}-{digest}."  # noqa: PTH119  # str paths: see above


def _make_staging_folder(clone_path: str) -> str:
    """A new folder to extract a bundle into.

    It is next to the clone or, when the clone's parent cannot be written, in
    the system temp folder.
    """
    parent = os.path.dirname(clone_path)  # noqa: PTH120  # str paths: see above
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


def _remove_unfinished_update_folders(clone_path: str) -> None:
    """Removes the folders that updates of the clone left, next to it or in the system temp folder.

    Those the updates left when the process stopped before they finished.
    """
    places = [
        (os.path.dirname(clone_path), _update_folder_prefix(clone_path)),  # noqa: PTH120  # str paths: see above
        (tempfile.gettempdir(), _temp_folder_prefix(clone_path)),
    ]
    stale = []
    for folder, prefix in places:
        try:
            with os.scandir(folder) as entries:
                stale.extend(
                    entry.path
                    for entry in entries
                    if entry.name.startswith(prefix) and entry.is_dir(follow_symlinks=False)
                )
        except OSError as error:
            logger.warning(
                "Could not look for unfinished policy bundle updates in {folder}: {error}",
                folder=folder,
                error=error,
            )
    for path in stale:
        logger.warning(
            "Removing {path}, left by a policy bundle update that did not finish",
            path=path,
        )
        _remove_folder(path)


def _remove_stale_index_lock(clone_path: str) -> None:
    """Removes the index lock a git process left in the clone; run at startup, before any update.

    A git process leaves it when it was killed while it wrote the index.
    """
    lock = os.path.join(clone_path, GIT_FOLDER, "index.lock")  # noqa: PTH118  # str paths: see above
    if os.path.lexists(lock):
        logger.warning(
            "Removing {lock}, left by a write of the policy repo's index that did not finish",
            lock=lock,
        )
        os.remove(lock)  # noqa: PTH107  # str paths: see above


class EmptyBundleError(ValueError):
    """A policy bundle with no file to commit."""


class TarFileToLocalGitExtractor:
    """This class takes tar file from remote api source and extract it to local git.

    So we could manage update to opal clients.

    Each bundle is extracted into a new folder next to the local repo and
    committed from there; only then do its files replace the repo's. A
    bundle that is refused, or whose commit fails, leaves the repo as it
    was. No git hook runs, and nothing of a bundle that is in a .git folder,
    or links into one, is extracted. The caller runs one update at a time:
    all of them extract the same ``tmp_bundle_path``.

    Args:
        local_clone_path(str):  path for the local git to manage policies
        tmp_bundle_path(Path):  path to download bundle from api source
        max_unpacked_bytes(int):  the most a bundle may unpack to, in bytes (0: no limit)
        max_files(int):  the most files, folders and links a bundle may hold (0: no limit)
    """

    def __init__(
        self,
        local_clone_path: str,
        tmp_bundle_path: Path,
        policy_bundle_git_add_pattern: str = "*",
        *,
        max_unpacked_bytes: int = DEFAULT_MAX_UNPACKED_BYTES,
        max_files: int = DEFAULT_MAX_FILES,
    ) -> None:
        self.local_clone_path = local_clone_path
        self.tmp_bundle_path = tmp_bundle_path
        self.policy_bundle_git_add_pattern = policy_bundle_git_add_pattern
        self.max_unpacked_bytes = max_unpacked_bytes
        self.max_files = max_files

    def create_local_git(self, commit_msg: str = "Init") -> git.Repo:
        """Commits the bundle to the local repo, and replaces the repo's files with the bundle's.

        The repo is created if needed; run at startup.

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
        clone_path = os.path.abspath(self.local_clone_path)  # noqa: PTH100  # str paths: see above
        _remove_unfinished_update_folders(clone_path)
        _remove_stale_index_lock(clone_path)
        local_git, _, _ = self._apply_bundle(commit_msg)
        return local_git

    def extract_bundle_to_local_git(
        self, commit_msg: str
    ) -> tuple[git.Repo, Commit | None, Commit | None]:
        """Commits the bundle to the local repo, and replaces the repo's files with the bundle's.

        It makes no commit when its files are those of the repo's last commit.

        Args:
            commit_msg(str):  text of the commit msg

        Returns:
            The local repo, its last commit before the bundle's (None if it
            had none) and the bundle's commit (None if none was made).

        Raises:
            BundleOverLimitError: the bundle unpacks to more than
                ``max_unpacked_bytes`` or holds more than ``max_files``.
            TarSafeError: the bundle has a member, or a link target,
                outside the folder it is extracted into, a device, or a hard
                link whose target is not a regular file extracted before it.
            EmptyBundleError: the bundle has no member outside a .git folder, or the
                add pattern matches no file in it.
            Exception: the commit failed.
        """
        return self._apply_bundle(commit_msg)

    def _apply_bundle(self, commit_msg: str) -> tuple[git.Repo, Commit | None, Commit | None]:
        """Extracts the bundle into a new folder next to the local repo and commits it from there.

        The folder is in the system temp folder when the repo's parent cannot
        be written. Its files are then moved in place of the repo's.

        No commit is made (and None is returned for it) when the bundle's
        files are those of the last commit.
        """
        clone_path = os.path.abspath(self.local_clone_path)  # noqa: PTH100  # str paths: see above
        staging = _make_staging_folder(clone_path)
        try:
            self.extract_bundle_tar(staging)
            prev_hash, new_hash = self._commit_from(
                staging,
                os.path.join(clone_path, GIT_FOLDER),  # noqa: PTH118  # str paths: see above
                commit_msg,
            )
        except Exception:
            _remove_folder(staging)
            raise
        self._replace_files(clone_path, staging)
        local_git = _open_repo(clone_path)
        prev_commit = local_git.commit(prev_hash) if prev_hash is not None and prev_hash else None
        new_commit = local_git.commit(new_hash) if new_hash is not None and new_hash else None
        # Ends the git that GitPython keeps running; a later read starts another.
        local_git.close()
        return local_git, prev_commit, new_commit

    def _commit_from(
        self, work_tree: str, git_dir: str, commit_msg: str
    ) -> tuple[str | None, str | None]:
        """Commits the files in ``work_tree`` the add pattern matches to the repo of ``git_dir``.

        Names that start with a dot are included, no hook is run; ``.git`` is
        never committed.

        The commit holds exactly those files: the index starts empty, so a
        file the last commit has and ``work_tree`` lacks is left out.
        ``work_tree/.git`` becomes a link to ``git_dir``. The repo's index
        file is written once the commit is made, so a failed commit leaves
        the repo's last commit and index as they were; an index that cannot
        be written after the commit is made is logged at WARNING, and the
        commit, which the policy is served from, stands. Nothing is
        committed when those files are the last commit's.

        Returns:
            The hash of the repo's last commit before (None if it had none)
            and that of the new commit (None if none was made).

        Raises:
            EmptyBundleError: the add pattern matches no file in ``work_tree``:
                nothing, or only folders that hold no file.
        """
        os.symlink(git_dir, os.path.join(work_tree, GIT_FOLDER))  # noqa: PTH118, PTH211  # str paths: see above
        repo = _open_repo(work_tree, odbt=_InProcessStore)
        try:
            # GitPython builds HEAD's commit with property(), which leaves it untyped.
            prev_commit = cast("Commit", repo.head.commit) if len(repo.heads) > 0 else None
            prev_hash = prev_commit.hexsha if prev_commit is not None else None
            paths = _paths_to_add(work_tree, self.policy_bundle_git_add_pattern)
            index = repo.index
            index.entries.clear()
            index.add(paths, write=False)
            # A matched folder that holds no file adds nothing.
            if not index.entries:
                msg = (
                    "OPAL_POLICY_BUNDLE_GIT_ADD_PATTERN="
                    f"{self.policy_bundle_git_add_pattern!r} matches no file in the "
                    "policy bundle; set it to a glob pattern, relative to the "
                    "bundle's root, that matches the bundle's files"
                )
                raise EmptyBundleError(msg)
            if prev_commit is not None and index.write_tree() == prev_commit.tree:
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
    def _replace_files(clone_path: str, staging: str) -> None:
        """Moves the files in ``staging`` in place of those of the local repo, whose .git stays.

        The policy is served from the repo's commits, not from these
        files: a failure here is logged, and the next bundle replaces
        them again.
        """
        try:
            for name in os.listdir(clone_path):  # noqa: PTH208  # str paths: see above
                path = os.path.join(clone_path, name)  # noqa: PTH118  # str paths: see above
                if name == GIT_FOLDER:
                    continue
                if Path(path).is_dir() and not Path(path).is_symlink():
                    shutil.rmtree(path)
                else:
                    os.remove(path)  # noqa: PTH107  # str paths: see above
            for name in os.listdir(staging):  # noqa: PTH208  # str paths: see above
                if name != GIT_FOLDER:
                    # A rename, or a copy from the system temp folder on
                    # another file system.
                    source = os.path.join(staging, name)  # noqa: PTH118  # str paths: see above
                    shutil.move(source, os.path.join(clone_path, name))  # noqa: PTH118  # str paths: see above
        except OSError as error:
            logger.warning(
                "Could not replace the files in {path} with the policy bundle's; "
                "the policy is served from the repo's last commit: {error}",
                path=clone_path,
                error=error,
            )
        _remove_folder(staging)

    def extract_bundle_tar(self, path: str) -> None:
        """Extracts the bundle at ``self.tmp_bundle_path`` into ``path``.

        It leaves out the members in a .git folder or linking into one.

        Args:
            path(str): the folder to extract into

        Raises:
            BundleOverLimitError: the bundle unpacks to more than
                ``max_unpacked_bytes`` or holds more than ``max_files``;
                nothing is extracted.
            TarSafeError: a member, or a link target, is outside ``path``,
                a member is a device, or a hard link's target is not a regular
                file extracted before it; nothing is extracted.
            EmptyBundleError: the bundle has no member outside a .git folder.
        """
        with (
            LimitedBundle(self.tmp_bundle_path, self.max_unpacked_bytes, self.max_files) as bundle,
            TarSafe.open(fileobj=bundle, mode="r:") as tar_file,
        ):
            members = bundle.read_members(tar_file)
            kept = [member for member in members if not _in_git_folder(member)]
            if not kept:
                msg = (
                    "The policy bundle has no file outside a .git folder; "
                    "check what the bundle server serves"
                )
                raise EmptyBundleError(msg)
            if len(kept) < len(members):
                logger.warning(
                    "Leaving out {count} policy bundle member(s) in a .git folder "
                    "or linking into one",
                    count=len(members) - len(kept),
                )
            tar_file.extractall(path=path, members=kept)  # noqa: S202  # TarSafe checks the members

    @staticmethod
    def is_git_repo(path: str) -> git.Repo | None:
        """Checks is this path is a git repo if it is return Repo obj.

        Return:
            Repo obj if it is a git repo if not returns None.
        """
        try:
            local_git = _open_repo(path)
            _ = local_git.git_dir
        except Exception:  # noqa: BLE001  # a path git cannot open as a repo is no repo here
            return None
        else:
            return local_git
