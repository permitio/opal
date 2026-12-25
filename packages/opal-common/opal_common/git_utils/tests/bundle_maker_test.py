import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from git import Actor, Repo
from git.objects import Commit
from opal_common.git_utils import bundle_maker
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.git_utils.tests.conftest import Helpers, WalkPerLookupViewer
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.log_capture import capture_records

OPA_FILE_EXTENSIONS = [".rego", ".json"]


@dataclass
class ManifestCase:
    """What a commit adds to ``local_repo`` (path: contents) and removes; the maker's options."""

    files: dict[str, str]
    deleted: tuple[str, ...] = ()
    root_manifest_path: str = ".manifest"
    bundle_ignore: tuple[str, ...] | None = None
    in_directories: tuple[str, ...] = (".",)

    def maker(self, repo: Repo) -> BundleMaker:
        return BundleMaker(
            repo,
            in_directories={Path(directory) for directory in self.in_directories},
            extensions=OPA_FILE_EXTENSIONS,
            root_manifest_path=self.root_manifest_path,
            bundle_ignore=None if self.bundle_ignore is None else list(self.bundle_ignore),
        )

    def commit(self, repo: Repo) -> Commit:
        root = Path(repo.working_dir)
        for name, contents in self.files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
            repo.index.add([str(path)])
        if self.deleted:
            repo.index.remove([str(root / name) for name in self.deleted], working_tree=True)
        return repo.index.commit("manifest case", author=Actor("John doe", "john@doe.com"))


def lines(*entries: str) -> str:
    """A manifest's text: one entry per line."""
    return "\n".join(entries)


def policies_in_nested_directories(count: int) -> dict[str, str]:
    """``count`` policies under policies/, and a root .manifest listing them last to first."""
    names = [f"policies/d{i % 3}/p{i}.rego" for i in range(count)]
    files = {name: Helpers.rego_contents(f"app.p{i}") for i, name in enumerate(names)}
    files[".manifest"] = lines(*reversed(names))
    return files


MANIFEST_CASES = {
    "nested manifests": ManifestCase(
        {
            ".manifest": lines("other/data.json", "some/dir", "other", "rbac.rego", "some"),
            "other/.manifest": lines("data.json", "abac.rego"),
            "some/dir/.manifest": lines("to"),
            "some/dir/to/.manifest": lines("file.rego"),
        }
    ),
    "duplicates and missing lines": ManifestCase(
        {
            ".manifest": lines(
                "rbac.rego",
                "rbac.rego",
                "missing.rego",
                "./rbac.rego",
                "other/",
                "other/abac.rego",
                "other/../rbac.rego",
                "",
                " ",
                "RBAC.rego",
                "other/missing/",
                "some/dir/to/file.rego",
                ".manifest",
            )
        }
    ),
    "paths outside the manifest's directory": ManifestCase(
        {
            ".manifest": lines("other", "rbac.rego"),
            "other/.manifest": lines(
                "../",
                "..",
                "./",
                ".",
                "../rbac.rego",
                "../other/abac.rego",
                "/other/abac.rego",
                "/rbac.rego",
                "data.json",
                "abac.rego",
            ),
        }
    ),
    "ignored lines": ManifestCase(
        {
            ".manifest": lines(
                "other/abac.rego", "other", "mylist.txt", "some/dir/to/file.rego", "rbac.rego"
            )
        },
        bundle_ignore=("other/**", "*.txt"),
    ),
    "lines in a directory the bundle leaves out": ManifestCase(
        {".manifest": lines("some/dir/to/file.rego", "other/data.json", "other/abac.rego")},
        in_directories=("other",),
    ),
    "deleted files": ManifestCase(
        {
            ".manifest": lines(
                "other/abac.rego", "rbac.rego", "some/dir/to/file.rego", "other/data.json"
            )
        },
        deleted=("rbac.rego", "some/dir/to/file.rego"),
    ),
    "root manifest named as a file": ManifestCase(
        {
            "other/order": lines(
                "data.json", "abac.rego", "some.json", "missing.rego", "../rbac.rego"
            )
        },
        root_manifest_path="other/order",
    ),
    "root manifest named as a directory": ManifestCase(
        {"some/.manifest": lines("dir/to/file.rego", "dir", "../rbac.rego")},
        root_manifest_path="some",
    ),
    "root manifest missing": ManifestCase(
        {".manifest": lines("rbac.rego")},
        root_manifest_path="nowhere",
    ),
    "windows line ends": ManifestCase({".manifest": "rbac.rego\r\nother/abac.rego\r\n"}),
    "an OPA bundle's manifest": ManifestCase({".manifest": '{"revision": "abc", "roots": [""]}'}),
    "many lines": ManifestCase(policies_in_nested_directories(30)),
}


