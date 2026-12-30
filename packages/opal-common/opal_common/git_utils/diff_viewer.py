from collections.abc import Callable, Generator, Iterable
from pathlib import Path
from types import TracebackType  # noqa: TC003  # inspect.signature evaluates annotations
from typing import Self, cast

from git.diff import Diff, DiffIndex, Lit_change_type
from git.objects import (  # noqa: TC002  # inspect.signature evaluates annotations
    Blob,
    IndexObject,
)
from git.objects.commit import Commit  # noqa: TC002  # inspect.signature evaluates annotations
from opal_common.git_utils.commit_viewer import VersionedFile
from opal_common.paths import PathUtils

DiffFilter = Callable[[Diff], bool]
PathFilter = Callable[[Path], bool]


def _blob_of(side: IndexObject | None) -> Blob:
    """The blob of one side of a diff, which the diffs read here all have.

    GitPython gives a side as a Blob, and None only for the side a file is
    missing from: the old side of an added file, the new side of a deleted
    one.
    """
    return cast("Blob", side)


def _changes_between(old: Commit, new: Commit) -> DiffIndex[Diff]:
    """The changes between two commits, renames found, as ``old.diff(new)`` gives them.

    GitPython decodes git's whole output as UTF-8, on a thread whose error nobody sees, and
    splits it at newlines: one file name that is not UTF-8 leaves that diff empty, and a name
    with a newline is cut. Here the names stay bytes, each up to the NUL that git ends it with.
    """
    output = cast(
        "bytes",
        old.repo.git.diff_tree(
            "-r", "-M", "--raw", "-z", "--no-abbrev", old.hexsha, new.hexsha, stdout_as_string=False
        ),
    )
    changes: DiffIndex[Diff] = DiffIndex()
    fields = iter(output.split(b"\0"))
    # The output ends with a NUL, so the last field is empty.
    while header := next(fields):
        old_mode, new_mode, old_blob, new_blob, change = header.decode().removeprefix(":").split()
        kind, score = change[0], change[1:]
        old_path = next(fields)
        added, deleted, renamed = kind == "A", kind == "D", kind == "R"
        new_path = next(fields) if renamed else old_path
        changes.append(
            Diff(
                repo=old.repo,
                a_rawpath=old_path,
                b_rawpath=new_path,
                a_blob_id=None if added else old_blob,
                b_blob_id=None if deleted else new_blob,
                a_mode=old_mode,
                b_mode=new_mode,
                new_file=added,
                deleted_file=deleted,
                copied_file=False,
                raw_rename_from=old_path if renamed else None,
                raw_rename_to=new_path if renamed else None,
                diff="",
                change_type=cast("Lit_change_type", kind),
                score=int(score) if score else None,
            )
        )
    return changes


def apply_filter(
    generator: Iterable[Diff],
    filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
) -> Generator[Diff]:
    """Applies an optional filter on top of a Diff generator.

    returns only the diffs yielded by the source generator that pass the
    filter. if no filter is provided, returns the same results as the
    source generator.
    """
    if filter is None:
        yield from generator
    else:
        for diff in generator:
            if filter(diff):
                yield diff


def diffed_file_has_extension(diff: Diff, extensions: list[str] | None = None) -> bool:
    """Filter on git diffs, filters only diffs on files that has a certain extension/type.

    if the file is renamed/added/removed, its enough that only one of
    its versions has the required extension.
    """
    if extensions is None:
        return True  # no filter

    for path in [diff.a_path, diff.b_path]:
        if path is not None and Path(path).suffix in extensions:
            return True
    return False


def diffed_file_is_under_directories(diff: Diff, directories: set[Path]) -> bool:
    """Filter on git diffs, filters only diffs on files that are located in certain directories.

    if a file is renamed/added/removed, its enough that only one of its
    versions was located in one of the required directories.
    """
    for path in [diff.a_path, diff.b_path]:
        if path is not None and PathUtils.is_child_of_directories(Path(path), directories):
            return True
    return False


