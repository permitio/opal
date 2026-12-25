from collections.abc import Callable, Generator, Iterator
from itertools import islice
from pathlib import Path
from types import TracebackType  # noqa: TC003  # inspect.signature evaluates annotations
from typing import TYPE_CHECKING, Self, cast

from git.objects import (  # noqa: TC002  # inspect.signature evaluates annotations
    Blob,
    Commit,
    IndexObject,
    Tree,
)
from opal_common.paths import PathUtils

if TYPE_CHECKING:
    from git import Repo
    from gitdb.base import OStream


class VersionedNode:
    """A *versioned* file or a directory in a git repo.

    VersionedNode is a base class for `VersionedFile` and
    `VersionedDirectory`.
    """

    def __init__(self, node: IndexObject, commit: Commit) -> None:
        self._node = node
        self._commit = commit
        self._repo: Repo = commit.repo

    @property
    def repo(self) -> Repo:
        """The repo containing the versioned node."""
        return self._repo

    @property
    def commit(self) -> Commit:
        """The commit in which the node (blob, tree) is located."""
        return self._commit

    @property
    def version(self) -> str:
        """The hash (hex sha) of the node's parent commit."""
        return self._commit.hexsha

    @property
    def path(self) -> Path:
        """The relative path to the node (either file path or directory path).

        It is relative to the repo root.
        """
        return Path(self._node.path)


class VersionedFile(VersionedNode):
    """Each instance of this class represents *one version* of a file (blob) in a git repo.

    That is the version of the file for a specific git commit.
    """

    def __init__(self, blob: Blob, commit: Commit) -> None:
        super().__init__(blob, commit)
        self._blob: Blob = blob

    @property
    def blob(self) -> Blob:
        """The blob containing metadata for the file version."""
        return self._blob

    @property
    def stream(self) -> OStream:
        """An io stream to the version of the file represented by that instance.

        reading that stream will return the contents of the file for
        that specific version (commit).
        """
        return self.blob.data_stream

    def read_bytes(self) -> bytes:
        """Returns the contents of the file as a byte array (without encoding)."""
        # gitdb's OStream reads bytes; its read is untyped.
        return cast("bytes", self.stream.read())

    def read(self, encoding: str = "utf-8") -> str:
        """Returns the contents of the file as a string, decoded according to the input `encoding`.

        (by default, git usually encodes source files as utf-8).
        """
        return self.read_bytes().decode(encoding=encoding)


class VersionedDirectory(VersionedNode):
    """Each instance of this class represents *one version* of a directory (git tree) in a git repo.

    That is the version of the directory for a specific git commit.
    """

    def __init__(self, directory: Tree, commit: Commit) -> None:
        super().__init__(directory, commit)
        self._dir: Tree = directory

    @property
    def dir(self) -> Tree:
        """The git tree representing the metadata for that version of the directory.

        i.e: one can get child directories (trees) and files (blobs) for
        the instance's version.
        """
        return self._dir


NodeFilter = Callable[[VersionedNode], bool]
FileFilter = Callable[[VersionedFile], bool]
DirectoryFilter = Callable[[VersionedDirectory], bool]


def has_extension(f: VersionedFile, extensions: list[str] | None = None) -> bool:
    """A filter on versioned files, filters only files with specific types (file extensions)."""
    if extensions is None:
        return True  # no filter
    return f.path.suffix in extensions


def find_ignore_match(maybe_path: Path, bundle_ignore: list[str] | None) -> str | None:
    """Determines the ignored glob path, if any, which matches the given file's path.

    Returns the matched glob path rather than a binary decision of
    whether there is a match to enable better logging in the case of
    matched paths in manifests.
    """
    if bundle_ignore is not None:
        return PathUtils.glob_style_match_path_to_list(Path(maybe_path).as_posix(), bundle_ignore)
    return None


def is_under_directories(f: VersionedFile, directories: set[Path]) -> bool:
    """A filter on versioned files, filters only files under certain directories in the repo."""
    return PathUtils.is_child_of_directories(f.path, directories)


