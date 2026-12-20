"""What the data files of the policy repo put in OPA, and what to write when they change.

A PUT to OPA's data API replaces everything under its path. The data of a ``data.json`` goes under
the path of its folder, where it may not be alone: the data files of deeper folders go there too,
and so may data updates. So the client keeps the files it stored, and which data among theirs
others wrote since, and writes only what a bundle changes in the files.
"""

import json
from itertools import chain
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from urllib.parse import quote, unquote

from opal_client.logger import logger
from opal_client.utils import policy_store_json
from opal_common.git_utils.bundle_utils import BundleUtils
from opal_common.logging_utils.errors import describe_error

if TYPE_CHECKING:
    from collections.abc import Iterator

    from opal_common.schemas.policy import DataModule, PolicyBundle

type DataPath = tuple[str, ...]

#: The text of each data file, by the path of its folder.
type _Files = dict[DataPath, str]

#: There is nothing at a path (None is JSON's null).
ABSENT: Final = object()


class DataChange(NamedTuple):
    """A value to write at a path of OPA's data, or ABSENT to remove what is there.

    With ``only_if_absent`` the value is an empty object that others may have data in, so it is
    written only where OPA has nothing.
    """

    path: DataPath
    value: object
    only_if_absent: bool = False

    def as_patch_action(self) -> dict[str, Any]:
        """The change as an action of a PATCH of OPA's whole data."""
        # OPA percent-decodes the path too, which a JSON pointer does not ask for
        keys = (key.replace("%", "%25").replace("~", "~0").replace("/", "~1") for key in self.path)
        path = "".join(f"/{key}" for key in keys)
        if self.value is ABSENT:
            return {"op": "remove", "path": path}
        return {"op": "add", "path": path, "value": self.value}


class DataFilesUpdate(NamedTuple):
    """What a bundle changes in the data files at a path and under it.

    ``document`` is all that its files have there, and ABSENT when they have nothing.
    """

    path: DataPath
    document: object
    changes: list[DataChange]

    @property
    def replaces_all(self) -> bool:
        """Whether the one change is to put the document in place of all that is at the path."""
        if not self.changes:
            return False
        first = self.changes[0]
        return first.path == self.path and not first.only_if_absent

    def value_at(self, path: DataPath) -> object:
        """What the bundle's files have at ``path``, which is the update's or under it."""
        return _value_at(self.document, path[len(self.path) :])


def wrap_root_list(data: object) -> object:
    """OPA's root document must be an object, so a list is put in one."""
    if not isinstance(data, list):
        return data
    logger.warning(
        "OPAL client was instructed to put a list on OPA's root document. In OPA the "
        "root document must be an object so the original value was wrapped."
    )
    return {"items": data}


def data_url_path(path: DataPath) -> str:
    """The path as it follows ``/v1/data`` in a URL, and "" for the root."""
    return "".join(f"/{quote(key, safe='')}" for key in path)


def parse_data_path(path: str) -> DataPath:
    """The keys that a path of OPA's data API names. OPA percent-decodes each of them."""
    return tuple(unquote(key) for key in path.split("/") if key)


def parse_action_path(path: str, action_path: str) -> DataPath:
    """The keys that an action of a PATCH to ``path`` names, as OPA reads them."""
    keys = parse_data_path(f"{path}/{action_path}")
    return tuple(key.replace("~1", "/").replace("~0", "~") for key in keys)


class _Region:
    """A part of OPA's data: whether the data files wrote it last, and where under it others did.

    ``parts`` holds only the keys under which something differs from the region itself.
    """

    __slots__ = ("by_files", "parts")

    def __init__(self, *, by_files: bool) -> None:
        self.by_files = by_files
        self.parts: dict[str, _Region] = {}

    def part(self, key: str) -> _Region:
        return self.parts.get(key) or _Region(by_files=self.by_files)

    def at(self, path: DataPath) -> _Region:
        region = self
        for key in path:
            region = region.part(key)
        return region

    def write(self, path: DataPath, *, by_files: bool) -> None:
        """Notes who wrote everything that is at ``path`` now."""
        if not path:
            self.by_files = by_files
            self.parts.clear()
            return
        part = self.part(path[0])
        part.write(path[1:], by_files=by_files)
        if part.parts or part.by_files != self.by_files:
            self.parts[path[0]] = part
        else:
            self.parts.pop(path[0], None)


