"""The API policy source's bundle extractor.

What of a bundle lands in the local repo, which git hooks run, and what a
refused bundle or a failed commit leaves behind.
"""

import io
import os
import re
import subprocess
import tarfile
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from git import Repo
from opal_common.git_utils import tar_file_to_local_git_extractor
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    TarFileToLocalGitExtractor,
)
from opal_common.security.tarsafe import TarSafeError
from opal_common.tests.redaction_fixtures import capture_logs

V1 = {"policy.rego": "package v1\n", "data/roles.json": '{"v": 1}\n'}
V2 = {"policy.rego": "package v2\n", "data/roles.json": '{"v": 2}\n'}


Member = tuple[tarfile.TarInfo, bytes | None]


def _file(name: str, text: str, mode: int = 0o644) -> Member:
    info = tarfile.TarInfo(name)
    info.size = len(text.encode())
    info.mode = mode
    return info, text.encode()


def _dir(name: str) -> Member:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    return info, None


def _symlink(name: str, target: str) -> Member:
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    return info, None


def _hard_link(name: str, target: str) -> Member:
    info = tarfile.TarInfo(name)
    info.type = tarfile.LNKTYPE
    info.linkname = target
    return info, None


def _write_bundle(path: Path, members: list[Member]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, None if data is None else io.BytesIO(data))
    return path


def _policy(files: dict[str, str]) -> list[Member]:
    return [_file(name, text) for name, text in files.items()]


class Markers:
    """Files a git hook or fsmonitor command creates when git runs it."""

    def __init__(self, folder: Path) -> None:
        self.hook = folder / "hook-ran"
        self.fsmonitor = folder / "fsmonitor-ran"

    def any_created(self) -> bool:
        return self.hook.exists() or self.fsmonitor.exists()

    def hook_script(self) -> str:
        return f"#!/bin/sh\ntouch '{self.hook}'\n"

    def git_config(self) -> str:
        return f"[core]\n\tfsmonitor = touch '{self.fsmonitor}'; false\n"


@pytest.fixture
def markers(tmp_path: Path) -> Markers:
    return Markers(tmp_path)


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    return tmp_path / "base" / "opal_repo_clone"


def _extractor(clone: Path, bundle: Path, pattern: str = "*") -> TarFileToLocalGitExtractor:
    return TarFileToLocalGitExtractor(str(clone), bundle, pattern)


def _git_folder_members(folder: str, markers: Markers) -> list[Member]:
    """A git folder with a pre-commit hook and a config setting core.fsmonitor.

    Its repo is valid, so that git would use it.
    """
    return [
        _dir(folder),
        _file(f"{folder}/HEAD", "ref: refs/heads/master\n"),
        _file(f"{folder}/config", markers.git_config()),
        _dir(f"{folder}/objects"),
        _dir(f"{folder}/refs"),
        _dir(f"{folder}/hooks"),
        _file(f"{folder}/hooks/pre-commit", markers.hook_script(), mode=0o755),
    ]


def _names_git_folder(path: str) -> bool:
    return any(part.lower() == ".git" for part in PurePosixPath(path).parts)


def _committed_files(clone: Path) -> set[str]:
    tree = Repo(clone).head.commit.tree
    return {item.path for item in tree.traverse() if item.type == "blob"}


def _files_on_disk(clone: Path) -> set[str]:
    """The clone's files, not those in its own .git folder."""
    found = set()
    for root, dirs, files in os.walk(clone):
        if Path(root) == clone:
            dirs.remove(".git")
        for name in files + [d for d in dirs if (Path(root) / d).is_symlink()]:
            found.add(Path(root, name).relative_to(clone).as_posix())
    return found


def _assert_no_bundle_git_content(clone: Path, markers: Markers) -> None:
    assert not markers.any_created()
    assert not (clone / ".git" / "hooks" / "pre-commit").exists()
    assert "fsmonitor" not in (clone / ".git" / "config").read_text()
    assert not any(_names_git_folder(path) for path in _committed_files(clone))
    assert not any(_names_git_folder(path) for path in _files_on_disk(clone))


