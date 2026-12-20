"""A policy bundle over a limit on its unpacked size or files is refused before it is extracted.

The limits hold for what the bundle's extraction would write, whatever its download took, and
they are checked while the bundle's headers are read: a bundle over a limit is neither
decompressed nor kept in memory past it.
"""

import gzip
import io
import re
import tarfile
import tracemalloc
from pathlib import Path

import pytest
from opal_common.git_utils.tar_file_to_local_git_extractor import (
    TarFileToLocalGitExtractor,
)
from opal_common.security.bundle_limits import BundleOverLimitError, LimitedBundle

KIB = 1024
MIB = 1024 * KIB
LIMIT = 100 * KIB
Member = tuple[tarfile.TarInfo, bytes]


def _file(name: str, content: bytes = b"package policy\n") -> Member:
    info = tarfile.TarInfo(name)
    info.size = len(content)
    return info, content


def _entry(name: str, kind: bytes, linkname: str = "") -> Member:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    info.mode = 0o755
    return info, b""


def _sparse(size: int, *pieces: tuple[int, int]) -> Member:
    """A sparse file of ``size`` bytes, of which the archive holds one.

    Each of ``pieces`` is the offset and the length of a part to write.
    """
    info, content = _file("sparse.json", b"1")
    info.pax_headers = {
        "GNU.sparse.map": ",".join(f"{offset},{length}" for offset, length in pieces),
        "GNU.sparse.size": str(size),
    }
    return info, content


def _with_comment(member: Member, size: int) -> Member:
    """``member`` with a comment of ``size`` bytes in its header."""
    info, content = member
    info.pax_headers = {"comment": "x" * size}
    return info, content


def _bundle(tmp_path: Path, *members: Member, global_headers: dict[str, str] | None = None) -> Path:
    path = tmp_path / "bundle.tar.gz"
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT, pax_headers=global_headers) as tar:
        for info, content in members:
            tar.addfile(info, io.BytesIO(content))
    return path


def _extract(bundle: Path, target: Path, *, max_unpacked_bytes: int, max_files: int) -> None:
    extractor = TarFileToLocalGitExtractor(
        str(target), bundle, max_unpacked_bytes=max_unpacked_bytes, max_files=max_files
    )
    extractor.extract_bundle_tar(str(target))


@pytest.fixture
def target(tmp_path: Path) -> Path:
    """The folder a bundle is extracted into, which its extraction makes."""
    return tmp_path / "extracted"


UNPACKS_TO_TOO_MUCH = {
    "one file": [_file("policy.rego"), _file("data.json", bytes(MIB))],
    "files that add up": [_file(f"{n}.json", bytes(40 * KIB)) for n in range(3)],
    "hard links to one file": [
        _file("data.json", bytes(40 * KIB)),
        _entry("copy1.json", tarfile.LNKTYPE, "data.json"),
        _entry("copy2.json", tarfile.LNKTYPE, "./data.json"),
    ],
    "a sparse file larger than its content": [_sparse(MIB, (0, 1))],
    "a sparse file whose pieces add up to more than its size": [
        _sparse(1, (0, 60 * KIB), (0, 60 * KIB))
    ],
    "a sparse file with a piece past its size": [_sparse(1, (MIB, 1))],
}


@pytest.mark.parametrize("members", UNPACKS_TO_TOO_MUCH.values(), ids=UNPACKS_TO_TOO_MUCH)
def test_a_bundle_that_unpacks_to_over_the_limit_is_refused_and_nothing_is_written(
    tmp_path: Path, target: Path, members: list[Member]
) -> None:
    bundle = _bundle(tmp_path, *members)
    assert bundle.stat().st_size < LIMIT

    with pytest.raises(
        BundleOverLimitError,
        match=re.escape(f"unpacks to over {LIMIT} bytes (POLICY_BUNDLE_MAX_UNPACKED_BYTES)"),
    ):
        _extract(bundle, target, max_unpacked_bytes=LIMIT, max_files=0)

    assert not target.exists()


