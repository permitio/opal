"""What the data files of the policy repo put in OPA, and what to write when they change.

A PUT to OPA's data API replaces everything under its path. The data of a ``data.json`` goes under
the path of its folder, where it may not be alone: the data files of deeper folders go there too,
and so may data updates. So the client keeps the files it stored, and which data among theirs
others wrote since, and writes only what a bundle changes in the files.
"""

import json
from copy import deepcopy
from itertools import chain
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from urllib.parse import quote, unquote

from opal_client.logger import logger
from opal_client.utils import policy_store_json
from opal_common.git_utils.bundle_utils import BundleUtils
from opal_common.logging_utils.errors import describe_error

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from opal_common.schemas.policy import PolicyBundle

type DataPath = tuple[str, ...]

#: There is nothing at a path (None is JSON's null).
ABSENT: Final = object()


class DataFile(NamedTuple):
    """The text of a data file, and the keys of the object in it."""

    text: str
    keys: frozenset[str]


#: The data files, by the path of their folder.
type _Files = dict[DataPath, DataFile]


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
    """What a bundle makes of the data files' data at a path and under it.

    ``document`` is all that its files have there, and ``olds`` are what OPA may have of them now.
    Each is ABSENT where there is nothing.
    """

    path: DataPath
    olds: list[object]
    document: object

    @property
    def is_new(self) -> bool:
        """Whether OPA may not have had the files, so that it may have anything in their place."""
        return any(old is ABSENT for old in self.olds)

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
        # The folders that a data file is in or under
        self._folders: set[DataPath] = set()
        self._data = _Region(by_files=True)

    def take(
        self, bundle: PolicyBundle, bundle_files: dict[DataPath, DataFile | None]
    ) -> Iterator[DataFilesUpdate]:
        """Notes the data files of a bundle that is about to be written.

        Args:
            bundle: The bundle.
            bundle_files: What ``read_data_files`` returned for it.

        Returns:
            What to write, with ``changes`` each. Getting the next one parses its files, which
            takes long for large ones. No update's path is under another's.
        """
        is_full = bundle.old_hash is None
        files = {} if is_full else dict(self._files)
        for folder in BundleUtils.sorted_data_modules_to_delete(bundle):
            files.pop(_file_path(str(folder)), None)
        for path, file in bundle_files.items():
            if file is not None:
                files[path] = file
            elif path in self._files:
                files[path] = self._files[path]
        older = [version for version in self._versions if version != files]
        if files and {} not in older and (is_full or not self._versions):
            # OPA may have lost its data since, as it does when it restarts
            older.insert(0, {})
        changed = {
            path
            for version in older
            for path in version.keys() | files.keys()
            if version.get(path) != files.get(path)
        }
        self._versions = [*older, files]
        self._folders = {
            path[:end]
            for version in self._versions
            for path in version
            for end in range(len(path) + 1)
        }
        outermost = sorted(
            path for path in changed if not any(path[:end] in changed for end in range(len(path)))
        )
        return _updates(outermost, self._versions)

    def changes(
        self,
        update: DataFilesUpdate,
        keys: dict[str, Any],
        present: Mapping[DataPath, frozenset[str]],
    ) -> list[DataChange]:
        """What to write for an update, where others may have written under its path.

        Args:
            update: The update.
            keys: For a new one, the keys that OPA has at its path, and under each key those that
                it has there, as far as ``has_unknown_keys`` asks for them.
            present: The keys that OPA has in some folders at the update's path or under it, as
                far as ``folders_to_ask`` asks for them. A key that OPA lacks there, and that the
                files did not have before, is written whole.
        """
        olds = [*update.olds, keys] if keys else update.olds
        data = self._data.at(update.path)
        return list(_changes(update.path, olds, update.document, data, present))

    def folders_to_ask(
        self, update: DataFilesUpdate, found: Mapping[DataPath, Iterable[str]] | None
    ) -> list[DataPath]:
        """The folders whose keys in OPA tell which objects of the files to write whole.

        Those are where ``changes`` would write an object that is new there value by value, which
        OPA refuses when it lacks the object too, as it then lacks the folder of each value.

        Args:
            update: The update.
            found: The keys that OPA has in the folders asked last, or None before any.

        Returns:
            The update's path, or folders that OPA has in those asked last.
        """
        if found is None:
            candidates = [update.path]
        else:
            candidates = [(*folder, key) for folder, keys in found.items() for key in keys]
        folders = []
        for folder in candidates:
            under = folder[len(update.path) :]
            olds = [_value_at(old, under) for old in update.olds]
            new = update.value_at(folder)
            if _writes_new_objects_by_value(folder, olds, new, self._data.at(folder)):
                folders.append(folder)
        return folders

    def has_unknown_keys(self, path: DataPath) -> bool:
        """Whether data of before the client started may be at ``path``, next to that of others.

        Where no others wrote, the files' data is written whole, and replaces it.
        """
        data = self._data.at(path)
        return data.by_files and bool(data.parts)

    def may_be_absent(self, update: DataFilesUpdate) -> bool:
        """Whether OPA may have nothing at an update's path, as others wrote there or above it."""
        return (
            update.is_new
            and isinstance(update.document, dict)
            and not self._data.at(update.path).by_files
        )

    def may_be_lost(self, update: DataFilesUpdate) -> None:
        """Notes that OPA may have none of the files, so that all of them are written again."""
        if not update.is_new:
            update.olds.append(ABSENT)
            self._versions.insert(0, {})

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
        """Notes that a data update wrote at ``path``.

        Data updates may write to any number of paths. While it is known which files OPA has, the
        outermost part of the path where they have no data stands for all of it.
        """
        if len(self._versions) == 1:
            files = self._versions[0]
            for end, key in enumerate(path):
                if path[:end] in files and key in files[path[:end]].keys:
                    break
                if path[: end + 1] not in self._folders:
                    path = path[: end + 1]
                    break
        self._data.write(path, by_files=False)


