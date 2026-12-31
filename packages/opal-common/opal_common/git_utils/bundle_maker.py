import json
from functools import partial
from pathlib import Path
from typing import cast, override

from ddtrace.trace import tracer
from git import Repo  # noqa: TC002  # inspect.signature evaluates annotations
from git.objects import Commit  # noqa: TC002  # inspect.signature evaluates annotations
from opal_common.engine import get_rego_package, is_data_module, is_policy_module
from opal_common.git_utils.commit_viewer import (
    CommitViewer,
    VersionedDirectory,
    VersionedFile,
    find_ignore_match,
    has_extension,
    is_under_directories,
)
from opal_common.git_utils.diff_viewer import DiffViewer
from opal_common.logger import logger
from opal_common.logging_utils.scrubbing import escape_control_characters
from opal_common.paths import PathUtils
from opal_common.schemas.policy import (
    DataModule,
    DeletedFiles,
    PolicyBundle,
    RegoModule,
)


def _is_opa_bundle_manifest(text: str) -> bool:
    """An OPA bundle's .manifest is a JSON object; OPAL's lists paths, one per line."""
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


class PolicyFileNotUtf8Error(ValueError):
    """A file belongs in a bundle that cannot hold it: its name or its contents are not UTF-8.

    There is no bundle without the file either: the policy may need its rules.

    Attributes:
        commit: The hash of the commit that has the file.
        path: The file's path, for a log: each byte that is not UTF-8, and each control
            character, is written as an escape.
        reason: What is not UTF-8.
    """

    def __init__(self, commit: str, path: str, reason: str) -> None:
        """Make the error of the file at ``path``, escaped already, in ``commit``."""
        super().__init__(commit, path, reason)
        self.commit = commit
        self.path = path
        self.reason = reason

    @override
    def __str__(self) -> str:
        return f"'{self.path}' in commit {self.commit}: {self.reason}"


def _has_utf8_path(file: VersionedFile) -> bool:
    """Whether ``file``'s path is UTF-8: a byte that is not is a lone surrogate in it."""
    try:
        str(file.path).encode()
    except UnicodeEncodeError:
        return False
    return True


def _not_utf8(file: VersionedFile, reason: str) -> PolicyFileNotUtf8Error:
    path = str(file.path).encode(errors="surrogateescape").decode(errors="backslashreplace")
    return PolicyFileNotUtf8Error(file.version, escape_control_characters(path), reason)


def _require_utf8_path(file: VersionedFile) -> None:
    if not _has_utf8_path(file):
        raise _not_utf8(file, "its path is not UTF-8")


def _read_utf8(file: VersionedFile) -> str:
    try:
        return file.read()
    except UnicodeDecodeError as error:
        line = error.object.count(b"\n", 0, error.start) + 1
        raise _not_utf8(file, f"its contents are not UTF-8 (line {line})") from error


