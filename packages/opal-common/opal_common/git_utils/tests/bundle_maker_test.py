import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from git import Actor, Repo
from git.objects import Commit
from opal_common.git_utils import bundle_maker
from opal_common.git_utils.bundle_maker import BundleMaker, PolicyFileNotUtf8Error
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.git_utils.tests.conftest import Helpers, WalkPerLookupViewer
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.log_capture import capture_records

OPA_FILE_EXTENSIONS = [".rego", ".json"]


@dataclass
class ManifestCase:
    """What a commit adds to ``local_repo`` (path: contents) and removes; the maker's options.

    ``bundle_starts_with``: the files the full bundle lists first, in that order.
    """

    files: dict[str, str]
    deleted: tuple[str, ...] = ()
    root_manifest_path: str = ".manifest"
    bundle_ignore: tuple[str, ...] | None = None
    in_directories: tuple[str, ...] = (".",)
    bundle_starts_with: tuple[str, ...] = ()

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


def policies_in_nested_directories(count: int) -> ManifestCase:
    """``count`` policies under policies/, and a root .manifest listing them last to first."""
    names = [f"policies/d{i % 3}/p{i}.rego" for i in range(count)]
    files = {name: Helpers.rego_contents(f"app.p{i}") for i, name in enumerate(names)}
    order = tuple(reversed(names))
    files[".manifest"] = lines(*order)
    return ManifestCase(files, bundle_starts_with=order)