def test_a_bundle_whose_files_take_the_limit_exactly_is_extracted(
    tmp_path: Path, target: Path
) -> None:
    """A hard link counts as the file it links to: three files of 40 KiB."""
    bundle = _bundle(tmp_path, *UNPACKS_TO_TOO_MUCH["hard links to one file"])

    _extract(bundle, target, max_unpacked_bytes=120 * KIB, max_files=0)

    assert {path.name: path.stat().st_size for path in target.iterdir()} == {
        "data.json": 40 * KIB,
        "copy1.json": 40 * KIB,
        "copy2.json": 40 * KIB,
    }


def test_a_file_over_the_limit_is_refused_by_its_header(tmp_path: Path, target: Path) -> None:
    """The bundle ends after the header: an attempt to read the file would find that first."""
    info = tarfile.TarInfo("data.json")
    info.size = 8 * 1024 * MIB - 1
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(gzip.compress(info.tobuf(format=tarfile.USTAR_FORMAT)))

    with pytest.raises(BundleOverLimitError, match="POLICY_BUNDLE_MAX_UNPACKED_BYTES"):
        _extract(bundle, target, max_unpacked_bytes=LIMIT, max_files=0)

    assert not target.exists()


def test_a_header_larger_than_files_need_is_refused_and_not_kept_in_memory(
    tmp_path: Path, target: Path
) -> None:
    info, content = _file("policy.rego")
    info.pax_headers = {"comment": "x" * (32 * MIB)}
    bundle = _bundle(tmp_path, (info, content))

    tracemalloc.start()
    try:
        with pytest.raises(BundleOverLimitError, match="POLICY_BUNDLE_MAX_UNPACKED_BYTES=0"):
            _extract(bundle, target, max_unpacked_bytes=1024 * MIB, max_files=0)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 8 * MIB
    assert not target.exists()


def test_global_headers_count_for_each_file_that_gets_a_copy(tmp_path: Path, target: Path) -> None:
    """Each member gets its own copy of the records of the archive's global headers."""
    records = {f"record{n:05}": "x" * 50 for n in range(10_000)}
    bundle = _bundle(tmp_path, *(_file(f"{n}.rego") for n in range(10)), global_headers=records)

    with pytest.raises(BundleOverLimitError, match="POLICY_BUNDLE_MAX_UNPACKED_BYTES=0"):
        _extract(bundle, target, max_unpacked_bytes=1024 * MIB, max_files=0)

    assert not target.exists()


HEADERS_THAT_KEEP_TOO_MUCH = {
    "sparse files of many pieces": [_sparse(1, *[(0, 0)] * 300) for _ in range(100)],
    "long names of wide characters": [
        _file(f"{n}/{'n' * 1200}\N{GRINNING FACE}.rego") for n in range(2000)
    ],
    # What many ordinary files leave of their allowance is not one file's to take.
    "one large header after many files": [
        *(_file(f"{n}.rego") for n in range(2000)),
        _with_comment(_file("policy.rego"), 2 * MIB),
    ],
}


@pytest.mark.parametrize(
    "members", HEADERS_THAT_KEEP_TOO_MUCH.values(), ids=HEADERS_THAT_KEEP_TOO_MUCH
)
def test_headers_count_for_the_memory_their_members_take(
    tmp_path: Path, target: Path, members: list[Member]
) -> None:
    """Each member's header is within the 4 KiB a member adds, or the headers together are."""
    bundle = _bundle(tmp_path, *members)

    with pytest.raises(BundleOverLimitError, match="POLICY_BUNDLE_MAX_UNPACKED_BYTES=0"):
        _extract(bundle, target, max_unpacked_bytes=1024 * MIB, max_files=0)

    assert not target.exists()


def test_the_records_of_a_header_are_not_kept_once_it_is_checked(tmp_path: Path) -> None:
    records = {f"record{n}": "x" for n in range(10)}
    files = [_file(f"{n}.rego") for n in range(3)]
    for info, _ in files:
        info.pax_headers = dict(records)
    bundle = _bundle(tmp_path, *files)

    with LimitedBundle(bundle, MIB, 0) as archive, tarfile.open(fileobj=archive) as tar:
        members = archive.read_members(tar)

    assert [member.name for member in members] == ["0.rego", "1.rego", "2.rego"]
    assert [member.pax_headers for member in members] == [{}, {}, {}]