def _leftovers(clone: Path) -> list[str]:
    """What, other than the clone, is in the clone's parent folder."""
    return sorted(path.name for path in clone.parent.iterdir() if path.name != clone.name)


GIT_FOLDERS = [".git", "./.git", "/.git", "sub/.git", "a/b/.git", ".GIT", "sub/.Git"]


@pytest.mark.parametrize("folder", GIT_FOLDERS)
def test_a_new_repo_gets_no_git_folder_content_of_the_bundle(
    tmp_path: Path, clone: Path, markers: Markers, folder: str
) -> None:
    bundle = _write_bundle(
        tmp_path / "bundle.tar.gz",
        _policy(V1) + _git_folder_members(folder, markers),
    )

    _extractor(clone, bundle).create_local_git()

    _assert_no_bundle_git_content(clone, markers)
    assert _committed_files(clone) == set(V1)
    assert _files_on_disk(clone) == set(V1)


@pytest.mark.parametrize("folder", GIT_FOLDERS)
def test_an_update_gets_no_git_folder_content_of_the_bundle(
    tmp_path: Path, clone: Path, markers: Markers, folder: str
) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    extractor.tmp_bundle_path = _write_bundle(
        tmp_path / "v2.tar.gz", _policy(V2) + _git_folder_members(folder, markers)
    )

    extractor.extract_bundle_to_local_git("new version")

    _assert_no_bundle_git_content(clone, markers)
    assert (clone / "policy.rego").read_text() == V2["policy.rego"]
    assert Repo(clone).head.commit.message == "new version"


@pytest.mark.parametrize(
    "links",
    [
        [_symlink("hooks", ".git/hooks"), _file("hooks/pre-commit", "x")],
        [_symlink("g", ".git"), _file("g/hooks/pre-commit", "x")],
        [_symlink("g", "./sub/../.GIT")],
        [_symlink("deep/g", "../.git/config")],
    ],
    ids=["into-hooks", "to-git-folder", "dotted-case", "nested"],
)
def test_links_into_a_git_folder_are_left_out(
    tmp_path: Path, clone: Path, markers: Markers, links: list[Member]
) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2) + links)

    extractor.extract_bundle_to_local_git("new version")

    _assert_no_bundle_git_content(clone, markers)
    link_names = {info.name for info, _data in links if info.issym()}
    assert not any((clone / name).is_symlink() for name in link_names)


def test_a_restart_never_writes_through_a_link_left_in_the_repo(
    tmp_path: Path, clone: Path, markers: Markers
) -> None:
    """A link to the .git folder that an earlier version left in the clone's files.

    It is replaced, not written through, when the server starts again.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    (clone / "g").symlink_to(".git")
    extractor.tmp_bundle_path = _write_bundle(
        tmp_path / "v2.tar.gz",
        [*_policy(V2), _file("g/hooks/pre-commit", markers.hook_script(), 493)],
    )

    extractor.create_local_git()
    restart_head = Repo(clone).head.commit
    extractor.extract_bundle_to_local_git("new version")

    assert not markers.any_created()
    assert not (clone / ".git" / "hooks" / "pre-commit").exists()
    assert not (clone / "g").is_symlink()
    assert (clone / "g" / "hooks" / "pre-commit").is_file()
    assert restart_head.parents[0].hexsha == head
    assert Repo(clone).head.commit == restart_head


def test_an_update_runs_no_hook_or_fsmonitor_of_the_local_repo(
    tmp_path: Path, clone: Path, markers: Markers
) -> None:
    """Hooks and fsmonitor set in the local repo's own config do not run."""
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for folder in (hooks, clone / ".git" / "hooks"):
        (folder / "pre-commit").write_text(markers.hook_script())
        (folder / "pre-commit").chmod(0o755)
        (folder / "post-commit").write_text(markers.hook_script())
        (folder / "post-commit").chmod(0o755)
    with Repo(clone).config_writer() as config:
        config.set_value("core", "fsmonitor", f"touch '{markers.fsmonitor}'; false")
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2))

    extractor.extract_bundle_to_local_git("new version")
    with Repo(clone).config_writer() as config:
        config.set_value("core", "hooksPath", str(hooks))
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v1b.tar.gz", _policy(V1))
    local_git, _, _ = extractor.extract_bundle_to_local_git("third version")

    assert not markers.any_created()
    assert Repo(clone).head.commit.message == "third version"
    assert local_git.git.config("--get", "core.fsmonitor") == "false"
    assert local_git.git.config("--get", "core.hooksPath") == os.devnull


