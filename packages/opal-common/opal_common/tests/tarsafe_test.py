"""TarSafe extracts an archive only when every member, and every link's target, stays inside.

Inside means inside the folder it extracts into, whatever the process's
working directory is. It checks the whole archive before it writes anything.

It also extracts with tarfile's ``data`` filter, which it passes itself
rather than leaving to the Python's default: a member's setuid bit and its
group and other write bits do not survive extraction.

The API policy source extracts each bundle into its clone folder, below the
working directory (``regoclone/`` in the image's WORKDIR).
"""

import io
import os
import re
import stat
import tarfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import pytest
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    TarFileToLocalGitExtractor,
)
from opal_common.security.tarsafe import TarSafe, TarSafeError

POLICY = b"package policy\n"
_Member = tuple[tarfile.TarInfo, bytes]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The working directory of the process."""
    work = tmp_path.resolve() / "opal"
    (work / "regoclone").mkdir(parents=True)
    (work / "app").mkdir()
    (work / "secret.txt").write_text("secret\n")
    monkeypatch.chdir(work)
    return work


@pytest.fixture
def target(work: Path) -> Path:
    """The folder an archive is extracted into, as the API policy source's clone folder.

    That is, below the working directory, and not yet made.
    """
    return work / "regoclone" / "opal_repo_clone-1"


def _file(name: str, mode: int = 0o644) -> _Member:
    info = tarfile.TarInfo(name)
    info.size = len(POLICY)
    info.mode = mode
    return info, POLICY


def _link(name: str, linkname: str, kind: bytes = tarfile.SYMTYPE) -> _Member:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info, b""


def _folder(name: str) -> _Member:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    return info, b""


def _archive(tmp_path: Path, *members: _Member) -> Path:
    path = tmp_path / "bundle.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for info, content in members:
            tar.addfile(info, io.BytesIO(content))
    return path


def _extractall(archive: Path, target: Path) -> None:
    with TarSafe.open(archive, mode="r:gz") as tar:
        tar.extractall(path=target)  # noqa: S202  # TarSafe's own extractall, under test


def _climb_to(path: Path) -> str:
    """A relative name that climbs up to ``/`` from any folder, then goes down to ``path``.

    It is the same file from the working directory and from the target folder.
    """
    return "../" * 40 + str(path).lstrip("/")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_extractall_applies_the_data_filter(tmp_path: Path) -> None:
    with TarSafe.open(_archive(tmp_path, _file("policy.rego", 0o4777))) as tar:
        tar.extractall(path=tmp_path / "out")  # noqa: S202  # TarSafe's own extractall, under test

    assert (tmp_path / "out" / "policy.rego").read_bytes() == POLICY
    assert _mode(tmp_path / "out" / "policy.rego") == 0o755


def test_extract_applies_the_data_filter(tmp_path: Path) -> None:
    with TarSafe.open(_archive(tmp_path, _file("policy.rego", 0o4777))) as tar:
        tar.extract("policy.rego", path=tmp_path / "out")

    assert _mode(tmp_path / "out" / "policy.rego") == 0o755


@pytest.mark.parametrize(
    "name",
    [
        lambda _work: "../dropped.rego",
        lambda _work: "sub/../../dropped.rego",
        lambda work: _climb_to(work / "dropped.rego"),
        lambda _work: "/../dropped.rego",
        lambda _work: "//sub/../../dropped.rego",
    ],
    ids=[
        "../",
        "sub/../../",
        "climb to the working directory",
        "/../",
        "//sub/../../",
    ],
)
def test_a_member_out_of_the_target_folder_is_refused_and_nothing_is_written(
    tmp_path: Path, work: Path, target: Path, name: Callable[[Path], str]
) -> None:
    archive = _archive(tmp_path, _file("policy.rego"), _file(name(work)))

    with pytest.raises(TarSafeError):
        _extractall(archive, target)

    assert not target.exists()
    assert list(tmp_path.rglob("dropped.rego")) == []


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("/policy.rego", "policy.rego"),
        ("//etc/policy.rego", "etc/policy.rego"),
        ("/./sub/../policy.rego", "policy.rego"),
    ],
)
def test_a_members_name_loses_its_leading_slashes(
    tmp_path: Path, target: Path, name: str, written: str
) -> None:
    """As GNU tar does it. ``opa build`` names each file of its bundle from ``/``."""
    with TarSafe.open(_archive(tmp_path, _folder("/"), _file(name))) as tar:
        assert tar.getnames() == ["", name.lstrip("/")]
        tar.extractall(path=target)  # noqa: S202  # TarSafe's own extractall, under test

    files = [path.relative_to(target) for path in target.rglob("*") if path.is_file()]
    assert files == [Path(written)]


def test_an_absolute_name_is_written_below_the_target_folder_only(
    tmp_path: Path, work: Path, target: Path
) -> None:
    secret = work / "secret.txt"

    _extractall(_archive(tmp_path, _file(str(secret))), target)

    assert secret.read_text() == "secret\n"
    assert (target / str(secret).lstrip("/")).read_bytes() == POLICY


@pytest.mark.parametrize(
    ("file", "link"), [("/policy.rego", "/policy.rego"), ("policy.rego", "//policy.rego")]
)
def test_a_hard_links_target_loses_its_leading_slashes(
    tmp_path: Path, target: Path, file: str, link: str
) -> None:
    _extractall(
        _archive(tmp_path, _file(file), _link("/sub/copy.rego", link, tarfile.LNKTYPE)), target
    )

    assert (target / "sub" / "copy.rego").read_bytes() == POLICY


@pytest.mark.parametrize(("symlink", "name"), [("/link", "link/x"), ("link", "/link/x")])
def test_a_path_through_a_symlink_is_refused_with_leading_slashes_too(
    tmp_path: Path, target: Path, symlink: str, name: str
) -> None:
    archive = _archive(tmp_path, _folder("sub"), _link(symlink, "sub"), _file(name))

    with pytest.raises(TarSafeError, match="through a symlink"):
        _extractall(archive, target)

    assert not target.exists()


@pytest.mark.parametrize(
    ("member", "linkname"),
    [
        ("escape", lambda _work: "../../app"),
        ("sub/escape", lambda _work: "../../../app"),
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
    tmp_path: Path, work: Path, target: Path, member: str, linkname: Callable[[Path], str]
) -> None:
    archive = _archive(tmp_path, _link(member, linkname(work)), _file(f"{member}/dropped.rego"))

    with pytest.raises(TarSafeError):
        _extractall(archive, target)

    assert not target.exists()
    assert list((work / "app").iterdir()) == []


@pytest.mark.parametrize(
    "linkname",
    [
        lambda _secret: "../../secret.txt",
        _climb_to,
        str,
    ],
    ids=["../../", "climb to the working directory", "absolute"],
)
def test_a_hard_link_to_a_file_out_of_the_target_folder_is_refused(
    tmp_path: Path, work: Path, target: Path, linkname: Callable[[Path], str]
) -> None:
    secret = work / "secret.txt"
    archive = _archive(tmp_path, _link("policy.rego", linkname(secret), tarfile.LNKTYPE))

    with pytest.raises(TarSafeError):
        _extractall(archive, target)

    assert not target.exists()
    assert secret.stat().st_nlink == 1


@pytest.mark.parametrize(
    "linkname",
    [
        lambda _secret: "../../secret.txt",
        _climb_to,
        lambda _secret: "/../../secret.txt",
    ],
    ids=["../../", "climb to the working directory", "/../../"],
)
def test_a_hard_link_out_of_the_target_folder_is_refused_when_it_is_left_out(
    tmp_path: Path, work: Path, target: Path, linkname: Callable[[Path], str]
) -> None:
    """The caller extracts only some members, as the API policy source does.

    Mutation: without the check of each hard link's target against the folder,
    the other member is extracted. The check of what an extracted hard link
    links to does not see this one.
    """
    link = _link("copy.rego", linkname(work / "secret.txt"), tarfile.LNKTYPE)
    archive = _archive(tmp_path, _file("policy.rego"), link)

    with TarSafe.open(archive, mode="r:gz") as tar:
        kept = [member for member in tar.getmembers() if not member.islnk()]
        with pytest.raises(TarSafeError, match="directory traversal via link"):
            tar.extractall(path=target, members=kept)  # noqa: S202  # TarSafe's own, under test

    assert not target.exists()


@pytest.mark.parametrize("kind", [tarfile.CHRTYPE, tarfile.BLKTYPE], ids=["character", "block"])
def test_a_device_is_refused(tmp_path: Path, target: Path, kind: bytes) -> None:
    info = tarfile.TarInfo("device")
    info.type = kind

    with pytest.raises(TarSafeError):
        _extractall(_archive(tmp_path, (info, b"")), target)

    assert not target.exists()


@pytest.mark.parametrize(
    "members",
    [
        [_file("../a\nb")],
        [_link("link", "../a\nb")],
        [_link("link", "../a\nb", tarfile.LNKTYPE)],
        [_link("a\nb", "missing", tarfile.LNKTYPE)],
        [_link("link", "sub"), _file("link/a\nb")],
    ],
    ids=["member", "symlink", "hard link", "hard link to no file", "path through a symlink"],
)
def test_the_error_names_a_refused_member_on_one_line(
    tmp_path: Path, target: Path, members: list[_Member]
) -> None:
    """The log shows the error, and a name with a line break would write a line of its own."""
    with TarSafe.open(_archive(tmp_path, *members)) as tar:
        # All but the hard link out of the folder, which a check that comes first would refuse.
        kept = [member for member in tar if member.linkname != "../a\nb" or member.issym()]
        with pytest.raises(TarSafeError, match=re.escape(r"a\nb")) as error:
            tar.extractall(path=target, members=kept)  # noqa: S202  # TarSafe's own, under test

    assert "\n" not in str(error.value)


def test_members_are_checked_against_the_target_folder_when_the_working_directory_is_the_root(
    tmp_path: Path, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target.mkdir()
    monkeypatch.chdir("/")
    archive = _archive(tmp_path, _file("../dropped.rego"))

    with pytest.raises(TarSafeError):
        _extractall(archive, target)

    assert not (target.parent / "dropped.rego").exists()


def test_folders_and_links_inside_the_target_folder_are_extracted(
    tmp_path: Path, target: Path
) -> None:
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
    assert (target / "sub" / "up.rego").readlink() == Path("../copy.rego")
    assert (target / "copy.rego").stat().st_ino == (target / "sub/policy.rego").stat().st_ino


def test_the_api_bundle_extraction_keeps_members_in_the_clone_folder(
    tmp_path: Path, work: Path, target: Path
) -> None:
    name = _climb_to(work / "dropped_outside_clone.py")
    bundle = _archive(tmp_path, _file("policy.rego"), _file(name))

    with pytest.raises(TarSafeError):
        TarFileToLocalGitExtractor(str(target), bundle).extract_bundle_tar(str(target))

    assert not (work / "dropped_outside_clone.py").exists()


def _symlink_chain_members(target: Path) -> list[_Member]:
    """The members of a bundle that climbs out of ``target`` through a chain of symlinks.

    The archive itself makes the symlinks, and each check of them, made
    lexically or with realpath against an empty folder, finds it inside: a
    symlink whose resolved path is longer than PATH_MAX ends realpath's
    resolution early, and the data filter of Python 3.11.4-3.11.12 and
    3.12.0-3.12.10 lets it through.
    """
    steps = "abcdefghijklmnop"
    staging = len(str(target))
    component = "d" * ((os.pathconf("/", "PC_PATH_MAX") - staging - 1) // (len(steps) + 1))
    members = [_file("policy.rego")]
    path = PurePosixPath()
    for step in steps:
        members.append(_folder(str(path / component)))
        members.append(_link(str(path / step), component))
        path /= component
    linkpath = PurePosixPath(*steps, "l" * 254)
    members.append(_link(str(linkpath), str(PurePosixPath(*[".."] * len(steps)))))
    members.append(_link("escape", str(linkpath / "..")))
    members.append(_file("escape/planted.rego"))
    return members


@pytest.mark.usefixtures("work")
def test_a_symlink_chain_out_of_the_target_folder_is_refused(tmp_path: Path, target: Path) -> None:
    """The reviewer's bundle: TarSafe refuses it before anything is written.

    It does so whichever Python extracts it.
    """
    archive = _archive(tmp_path, *_symlink_chain_members(target))

    with pytest.raises(TarSafeError, match="through a symlink"):
        _extractall(archive, target)

    assert not target.exists()
    assert list(tmp_path.rglob("planted.rego")) == []


@pytest.mark.parametrize(
    "members",
    [
        [_folder("sub"), _link("link", "sub"), _file("link/x.rego")],
        [_link("link", "sub"), _folder("sub"), _file("link/x.rego")],
        [_folder("a/b"), _link("a/s", "b"), _file("a/s/x.rego")],
        [_folder("sub"), _link("link", "sub"), _folder("link/inner")],
        [_folder("sub"), _link("link", "sub"), _link("link/l2", "../sub")],
        [_folder("sub"), _link("link", "sub"), _file("./link/x.rego")],
        [_folder("sub"), _link("link", "sub"), _file("link/../x.rego")],
        [_folder("sub"), _link("link", "sub"), _file("LINK/x.rego")],
        [_file("link/x.rego"), _folder("sub"), _link("link", "sub")],
    ],
    ids=[
        "a file through a symlink to a folder",
        "the symlink before its target",
        "in a subfolder",
        "a folder through a symlink",
        "a symlink through a symlink",
        "with ./",
        "with .. after the symlink",
        "in another letter case",
        "the symlink after the member",
    ],
)
def test_a_member_whose_path_goes_through_a_symlink_is_refused(
    tmp_path: Path, target: Path, members: list[_Member]
) -> None:
    """Even when the symlink stays inside the target folder.

    The checks read a member's path as folders, which it then is not.
    """
    archive = _archive(tmp_path, *members)

    with pytest.raises(TarSafeError, match="through a symlink"):
        _extractall(archive, target)

    assert not target.exists()


def test_a_symlink_beside_the_members_is_extracted(tmp_path: Path, target: Path) -> None:
    archive = _archive(
        tmp_path,
        _folder("sub"),
        _file("sub/x.rego"),
        _link("link", "sub"),
        _link("sub/alias.rego", "x.rego"),
    )

    _extractall(archive, target)

    assert (target / "link").is_symlink()
    assert (target / "link" / "x.rego").read_bytes() == POLICY
    assert (target / "sub" / "alias.rego").read_bytes() == POLICY
