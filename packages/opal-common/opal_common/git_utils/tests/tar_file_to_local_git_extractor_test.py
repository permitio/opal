"""The API policy source's bundle extractor: what of a bundle lands in the
local repo, and which git hooks run."""

import io
import os
import tarfile
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Set, Tuple

import pytest
from git import Repo
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    TarFileToLocalGitExtractor,
)

V1 = {"policy.rego": "package v1\n", "data/roles.json": '{"v": 1}\n'}
V2 = {"policy.rego": "package v2\n", "data/roles.json": '{"v": 2}\n'}


Member = Tuple[tarfile.TarInfo, Optional[bytes]]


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


def _write_bundle(path: Path, members: List[Member]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, None if data is None else io.BytesIO(data))
    return path


def _policy(files: Dict[str, str]) -> List[Member]:
    return [_file(name, text) for name, text in files.items()]


class Markers:
    """Files a git hook or fsmonitor command creates when git runs it."""

    def __init__(self, folder: Path):
        self.hook = folder / "hook-ran"
        self.fsmonitor = folder / "fsmonitor-ran"

    def any_created(self) -> bool:
        return self.hook.exists() or self.fsmonitor.exists()

    def hook_script(self) -> str:
        return f"#!/bin/sh\ntouch '{self.hook}'\n"

    def git_config(self) -> str:
        return f"[core]\n\tfsmonitor = touch '{self.fsmonitor}'; false\n"


@pytest.fixture
def markers(tmp_path) -> Markers:
    return Markers(tmp_path)


@pytest.fixture
def clone(tmp_path) -> Path:
    return tmp_path / "base" / "opal_repo_clone"


def _extractor(clone: Path, bundle: Path, pattern: str = "*"):
    return TarFileToLocalGitExtractor(str(clone), bundle, pattern)


def _git_folder_members(folder: str, markers: Markers) -> List[Member]:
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


def _committed_files(clone: Path) -> Set[str]:
    tree = Repo(clone).head.commit.tree
    return {item.path for item in tree.traverse() if item.type == "blob"}


def _files_on_disk(clone: Path) -> Set[str]:
    """The clone's files, not those in its own .git folder."""
    found = set()
    for root, dirs, files in os.walk(clone):
        if Path(root) == clone:
            dirs.remove(".git")
        for name in files + [d for d in dirs if os.path.islink(os.path.join(root, d))]:
            found.add(Path(root, name).relative_to(clone).as_posix())
    return found


def _assert_no_bundle_git_content(clone: Path, markers: Markers):
    assert not markers.any_created()
    assert not (clone / ".git" / "hooks" / "pre-commit").exists()
    assert "fsmonitor" not in (clone / ".git" / "config").read_text()
    assert not any(_names_git_folder(path) for path in _committed_files(clone))
    assert not any(_names_git_folder(path) for path in _files_on_disk(clone))


GIT_FOLDERS = [".git", "./.git", "sub/.git", "a/b/.git", ".GIT", "sub/.Git"]


@pytest.mark.parametrize("folder", GIT_FOLDERS)
def test_a_new_repo_gets_no_git_folder_content_of_the_bundle(
    tmp_path, clone, markers, folder
):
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
    tmp_path, clone, markers, folder
):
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
def test_links_into_a_git_folder_are_left_out(tmp_path, clone, markers, links):
    extractor = _extractor(clone, _write_bundle(tmp_path / "v1.tar.gz", _policy(V1)))
    extractor.create_local_git()
    extractor.tmp_bundle_path = _write_bundle(
        tmp_path / "v2.tar.gz", _policy(V2) + links
    )

    extractor.extract_bundle_to_local_git("new version")

    _assert_no_bundle_git_content(clone, markers)
    link_names = {info.name for info, _data in links if info.issym()}
    assert not any(os.path.islink(clone / name) for name in link_names)


def test_an_update_runs_no_hook_or_fsmonitor_of_the_local_repo(
    tmp_path, clone, markers
):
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