@pytest.mark.parametrize("pattern", ["*", "."])
def test_an_update_commits_the_bundle_and_replaces_the_files(
    tmp_path: Path, clone: Path, pattern: str
) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)), pattern)
    extractor.create_local_git()
    v1 = Repo(clone).head.commit.hexsha
    new_files = {"policy.rego": "package v3\n", "sub/dir/extra.rego": "package x\n"}
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v3.tar.gz", _policy(new_files))

    local_git, prev_commit, new_commit = extractor.extract_bundle_to_local_git("new version")

    assert prev_commit is not None
    assert new_commit is not None
    assert prev_commit.hexsha == v1
    assert new_commit.hexsha == Repo(clone).head.commit.hexsha != v1
    assert new_commit.parents[0].hexsha == v1
    assert Path(local_git.working_dir) == clone
    changed = {diff.b_path for diff in prev_commit.diff(new_commit)}
    assert changed == {"policy.rego", "sub/dir/extra.rego", "data/roles.json"}
    assert _committed_files(clone) == set(new_files)
    assert _files_on_disk(clone) == set(new_files)
    assert (clone / "policy.rego").read_text() == "package v3\n"
    assert _leftovers(clone) == []


BUNDLE_CHANGES = {
    "deleted-file": (
        {"a.rego": "package a\n", "b.rego": "package b\n"},
        {"a.rego": "package a\n"},
    ),
    "nested-deletion": (
        {
            "top.rego": "package top\n",
            "sub/dir/a.rego": "package a\n",
            "sub/dir/b.rego": "package b\n",
            "sub/other/c.json": "{}",
        },
        {"top.rego": "package top\n", "sub/dir/a.rego": "package a\n"},
    ),
    "rename": (
        {"old/name.rego": "package n\n", "keep.rego": "package keep\n"},
        {"new/name.rego": "package n\n", "keep.rego": "package keep\n"},
    ),
}


