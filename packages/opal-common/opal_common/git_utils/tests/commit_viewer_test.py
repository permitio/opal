import gc
import weakref
from collections.abc import Iterable
from pathlib import Path
from typing import cast

import pytest
from git import Actor, Repo
from git.index.typ import BaseIndexEntry
from git.objects import Commit, Tree
from opal_common.git_utils.commit_viewer import CommitViewer, VersionedNode
from opal_common.git_utils.tests.conftest import Helpers, WalkPerLookupViewer


def node_paths(nodes: Iterable[VersionedNode]) -> list[Path]:
    return [node.path for node in nodes]


def described(node: VersionedNode | None) -> tuple[str, Path, bytes] | None:
    """What tells two nodes apart: their kind, path and git object."""
    if node is None:
        return None
    return (type(node).__name__, node.path, node._node.binsha)


@pytest.fixture
def tree_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The path of each tree read from the repository while the test runs, in read order."""
    read = Tree._set_cache_
    reads: list[str] = []

    def _read(tree: Tree, attr: str) -> None:
        if attr == "_cache":  # a tree's entries
            reads.append(str(tree.path))
        read(tree, attr)

    monkeypatch.setattr(Tree, "_set_cache_", _read)
    return reads


def test_a_lookup_reads_only_the_trees_on_its_way_each_once(
    local_repo: Repo, tree_reads: list[str], root_walks: list[str]
) -> None:
    viewer = CommitViewer(local_repo.head.commit)
    assert tree_reads == [], "a viewer reads no tree before it is asked"

    assert not viewer.exists(Path("missing.rego"))
    assert viewer.get_file(Path("rbac.rego")) is not None
    assert viewer.get_directory(Path("other")) is not None
    assert tree_reads == [""]

    assert viewer.get_file(Path("some/dir/to/file.rego")) is not None
    assert viewer.get_directory(Path("some/dir/to")) is not None
    assert not viewer.exists(Path("some/dir/missing.rego"))
    assert not viewer.exists(Path("some/missing/file.rego"))
    assert tree_reads == ["", "some", "some/dir", "some/dir/to"]
    assert root_walks == [], "no lookup walks the tree"


def test_a_listing_walks_the_tree_and_keeps_no_node(
    local_repo: Repo, root_walks: list[str]
) -> None:
    commit = local_repo.head.commit
    viewer = CommitViewer(commit)

    listed = list(viewer.nodes())
    # 5 directories (the root among them) and 7 files
    assert len(listed) == 12
    left = [weakref.ref(node) for node in listed]
    del listed
    gc.collect()

    assert [node() for node in left] == [None] * 12, "the viewer keeps no node it listed"
    assert len(viewer.paths) == 12
    assert root_walks == [commit.hexsha] * 2, "one walk for each listing"


def test_a_viewer_answers_as_a_walk_per_lookup_did(local_repo: Repo) -> None:
    head = local_repo.head.commit
    # A submodule: the walk meets no node at its path, nor under it.
    local_repo.index.add([BaseIndexEntry((0o160000, head.binsha, 0, "vendored"))])
    commit = local_repo.index.commit("add a submodule", author=Actor("John doe", "john@doe.com"))
    kept = CommitViewer(commit)
    walked = WalkPerLookupViewer(commit)
    asked = [
        *walked.paths,
        Path(),
        Path("/"),
        Path("missing.rego"),
        Path("other/missing"),
        Path("other/../rbac.rego"),
        Path("./other/"),
        Path("other/./abac.rego"),
        Path("/rbac.rego"),
        Path("RBAC.rego"),
        Path("rbac.rego/inside"),
        Path("vendored"),
        Path("vendored/rbac.rego"),
    ]

    for path in asked:
        assert described(kept.get_node(path)) == described(walked.get_node(path)), path
        assert described(kept.get_file(path)) == described(walked.get_file(path)), path
        assert described(kept.get_directory(path)) == described(walked.get_directory(path)), path
        assert kept.exists(path) == walked.exists(path), path


def test_a_tree_that_cannot_be_read_fails_every_lookup_that_goes_through_it(
    local_repo: Repo,
) -> None:
    """A failed read is not taken for a missing path: the next lookup fails again."""
    unreadable = local_repo.git.rev_parse("HEAD:some/dir")
    (Path(local_repo.git_dir) / "objects" / unreadable[:2] / unreadable[2:]).unlink()
    viewer = CommitViewer(local_repo.head.commit)

    assert viewer.get_file(Path("rbac.rego")) is not None
    assert viewer.get_file(Path("other/abac.rego")) is not None
    assert not viewer.exists(Path("missing.rego"))
    assert viewer.get_directory(Path("some/dir")) is not None
    for _ in range(2):
        with pytest.raises(ValueError, match=unreadable):
            viewer.get_file(Path("some/dir/to/file.rego"))
        with pytest.raises(ValueError, match=unreadable):
            viewer.exists(Path("some/dir/missing.rego"))
    with pytest.raises(ValueError, match=unreadable):
        list(viewer.files())
    with pytest.raises(ValueError, match=unreadable):
        _ = viewer.paths


def test_commit_viewer_node_filters(local_repo: Repo) -> None:
    """Test nodes() generator with and without filters."""
    repo: Repo = local_repo

    with CommitViewer(repo.head.commit) as viewer:
        num_nodes = len(list(viewer.nodes()))

        # assert top-level and in-directory paths are found
        assert Path("rbac.rego") in viewer.paths
        assert Path("some/dir/to/file.rego") in viewer.paths

        # test path filter
        nodes = list(viewer.nodes(lambda node: str(node.path).startswith("some")))
        # assert filtered list is smaller
        assert len(nodes) < num_nodes
        # filter matches only some/dir/to/file.rego
        # assert each level in the hierarchy (which is a separate node) is in the list
        assert len(nodes) == 4
        paths = node_paths(nodes)
        assert Path("some") in paths
        assert Path("some/dir") in paths
        assert Path("some/dir/to") in paths
        assert Path("some/dir/to/file.rego") in paths

        # test extension filter
        nodes = list(viewer.nodes(lambda node: node.path.suffix == ".rego"))
        # this time, the filter only matches file nodes (we have 3 rego files in the dummy repo)
        assert len(nodes) == 3
        paths = node_paths(nodes)
        assert Path("rbac.rego") in paths
        assert Path("other/abac.rego") in paths
        assert Path("some/dir/to/file.rego") in paths


def test_commit_viewer_file_filters(local_repo: Repo) -> None:
    """Check files() returns only the file paths we expect (and no directory paths)."""
    repo: Repo = local_repo

    with CommitViewer(repo.head.commit) as viewer:
        # assert only files are returned by files()
        # (3 .rego and 3 .json and 1 .txt in dummy repo)
        all_files = list(viewer.files())
        assert len(all_files) == 7

        # assert directories are not in files() results
        paths = node_paths(all_files)
        assert Path("other") not in paths
        assert Path("some") not in paths

        # assert that same filter as before returns 1 entry (because only files are filtered)
        # therefore intermediate directories are not returned
        nodes = list(viewer.files(lambda node: str(node.path).startswith("some")))
        assert len(nodes) == 1

        # slightly different filter does not return the "some" directory, but returns
        # some.json and some/dir/to/file.rego, both are files with "some" in their path
        nodes = list(viewer.files(lambda node: str(node.path).find("some") > -1))
        assert len(nodes) == 2
        paths = node_paths(nodes)
        assert Path("other/some.json") in paths
        assert Path("some/dir/to/file.rego") in paths

        # test extension filter
        nodes = list(viewer.files(lambda node: node.path.suffix == ".rego"))
        assert len(nodes) == 3
        paths = node_paths(nodes)
        assert Path("rbac.rego") in paths
        assert Path("other/abac.rego") in paths
        assert Path("some/dir/to/file.rego") in paths

        # test file name filter
        nodes = list(viewer.files(lambda node: node.path.name == "data.json"))
        assert len(nodes) == 1
        paths = node_paths(nodes)
        assert Path("other/data.json") in paths


def test_commit_viewer_directory_filters(local_repo: Repo) -> None:
    """Check directories() returns only the directory paths we expect (and no file paths)."""
    repo: Repo = local_repo

    with CommitViewer(repo.head.commit) as viewer:
        # assert only directories are returned
        # ".", "other", "some", "some/dir", "some/dir/to"
        all_directories = list(viewer.directories())
        assert len(all_directories) == 5

        # assert files are not in directories results
        paths = node_paths(all_directories)
        for path in paths:
            assert path.suffix == ""

        # assert that same filter as before returns 3 entries
        # (filter matches only some/dir/to/file.rego) intermediate directories
        nodes = list(viewer.directories(lambda node: str(node.path).startswith("some")))
        assert len(nodes) == 3
        paths = node_paths(nodes)
        assert Path("some/dir/to") in paths
        assert Path("some/dir/to/file.rego") not in paths

        # filter matches some.json and some dir, only some dir is returned
        nodes = list(viewer.directories(lambda node: node.path.name.find("some") > -1))
        assert len(nodes) == 1
        paths = node_paths(nodes)
        assert Path("some") in paths


def test_file_removed_file_does_not_exist(local_repo: Repo, helpers: Helpers) -> None:
    """Check that viewing the repository from two different commits yields different results.

    More specifically, if in the 2nd commit we removed a file from the
    repo, we will see the file when viewing from the 1st commit
    perspective, and won't see the file from the 2nd commit perspective.
    """
    repo: Repo = local_repo
    previous_head = cast(Commit, repo.head.commit)

    with CommitViewer(previous_head) as viewer:
        paths = node_paths(list(viewer.files(lambda node: str(node.path).startswith("some"))))
        assert len(paths) == 1
        assert Path("some/dir/to/file.rego") in paths

    helpers.create_delete_file_commit(
        local_repo, Path(local_repo.working_dir) / "some/dir/to/file.rego"
    )

    new_head = cast(Commit, repo.head.commit)
    assert previous_head != new_head

    with CommitViewer(new_head) as viewer:
        paths = node_paths(list(viewer.files(lambda node: str(node.path).startswith("some"))))
        assert len(paths) == 0
        assert Path("some/dir/to/file.rego") not in paths
