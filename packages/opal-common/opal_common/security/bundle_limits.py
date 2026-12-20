"""The limits on what a policy bundle, a .tar.gz archive, unpacks to.

Reading the headers of a compressed archive decompresses all of it, and tarfile keeps what each
header holds in memory. So the limits are checked header by header, before the archive is read
any further, and before anything is extracted.
"""

import gzip
import io
import os
import tarfile  # noqa: TC003  # inspect.signature evaluates annotations
from pathlib import Path  # noqa: TC003  # inspect.signature evaluates annotations
from typing import cast, override

from opal_common.security.tarsafe import TarSafeError

#: The most a bundle unpacks to unless told otherwise: 4 GiB, and 100,000 files.
DEFAULT_MAX_UNPACKED_BYTES = 4 * 1024**3
DEFAULT_MAX_FILES = 100_000

#: The bytes of headers a bundle may hold, and how many more for each member read. The headers of
#: an ordinary member take up to 2 KiB; one with large extended attributes may take more.
_HEADER_BYTES = 1024**2
_HEADER_BYTES_PER_MEMBER = 4 * 1024


class BundleOverLimitError(TarSafeError):
    """A policy bundle over a limit; the text says which, and names its setting."""


class LimitedBundle(gzip.GzipFile):
    """The tar archive inside a policy bundle, for ``TarSafe.open(fileobj=..., mode="r:")``.

    Until ``read_members`` has read every header, a read or a seek that passes
    ``max_unpacked_bytes`` raises BundleOverLimitError, as do headers that hold far more than
    their files need.

    Args:
        path (Path): the bundle, a .tar.gz file.
        max_unpacked_bytes (int): the most the tar archive may hold, and the most its files may
            take once extracted. 0 sets no limit, on the headers either.
        max_files (int): the most members the archive may have: files, folders and links. 0 sets
            no limit.
    """

    def __init__(self, path: Path, max_unpacked_bytes: int, max_files: int) -> None:
        super().__init__(path, "rb")
        self._max_unpacked_bytes = max_unpacked_bytes
        self._max_files = max_files
        self._header_bytes_left = _HEADER_BYTES
        self._reading_headers = True

    @override
    def read(self, size: int | None = -1) -> bytes:
        # tarfile asks for the size that a header gives; nothing is read for one over a limit.
        if self._reading_headers and size is not None:
            self._count_header_bytes(size)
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
        bytes_by_name: dict[str, int] = {}
        for count, member in enumerate(tar_file, start=1):
            if self._max_files and count > self._max_files:
                msg = (
                    f"holds over {self._max_files} files, folders and links "
                    "(POLICY_BUNDLE_MAX_FILES)"
                )
                raise BundleOverLimitError(msg)
            if member.islnk():
                # tarfile copies the file where it cannot link to it, and git reads each link.
                member_bytes = bytes_by_name.get(os.path.normpath(member.linkname), 0)
            else:
                member_bytes = _extracted_bytes(member)
            bytes_by_name[os.path.normpath(member.name)] = member_bytes
            unpacked_bytes += member_bytes
            self._check_unpacked_bytes(unpacked_bytes)
            # Each member gets its own copy of the records of the archive's global headers.
            records = sum(len(key) + len(value) for key, value in member.pax_headers.items())
            self._count_header_bytes(records - _HEADER_BYTES_PER_MEMBER)
        self._reading_headers = False
        return tar_file.getmembers()

    def _check_unpacked_bytes(self, unpacked_bytes: int) -> None:
        limit = self._max_unpacked_bytes
        if limit and unpacked_bytes > limit:
            msg = f"unpacks to over {limit} bytes (POLICY_BUNDLE_MAX_UNPACKED_BYTES)"
            raise BundleOverLimitError(msg)

    def _count_header_bytes(self, header_bytes: int) -> None:
        self._header_bytes_left -= header_bytes
        if self._max_unpacked_bytes and self._header_bytes_left < 0:
            msg = (
                "has tar headers far larger than its files need "
                "(POLICY_BUNDLE_MAX_UNPACKED_BYTES=0 turns this check off)"
            )
            raise BundleOverLimitError(msg)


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