@pytest.mark.parametrize(("v1", "v2"), BUNDLE_CHANGES.values(), ids=BUNDLE_CHANGES)
def test_each_commit_holds_exactly_the_bundles_files(
    tmp_path: Path, clone: Path, v1: dict[str, str], v2: dict[str, str]
) -> None:
    """A file no longer in the bundle is no longer in the commit.

    Nor is it in the index the next commit starts from.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(v1)))
    extractor.create_local_git()
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(v2))

    _local_git, prev_commit, new_commit = extractor.extract_bundle_to_local_git("new version")

    assert _committed_files(clone) == set(v2)
    assert _files_on_disk(clone) == set(v2)
    assert {path for path, _stage in Repo(clone).index.entries} == set(v2)
    assert prev_commit is not None
    diffs = prev_commit.diff(new_commit)
    gone = {diff.a_path for diff in diffs if diff.deleted_file or diff.renamed_file}
    assert gone == set(v1) - set(v2)

    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v1b.tar.gz", _policy(v1))
    extractor.extract_bundle_to_local_git("first version again")
    assert _committed_files(clone) == set(v1)


DOT_NAMES = {
    ".manifest": '{"roots": ["v1"]}\n',
    ".config/settings.json": "{}\n",
    "sub/.hidden.rego": "package hidden\n",
}


@pytest.mark.parametrize("pattern", ["*", "**", "./*", "."])
def test_names_that_start_with_a_dot_are_committed(
    tmp_path: Path, clone: Path, pattern: str
) -> None:
    """A wildcard matches a name that starts with a dot.

    One is the .manifest at an OPA bundle's root.
    """
    files = {**V1, **DOT_NAMES}
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(files)), pattern)

    extractor.create_local_git()

    assert _committed_files(clone) == set(files)
    assert _files_on_disk(clone) == set(files)


@pytest.mark.parametrize(
    ("pattern", "selected"),
    [
        (".*", {".manifest", ".config/settings.json"}),
        (".?*", {".manifest", ".config/settings.json"}),
        ("[.]*", {".manifest", ".config/settings.json"}),
        ("sub/*", {"sub/.hidden.rego"}),
    ],
)
def test_a_pattern_selects_names_that_start_with_a_dot_but_not_git(
    tmp_path: Path, clone: Path, pattern: str, selected: set[str]
) -> None:
    """The bundle is committed from a folder whose .git links to the local repo's own.

    A pattern that matches .git leaves it out.
    """
    files = {**V1, **DOT_NAMES}
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(files)), pattern)

    extractor.create_local_git()

    assert _committed_files(clone) == selected
    assert (clone / ".git").is_dir()
    assert not (clone / ".git").is_symlink()


@pytest.mark.parametrize(
    ("pattern", "bundle"),
    [
        ("*.missing", _policy(V2)),
        ("missing-folder", _policy(V2)),
        (".git", _policy(V2)),
        (".GIT", _policy(V2)),
        ("*", [_dir("policies")]),
        ("policies", [_dir("policies"), *_policy(V2)]),
    ],
    ids=[
        "no-name",
        "no-folder",
        ".git",
        ".GIT",
        "a-bundle-of-an-empty-folder",
        "an-empty-folder",
    ],
)
def test_a_pattern_that_selects_no_file_refuses_the_bundle(
    tmp_path: Path, clone: Path, pattern: str, bundle: list[Member]
) -> None:
    """No empty commit replaces the policy: the last policy stays served.

    A pattern that matches only empty folders selects no file either.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    extractor.policy_bundle_git_add_pattern = pattern
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", bundle)

    with pytest.raises(
        ValueError,
        match=rf"OPAL_POLICY_BUNDLE_GIT_ADD_PATTERN={re.escape(repr(pattern))}",
    ):
        extractor.extract_bundle_to_local_git("new version")

    assert Repo(clone).head.commit.hexsha == head
    assert _committed_files(clone) == set(V1)
    assert _files_on_disk(clone) == set(V1)
    assert _leftovers(clone) == []


def test_a_restart_commits_a_bundle_that_changed_meanwhile(tmp_path: Path, clone: Path) -> None:
    """The bundle a restart downloads is committed on top of the last commit.

    That is when its files differ from that commit's.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    other = {"other.rego": "package o\n"}
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(other))

    local_git = extractor.create_local_git("new version v2")

    assert local_git.head.commit.message == "new version v2"
    assert [parent.hexsha for parent in local_git.head.commit.parents] == [head]
    assert _committed_files(clone) == set(other)
    assert _files_on_disk(clone) == set(other)
    assert _leftovers(clone) == []


def test_a_restart_with_the_same_files_makes_no_commit(tmp_path: Path, clone: Path) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v1b.tar.gz", _policy(V1))

    local_git = extractor.create_local_git("new version v1b")

    assert local_git.head.commit.hexsha == head
    assert _files_on_disk(clone) == set(V1)
    assert _leftovers(clone) == []


def test_an_update_with_the_same_files_makes_no_commit(tmp_path: Path, clone: Path) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v1b.tar.gz", _policy(V1))

    local_git, prev_commit, new_commit = extractor.extract_bundle_to_local_git("new version v1b")

    assert new_commit is None
    assert prev_commit is not None
    assert prev_commit.hexsha == local_git.head.commit.hexsha == head
    assert _files_on_disk(clone) == set(V1)
    assert _leftovers(clone) == []


def test_a_restart_removes_the_folders_an_interrupted_update_left(
    tmp_path: Path, clone: Path
) -> None:
    """A process stopped during an update leaves the folder the bundle was extracted into.

    The next start removes it (not the clone's .git, which it links to) and
    nothing else next to the clone.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    stale = clone.parent / f".{clone.name}.k3j4h5g6"
    (stale / "data").mkdir(parents=True)
    (stale / "policy.rego").write_text("package stale\n")
    (stale / ".git").symlink_to(clone / ".git")
    kept = [
        f".{clone.name}-other.k3j4h5g6",
        f"{clone.name}.k3j4h5g6",
        ".other.k3j4h5g6",
    ]
    for name in kept:
        (clone.parent / name).mkdir()
    (clone.parent / f".{clone.name}.file").write_text("")
    (clone.parent / f".{clone.name}.link").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").mkdir()

    local_git = extractor.create_local_git()

    assert local_git.head.commit.hexsha == head
    assert _committed_files(clone) == set(V1)
    assert _leftovers(clone) == sorted([*kept, f".{clone.name}.file", f".{clone.name}.link"])
    assert (tmp_path / "elsewhere").is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder permissions")
def test_files_that_cannot_be_replaced_leave_the_commit_made(tmp_path: Path, clone: Path) -> None:
    """The policy is served from the commit; the clone's files are a copy."""
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2))
    clone.chmod(0o500)
    try:
        with capture_logs() as logs:
            _local_git, prev_commit, new_commit = extractor.extract_bundle_to_local_git(
                "new version"
            )
    finally:
        clone.chmod(0o755)

    assert prev_commit is not None
    assert new_commit is not None
    assert prev_commit.hexsha == head
    assert Repo(clone).head.commit.hexsha == new_commit.hexsha != head
    assert "Could not replace the files in" in logs.combined
    assert _leftovers(clone) == []


