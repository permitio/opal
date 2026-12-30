import os
from pathlib import Path

import pytest
from git import Actor, Diff, Repo
from git.objects import Commit
from opal_common.git_utils.commit_viewer import VersionedFile
from opal_common.git_utils.diff_viewer import DiffViewer


def diff_paths(diffs: list[Diff]) -> list[Path]:
    paths = set()
    for diff in diffs:
        for path in [diff.a_path, diff.b_path]:
            if path is not None:
                paths.add(Path(path))
    return list(paths)


def _is_under_other(diff: Diff) -> bool:
    return any(
        path is not None and path.startswith("other/") for path in (diff.a_path, diff.b_path)
    )


def file_paths(files: list[VersionedFile]) -> list[Path]:
    return [file.path for file in files]


def test_diff_viewer_filter_changes(repo_with_diffs: tuple[Repo, Commit, Commit]) -> None:
    """Test returning changes() only in a certain directory."""
    _repo, previous_head, new_head = repo_with_diffs

    # now we can test what changes are returned
    with DiffViewer(previous_head, new_head) as viewer:
        diffs = list(viewer.changes())
        assert len(diffs) == 4  # we touched (made any type of change) to 4 files

        paths = diff_paths(diffs)
        assert Path("other/gbac.rego") in paths
        assert Path("mylist.txt") in paths
        assert Path("other/data.json") in paths
        # renamed file diffs have 2 paths (old and new)
        assert Path("ignored.json") in paths
        assert Path("ignored2.json") in paths

        # now lets apply a filter
        diffs = list(viewer.changes(_is_under_other))
        # only diffs under 'other' directory is returned
        # matching diffs:
        # (A) other/gbac.rego
        # (D) other/data.json
        assert len(diffs) == 2

        paths = diff_paths(diffs)
        assert Path("other/gbac.rego") in paths
        assert Path("other/data.json") in paths
        assert Path("mylist.txt") not in paths
        assert Path("ignored2.json") not in paths


def test_diff_viewer_filter_by_change_type(
    repo_with_diffs: tuple[Repo, Commit, Commit],
) -> None:
    """Test added(), deleted(), renamed(), modified() return only appropriate diffs."""
    _repo, previous_head, new_head = repo_with_diffs
    with DiffViewer(previous_head, new_head) as viewer:
        # we added 1 file, we expect the added() generator to return only 1 diff
        diffs = list(viewer.added())
        assert len(diffs) == 1
        paths = diff_paths(diffs)
        assert Path("other/gbac.rego") in paths

        # we modified 1 file, we expect the modified() generator to return only 1 diff
        diffs = list(viewer.modified())
        assert len(diffs) == 1
        paths = diff_paths(diffs)
        assert Path("mylist.txt") in paths

        # we deleted 1 file, we expect the deleted() generator to return only 1 diff
        diffs = list(viewer.deleted())
        assert len(diffs) == 1
        paths = diff_paths(diffs)
        assert Path("other/data.json") in paths

        # we renamed 1 file, we expect the renamed() generator to return only 1 diff
        diffs = list(viewer.renamed())
        assert len(diffs) == 1
        paths = diff_paths(diffs)
        assert len(paths) == 2  # both old and new file name
        assert Path("ignored.json") in paths
        assert Path("ignored2.json") in paths


def test_diff_viewer_affected_paths(repo_with_diffs: tuple[Repo, Commit, Commit]) -> None:
    """Test affected_path() returns only file paths of changed files."""
    _repo, previous_head, new_head = repo_with_diffs
    with DiffViewer(previous_head, new_head) as viewer:
        paths = viewer.affected_paths()
        # we touched 4 files, 1 is a rename so it has two paths (old and new)
        assert len(paths) == 5
        assert Path("other/gbac.rego") in paths
        assert Path("mylist.txt") in paths
        assert Path("other/data.json") in paths
        assert Path("ignored.json") in paths
        assert Path("ignored2.json") in paths


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        # a rename is a deleted file and an added one with the same contents
        ("added_files", ["ignored2.json", "other/gbac.rego"]),
        ("modified_files", ["mylist.txt"]),
        ("deleted_files", ["ignored.json", "other/data.json"]),
    ],
)
def test_diff_viewer_returns_the_files_of_each_change_type(
    repo_with_diffs: tuple[Repo, Commit, Commit], method: str, expected: list[str]
) -> None:
    """added_files() and modified_files() return the new version of the files.

    deleted_files() the old one; a renamed file is in both the added and the
    deleted ones.
    """
    _repo, previous_head, new_head = repo_with_diffs
    with DiffViewer(previous_head, new_head) as viewer:
        files: list[VersionedFile] = list(getattr(viewer, method)())

    assert sorted(file_paths(files)) == [Path(path) for path in expected]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        pytest.param(b"notes-\xe9.txt", "notes-\ufffd.txt", id="not UTF-8"),
        pytest.param(b"two\nlines.txt", "two\nlines.txt", id="newline"),
        pytest.param("café.txt".encode(), "café.txt", id="UTF-8"),
    ],
)
def test_diff_viewer_reads_every_change_whatever_the_file_names(
    local_repo: Repo, name: bytes, shown: str
) -> None:
    """A name takes neither its own change nor the others' out of the diff."""
    old = local_repo.head.commit
    author = Actor("John doe", "john@doe.com")
    # Through the index: not every file system can hold such a name.
    blob = old.tree["other/data.json"].hexsha
    local_repo.git.update_index("--add", "--cacheinfo", f"100644,{blob},{os.fsdecode(name)}")
    local_repo.git.update_index("--force-remove", "mylist.txt")
    local_repo.git.update_index("--add", "--cacheinfo", f"100644,{blob},rbac.rego")
    new = Commit.create_from_tree(
        local_repo, local_repo.git.write_tree(), "change", [old], author=author, committer=author
    )

    with DiffViewer(old, new) as viewer:
        assert file_paths(list(viewer.added_files())) == [Path(shown)]
        assert file_paths(list(viewer.modified_files())) == [Path("rbac.rego")]
        assert file_paths(list(viewer.deleted_files())) == [Path("mylist.txt")]
        assert viewer.affected_paths() == {Path(shown), Path("rbac.rego"), Path("mylist.txt")}