class DiffViewer:
    """This class allows us to view the changes made between two commits.

    these two commits are not necessarily consecutive.
    """

    def __init__(self, old: Commit, new: Commit) -> None:
        """[summary].

        Args:
            old (Commit): the older/earlier commit that defines the diff
            new (Commit): the newer/later commit that defines the diff
        """
        if old.repo != new.repo:
            msg = "you can only diff two commits from the same repo!"
            raise ValueError(msg)
        self._old = old
        self._new = new
        self._diffs: DiffIndex[Diff] = _changes_between(old, new)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        pass

    def changes(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[Diff]:
        """A generator yielding all the diffs between the old commit and the new commit.

        Those after applying the filter.

        Each diff (instance of `Diff`) is a change in one file, i.e: if the
        diff between the commits returned by git diff is as following:

        Changes to be committed:
        (use "git restore --staged <file>..." to unstage)
            modified:   server/main.py
            deleted:    server/policy/publisher.py
            new file:   server/publisher.py

        then 3 Diffs will be returned (one modified, one deleted, one added).

        Args:
            filter (Optional[DiffFilter]): an optional predicate to filter only specific diffs.

        Yields:
            the next diff found (only for diffs passing the filter).
        """
        for diff in self._diffs:
            if filter is None or filter(diff):
                yield diff

    def added(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[Diff]:
        """A generator yielding all the diffs between the old commit and the new commit, added.

        Those that are of type "new file" (i.e: added), after applying the filter.

        @see `changes()`
        """
        diff_generator = self._diffs.iter_change_type("A")
        yield from apply_filter(diff_generator, filter)

    def deleted(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[Diff]:
        """A generator yielding all the diffs between the old commit and the new commit, of a type.

        Those that are of type "deleted", after applying the filter.

        @see `changes()`
        """
        diff_generator = self._diffs.iter_change_type("D")
        yield from apply_filter(diff_generator, filter)

    def renamed(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[Diff]:
        """A generator yielding all the diffs between the old commit and the new commit, of a type.

        Those that are of type "renamed", after applying the filter.

        @see `changes()`
        """
        diff_generator = self._diffs.iter_change_type("R")
        yield from apply_filter(diff_generator, filter)

    def modified(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[Diff]:
        """A generator yielding all the diffs between the old commit and the new commit, of a type.

        Those that are of type "modified", after applying the filter.

        @see `changes()`
        """
        diff_generator = self._diffs.iter_change_type("M")
        yield from apply_filter(diff_generator, filter)

    def added_files(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[VersionedFile]:
        """A generator yielding the new version (blob) of files that were added.

        Or renamed, meaning a new file was added under the new name, in the
        diff, between the old and new commits.

        In both cases, a new file that has not existed before was added
        to the repo.
        """
        for diff in self.added(filter):
            yield VersionedFile(_blob_of(diff.b_blob), self._new)

        for diff in self.renamed(filter):
            yield VersionedFile(_blob_of(diff.b_blob), self._new)

    def deleted_files(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[VersionedFile]:
        """A generator yielding the old version (blob) of the files that were removed.

        Or renamed, meaning the file under the old name was removed, in the
        diff between the old and new commits.

        In both cases, a file is removed from the repo.
        """
        for diff in self.deleted(filter):
            yield VersionedFile(_blob_of(diff.a_blob), self._old)

        for diff in self.renamed(filter):
            yield VersionedFile(_blob_of(diff.a_blob), self._old)

    def modified_files(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[VersionedFile]:
        """A generator yielding the new version (blob) of files that were changed (modified).

        Those in the diff between the old and new commit.
        """
        for diff in self.modified(filter):
            yield VersionedFile(_blob_of(diff.b_blob), self._new)

    def added_or_modified_files(
        self,
        filter: DiffFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> Generator[VersionedFile]:
        """A generator yielding both `added_files()` and `modified_files()`, each file once.

        A file that was renamed and changed is in both.
        """
        yield from self.added_files(filter)
        for diff in self.modified(filter):
            if not diff.renamed_file:
                yield VersionedFile(_blob_of(diff.b_blob), self._new)

    def affected_paths(
        self,
        filter: PathFilter | None = None,  # noqa: A002  # a public parameter name
    ) -> set[Path]:
        """Returns the set of paths of all files that were affected in the diff.

        That is the diff between the old and new commits.

        only file paths are returned (and not directories).
        """
        paths = set()
        for diff in self._diffs:
            diff: Diff
            for str_path in [diff.a_path, diff.b_path]:
                if str_path is not None:
                    path = Path(str_path)
                    if filter is None or filter(path):
                        paths.add(path)
        return paths