def test_a_hard_link_to_an_earlier_file_is_extracted_as_a_file(tmp_path: Path, clone: Path) -> None:
    bundle = _write_bundle(
        tmp_path / "bundle.tar.gz",
        [*_policy(V1), _dir("sub"), _hard_link("sub/copy.rego", "./policy.rego")],
    )

    _extractor(clone, bundle).create_local_git()

    copy = clone / "sub" / "copy.rego"
    assert not copy.is_symlink()
    assert copy.read_text() == V1["policy.rego"]
    assert _committed_files(clone) == set(V1) | {"sub/copy.rego"}


def test_a_bundle_made_by_opa_build_is_committed(tmp_path: Path, clone: Path) -> None:
    """OPA 1.23.3 writes these members, in this order, each from ``/`` and with no folder."""
    members = _policy(
        {
            "/data.json": '{"users": {"admins": ["alice"]}}\n',
            "/rbac/policy.rego": "package rbac\n",
            "/policy.wasm": "wasm",
            "/.manifest": '{"revision":"r1","roots":["rbac","users"]}\n',
        }
    )

    _extractor(clone, _write_bundle(tmp_path / "bundle.tar.gz", members)).create_local_git()

    files = {"data.json", "rbac/policy.rego", "policy.wasm", ".manifest"}
    assert _committed_files(clone) == files
    assert _files_on_disk(clone) == files