class BundleMaker:
    """Creates a policy bundle.

    It is based on:
    - the current state of the policy git repo
    - filtering criteria on the policy git repo (specific directories, specific file types, etc)

    there are two types of bundles:
    - a full/complete bundle, representing the state of the repo at one commit
    - a diff bundle, representing only the *changes* made to the policy between two commits
      (the diff).
    """

    def __init__(
        self,
        repo: Repo,
        in_directories: set[Path],
        extensions: list[str] | None = None,
        root_manifest_path: str = ".manifest",
        bundle_ignore: list[str] | None = None,
    ) -> None:
        """[summary].

        Args:
            repo (Repo): the policy repo
            in_directories (Set[Path]): the directories in the repo that we want to filter on.
                if the entire repo is relevant, pass Path(".") as the directory
                (all paths are relative to the repo root).
            extensions (Optional[List[str]]): optional filtering on file extensions.
            root_manifest_path (str): the root manifest, relative to the repo root: a manifest
                file, or a directory holding a ".manifest" file.
            bundle_ignore (Optional[List[str]]): optional ignoring of files using glob paths.
                Note that the std lib's implementation of Path does not support interpreting
                double asterisks (**) in glob paths as recursive directories so globs will
                need to explicitly match those directories.
                Issue: https://github.com/python/cpython/pull/101398
        """
        self._repo = repo
        self._has_extension = partial(has_extension, extensions=extensions)
        self._is_under_directories = partial(is_under_directories, directories=in_directories)
        self._root_manifest_path = Path(root_manifest_path)

        self._bundle_ignore = bundle_ignore
        self._find_ignore_match = partial(find_ignore_match, bundle_ignore=bundle_ignore)

    def _is_bundled(self, file: VersionedFile) -> bool:
        """Whether ``file`` is in the bundle of its commit.

        A diff bundle asks it for each side of a rename: the old name may have been in the
        client's bundle when the new one is not in it, and the other way round.
        """
        return (
            self._has_extension(file)
            and (is_data_module(file.path) or is_policy_module(file.path))
            and self._is_under_directories(file)
            and self._find_ignore_match(file.path) is None
        )

    def _skip_manifest_entry(
        self,
        viewer: CommitViewer,
        directory: VersionedDirectory,
        path_entry: Path,
        visited_paths: set[Path],
    ) -> bool:
        """Whether a manifest leaves ``path_entry`` out, which it logs.

        An entry is left out when it is outside the manifest's directory, does
        not exist, is ignored (bundle_ignore), or was referenced before.
        """
        if path_entry.is_absolute() or directory.path.resolve() not in path_entry.resolve().parents:
            # Block absolute paths or paths with ".." (CommitViewer ignores those anyway,
            # but be explicit)
            logger.warning("  Path '{}' is outside current .manifest directory", path_entry)
            return True

        if not viewer.exists(path_entry):
            logger.warning("  Path '{}' does not exist", path_entry)
            return True

        ignore_path_match = find_ignore_match(Path(path_entry), self._bundle_ignore)
        if ignore_path_match is not None:
            logger.warning(
                "  Path'{} is ignored by ignore glob '{}'", path_entry, ignore_path_match
            )
            return True

        if path_entry in visited_paths:
            logger.warning("  Path '{}' has redundant references", path_entry)
            return True

        return False

    def _get_explicit_manifest(self, viewer: CommitViewer) -> list[str] | None:
        """Rego policies often have dependencies (import statements) between policies.

        Since the OPAL client is limited by the OPA REST api and this
        api currently does not allow to load bundles (multiple policies
        together), OPAL client can only load one policy at a time.

        If policies with dependencies between them are loaded out-of-
        order, OPA will throw an exception.

        To mitigate this, we allow the developer to put a manifest file
        in the repository (default path: .manifest). This file, if
        exists, should contain the list of policy files (.rego) in the
        correct order they should be loaded into OPA.

        This method searches for an explicit manifest file, reads it and
        returns the list of paths, or None if not found.

        The manifest file can include references to other directories
        containing a ".manifest" file, those would be recursively
        expanded to compile the final manifest list.
        """
        visited_paths: set[Path] = set()

        def _compile_manifest_file(
            directory: VersionedDirectory,
            manifest_file_name: str = ".manifest",
            _branch: list[str] | None = None,
        ) -> list[str]:
            branch = [] if _branch is None else _branch
            explicit_manifest: list[str] = []
            manifest_file_path = directory.path / manifest_file_name
            branch.append(str(manifest_file_path))

            logger.debug("Compiling manifest file {}", " -> ".join(branch))
            try:
                manifest_file = viewer.get_file(directory.path / manifest_file_name)
                if manifest_file is None:
                    logger.info("Manifest file {} not found, assuming empty", manifest_file_path)
                else:
                    manifest_text = manifest_file.read()
                    if _is_opa_bundle_manifest(manifest_text):
                        logger.debug(
                            "Manifest file {} is an OPA bundle's (JSON), not a list of paths: "
                            "no explicit order",
                            manifest_file_path,
                        )
                        return []
                    for line in manifest_text.splitlines():
                        # Path is relative to current directory, make it absolute
                        path_entry = directory.path / line

                        if self._skip_manifest_entry(viewer, directory, path_entry, visited_paths):
                            continue

                        visited_paths.add(path_entry)

                        dir_entry = viewer.get_directory(path_entry)
                        if dir_entry is not None:
                            # Reference to another directory, try to recursively load its
                            # manifest file
                            explicit_manifest += _compile_manifest_file(
                                dir_entry, _branch=list(branch)
                            )
                            continue

                        # This is an existing file
                        explicit_manifest.append(str(path_entry))
                        logger.debug("  Path '{}' was added to explicit manifest", path_entry)

            except Exception:
                logger.exception("   Failed to compile manifest file '{}'", manifest_file_path)
                return []

            return explicit_manifest

        root_manifest = viewer.get_node(self._root_manifest_path)
        if isinstance(root_manifest, VersionedFile):
            # Root manifest is supplied in old-fashioned way (as file path) - support for
            # backward compatibility
            logger.info("Using root manifest file path (old-fashioned): '{}'", root_manifest.path)
            # The folder of a file the viewer found is a directory the viewer has.
            root_directory = cast(
                "VersionedDirectory", viewer.get_directory(root_manifest.path.parent)
            )
            return _compile_manifest_file(
                root_directory,
                manifest_file_name=root_manifest.path.name,
            )

        if isinstance(root_manifest, VersionedDirectory):
            # Root manifest is supplied in new-fashioned way (as a directory path containing
            # ".manifest" file)
            logger.info("Using root manifest dir path (new-fashioned): '{}'", root_manifest.path)
            return _compile_manifest_file(root_manifest)

        logger.info(
            "Root manifest path doesn't exist, no explicit order would be imposed on policy bundle"
        )
        return []

    def _sort_manifest(
        self, unsorted_manifest: list[str], explicit_sorting: list[str] | None
    ) -> list[str]:
        """Sorts the manifest as explicit_sorting does.

        The way this sorting works, is assuming that explicit_sorting does
        NOT necessarily contains all the policies found in the manifest, or
        that even "policies" mentioned in it actually exists in the actual
        generated manifest.

        We must ensure that all items in unsorted_manifest must also
        exist in the output list.
        """
        if explicit_sorting is None or not explicit_sorting:
            return unsorted_manifest

        # casting to Path
        unsorted_paths = [Path(path) for path in unsorted_manifest]
        sorting = [Path(path) for path in explicit_sorting]

        # sorting the list
        sorted_paths = PathUtils.sort_paths_according_to_explicit_sorting(unsorted_paths, sorting)

        # cast back to string paths
        return [str(path) for path in sorted_paths]

    def make_bundle(self, commit: Commit) -> PolicyBundle:
        """Creates a *complete* bundle of all the policy and data modules found in the policy repo.

        That is when the repo HEAD is at the given `commit`.

        Args:
            commit (Commit): the commit the repo should be checked out on to search for
                policy files.

        Returns:
            bundle (PolicyBundle): the bundle of policy modules found in the repo
                (checked out on `commit`)

        Raises:
            PolicyFileNotUtf8Error: The path or the contents of one of them are not UTF-8.
        """
        data_modules = []
        policy_modules = []
        manifest = []

        with CommitViewer(commit) as viewer:
            explicit_manifest = self._get_explicit_manifest(viewer)
            logger.debug("Explicit manifest to be used: {}", explicit_manifest)

            for source_file in viewer.files(self._is_bundled):
                _require_utf8_path(source_file)
                with tracer.trace("bundle_maker.git_file_read", resource=str(source_file.path)):
                    contents = _read_utf8(source_file)
                path = source_file.path

                if is_data_module(path):
                    data_modules.append(DataModule(path=str(path.parent), data=contents))
                    manifest.append(str(path))
                else:
                    policy_modules.append(
                        RegoModule(
                            path=str(path),
                            package_name=get_rego_package(contents) or "",
                            rego=contents,
                        )
                    )
                    manifest.append(str(path))

            return PolicyBundle(
                manifest=self._sort_manifest(manifest, explicit_manifest),
                hash=commit.hexsha,
                data_modules=data_modules,
                policy_modules=policy_modules,
            )

    def make_diff_bundle(self, old_commit: Commit, new_commit: Commit) -> PolicyBundle:
        """Creates a *diff* bundle of all the policy and data modules that were changed.

        That is either added, renamed, modified or deleted between the
        `old_commit` and `new_commit`. essentially all the relevant files when
        running `git diff old_commit..new_commit`.

        Note that we still filter only directories and file types given in the constructor.

        Args:
            old_commit (Commit): represents the previous known state of the repo.
                The opal client subscribes to the policy state and gets updates from
                the server via a pubsub channel. When it receives an update that
                new state is available in the policy repo, the client requests a
                *diff bundle* from the /policy api route. The client will report
                its last known commit as the `old_commit`, and only new state
                (the diff from the client known commit to the server newest commit)
                will be returned back.
            new_commit (Commit): represents the newest known commit in the server (the new state).

        Returns:
            bundle (PolicyBundle): a diff bundle containing only the policy modules changed
                between `old_commit` and `new_commit`.

        Raises:
            PolicyFileNotUtf8Error: The path or the contents of an added, renamed or modified
                one are not UTF-8 in `new_commit`.
        """
        data_modules = []
        policy_modules = []
        deleted_data_modules = []
        deleted_policy_modules = []
        manifest = []
        explicit_manifest = self._get_explicit_manifest(CommitViewer(new_commit))

        with DiffViewer(old_commit, new_commit) as viewer:
            for source_file in filter(self._is_bundled, viewer.added_or_modified_files()):
                _require_utf8_path(source_file)
                contents = _read_utf8(source_file)
                path = source_file.path

                if is_data_module(path):
                    data_modules.append(
                        # in OPA, the data module path is the containing directory
                        # i.e: /path/to/data.json will put the json contents under "/path/to"
                        # in the opa tree
                        DataModule(path=str(path.parent), data=contents)
                    )
                    manifest.append(str(path))
                else:
                    policy_modules.append(
                        RegoModule(
                            path=str(path),
                            package_name=get_rego_package(contents) or "",
                            rego=contents,
                        )
                    )
                    manifest.append(str(path))

            for source_file in filter(self._is_bundled, viewer.deleted_files()):
                if not _has_utf8_path(source_file):
                    continue  # no bundle had it, so no client has it
                path = source_file.path

                if is_data_module(path):
                    # in OPA, the data module path is the containing directory (see above)
                    deleted_data_modules.append(str(path.parent))
                else:
                    deleted_policy_modules.append(str(path))

            if deleted_data_modules or deleted_policy_modules:
                deleted_policies = self._sort_manifest(deleted_policy_modules, explicit_manifest)
                # when removed, dependent policies should be removed first
                deleted_policies.reverse()

                deleted_files = DeletedFiles(
                    data_modules=deleted_data_modules,
                    policy_modules=deleted_policies,
                )
            else:
                deleted_files = None

            return PolicyBundle(
                manifest=self._sort_manifest(manifest, explicit_manifest),
                hash=new_commit.hexsha,
                old_hash=old_commit.hexsha,
                data_modules=data_modules,
                policy_modules=policy_modules,
                deleted_files=deleted_files,
            )
