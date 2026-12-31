"""Sets of data source entries, for a data sources configuration with thousands of them."""

from collections import Counter
from collections.abc import Iterable, Iterator, MutableSet
from contextlib import suppress
from typing import override

from opal_client.data.dst_path import normalize_data_path
from opal_client.policy_store.data_files import DataPath, parse_data_path
from opal_common.schemas.data import DataSourceEntry
from opal_common.synchronization._path_index import path_prefixes


class EntrySet(MutableSet[DataSourceEntry]):
    """Entries that differ in what they say.

    An entry has no hash, as its config is a dict. So one is compared only with those of the
    same url and path: to compare each entry of a large configuration with each other one would
    hold up the event loop for seconds.
    """

    def __init__(self, entries: Iterable[DataSourceEntry] = ()) -> None:
        """Makes a set of the entries, of which each is in it once."""
        self._alike: dict[tuple[str, str, str], list[DataSourceEntry]] = {}
        for entry in entries:
            self.add(entry)

    @override
    def __contains__(self, entry: object) -> bool:
        """Whether an entry that says the same is in the set."""
        return isinstance(entry, DataSourceEntry) and entry in self._alike.get(_key(entry), ())

    @override
    def __iter__(self) -> Iterator[DataSourceEntry]:
        """The entries."""
        for alike in self._alike.values():
            yield from alike

    @override
    def __len__(self) -> int:
        """How many entries there are."""
        return sum(len(alike) for alike in self._alike.values())

    def __bool__(self) -> bool:
        """Whether there is any entry."""
        return bool(self._alike)

    @override
    def add(self, value: DataSourceEntry) -> None:
        """Adds an entry, unless one that says the same is there."""
        if value not in self:
            self._alike.setdefault(_key(value), []).append(value)

    @override
    def discard(self, value: DataSourceEntry) -> None:
        """Takes out the entry that says the same, if there is one."""
        if value in self:
            alike = self._alike[_key(value)]
            alike.remove(value)
            if not alike:
                del self._alike[_key(value)]


def with_data_of_their_own(entries: EntrySet) -> EntrySet:
    """Those of the entries whose data no other one writes: at their path, above it or under it.

    One whose path is refused is not among them, and writes nothing.
    """
    paths: list[tuple[DataSourceEntry, DataPath]] = []
    for entry in entries:
        with suppress(ValueError):
            paths.append((entry, parse_data_path(normalize_data_path(entry.dst_path))))
    at = Counter(path for _, path in paths)
    above = {prefix for path in at for prefix in path_prefixes(path) if prefix != path}
    return EntrySet(
        entry
        for entry, path in paths
        if path not in above and sum(at[prefix] for prefix in path_prefixes(path)) == 1
    )


def _key(entry: DataSourceEntry) -> tuple[str, str, str]:
    return entry.url, entry.dst_path, entry.save_method