class StoredDataFiles:
    """The data files that OPA has, and where others wrote among their data.

    ``take`` notes a bundle before it is written, ``data_stored`` that its data files were, and
    ``bundle_stored`` that its policies were too.
    """

    def __init__(self) -> None:
        # The files of the last bundle that was stored whole, which the next diff starts from
        self._files: _Files = {}
        # The files that OPA may have, the newest last. A write that failed may have been made, or
        # a part of it, so those of before it are kept until one succeeds. Empty before any bundle.
        self._versions: list[_Files] = []
        # Whether the newest are from a full bundle: all of them are written again
        self._full = False
        # The folders that a data file is in or under
        self._folders: set[DataPath] = set()
        self._data = _Region(by_files=True)

    def take(self, bundle: PolicyBundle) -> list[DataPath]:
        """Notes the data files of a bundle that is about to be written.

        Returns:
            The paths to write, with ``changes_at`` each. None of them is under another.
        """
        self._full = bundle.old_hash is None
        files = {} if self._full else dict(self._files)
        for folder in BundleUtils.sorted_data_modules_to_delete(bundle):
            files.pop(_file_path(str(folder)), None)
        for module in BundleUtils.sorted_data_modules_to_load(bundle):
            path = _file_path(module.path)
            if _is_json(module, path, bundle.hash):
                files[path] = module.data
            elif path in self._files:
                files[path] = self._files[path]
        older = [version for version in self._versions or [{}] if version != files]
        changed = {
            path
            for version in older
            for path in version.keys() | files.keys()
            if version.get(path) != files.get(path)
        }
        if self._full:
            changed.update(files)
        self._versions = [*older, files]
        self._folders = {
            path[:end]
            for version in self._versions
            for path in version
            for end in range(len(path) + 1)
        }
        return sorted(
            path for path in changed if not any(path[:end] in changed for end in range(len(path)))
        )

    def changes_at(self, path: DataPath) -> DataFilesUpdate:
        """What to write at ``path`` and under it, for the files that ``take`` noted last."""
        *older, files = self._versions
        document = _document_at(files, path)
        olds = [_document_at(version, path) for version in older]
        if self._full:
            # OPA may have lost its data since, as it does when it restarts
            olds.append(ABSENT)
        changes = _changes(path, olds, document, self._data.at(path))
        return DataFilesUpdate(path, document, list(changes))

    def data_stored(self) -> None:
        """Notes that OPA has the data files that ``take`` noted last, and no others."""
        self._versions = self._versions[-1:]

    def bundle_stored(self) -> None:
        """Notes that the next diff starts from the bundle that ``take`` noted last."""
        self._files = self._versions[-1]

    def files_wrote(self, path: DataPath) -> None:
        """Notes that all data at ``path`` is what the data files have there."""
        self._data.write(path, by_files=True)

    def others_wrote(self, path: DataPath) -> None:
        """Notes that a data update wrote at ``path``, or removed what was there.

        Data updates may write to any number of paths. Once a bundle has told where data files
        are, the outermost folder that has none above it, in it or under it stands for the path.
        """
        if self._versions:
            for end in range(len(path)):
                folder = path[:end]
                if any(folder in version for version in self._versions):
                    break
                if folder not in self._folders:
                    path = folder
                    break
        self._data.write(path, by_files=False)


def _file_path(folder: str) -> DataPath:
    """The path of a data file's data: its folder in the repo, which is "." for the repo's root."""
    return PurePosixPath(folder.lstrip("/")).parts


def _is_json(module: DataModule, path: DataPath, commit_hash: str) -> bool:
    try:
        json.loads(module.data)
    except json.JSONDecodeError as e:
        logger.warning(
            "bundle contains non-json data module: {module_path}",
            err=describe_error(e),
            module_path=f"/{'/'.join(path)}",
            bundle_hash=commit_hash,
        )
        return False
    return True


def _load(path: DataPath, text: str) -> object:
    """A data file's data as OPA is sent it."""
    data = policy_store_json(json.loads(text))
    return data if path else wrap_root_list(data)


def _document_at(files: _Files, path: DataPath) -> object:
    """What the files have at ``path``, as if the outer folders' were written first."""
    ends = range(len(path), -1, -1)
    above = next((path[:end] for end in ends if path[:end] in files), None)
    document: object = ABSENT
    if above is not None:
        document = _value_at(_load(above, files[above]), path[len(above) :])
    below = (file for file in files if len(file) > len(path) and file[: len(path)] == path)
    for file in sorted(below, key=len):
        document = _with_value(document, file[len(path) :], _load(file, files[file]))
    return document


def _value_at(document: object, path: DataPath) -> object:
    for key in path:
        if not isinstance(document, dict) or key not in document:
            return ABSENT
        document = document[key]
    return document


def _with_value(document: object, path: DataPath, value: object) -> dict[str, Any]:
    """Puts ``value`` at ``path`` of the document, in objects that replace any other value."""
    root: dict[str, Any] = document if isinstance(document, dict) else {}
    parent = root
    for key in path[:-1]:
        if not isinstance(parent.get(key), dict):
            parent[key] = {}
        parent = parent[key]
    parent[path[-1]] = value
    return root


def _is_same(old: object, new: object) -> bool:
    """Whether two values are the same JSON. In Python, 1 == True."""
    return old is not ABSENT and (
        json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True)
    )


def _changes(
    path: DataPath, olds: list[object], new: object, data: _Region
) -> Iterator[DataChange]:
    """What to write for the files' value at ``path`` to go from any of ``olds`` to ``new``.

    Where others wrote under the path, or wrote what is there now, the value is compared key by
    key, so that only the keys that differ are written. Of what is gone from the files, only what
    the files wrote last is removed.
    """
    is_gone = new is ABSENT
    is_shared = bool(data.parts) or not data.by_files
    # OPA's API cannot name an empty key, and a URL cannot name what is under "." or ".."
    if (
        is_shared
        and path[-1:] not in {(".",), ("..",)}
        and (
            (isinstance(new, dict) and "" not in new)
            or (is_gone and any(isinstance(old, dict) for old in olds))
        )
    ):
        if new == {} and not all(isinstance(old, dict) for old in olds):
            yield DataChange(path, new, only_if_absent=True)
        members = [value if isinstance(value, dict) else {} for value in (*olds, new)]
        for key in dict.fromkeys(chain.from_iterable(members)):
            if key:
                *old_values, new_value = [value.get(key, ABSENT) for value in members]
                yield from _changes((*path, key), old_values, new_value, data.part(key))
    elif is_gone:
        if data.by_files and any(old is not ABSENT for old in olds):
            yield DataChange(path, ABSENT)
    elif not all(_is_same(old, new) for old in olds):
        yield DataChange(path, new)
