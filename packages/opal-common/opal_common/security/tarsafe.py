# This file is a copy of tarsafe by Andrew Scott MIT license https://github.com/beatsbears/tarsafe
import os
import posixpath
import tarfile
from collections.abc import Callable, Iterable
from typing import Literal, override

type _Path = str | bytes | os.PathLike[str] | os.PathLike[bytes]
type _TarFilter = (
    Literal["fully_trusted", "tar", "data"]
    | Callable[[tarfile.TarInfo, str], tarfile.TarInfo | None]
)


class TarSafe(tarfile.TarFile):
    """A safe subclass of the TarFile class for interacting with tar files."""

    @override
    def next(self) -> tarfile.TarInfo | None:
        """The next member, its name and a hard link's target without their leading slashes.

        So each name is the one that is written, below the folder extracted into, for every
        check: ``opa build`` names the files of its bundles from ``/``. GNU tar does the same.
        """
        member = super().next()
        if member is not None:
            member.name = member.name.lstrip("/")
            if member.islnk():
                member.linkname = member.linkname.lstrip("/")
        return member

    @override
    def extract(
        self,
        member: str | tarfile.TarInfo,
        path: _Path = "",
        set_attrs: bool = True,
        *,
        numeric_owner: bool = False,
        filter: _TarFilter | None = "data",
    ) -> None:
        """Override the parent extract method and add safety checks.

        Extracts with tarfile's ``data`` filter, Python 3.14's default,
        passed here so that the extraction never depends on the default.
        """
        self._safetar_check(path, self.getmembers())
        super().extract(
            member,
            path,
            set_attrs=set_attrs,
            numeric_owner=numeric_owner,
            filter=filter,
        )

    @override
    def extractall(
        self,
        path: _Path = ".",
        members: Iterable[tarfile.TarInfo] | None = None,
        numeric_owner: bool = False,
        *,
        filter: _TarFilter | None = "data",
    ) -> None:
        """Override the parent extractall method and add safety checks.

        Extracts with tarfile's ``data`` filter, as extract does.
        """
        members = self.getmembers() if members is None else list(members)
        self._safetar_check(path, members)
        super().extractall(  # noqa: S202  # the members passed _safetar_check above
            path, members, numeric_owner=numeric_owner, filter=filter
        )

    def _safetar_check(self, path: _Path, extracted: list[tarfile.TarInfo]) -> None:
        """Refuses the archive, before anything of it is written, when unsafe.

        That is, when a member or a link's target is outside ``path``, the
        folder it is extracted into, when a member is a device, or when a hard
        link among ``extracted`` has another target than a regular file
        extracted before it, or when the path of a member among ``extracted``
        goes through a symlink among them.
        """
        self._check_symlink_paths(extracted)
        self._check_hard_links(extracted)
        directory = os.path.realpath(os.fsdecode(path))
        for tarinfo in self:
            if not self._is_inside(directory, tarinfo.name):
                msg = f"Attempted directory traversal for member: {tarinfo.name!r}"
                raise TarSafeError(msg)
            if self._is_unsafe_symlink(directory, tarinfo):
                msg = f"Attempted directory traversal via symlink for member: {tarinfo.linkname!r}"
                raise TarSafeError(msg)
            if self._is_unsafe_link(directory, tarinfo):
                msg = f"Attempted directory traversal via link for member: {tarinfo.linkname!r}"
                raise TarSafeError(msg)
            if self._is_device(tarinfo):
                msg = "tarfile returns true for isblk() or ischr()"
                raise TarSafeError(msg)

    def _check_symlink_paths(self, extracted: list[tarfile.TarInfo]) -> None:
        """Refuses a member among ``extracted`` whose path goes through a symlink among them.

        It does so wherever the symlink points. The other checks read each
        member's path as folders: through a symlink, the path lands where the
        symlink points, which a chain of symlinks can take out of the folder
        in ways a check of the names does not see (the data filter of Python
        3.11.4-3.11.12 and 3.12.0-3.12.10 does not either). Names are
        compared in any letter case, as a file system that ignores case reads
        them.
        """
        symlinks = {
            posixpath.normpath(tarinfo.name).casefold() for tarinfo in extracted if tarinfo.issym()
        }
        if not symlinks:
            return
        for tarinfo in extracted:
            parts = [part for part in tarinfo.name.split("/") if part not in ("", ".")]
            for end in range(1, len(parts)):
                folder = posixpath.normpath("/".join(parts[:end])).casefold()
                if folder in symlinks:
                    msg = f"Member whose path goes through a symlink: {tarinfo.name!r}"
                    raise TarSafeError(msg)

    def _check_hard_links(self, extracted: list[tarfile.TarInfo]) -> None:
        """Refuses a hard link whose target is not a regular file extracted before it.

        The tarfile module extracts a hard link by linking to its
        target's path or, when nothing is there, by extracting the
        target member at the link's path: a link, or a member left out,
        would land there past the checks made at its own path. The
        target is the last member before the link whose normalized name
        is the link's target, as tarfile finds it.
        """
        extracted_ids = {id(member) for member in extracted}
        last_by_name: dict[str, tarfile.TarInfo] = {}
        for tarinfo in self.getmembers():
            if tarinfo.islnk() and id(tarinfo) in extracted_ids:
                target = last_by_name.get(os.path.normpath(tarinfo.linkname))
                if target is None or not target.isreg() or id(target) not in extracted_ids:
                    msg = (
                        "Hard link to a member that is not a regular file "
                        f"extracted before it: {tarinfo.name!r}"
                    )
                    raise TarSafeError(msg)
            last_by_name[os.path.normpath(tarinfo.name)] = tarinfo

    @staticmethod
    def _is_inside(directory: str, name: str) -> bool:
        """Whether ``name``, relative to ``directory`` (or absolute), is in ``directory``.

        That is, ``directory`` itself or a path below it.
        """
        # os.path keeps a trailing slash of the name that pathlib would drop.
        resolved = os.path.realpath(os.path.join(directory, name))  # noqa: PTH118  # see above
        return os.path.commonpath([directory, resolved]) == directory

    def _is_unsafe_symlink(self, directory: str, tarinfo: tarfile.TarInfo) -> bool:
        """A symlink's target is relative to the folder of the symlink."""
        if not tarinfo.issym():
            return False
        # os.path reads a name with a trailing slash as a folder; pathlib drops the slash.
        folder = os.path.dirname(tarinfo.name)  # noqa: PTH120  # see above
        target = os.path.join(folder, tarinfo.linkname)  # noqa: PTH118  # see above
        return not self._is_inside(directory, target)

    def _is_unsafe_link(self, directory: str, tarinfo: tarfile.TarInfo) -> bool:
        """A hard link's target is relative to the folder extracted into."""
        return tarinfo.islnk() and not self._is_inside(directory, tarinfo.linkname)

    def _is_device(self, tarinfo: tarfile.TarInfo) -> bool:
        """Whether ``tarinfo`` is a character or block device."""
        return tarinfo.ischr() or tarinfo.isblk()


class TarSafeError(Exception):
    """An archive TarSafe refuses to extract."""


open = TarSafe.open  # noqa: A001  # mirrors tarfile.open, as the tarsafe module it copies does