def bundles_and_logs(
    maker: BundleMaker, viewer: type[CommitViewer], base: Commit, head: Commit
) -> tuple[list[str] | None, PolicyBundle, PolicyBundle, list[tuple[str, str]]]:
    """The explicit manifest, the full and the diff bundle, and every line logged making them."""
    with capture_records() as records:
        explicit = maker._get_explicit_manifest(viewer(head))
        full = maker.make_bundle(head)
        diff = maker.make_diff_bundle(base, head)
    logged: list[tuple[str, str]] = [
        (record["level"].name, record["message"]) for record in records.emitted
    ]
    return explicit, full, diff, logged


@pytest.mark.parametrize("case", list(MANIFEST_CASES.values()), ids=list(MANIFEST_CASES))
def test_bundles_are_as_a_walk_per_lookup_made_them(
    local_repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    root_walks: list[str],
    case: ManifestCase,
) -> None:
    """Same bundles, same order and the same log lines, with one walk of the tree per viewer."""
    base = local_repo.head.commit
    head = case.commit(local_repo)
    maker = case.maker(local_repo)

    kept = bundles_and_logs(maker, CommitViewer, base, head)
    assert root_walks == [head.hexsha] * 3, "one viewer for each of the three"

    monkeypatch.setattr(bundle_maker, "CommitViewer", WalkPerLookupViewer)
    walked = bundles_and_logs(maker, WalkPerLookupViewer, base, head)

    assert kept == walked


@pytest.mark.parametrize("count", [1, 30])
def test_a_manifest_of_n_lines_walks_the_tree_once_per_bundle(
    local_repo: Repo, monkeypatch: pytest.MonkeyPatch, root_walks: list[str], count: int
) -> None:
    base = local_repo.head.commit
    case = ManifestCase(policies_in_nested_directories(count))
    head = case.commit(local_repo)
    maker = case.maker(local_repo)

    bundle = maker.make_bundle(head)
    assert root_walks == [head.hexsha]
    assert bundle.manifest[:count] == case.files[".manifest"].splitlines()

    root_walks.clear()
    maker.make_diff_bundle(base, head)
    assert root_walks == [head.hexsha]

    # The count is the one that changed: a walk per lookup walked twice per line.
    root_walks.clear()
    monkeypatch.setattr(bundle_maker, "CommitViewer", WalkPerLookupViewer)
    assert maker.make_bundle(head) == bundle
    assert len(root_walks) >= 2 * count


def assert_is_complete_bundle(bundle: PolicyBundle) -> None:
    assert bundle.old_hash is None
    assert bundle.deleted_files is None


def test_bundle_maker_only_includes_opa_files(local_repo: Repo, helpers: Helpers) -> None:
    """Test bundle maker on a repo with non-opa files."""
    repo: Repo = local_repo

    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    commit = cast(Commit, repo.head.commit)
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha
    # assert the manifest only includes opa files
    # the source repo contains 3 rego files and 1 data.json file
    # the bundler ignores files like "some.json" and "mylist.txt"
    assert len(bundle.manifest) == 4
    assert "other/abac.rego" in bundle.manifest
    assert "other/data.json" in bundle.manifest
    assert "rbac.rego" in bundle.manifest
    assert "some/dir/to/file.rego" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 1
    assert bundle.data_modules[0].path == "other"
    assert bundle.data_modules[0].data == helpers.json_contents()

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 3
    policy_modules = sorted(bundle.policy_modules, key=lambda el: el.path)

    assert policy_modules[0].path == "other/abac.rego"
    assert policy_modules[0].package_name == "app.abac"

    assert policy_modules[1].path == "rbac.rego"
    assert policy_modules[1].package_name == "app.rbac"

    assert policy_modules[2].path == "some/dir/to/file.rego"
    assert policy_modules[2].package_name == "envoy.http.public"

    for module in policy_modules:
        assert "Role-based Access Control (RBAC)" in module.rego


