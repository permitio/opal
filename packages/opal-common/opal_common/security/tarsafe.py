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
        self._safetar_check(path, self.getmembers())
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
        members = self.getmembers() if members is None else list(members)
        self._safetar_check(path, members)
        super().extractall(path, members, numeric_owner=numeric_owner, filter=filter)

    def _safetar_check(self, path, extracted):
        """Refuses the archive, before anything of it is written, when a member
        or a link's target is outside ``path``, the folder it is extracted
        into, when a member is a device, or when a hard link among
        ``extracted`` has another target than a regular file extracted before
        it."""
        self._check_hard_links(extracted)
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

    def _check_hard_links(self, extracted):
        """Refuses a hard link whose target is not a regular file extracted
        before it.

        The tarfile module extracts a hard link by linking to its
        target's path or, when nothing is there, by extracting the
        target member at the link's path: a link, or a member left out,
        would land there past the checks made at its own path. The
        target is the last member before the link whose normalized name
        is the link's target, as tarfile finds it.
        """
        extracted_ids = {id(member) for member in extracted}
        last_by_name = {}
        for tarinfo in self.getmembers():
            if tarinfo.islnk() and id(tarinfo) in extracted_ids:
                target = last_by_name.get(os.path.normpath(tarinfo.linkname))
                if (
                    target is None
                    or not target.isreg()
                    or id(target) not in extracted_ids
                ):
                    raise TarSafeException(
                        "Hard link to a member that is not a regular file "
                        f"extracted before it: {tarinfo.name}"
                    )
            last_by_name[os.path.normpath(tarinfo.name)] = tarinfo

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
