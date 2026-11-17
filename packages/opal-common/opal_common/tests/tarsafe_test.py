"""TarSafe extracts an archive only when every member, and every link's target,
stays inside the folder it extracts into, whatever the process's working
directory is. It checks the whole archive before it writes anything.

It also extracts with tarfile's ``data`` filter, which it passes itself
rather than leaving to the Python's default: a member's setuid bit and its
group and other write bits do not survive extraction.

The API policy source extracts each bundle into its clone folder, below the
working directory (``regoclone/`` in the image's WORKDIR).
"""

import io
import os
import stat
import tarfile
from pathlib import Path

import pytest
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    TarFileToLocalGitExtractor,
)
from opal_common.security.tarsafe import TarSafe, TarSafeException

POLICY = b"package policy\n"


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """The working directory of the process."""
    work = tmp_path.resolve() / "opal"
    (work / "regoclone").mkdir(parents=True)
    (work / "app").mkdir()
    (work / "secret.txt").write_text("secret\n")
    monkeypatch.chdir(work)
    return work


@pytest.fixture
def target(work) -> Path:
    """The folder an archive is extracted into, as the API policy source's
    clone folder: below the working directory, and not yet made."""
    return work / "regoclone" / "opal_repo_clone-1"


def _file(name: str, mode: int = 0o644):
    info = tarfile.TarInfo(name)
    info.size = len(POLICY)
    info.mode = mode
    return info, POLICY


def _link(name: str, linkname: str, kind: bytes = tarfile.SYMTYPE):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info, b""


def _folder(name: str):
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    return info, b""


def _archive(tmp_path: Path, *members) -> Path:
    path = tmp_path / "bundle.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for info, content in members:
            tar.addfile(info, io.BytesIO(content))
    return path


def _extractall(archive: Path, target: Path):
    with TarSafe.open(archive, mode="r:gz") as tar:
        tar.extractall(path=target)


def _climb_to(path: Path) -> str:
    """A relative name that climbs up to ``/`` from any folder, then goes down
    to ``path``: the same file from the working directory and from the target
    folder."""
    return "../" * 40 + str(path).lstrip("/")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_extractall_applies_the_data_filter(tmp_path):
    with TarSafe.open(_archive(tmp_path, _file("policy.rego", 0o4777))) as tar:
        tar.extractall(path=tmp_path / "out")

    assert (tmp_path / "out" / "policy.rego").read_bytes() == POLICY
    assert _mode(tmp_path / "out" / "policy.rego") == 0o755


def test_extract_applies_the_data_filter(tmp_path):
    with TarSafe.open(_archive(tmp_path, _file("policy.rego", 0o4777))) as tar:
        tar.extract("policy.rego", path=tmp_path / "out")

    assert _mode(tmp_path / "out" / "policy.rego") == 0o755


@pytest.mark.parametrize(
    "name",
    [
        lambda work: "../dropped.rego",
        lambda work: "sub/../../dropped.rego",
        lambda work: _climb_to(work / "dropped.rego"),
        lambda work: str(work / "dropped.rego"),
    ],
    ids=[
        "../",
        "sub/../../",
        "climb to the working directory",
        "absolute, in the working directory",
    ],
)
def test_a_member_out_of_the_target_folder_is_refused_and_nothing_is_written(
    tmp_path, work, target, name
):
    archive = _archive(tmp_path, _file("policy.rego"), _file(name(work)))

    with pytest.raises(TarSafeException):
        _extractall(archive, target)

    assert not target.exists()
    assert list(tmp_path.rglob("dropped.rego")) == []


@pytest.mark.parametrize(
    "member, linkname",
    [
        ("escape", lambda work: "../../app"),
        ("sub/escape", lambda work: "../../../app"),
        ("escape", lambda work: _climb_to(work / "app")),
        ("escape", lambda work: str(work / "app")),
    ],
    ids=[
        "../../",
        "../../../ from a subfolder",
        "climb to the working directory",
        "absolute, in the working directory",
    ],
)
def test_a_symlink_out_of_the_target_folder_is_refused(
    tmp_path, work, target, member, linkname
):
    archive = _archive(
        tmp_path, _link(member, linkname(work)), _file(f"{member}/dropped.rego")
    )

    with pytest.raises(TarSafeException):
        _extractall(archive, target)

    assert not target.exists()
    assert list((work / "app").iterdir()) == []


@pytest.mark.parametrize(
    "linkname",
    [
        lambda secret: "../../secret.txt",
        lambda secret: _climb_to(secret),
        lambda secret: str(secret),
    ],
    ids=["../../", "climb to the working directory", "absolute"],
)
def test_a_hard_link_to_a_file_out_of_the_target_folder_is_refused(
    tmp_path, work, target, linkname
):
    secret = work / "secret.txt"
    archive = _archive(
        tmp_path, _link("policy.rego", linkname(secret), tarfile.LNKTYPE)
    )

    with pytest.raises(TarSafeException):
        _extractall(archive, target)

    assert not target.exists()
    assert secret.stat().st_nlink == 1


@pytest.mark.parametrize(
    "kind", [tarfile.CHRTYPE, tarfile.BLKTYPE], ids=["character", "block"]
)
def test_a_device_is_refused(tmp_path, target, kind):
    info = tarfile.TarInfo("device")
    info.type = kind

    with pytest.raises(TarSafeException):
        _extractall(_archive(tmp_path, (info, b"")), target)

    assert not target.exists()


def test_members_are_checked_against_the_target_folder_when_the_working_directory_is_the_root(
    tmp_path, target, monkeypatch
):
    target.mkdir()
    monkeypatch.chdir("/")
    archive = _archive(tmp_path, _file("../dropped.rego"))

    with pytest.raises(TarSafeException):
        _extractall(archive, target)

    assert not (target.parent / "dropped.rego").exists()


def test_folders_and_links_inside_the_target_folder_are_extracted(tmp_path, target):
    archive = _archive(
        tmp_path,
        _folder("sub"),
        _file("sub/policy.rego"),
        _link("sub/alias.rego", "policy.rego"),
        _link("top.rego", "sub/policy.rego"),
        _link("copy.rego", "sub/policy.rego", tarfile.LNKTYPE),
        _link("sub/up.rego", "../copy.rego"),
    )

    _extractall(archive, target)

    for name in ("sub/policy.rego", "sub/alias.rego", "top.rego", "sub/up.rego"):
        assert (target / name).read_bytes() == POLICY
    assert os.readlink(target / "sub" / "up.rego") == "../copy.rego"
    assert (target / "copy.rego").stat().st_ino == (
        target / "sub/policy.rego"
    ).stat().st_ino


def test_the_api_bundle_extraction_keeps_members_in_the_clone_folder(
    tmp_path, work, target
):
    name = _climb_to(work / "dropped_outside_clone.py")
    bundle = _archive(tmp_path, _file("policy.rego"), _file(name))

    with pytest.raises(TarSafeException):
        TarFileToLocalGitExtractor(str(target), bundle).extract_bundle_tar(str(target))

    assert not (work / "dropped_outside_clone.py").exists()