def test_a_bundle_of_many_files_with_extended_headers_is_extracted(
    tmp_path: Path, target: Path
) -> None:
    """Each path is too long for a plain tar header: the bundle holds 1.5 MiB of headers."""
    folder = "f" * 120
    files = [_file(f"{folder}/{n}.rego") for n in range(1000)]
    bundle = _bundle(tmp_path, *files, global_headers={"comment": "0" * 40})

    _extract(bundle, target, max_unpacked_bytes=64 * MIB, max_files=1001)

    assert len(list((target / folder).iterdir())) == 1000


FOUR_MEMBERS = [
    _entry("sub", tarfile.DIRTYPE),
    _file("sub/policy.rego"),
    _entry("link.rego", tarfile.SYMTYPE, "sub/policy.rego"),
    _entry("copy.rego", tarfile.LNKTYPE, "sub/policy.rego"),
]


def test_a_bundle_with_too_many_members_is_refused_and_nothing_is_written(
    tmp_path: Path, target: Path
) -> None:
    bundle = _bundle(tmp_path, *FOUR_MEMBERS)

    with pytest.raises(
        BundleOverLimitError,
        match=re.escape("holds over 3 files, folders and links (POLICY_BUNDLE_MAX_FILES)"),
    ):
        _extract(bundle, target, max_unpacked_bytes=0, max_files=3)

    assert not target.exists()


def test_a_bundle_with_as_many_members_as_the_limit_is_extracted(
    tmp_path: Path, target: Path
) -> None:
    _extract(_bundle(tmp_path, *FOUR_MEMBERS), target, max_unpacked_bytes=0, max_files=4)

    assert {path.name for path in target.iterdir()} == {"sub", "link.rego", "copy.rego"}


UNLISTED_FOLDERS = {
    # 3 folders and a file
    "one deep file": [_file("a/b/c/policy.rego")],
    # "b/.." leads back to "a", and extracting the file makes "b" all the same.
    "a path that leads back": [_file("a/b/../c/policy.rego")],
    # 2 folders and 2 files
    "files that share their folders": [_file("a/b/policy.rego"), _file("a/./b/data.json")],
    # "a" counts once, though it is made for the file and listed after it.
    "a folder listed after its file": [
        _file("a/b/policy.rego"),
        _entry("./a/", tarfile.DIRTYPE),
        _entry("link.rego", tarfile.SYMTYPE, "a/b/policy.rego"),
    ],
    "a folder listed twice": [
        _entry("a", tarfile.DIRTYPE),
        _entry("a", tarfile.DIRTYPE),
        _entry("a", tarfile.DIRTYPE),
        _file("a/policy.rego"),
    ],
}


@pytest.mark.parametrize("members", UNLISTED_FOLDERS.values(), ids=UNLISTED_FOLDERS)
def test_the_folders_on_a_files_path_count_whether_the_bundle_lists_them_or_not(
    tmp_path: Path, target: Path, members: list[Member]
) -> None:
    """Each bundle makes 4 files, folders and links, or lists as many."""
    bundle = _bundle(tmp_path, *members)

    with pytest.raises(BundleOverLimitError, match="POLICY_BUNDLE_MAX_FILES"):
        _extract(bundle, target, max_unpacked_bytes=0, max_files=3)
    assert not target.exists()

    _extract(bundle, target, max_unpacked_bytes=0, max_files=4)
    assert list(target.rglob("policy.rego"))


def test_limits_of_zero_take_any_bundle(tmp_path: Path, target: Path) -> None:
    info, content = _file("policy.rego")
    info.pax_headers = {"comment": "x" * (2 * MIB)}
    bundle = _bundle(tmp_path, (info, content), _file("data.json", bytes(MIB)))

    _extract(bundle, target, max_unpacked_bytes=0, max_files=0)

    assert (target / "policy.rego").read_bytes() == content
    assert (target / "data.json").stat().st_size == MIB