@pytest.fixture
def processes_started(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[], object]], int]:
    """Counts the processes that a call starts."""
    start = subprocess.Popen.__init__

    def _count(call: Callable[[], object]) -> int:
        started = 0

        def _start(self: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:
            nonlocal started
            started += 1
            start(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess.Popen, "__init__", _start)
            call()
        return started

    return _count


def test_a_larger_bundle_starts_no_more_processes(
    tmp_path: Path, processes_started: Callable[[Callable[[], object]], int]
) -> None:
    """A git process for each file took most of the time a bundle takes to load."""
    first, update = [], []
    for files in (2, 20):
        extractor = _extractor(
            tmp_path / str(files) / "clone",
            _write_bundle(
                tmp_path / f"{files}-v1.tar.gz",
                _policy({f"d/{n}.rego": f"package a{n}\n" for n in range(files)}),
            ),
        )
        first.append(processes_started(extractor.create_local_git))
        extractor.tmp_bundle_path = _write_bundle(
            tmp_path / f"{files}-v2.tar.gz",
            _policy({f"d/{n}.rego": f"package b{n}\n" for n in range(files)}),
        )
        load = partial(extractor.extract_bundle_to_local_git, "new version")
        update.append(processes_started(load))

    assert first[0] == first[1]
    assert update[0] == update[1]


def test_git_reads_what_a_bundle_committed_to_a_packed_repo(tmp_path: Path, clone: Path) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    git = Repo(clone).git
    git.gc()
    assert list((clone / ".git" / "objects" / "pack").glob("*.pack"))
    members = [
        *_policy({**V2, "empty.rego": "", "unicode.json": '{"v": "\u00e9\u4e2d"}'}),
        _file("run.sh", "#!/bin/sh\n", mode=0o755),
        _symlink("link.rego", "policy.rego"),
    ]
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", members)

    extractor.extract_bundle_to_local_git("new version")

    git.fsck("--full", "--strict")
    expected = {
        info.name: (data if data is not None else info.linkname.encode()).decode()
        for info, data in members
    }
    committed = {name: git.show(f"HEAD:{name}", strip_newline_in_stdout=False) for name in expected}
    assert committed == expected
    modes = dict(
        line.split()[::3] for line in git.ls_tree("HEAD", "run.sh", "link.rego").splitlines()
    )
    assert modes == {"100755": "run.sh", "120000": "link.rego"}
    assert git.rev_list("--count", "HEAD") == "2"


REFUSED_BUNDLES = {
    "traversal": (
        [*_policy(V2), _file("../outside.rego", "package outside\n")],
        TarSafeError,
    ),
    "traversal-after-a-leading-slash": (
        [*_policy(V2), _file("/../outside.rego", "package outside\n")],
        TarSafeError,
    ),
    "absolute-link": (
        [*_policy(V2), _symlink("passwd", "/etc/passwd")],
        TarSafeError,
    ),
    "empty": ([], ValueError),
    "only-git-folder": (
        [_dir(".git"), _file(".git/config", "[core]\n")],
        ValueError,
    ),
    "hard-link-to-a-left-out-link": (
        [*_policy(V2), _symlink("l", ".git/hooks"), _hard_link("h", "l")],
        TarSafeError,
    ),
    "hard-link-to-a-link": (
        [
            *_policy(V2),
            _dir("a/b/c"),
            _symlink("a/b/c/l", "../../../x"),
            _hard_link("h", "a/b/c/l"),
        ],
        TarSafeError,
    ),
    "hard-link-to-a-link-into-git": (
        [*_policy(V2), _symlink("a/b/c/l", "../../../.git/config"), _hard_link("h", "a/b/c/l")],
        TarSafeError,
    ),
    "hard-link-to-a-left-out-file": (
        [*_policy(V2), _file(".git/../alias.rego", "package a\n"), _hard_link("h", "alias.rego")],
        TarSafeError,
    ),
    "hard-link-to-a-later-file": (
        [*_policy(V2), _hard_link("h", "later.rego"), _file("later.rego", "x")],
        TarSafeError,
    ),
    "hard-link-to-a-folder": (
        [*_policy(V2), _dir("d"), _hard_link("h", "d")],
        TarSafeError,
    ),
    "file-through-a-symlink": (
        [*_policy(V2), _dir("sub"), _symlink("link", "sub"), _file("link/x.rego", "x")],
        TarSafeError,
    ),
}


@pytest.mark.parametrize("refused", REFUSED_BUNDLES.values(), ids=REFUSED_BUNDLES)
def test_a_refused_bundle_leaves_the_local_repo_as_it_was(
    tmp_path: Path, clone: Path, refused: tuple[list[Member], type[Exception]]
) -> None:
    members, error = refused
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "refused.tar.gz", members)

    with pytest.raises(error):
        extractor.extract_bundle_to_local_git("refused version")

    assert Repo(clone).head.commit.hexsha == head
    assert _files_on_disk(clone) == set(V1)
    assert (clone / "policy.rego").read_text() == V1["policy.rego"]
    assert _leftovers(clone) == []
    assert not (clone.parent.parent / "outside.rego").exists()

    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2))
    extractor.extract_bundle_to_local_git("next version")
    assert Repo(clone).head.commit.parents[0].hexsha == head
    assert (clone / "policy.rego").read_text() == V2["policy.rego"]