def test_bundle_maker_can_filter_on_directories(local_repo: Repo, helpers: Helpers) -> None:
    """Test bundle maker filtered on directory only returns opa files from that directory."""
    repo: Repo = local_repo
    commit = cast(Commit, repo.head.commit)

    maker = BundleMaker(
        repo,
        in_directories={Path("other")},
        extensions=OPA_FILE_EXTENSIONS,
    )
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only filter directory files are in the manifest
    assert len(bundle.manifest) == 2
    assert "other/abac.rego" in bundle.manifest
    assert "other/data.json" in bundle.manifest
    assert "some/dir/to/file.rego" not in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 1
    assert bundle.data_modules[0].path == "other"
    assert bundle.data_modules[0].data == helpers.json_contents()

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 1

    assert bundle.policy_modules[0].path == "other/abac.rego"
    assert bundle.policy_modules[0].package_name == "app.abac"

    maker = BundleMaker(repo, in_directories={Path("some")}, extensions=OPA_FILE_EXTENSIONS)
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only filter directory files are in the manifest
    assert len(bundle.manifest) == 1
    assert "some/dir/to/file.rego" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 0

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 1

    assert bundle.policy_modules[0].path == "some/dir/to/file.rego"
    assert bundle.policy_modules[0].package_name == "envoy.http.public"


def test_bundle_maker_detects_changes_in_source_files(
    repo_with_diffs: tuple[Repo, Commit, Commit],
) -> None:
    """See that making changes to the repo results in different bundles."""
    repo, previous_head, new_head = repo_with_diffs
    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    bundle: PolicyBundle = maker.make_bundle(previous_head)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == previous_head.hexsha

    # assert on manifest contents
    assert len(bundle.manifest) == 4
    assert "other/gbac.rego" not in bundle.manifest
    assert "other/data.json" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 1

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 3

    # now in the new head, other/gbac.rego was added and other/data.json was deleted
    bundle: PolicyBundle = maker.make_bundle(new_head)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == new_head.hexsha

    # assert on manifest contents
    assert len(bundle.manifest) == 4
    assert "other/gbac.rego" in bundle.manifest
    assert "other/data.json" not in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 0

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 4


def test_bundle_maker_diff_bundle(repo_with_diffs: tuple[Repo, Commit, Commit]) -> None:
    """See that only changes to the repo are returned in a diff bundle."""
    repo, previous_head, new_head = repo_with_diffs
    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    bundle: PolicyBundle = maker.make_diff_bundle(previous_head, new_head)
    # assert both hashes are included
    assert bundle.hash == new_head.hexsha
    assert bundle.old_hash == previous_head.hexsha

    # assert manifest only returns modified files that are not deleted
    assert len(bundle.manifest) == 1
    assert "other/gbac.rego" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 0
    assert len(bundle.policy_modules) == 1

    assert bundle.policy_modules[0].path == "other/gbac.rego"
    assert bundle.policy_modules[0].package_name == "app.gbac"
    assert "Role-based Access Control (RBAC)" in bundle.policy_modules[0].rego

    # assert bundle.deleted_files only includes deleted files
    assert bundle.deleted_files is not None
    assert len(bundle.deleted_files.policy_modules) == 0
    assert len(bundle.deleted_files.data_modules) == 1
    assert bundle.deleted_files.data_modules[0] == Path("other")  # other/data.json was deleted


