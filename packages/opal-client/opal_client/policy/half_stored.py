"""What policy bundles that were not stored whole may have left in the policy store."""

from pathlib import Path

from opal_common.schemas.policy import DeletedFiles, PolicyBundle


class HalfStoredBundles:
    """The files of the bundles that failed since the policy store last took a whole one.

    The store writes a bundle file by file. After one that failed, the store holds each file of it
    as the store's version has it, or as the bundle does. A diff from that version does not name
    the files that the newest commit has as the version does, so it would leave them as the failed
    bundle had them: every file of a commit that was reverted.
    """

    def __init__(self) -> None:
        #: The directories the bundles were fetched for.
        self.directories: list[str] = []
        self._policies: set[Path] = set()
        self._data: set[Path] = set()

    def __bool__(self) -> bool:
        """Whether there are any: each was fetched for a directory or more."""
        return bool(self.directories)

    def add(self, bundle: PolicyBundle, directories: list[str]) -> None:
        """Notes a bundle, fetched for the directories, before the store writes it."""
        policies, data = _files(bundle)
        self._policies |= policies
        self._data |= data
        self.directories = list(dict.fromkeys([*self.directories, *directories]))

    def clear(self) -> None:
        """Forgets them all, when the store took a whole bundle."""
        self.directories = []
        self._policies = set()
        self._data = set()

    def covered_by(self, diff: PolicyBundle) -> bool:
        """Whether the diff names every one of the files."""
        policies, data = _files(diff)
        return self._policies <= policies and self._data <= data

    def add_left_out(self, diff: PolicyBundle, full: PolicyBundle) -> PolicyBundle:
        """Adds the files the diff does not name, as the full bundle of the same commit has them.

        Returns:
            The diff, which also deletes those of the files that are not in the full bundle.
        """
        diff_policies, diff_data = _files(diff)
        full_policies, full_data = _files(full)
        policies, data = self._policies - diff_policies, self._data - diff_data
        deleted = diff.deleted_files or DeletedFiles()
        return PolicyBundle(
            manifest=full.manifest,
            hash=diff.hash,
            old_hash=diff.old_hash,
            data_modules=[
                *diff.data_modules,
                *(module for module in full.data_modules if Path(module.path) in data),
            ],
            policy_modules=[
                *diff.policy_modules,
                *(module for module in full.policy_modules if Path(module.path) in policies),
            ],
            deleted_files=DeletedFiles(
                data_modules=[*deleted.data_modules, *sorted(data - full_data)],
                policy_modules=[*deleted.policy_modules, *sorted(policies - full_policies)],
            ),
        )


def _files(bundle: PolicyBundle) -> tuple[set[Path], set[Path]]:
    """The policy files and the data files that a bundle writes or deletes."""
    deleted = bundle.deleted_files or DeletedFiles()
    policies = {Path(module.path) for module in bundle.policy_modules}
    data = {Path(module.path) for module in bundle.data_modules}
    return policies.union(deleted.policy_modules), data.union(deleted.data_modules)
