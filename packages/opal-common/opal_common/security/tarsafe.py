# This file is a copy of tarsafe by Andrew Scott MIT license https://github.com/beatsbears/tarsafe
import os
import tarfile


class TarSafe(tarfile.TarFile):
    """A safe subclass of the TarFile class for interacting with tar files."""

    @classmethod
    def open(
        cls, name=None, mode="r", fileobj=None, bufsize=tarfile.RECORDSIZE, **kwargs
    ):
        return super().open(name, mode, fileobj, bufsize, **kwargs)

    def extract(
        self, member, path="", set_attrs=True, *, numeric_owner=False, filter="data"
    ):
        """Override the parent extract method and add safety checks.

        Extracts with tarfile's ``data`` filter, Python 3.14's default,
        passed here so that the extraction never depends on the default.
        """
        self._safetar_check(path)
        super().extract(
            member,
            path,
            set_attrs=set_attrs,
            numeric_owner=numeric_owner,
            filter=filter,
        )

    def extractall(self, path=".", members=None, numeric_owner=False, *, filter="data"):
        """Override the parent extractall method and add safety checks.

        Extracts with tarfile's ``data`` filter, as extract does.
        """
        self._safetar_check(path)
        super().extractall(path, members, numeric_owner=numeric_owner, filter=filter)

    def _safetar_check(self, path):
        """Refuses the archive, before anything of it is written, when a member
        or a link's target is outside ``path``, the folder it is extracted
        into, or when a member is a device."""
        directory = os.path.realpath(path)
        for tarinfo in self:
            if not self._is_inside(directory, tarinfo.name):
                raise TarSafeException(
                    f"Attempted directory traversal for member: {tarinfo.name}"
                )
            if self._is_unsafe_symlink(directory, tarinfo):
                raise TarSafeException(
                    f"Attempted directory traversal via symlink for member: {tarinfo.linkname}"
                )
            if self._is_unsafe_link(directory, tarinfo):
                raise TarSafeException(
                    f"Attempted directory traversal via link for member: {tarinfo.linkname}"
                )
            if self._is_device(tarinfo):
                raise TarSafeException("tarfile returns true for isblk() or ischr()")

    @staticmethod
    def _is_inside(directory, name):
        """Whether ``name``, relative to ``directory`` (or absolute), is
        ``directory`` or a path below it."""
        resolved = os.path.realpath(os.path.join(directory, name))
        return os.path.commonpath([directory, resolved]) == directory

    def _is_unsafe_symlink(self, directory, tarinfo):
        """A symlink's target is relative to the folder of the symlink."""
        if not tarinfo.issym():
            return False
        target = os.path.join(os.path.dirname(tarinfo.name), tarinfo.linkname)
        return not self._is_inside(directory, target)

    def _is_unsafe_link(self, directory, tarinfo):
        """A hard link's target is relative to the folder extracted into."""
        return tarinfo.islnk() and not self._is_inside(directory, tarinfo.linkname)

    def _is_device(self, tarinfo):
        return tarinfo.ischr() or tarinfo.isblk()


class TarSafeException(Exception):
    pass


open = TarSafe.open