def test_bundle_maker_sorts_according_to_explicit_manifest(
    local_repo: Repo, helpers: Helpers
) -> None:
    """Test bundle maker filtered on directory only returns opa files from that directory."""
    repo: Repo = local_repo
    root = Path(repo.working_dir)
    manifest_path = root / ".manifest"

    # create a manifest with this sorting: abac.rego comes before rbac.rego
    helpers.create_new_file_commit(
        repo,
        manifest_path,
        contents="other/abac.rego\nrbac.rego",
    )

    commit = cast(Commit, repo.head.commit)

    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only filter directory files are in the manifest
    assert len(bundle.manifest) == 4
    assert bundle.manifest[0] == "other/abac.rego"
    assert bundle.manifest[1] == "rbac.rego"
    assert "other/data.json" in bundle.manifest
    assert "some/dir/to/file.rego" in bundle.manifest

    # change the manifest, now sorting will be different
    helpers.create_delete_file_commit(repo, manifest_path)
    helpers.create_new_file_commit(
        repo,
        manifest_path,
        contents="some/dir/to/file.rego\nother/abac.rego",
    )

    commit = cast(Commit, repo.head.commit)

    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only filter directory files are in the manifest
    assert len(bundle.manifest) == 4
    assert bundle.manifest[0] == "some/dir/to/file.rego"
    assert bundle.manifest[1] == "other/abac.rego"
    assert "rbac.rego" in bundle.manifest
    assert "other/data.json" in bundle.manifest


@pytest.mark.parametrize("indent", [None, 2], ids=["one-line", "pretty"])
def test_an_opa_bundle_manifest_is_skipped_without_warnings(
    local_repo: Repo, helpers: Helpers, indent: int | None
) -> None:
    """An OPA-built bundle (an API bundle source) carries a JSON .manifest of its own.

    It orders nothing and is not read line by line as OPAL's.
    """
    repo: Repo = local_repo
    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    without_manifest = maker.make_bundle(repo.head.commit).manifest
    helpers.create_new_file_commit(
        repo,
        Path(repo.working_dir) / ".manifest",
        contents=json.dumps({"revision": "abc", "roots": [""]}, indent=indent),
    )

    with capture_records() as records:
        bundle = maker.make_bundle(repo.head.commit)

    assert bundle.manifest == without_manifest
    assert [r["message"] for r in records.emitted if r["level"].name == "WARNING"] == []


@pytest.mark.parametrize("text", ['["rbac.rego"]', "123", '"rbac.rego"'])
def test_a_manifest_of_json_that_is_not_an_object_is_read_as_paths(
    local_repo: Repo, helpers: Helpers, text: str
) -> None:
    """Only a JSON object is an OPA manifest.

    Other text is OPAL's list of paths, line by line.
    """
    repo: Repo = local_repo
    helpers.create_new_file_commit(
        repo,
        Path(repo.working_dir) / ".manifest",
        contents=f"{text}\nrbac.rego",
    )
    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)

    with capture_records() as records:
        bundle = maker.make_bundle(repo.head.commit)

    assert bundle.manifest[0] == "rbac.rego"
    warnings = [r["message"] for r in records.emitted if r["level"].name == "WARNING"]
    assert any(text in warning for warning in warnings)


def test_bundle_maker_sorts_according_to_explicit_manifest_nested(
    local_repo: Repo, helpers: Helpers
) -> None:
    """Test bundle maker filtered on directory only returns opa files from that directory."""
    repo: Repo = local_repo
    root = Path(repo.working_dir)

    # Create multiple recursive .manifest files
    helpers.create_new_file_commit(
        repo,
        root / ".manifest",
        contents="other/data.json\nsome/dir\nother\nrbac.rego\nsome",
    )
    helpers.create_new_file_commit(
        repo,
        root / "other/.manifest",
        contents="data.json\nabac.rego",
    )
    helpers.create_new_file_commit(repo, root / "some/dir/.manifest", contents="to")
    helpers.create_new_file_commit(repo, root / "some/dir/to/.manifest", contents="file.rego")

    commit = cast(Commit, repo.head.commit)

    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert manifest compiled in right order, redundant references skipped ('other/data.json'),
    # and empty directories ignored ('some')
    assert bundle.manifest == [
        "other/data.json",
        "some/dir/to/file.rego",
        "other/abac.rego",
        "rbac.rego",
    ]


