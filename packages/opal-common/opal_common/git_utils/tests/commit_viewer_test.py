from collections.abc import Generator, Iterable
from pathlib import Path
from typing import cast

import pytest
from git import Repo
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


class UnreadableTreeError(Exception):
    pass


def test_a_viewer_walks_the_tree_once_for_every_listing_and_lookup(
    local_repo: Repo, root_walks: list[str]
) -> None:
    with CommitViewer(local_repo.head.commit) as viewer:
        assert root_walks == [], "a viewer reads no tree before it is asked"

        assert viewer.get_file(Path("rbac.rego")) is not None
        assert viewer.get_file(Path("other")) is None
        assert viewer.get_directory(Path("other")) is not None
        assert viewer.get_directory(Path("rbac.rego")) is None
        assert viewer.get_node(Path()) is not None
        assert viewer.exists(Path("some/dir/to/file.rego"))
        assert not viewer.exists(Path("missing.rego"))
        assert not viewer.exists(Path("missing.rego"))
        # 5 directories (the root among them) and 7 files
        assert len(viewer.paths) == 12
        assert len(list(viewer.files())) == 7
        assert len(list(viewer.directories())) == 5

    assert root_walks == [local_repo.head.commit.hexsha]


def test_a_viewer_answers_as_a_walk_per_lookup_did(local_repo: Repo) -> None:
    commit = local_repo.head.commit
    kept = CommitViewer(commit)
    walked = WalkPerLookupViewer(commit)
    asked = [
        *walked.paths,
        Path("missing.rego"),
        Path("other/missing"),
        Path("other/../rbac.rego"),
        Path("./other/"),
        Path("/rbac.rego"),
        Path("RBAC.rego"),
    ]

    for path in asked:
        assert described(kept.get_node(path)) == described(walked.get_node(path)), path
        assert described(kept.get_file(path)) == described(walked.get_file(path)), path
        assert described(kept.get_directory(path)) == described(walked.get_directory(path)), path
        assert kept.exists(path) == walked.exists(path), path


def test_a_listing_keeps_its_order_while_lookups_walk_ahead(local_repo: Repo) -> None:
    commit = local_repo.head.commit
    expected = [described(node) for node in WalkPerLookupViewer(commit).nodes()]
    viewer = CommitViewer(commit)

    listing = viewer.nodes()
    started = [described(next(listing)) for _ in range(3)]
    assert not viewer.exists(Path("missing.rego"))  # walks the whole tree
    second = viewer.nodes()
    assert [*started, *(described(node) for node in listing)] == expected
    assert [described(node) for node in second] == expected


@pytest.mark.parametrize("viewer_class", [CommitViewer, WalkPerLookupViewer])
def test_a_tree_that_cannot_be_read_fails_every_lookup_that_reaches_it(
    local_repo: Repo, monkeypatch: pytest.MonkeyPatch, viewer_class: type[CommitViewer]
) -> None:
    """A failed walk is not taken for the end of the tree: the next lookup fails again."""
    walk = CommitViewer._nodes_in_tree

    def _walk(viewer: CommitViewer, root: Tree) -> Generator[VersionedNode]:
        if root.path == "some/dir":
            raise UnreadableTreeError(root.path)
        yield from walk(viewer, root)

    monkeypatch.setattr(CommitViewer, "_nodes_in_tree", _walk)
    viewer = viewer_class(local_repo.head.commit)

    # in walk order, the root's files and "other" come before "some/dir"
    assert viewer.get_file(Path("rbac.rego")) is not None
    for _ in range(2):
        with pytest.raises(UnreadableTreeError):
            viewer.exists(Path("missing.rego"))
    assert viewer.get_directory(Path("other")) is not None
    assert viewer.get_file(Path("other/abac.rego")) is not None
    with pytest.raises(UnreadableTreeError):
        viewer.get_file(Path("some/dir/to/file.rego"))
    with pytest.raises(UnreadableTreeError):
        list(viewer.files())
    with pytest.raises(UnreadableTreeError):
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