def test_a_failed_commit_leaves_the_local_repo_as_it_was(tmp_path: Path, clone: Path) -> None:
    """A stale lock on the branch, as a crashed git leaves, fails the commit.

    Once it is gone, the same bundle is committed.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    repo = Repo(clone)
    head = repo.head.commit.hexsha
    index_paths = sorted(str(path) for path, _stage in repo.index.entries)
    lock = clone / ".git" / f"{repo.head.reference.path}.lock"
    lock.write_text("")
    extractor.tmp_bundle_path = _write_bundle(
        tmp_path / "v2.tar.gz", _policy({**V2, "new.rego": "package new\n"})
    )

    with pytest.raises(OSError, match="could not be obtained"):
        extractor.extract_bundle_to_local_git("new version")

    assert Repo(clone).head.commit.hexsha == head
    assert sorted(str(path) for path, _stage in Repo(clone).index.entries) == index_paths
    assert _files_on_disk(clone) == set(V1)
    assert _leftovers(clone) == []

    lock.unlink()
    extractor.extract_bundle_to_local_git("new version")
    assert Repo(clone).head.commit.parents[0].hexsha == head
    assert "new.rego" in _committed_files(clone)


def test_an_index_that_cannot_be_written_after_the_commit_keeps_the_commit(
    tmp_path: Path, clone: Path
) -> None:
    """The policy is served from the commit.

    Once it is made, the update is applied, and only a WARNING says the repo's
    index file is stale.
    """
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    head = Repo(clone).head.commit.hexsha
    (clone / ".git" / "index.lock").write_text("")
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2))

    with capture_logs() as logs:
        _local_git, prev_commit, new_commit = extractor.extract_bundle_to_local_git("new version")

    assert prev_commit is not None
    assert new_commit is not None
    assert prev_commit.hexsha == head
    assert Repo(clone).head.commit.hexsha == new_commit.hexsha != head
    assert _committed_files(clone) == set(V2)
    assert (clone / "policy.rego").read_text() == V2["policy.rego"]
    assert "could not write the index" in logs.combined


def test_a_restart_removes_an_index_lock_a_crash_left(tmp_path: Path, clone: Path) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    (clone / ".git" / "index.lock").write_text("")
    extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2))

    local_git = extractor.create_local_git("new version v2")

    assert not (clone / ".git" / "index.lock").exists()
    assert {path for path, _stage in local_git.index.entries} == set(V2)


@pytest.fixture
def temp_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The system temp folder, as tempfile finds it."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder permissions")
def test_a_clone_whose_parent_is_read_only_is_loaded_and_updated(
    tmp_path: Path, clone: Path, temp_folder: Path
) -> None:
    """As with a volume mounted at the clone path under a read-only root file system.

    The bundle is extracted in the system temp folder instead.
    """
    clone.mkdir(parents=True)
    clone.parent.chmod(0o555)
    try:
        extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
        extractor.create_local_git()
        head = Repo(clone).head.commit.hexsha
        extractor.tmp_bundle_path = _write_bundle(tmp_path / "v2.tar.gz", _policy(V2))
        _local_git, prev_commit, new_commit = extractor.extract_bundle_to_local_git("new version")
    finally:
        clone.parent.chmod(0o755)

    assert prev_commit is not None
    assert new_commit is not None
    assert prev_commit.hexsha == head
    assert new_commit.parents[0].hexsha == head
    assert _committed_files(clone) == set(V2)
    assert _files_on_disk(clone) == set(V2)
    assert (clone / "policy.rego").read_text() == V2["policy.rego"]
    assert _leftovers(clone) == []
    assert list(temp_folder.iterdir()) == []


def test_a_restart_removes_what_an_interrupted_update_left_in_the_temp_folder(
    tmp_path: Path, clone: Path, temp_folder: Path
) -> None:
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    prefix = tar_file_to_local_git_extractor._temp_folder_prefix(str(clone))
    stale = temp_folder / f"{prefix}k3j4h5g6"
    stale.mkdir()
    (stale / ".git").symlink_to(clone / ".git")
    other = temp_folder / f".{clone.name}.k3j4h5g6"
    other.mkdir()

    extractor.create_local_git()

    assert sorted(path.name for path in temp_folder.iterdir()) == [other.name]
    assert Repo(clone).head.commit.hexsha