def test_bundle_maker_nested_manifest_cycle(local_repo: Repo, helpers: Helpers) -> None:
    repo: Repo = local_repo
    root = Path(repo.working_dir)

    # Create recursive .manifest files with some error cases
    helpers.create_new_file_commit(
        repo,
        root / ".manifest",
        contents="other/data.json\nother\nsome",  # 'some' doesn't have a ".manifest" file
    )
    helpers.create_new_file_commit(
        repo,
        root / "other/.manifest",
        contents="\n".join(
            [
                # Those aren't safe (could include infinite recursion) and insecure
                "../",
                "..",
                "./",
                ".",
                # Paths are always relative so those should not be found
                str(root),
                str(root / "some/dir/to/.manifest"),
                str(Path().absolute() / "some/dir/to/.manifest"),
                str(Path().absolute() / "other"),
                "some/dir/to/.manifest",
                "other",
                "data.json",  # Already visited, should be ignored
                "abac.rego",
            ]
        ),
    )
    helpers.create_new_file_commit(repo, root / "some/dir/to/.manifest", contents="file.rego")

    commit = cast(Commit, repo.head.commit)

    maker = BundleMaker(repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)
    # Here we check the explicit manifest directly, rather than checking the final result is sorted
    # Make sure:
    #   1. we don't have '../' in list, or getting infinite recursion error
    #   2. 'other/data.json' appears once
    #   3. referencing non existing 'some/.manifest' doesn't cause an error
    explicit_manifest = maker._get_explicit_manifest(CommitViewer(commit))
    assert explicit_manifest == ["other/data.json", "other/abac.rego"]


def test_bundle_maker_can_ignore_files_using_a_glob_path(
    local_repo: Repo, helpers: Helpers
) -> None:
    """Test bundle maker with ignore glob does not include files matching the provided glob."""
    repo: Repo = local_repo
    commit = cast(Commit, repo.head.commit)

    maker = BundleMaker(
        repo,
        in_directories={Path()},
        extensions=OPA_FILE_EXTENSIONS,
        bundle_ignore=["other/**"],
    )
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only non-ignored files are in the manifest
    assert len(bundle.manifest) == 2
    assert "rbac.rego" in bundle.manifest
    assert "some/dir/to/file.rego" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 0

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 2
    policy_modules = sorted(bundle.policy_modules, key=lambda el: el.path)

    assert policy_modules[0].path == "rbac.rego"
    assert policy_modules[0].package_name == "app.rbac"

    assert policy_modules[1].path == "some/dir/to/file.rego"
    assert policy_modules[1].package_name == "envoy.http.public"

    maker = BundleMaker(
        repo,
        in_directories={Path()},
        extensions=OPA_FILE_EXTENSIONS,
        bundle_ignore=["some/*/*/file.rego"],
    )
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only filter directory files are in the manifest
    assert len(bundle.manifest) == 3
    assert "other/abac.rego" in bundle.manifest
    assert "other/data.json" in bundle.manifest
    assert "rbac.rego" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 1
    assert bundle.data_modules[0].path == "other"
    assert bundle.data_modules[0].data == helpers.json_contents()

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 2
    policy_modules = sorted(bundle.policy_modules, key=lambda el: el.path)

    assert policy_modules[0].path == "other/abac.rego"
    assert policy_modules[0].package_name == "app.abac"

    assert policy_modules[1].path == "rbac.rego"
    assert policy_modules[1].package_name == "app.rbac"

    maker = BundleMaker(
        repo,
        in_directories={Path()},
        extensions=OPA_FILE_EXTENSIONS,
        bundle_ignore=["*bac*"],
    )
    bundle: PolicyBundle = maker.make_bundle(commit)
    # assert the bundle is a complete bundle (no old hash, etc)
    assert_is_complete_bundle(bundle)
    # assert the commit hash is correct
    assert bundle.hash == commit.hexsha

    # assert only filter directory files are in the manifest
    assert len(bundle.manifest) == 2
    assert "other/data.json" in bundle.manifest
    assert "some/dir/to/file.rego" in bundle.manifest

    # assert on the contents of data modules
    assert len(bundle.data_modules) == 1
    assert bundle.data_modules[0].path == "other"
    assert bundle.data_modules[0].data == helpers.json_contents()

    # assert on the contents of policy modules
    assert len(bundle.policy_modules) == 1
    policy_modules = sorted(bundle.policy_modules, key=lambda el: el.path)

    assert policy_modules[0].path == "some/dir/to/file.rego"
    assert policy_modules[0].package_name == "envoy.http.public"
