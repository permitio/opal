"""The limits on what a policy bundle, a .tar.gz archive, unpacks to.

Reading the headers of a compressed archive decompresses all of it, and tarfile keeps what each
header holds in memory. So the limits are checked header by header, before the archive is read
any further, and before anything is extracted.
"""

import gzip
import io
import os
import sys
import tarfile  # noqa: TC003  # inspect.signature evaluates annotations
from pathlib import Path  # noqa: TC003  # inspect.signature evaluates annotations
from typing import cast, override

from opal_common.security.tarsafe import TarSafeError

#: The most a bundle unpacks to unless told otherwise: 4 GiB, and 100,000 files.
DEFAULT_MAX_UNPACKED_BYTES = 4 * 1024**3
DEFAULT_MAX_FILES = 100_000

#: The most bytes of headers that are read for one member. It is also the memory that the headers
#: of all members may take, with more for each member read: an ordinary one takes up to 2.5 KiB,
#: and one with large extended attributes may take more.
_HEADER_BYTES = 1024**2
_HEADER_BYTES_PER_MEMBER = 4 * 1024
#: About what tarfile keeps for each piece of a sparse file: two numbers, their pair and its place
#: in a list.
_SPARSE_PIECE_BYTES = 150

#: The folders in a folder, by name.
type _Folders = dict[str, _Folders]


class BundleOverLimitError(TarSafeError):
    """A policy bundle over a limit; the text says which, and names its setting."""


class LimitedBundle(gzip.GzipFile):
    """The tar archive inside a policy bundle, for ``TarSafe.open(fileobj=..., mode="r:")``.

    Until ``read_members`` has read every header, a read or a seek that passes
    ``max_unpacked_bytes`` raises BundleOverLimitError, as do headers that are far larger, or
    take far more memory, than their files need.

    Args:
        path (Path): the bundle, a .tar.gz file.
        max_unpacked_bytes (int): the most the tar archive may hold, and the most its files may
            take once extracted. 0 sets no limit, on the headers either.
        max_files (int): the most members the archive may have, and the most files, folders and
            links that extracting it may make: each folder on a member's path is made, listed in
            the archive or not. 0 sets no limit.
    """

    def __init__(self, path: Path, max_unpacked_bytes: int, max_files: int) -> None:
        super().__init__(path, "rb")
        self._max_unpacked_bytes = max_unpacked_bytes
        self._max_files = max_files
        self._member_header_bytes = 0
        self._made = 0
        self._folders: _Folders = {}
        self._reading_headers = True

    @override
    def read(self, size: int | None = -1) -> bytes:
        # tarfile asks for the size that a header gives; nothing is read for one over a limit.
        if self._reading_headers and size is not None:
            self._member_header_bytes += size
            self._check_headers(self._member_header_bytes, _HEADER_BYTES)
            self._check_unpacked_bytes(self.tell() + size)
        return super().read(size)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        # tarfile seeks past a file's content, all of which a seek decompresses.
        if self._reading_headers and whence == io.SEEK_SET:
            self._check_unpacked_bytes(offset)
        return super().seek(offset, whence)

    def read_members(self, tar_file: tarfile.TarFile) -> list[tarfile.TarInfo]:
        """Reads the headers of ``tar_file``, opened from this file, and lifts the limits.

        Raises:
            BundleOverLimitError: the bundle is over a limit; nothing past the limit was read.
        """
        unpacked_bytes = 0
        header_memory = 0
        bytes_by_name: dict[str, int] = {}
        for count, member in enumerate(tar_file, start=1):
            self._member_header_bytes = 0
            # Each member gets its own copy of the records of the archive's global headers.
            header_memory += _header_memory(member)
            self._check_headers(header_memory, _HEADER_BYTES + count * _HEADER_BYTES_PER_MEMBER)
            # tarfile has read them into the member's attributes, and needs them no more.
            member.pax_headers = {}
            self._check_files(count)
            self._count_made(member)
            if member.islnk():
                # tarfile copies the file where it cannot link to it, and git reads each link.
                member_bytes = bytes_by_name.get(os.path.normpath(member.linkname), 0)
            else:
                member_bytes = _extracted_bytes(member)
            bytes_by_name[os.path.normpath(member.name)] = member_bytes
            unpacked_bytes += member_bytes
            self._check_unpacked_bytes(unpacked_bytes)
        self._reading_headers = False
        return tar_file.getmembers()

    def _check_unpacked_bytes(self, unpacked_bytes: int) -> None:
        limit = self._max_unpacked_bytes
        if limit and unpacked_bytes > limit:
            msg = f"unpacks to over {limit} bytes (POLICY_BUNDLE_MAX_UNPACKED_BYTES)"
            raise BundleOverLimitError(msg)

    def _check_files(self, files: int) -> None:
        if self._max_files and files > self._max_files:
            msg = f"holds over {self._max_files} files, folders and links (POLICY_BUNDLE_MAX_FILES)"
            raise BundleOverLimitError(msg)

    def _count_made(self, member: tarfile.TarInfo) -> None:
        """Counts what extracting ``member`` makes: itself, and each folder not made before it."""
        if not self._max_files:
            return
        folders = member.name.split("/")
        if not member.isdir():
            folders.pop()
            self._made += 1
        path = [self._folders]
        for name in folders:
            if name == ".." and len(path) > 1:
                path.pop()
            elif name not in ("", ".", ".."):
                if name not in path[-1]:
                    path[-1][name] = {}
                    self._made += 1
                    self._check_files(self._made)
                path.append(path[-1][name])
        self._check_files(self._made)

    def _check_headers(self, header_bytes: int, limit: int) -> None:
        if self._max_unpacked_bytes and header_bytes > limit:
            msg = (
                "has tar headers far larger than its files need "
                "(POLICY_BUNDLE_MAX_UNPACKED_BYTES=0 turns this check off)"
            )
            raise BundleOverLimitError(msg)


def _header_memory(member: tarfile.TarInfo) -> int:
    """About how many bytes the parts of ``member``'s header that can be large take in memory."""
    records = member.pax_headers
    texts = (member.name, member.linkname, member.uname, member.gname, *records, *records.values())
    pieces = len(member.sparse or ())
    return sum(map(sys.getsizeof, texts)) + pieces * _SPARSE_PIECE_BYTES


def _extracted_bytes(member: tarfile.TarInfo) -> int:
    """The most that extracting ``member`` reads or writes.

    The header of a sparse file gives its size and, apart from it, the pieces to write: where
    each one goes, and how long it is.
    """
    # typeshed has bytes for these pairs.
    pieces = cast("list[tuple[int, int]]", member.sparse or [])
    largest = max(member.size, 0)
    written = 0
    for offset, length in pieces:
        written += max(length, 0)
        largest = max(largest, written, offset + length)
    return largest