MANIFEST_CASES = {
    "nested manifests": ManifestCase(
        {
            ".manifest": lines("other/data.json", "some/dir", "other", "rbac.rego", "some"),
            "other/.manifest": lines("data.json", "abac.rego"),
            "some/dir/.manifest": lines("to"),
            "some/dir/to/.manifest": lines("file.rego"),
        },
        # All of the bundle's files, in this order: other/data.json, referenced again, is
        # skipped, and some, which holds no .manifest, adds nothing.
        bundle_starts_with=(
            "other/data.json",
            "some/dir/to/file.rego",
            "other/abac.rego",
            "rbac.rego",
        ),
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
    "many lines": policies_in_nested_directories(30),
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
    """Same bundles, same order and the same log lines; the manifest's lookups walk no tree.

    The full bundle lists first the files the manifest names, in its order.
    """
    base = local_repo.head.commit
    head = case.commit(local_repo)
    maker = case.maker(local_repo)

    kept = bundles_and_logs(maker, CommitViewer, base, head)
    assert root_walks == [head.hexsha], "one walk: the full bundle's listing of the files"
    _, full, _, _ = kept
    assert full.manifest[: len(case.bundle_starts_with)] == list(case.bundle_starts_with)

    monkeypatch.setattr(bundle_maker, "CommitViewer", WalkPerLookupViewer)
    walked = bundles_and_logs(maker, WalkPerLookupViewer, base, head)

    assert kept == walked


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


@dataclass(frozen=True)
class RenameCase:
    """A file of ``local_repo`` that a commit renames, and the maker's options."""

    old: str
    new: str
    in_directories: tuple[str, ...] = (".",)
    bundle_ignore: tuple[str, ...] = ()
    #: Whether the commit adds a line to it, too.
    edited: bool = False


RENAME_CASES = {
    "in place": RenameCase("rbac.rego", "rbac2.rego"),
    "in place, and edited": RenameCase("rbac.rego", "rbac2.rego", edited=True),
    "into an ignored directory": RenameCase(
        "rbac.rego", "off/rbac.rego", bundle_ignore=("off/**",)
    ),
    "into an ignored directory, and edited": RenameCase(
        "rbac.rego", "off/rbac.rego", bundle_ignore=("off/**",), edited=True
    ),
    "out of an ignored directory": RenameCase(
        "other/abac.rego", "abac.rego", bundle_ignore=("other/**",)
    ),
    "a data file into an ignored directory": RenameCase(
        "other/data.json", "off/data.json", bundle_ignore=("off/**",)
    ),
    "out of the directories": RenameCase(
        "other/abac.rego", "some/abac.rego", in_directories=("other",)
    ),
    "into the directories": RenameCase("rbac.rego", "other/rbac.rego", in_directories=("other",)),
    "to another extension": RenameCase("rbac.rego", "rbac.txt"),
}


def held_after(full: PolicyBundle, diff: PolicyBundle) -> dict[str, str]:
    """What a client that had the full bundle holds after the diff: contents by path."""
    held = {module.path: module.data for module in full.data_modules}
    held |= {module.path: module.rego for module in full.policy_modules}
    if diff.deleted_files is not None:
        for path in [*diff.deleted_files.data_modules, *diff.deleted_files.policy_modules]:
            held.pop(str(path), None)
    held |= {module.path: module.data for module in diff.data_modules}
    return held | {module.path: module.rego for module in diff.policy_modules}


NOTHING = PolicyBundle(manifest=[], hash="", data_modules=[], policy_modules=[])


@pytest.mark.parametrize("case", RENAME_CASES.values(), ids=RENAME_CASES)
def test_after_the_diff_of_a_rename_a_client_holds_what_the_full_bundle_has(
    local_repo: Repo, case: RenameCase
) -> None:
    root = Path(local_repo.working_dir)
    before = local_repo.head.commit
    (root / case.new).parent.mkdir(exist_ok=True)
    local_repo.index.move([str(root / case.old), str(root / case.new)])
    if case.edited:
        with (root / case.new).open("a") as file:
            file.write("\n")
        local_repo.index.add([str(root / case.new)])
    after = local_repo.index.commit("rename", author=Actor("John doe", "john@doe.com"))
    [change] = before.diff(after)
    assert change.renamed_file
    maker = BundleMaker(
        local_repo,
        in_directories={Path(directory) for directory in case.in_directories},
        extensions=OPA_FILE_EXTENSIONS,
        bundle_ignore=list(case.bundle_ignore),
    )

    diff = maker.make_diff_bundle(before, after)

    assert held_after(maker.make_bundle(before), diff) == held_after(
        maker.make_bundle(after), NOTHING
    )
    assert len(diff.manifest) == len(set(diff.manifest))


@dataclass(frozen=True)
class NotUtf8Case:
    """A file that is not UTF-8, which a commit adds to ``local_repo``, and how a log shows it."""

    name: bytes
    contents: bytes
    shown: str
    reason: str


NOT_UTF8_CASES = {
    "a policy's contents": NotUtf8Case(
        b"other/latin.rego",
        b"package app.latin\n# name-\xe9\n",
        "other/latin.rego",
        "its contents are not UTF-8 (line 2)",
    ),
    "a data file's contents": NotUtf8Case(
        b"latin/data.json",
        b'{"name": "name-\xe9"}',
        "latin/data.json",
        "its contents are not UTF-8 (line 1)",
    ),
    "a policy's name": NotUtf8Case(
        b"name-\xe9\n.rego",
        b"package app.latin\n",
        r"name-\xe9\n.rego",
        "its path is not UTF-8",
    ),
    "a data file's folder": NotUtf8Case(
        b"name-\xe9/data.json", b"{}", r"name-\xe9/data.json", "its path is not UTF-8"
    ),
}


@pytest.mark.parametrize("is_diff", [False, True], ids=["full", "diff"])
@pytest.mark.parametrize("case", NOT_UTF8_CASES.values(), ids=NOT_UTF8_CASES)
def test_a_bundle_is_refused_for_a_file_that_is_not_utf8(
    local_repo: Repo, case: NotUtf8Case, *, is_diff: bool
) -> None:
    """It names the commit and the file, in text that any log can take."""
    before = local_repo.head.commit
    after = Helpers.commit_through_index(local_repo, {case.name: case.contents})
    maker = BundleMaker(local_repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)

    with pytest.raises(PolicyFileNotUtf8Error) as refused:
        _ = maker.make_diff_bundle(before, after) if is_diff else maker.make_bundle(after)

    assert str(refused.value) == f"'{case.shown}' in commit {after.hexsha}: {case.reason}"
    assert refused.value.commit == after.hexsha


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(b"notes.txt", id="another extension"),
        pytest.param(b"some.json", id="JSON that is no data.json"),
        pytest.param(b"off/latin.rego", id="ignored"),
        pytest.param(b"off/name-\xe9.rego", id="ignored, with such a name"),
        pytest.param(b"elsewhere/latin.rego", id="outside the directories"),
    ],
)
def test_a_file_that_is_in_no_bundle_may_have_any_encoding(local_repo: Repo, name: bytes) -> None:
    before = local_repo.head.commit
    after = Helpers.commit_through_index(
        local_repo, {name: b"name-\xe9", b"other/new.rego": b"package app.new\n"}
    )
    maker = BundleMaker(
        local_repo,
        in_directories={Path("other"), Path("off")} if name.startswith(b"else") else {Path()},
        extensions=OPA_FILE_EXTENSIONS,
        bundle_ignore=["off/**"],
    )

    full, diff = maker.make_bundle(after), maker.make_diff_bundle(before, after)

    assert "other/new.rego" in full.manifest
    assert diff.manifest == ["other/new.rego"]


@pytest.mark.parametrize(
    ("bad", "fixed"),
    [
        pytest.param(b"name-\xe9.rego", b"name-e.rego", id="its name"),
        pytest.param(b"name-\xe9.rego", None, id="its name, by its deletion"),
        pytest.param(b"name-e.rego", b"name-e.rego", id="its contents"),
    ],
)
def test_a_diff_is_made_again_once_the_file_is_fixed(
    local_repo: Repo, bad: bytes, fixed: bytes | None
) -> None:
    """From the commit with the file too, which a client can have from an earlier release.

    The diff does not name the file's old path: no bundle had it, and no JSON could.
    """
    good = local_repo.head.commit
    broken = Helpers.commit_through_index(local_repo, {bad: b"package app.name\n# name-\xe9\n"})
    repaired = Helpers.commit_through_index(
        local_repo,
        {} if fixed is None else {fixed: b"package app.name\n# name-e\n"},
        deleted=[] if fixed == bad else [bad],
    )
    maker = BundleMaker(local_repo, in_directories={Path()}, extensions=OPA_FILE_EXTENSIONS)

    for held in (good, broken):
        diff = maker.make_diff_bundle(held, repaired)

        assert diff.manifest == ([] if fixed is None else [fixed.decode()])
        assert diff.deleted_files is None
        assert PolicyBundle.model_validate_json(diff.model_dump_json()) == diff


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