def _file_path(folder: str) -> DataPath:
    """The path of a data file's data: its folder in the repo, which is "." for the repo's root."""
    return PurePosixPath(folder.lstrip("/")).parts


def read_data_files(bundle: PolicyBundle) -> dict[DataPath, DataFile | None]:
    """A bundle's data files by the path of their data, None for one that is not JSON.

    It parses them, which takes long for large ones.
    """
    files: dict[DataPath, DataFile | None] = {}
    for module in bundle.data_modules:
        path = _file_path(module.path)
        text = module.data
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            logger.warning(
                "bundle contains non-json data module: {module_path}",
                err=describe_error(e),
                module_path=f"/{'/'.join(path)}",
                bundle_hash=bundle.hash,
            )
            files[path] = None
            continue
        if not path and isinstance(data, list):
            data = wrap_root_list(data)
            text = json.dumps(data)
        files[path] = DataFile(text, frozenset(data if isinstance(data, dict) else ()))
    return files


def _load(file: DataFile) -> object:
    """A data file's data as OPA is sent it."""
    return policy_store_json(json.loads(file.text))


def _updates(paths: list[DataPath], versions: list[_Files]) -> Iterator[DataFilesUpdate]:
    """What to write at each path, from any of the older versions to the last one."""
    # The last outer file that was parsed, since many paths in a row may be under it. It is the
    # same in all versions: otherwise its path would be the one to write.
    outer: dict[DataPath, object] = {}
    for path in paths:
        *olds, document = [_document_at(files, path, outer) for files in versions]
        yield DataFilesUpdate(path, olds, document)


def _document_at(files: _Files, path: DataPath, outer: dict[DataPath, object]) -> object:
    """What the files have at ``path``, as if the outer folders' were written first."""
    document: object = ABSENT
    if path in files:
        document = _load(files[path])
    else:
        ends = range(len(path) - 1, -1, -1)
        above = next((path[:end] for end in ends if path[:end] in files), None)
        if above is not None:
            if above not in outer:
                outer.clear()
                outer[above] = _load(files[above])
            document = _value_at(outer[above], path[len(above) :])
            if isinstance(document, dict):
                document = deepcopy(document)
    below = (file for file in files if len(file) > len(path) and file[: len(path)] == path)
    for file in sorted(below, key=len):
        document = _with_value(document, file[len(path) :], _load(files[file]))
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
    """Whether two values are the same JSON."""
    # in Python, 1 == True
    return old == new and json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True)


def _is_by_keys(path: DataPath, olds: list[object], new: object, data: _Region) -> bool:
    """Whether ``_changes`` compares the values at ``path`` key by key.

    It does where others wrote under the path, or wrote what is there now. OPA's API cannot name
    an empty key, and a URL cannot name what is under "." or "..".
    """
    return (
        (bool(data.parts) or not data.by_files)
        and path[-1:] not in {(".",), ("..",)}
        and (
            (isinstance(new, dict) and "" not in new)
            or (new is ABSENT and any(isinstance(old, dict) for old in olds))
        )
    )


def _writes_new_objects_by_value(
    path: DataPath, olds: list[object], new: object, data: _Region
) -> bool:
    """Whether ``_changes`` would write value by value an object under ``path`` that no old has."""
    if not isinstance(new, dict) or not _is_by_keys(path, olds, new, data):
        return False
    members = [old for old in olds if isinstance(old, dict)]
    return any(
        all(key not in old for old in members)
        and _is_by_keys((*path, key), [], value, data.part(key))
        for key, value in new.items()
    )


def _changes(
    path: DataPath,
    olds: list[object],
    new: object,
    data: _Region,
    present: Mapping[DataPath, frozenset[str]],
) -> Iterator[DataChange]:
    """What to write for the files' value at ``path`` to go from any of ``olds`` to ``new``.

    Where others wrote under the path, or wrote what is there now, the value is compared key by
    key, so that only the keys that differ are written. A key that no old value has is written
    whole where ``present`` shows that OPA lacks it, since nobody else has data in it. Of what is
    gone from the files, only what the files wrote last is removed.
    """
    is_gone = new is ABSENT
    is_shared = bool(data.parts) or not data.by_files
    if _is_by_keys(path, olds, new, data):
        if new == {} and not all(isinstance(old, dict) for old in olds):
            yield DataChange(path, new, only_if_absent=True)
        in_opa = present.get(path)
        members = [value if isinstance(value, dict) else {} for value in (*olds, new)]
        for key in dict.fromkeys(chain.from_iterable(members)):
            if key:
                *old_values, new_value = [value.get(key, ABSENT) for value in members]
                if (
                    in_opa is not None
                    and key not in in_opa
                    and all(old is ABSENT for old in old_values)
                ):
                    yield DataChange((*path, key), new_value)
                else:
                    yield from _changes(
                        (*path, key), old_values, new_value, data.part(key), present
                    )
    elif is_gone:
        if data.by_files and any(old is not ABSENT for old in olds):
            yield DataChange(path, ABSENT)
    elif not all(_is_same(old, new) for old in olds):
        if is_shared and isinstance(new, dict):
            logger.warning(
                "A data file replaces what data updates wrote at {path}: OPA's API cannot write "
                'next to it a key that is "", or that is under a key "." or ".."',
                path=f"/{'/'.join(path)}",
            )
        yield DataChange(path, new)