class CommitViewer:
    """This class allows us to view the repository files and directories at a commit.

    That is from the perspective of a specific git commit (i.e: version).

    i.e: if in the latest commit we removed a file called `a.txt`, we
    will see it while initializing CommitViewer with commit=HEAD~1, but
    we will not see `a.txt` if we initialize the CommitViewer with
    commit=HEAD.

    The viewer also allows us to filter out certain paths of the commit
    tree.

    A commit never changes, so the viewer walks its tree at most once: it
    keeps each node it walks, in walk order and by path, and answers every
    listing and lookup from them, walking further only as far as one needs.
    A viewer is for one thread at a time.
    """

    def __init__(self, commit: Commit) -> None:
        """[summary].

        Args:
            commit (Commit): the commit that defines the perspective (or lens)
                through which we look at the repo filesystem. i.e: the commit
                that defines the "checkout".
        """
        self._repo: Repo = commit.repo
        self._commit = commit
        self._root = commit.tree
        self._walk: Iterator[VersionedNode] = self._nodes_in_tree(self._root)
        self._walked: list[VersionedNode] = []
        # The first node of each kind a walk meets at a path, as a lookup that
        # walked the tree from its root returned.
        self._node_at: dict[Path, VersionedNode] = {}
        self._file_at: dict[Path, VersionedFile] = {}
        self._directory_at: dict[Path, VersionedDirectory] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        pass

    def nodes(self, predicate: NodeFilter | None = None) -> Generator[VersionedNode]:
        """A generator yielding all the nodes (files and directories) found in the repository.

        Those for the current commit, after applying the filter.

        Args:
            predicate (Optional[NodeFilter]): an optional predicate to filter only specific nodes.

        Yields:
            the next node found (only for nodes passing the filter).
        """
        nodes_generator = self._walked_nodes()
        if predicate is None:
            return nodes_generator
        return (node for node in nodes_generator if predicate(node))

    def files(self, predicate: FileFilter | None = None) -> Generator[VersionedFile]:
        """A generator yielding all the files found in the repository.

        Those for the current commit, after applying the filter.

        Args:
            predicate (Optional[FileFilter]): an optional predicate to filter only specific files.

        Yields:
            the next file found (only for files passing the filter).
        """
        return (
            node
            for node in self.nodes()
            if isinstance(node, VersionedFile) and (predicate is None or predicate(node))
        )

    def directories(
        self, predicate: DirectoryFilter | None = None
    ) -> Generator[VersionedDirectory]:
        """A generator yielding all the directories found in the repository.

        Those for the current commit, after applying the filter.

        Args:
            predicate (Optional[DirectoryFilter]): an optional predicate to filter only
                specific directories.

        Yields:
            the next directory found (only for directories passing the filter).
        """
        return (
            node
            for node in self.nodes()
            if isinstance(node, VersionedDirectory) and (predicate is None or predicate(node))
        )

    def get_node(self, path: Path) -> VersionedNode | None:
        """Returns the node in the given path, None if it doesn't exist."""
        return self._first_at(self._node_at, path)

    def get_directory(self, path: Path) -> VersionedDirectory | None:
        """Returns the directory in the given path, None if it doesn't exist."""
        return self._first_at(self._directory_at, path)

    def get_file(self, path: Path) -> VersionedFile | None:
        """Returns the file in the given path, None if it doesn't exist."""
        return self._first_at(self._file_at, path)

    @property
    def paths(self) -> list[Path]:
        """Returns all the paths in the repo for the current commit (both files and directories)."""
        return [node.path for node in self.nodes()]

    def exists(self, path: Path) -> bool:
        """Checks if a certain path exists in the repo in the current commit."""
        return self.get_node(path) is not None

    def _first_at[N: VersionedNode](self, found: dict[Path, N], path: Path) -> N | None:
        """The node ``found`` holds for ``path``, walking the tree only as far as it takes."""
        while path not in found and self._walk_further():
            pass
        return found.get(path)

    def _walked_nodes(self) -> Generator[VersionedNode]:
        """Every node of the tree in walk order: those walked already, then the walk's next."""
        index = 0
        while index < len(self._walked) or self._walk_further():
            yield self._walked[index]
            index += 1

    def _walk_further(self) -> bool:
        """Walks to the tree's next node and keeps it.

        Returns:
            False once the whole tree was walked.

        Raises:
            Exception: what the walk raised, such as for a tree the repository
                cannot read. The next call walks from the root again, past the
                nodes kept, to the same place, as each lookup used to.
        """
        try:
            node = next(self._walk, None)
        except BaseException:
            self._walk = islice(self._nodes_in_tree(self._root), len(self._walked), None)
            raise
        if node is None:
            return False
        self._walked.append(node)
        self._node_at.setdefault(node.path, node)
        if isinstance(node, VersionedFile):
            self._file_at.setdefault(node.path, node)
        elif isinstance(node, VersionedDirectory):
            self._directory_at.setdefault(node.path, node)
        return True

    def _nodes_in_tree(self, root: Tree) -> Generator[VersionedNode]:
        """A generator returning all the nodes (files and directories) under a certain git Tree.

        That is a versioned directory.
        """
        # yield current directory
        yield VersionedDirectory(root, self._commit)
        # yield files under current directory
        for blob in root.blobs:
            yield VersionedFile(blob, self._commit)
        # yield subdirectories (and their children etc) under current directory
        for tree in root.trees:
            yield from self._nodes_in_tree(tree)
