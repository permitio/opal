"""The data entries that were not saved, and the newer ones that must outlive them.

An entry that is fetched again later must leave the policy store as if it had been saved when
it came, before the entries that came after it. So the updater keeps, in the order they came:

- each entry to fetch again;
- each newer entry that is in the store already, but whose data an older entry to fetch again
  will overwrite: its *replay*. It is written once more, right after that older entry.

A newer PUT that covers all an older entry writes replaces that entry, which is then not
fetched again. A PATCH may add to what is there, so it is right only when it is applied once to
the data that came before it: it is applied at once only when the older entries it overlaps are
documents that will replace all it changes, and else waits for them.

The caller holds the lock of an entry's path when it passes the entry here, so entries that
overlap come one at a time.
"""

from bisect import insort
from dataclasses import dataclass, field
from itertools import count
from typing import TYPE_CHECKING
from urllib.parse import unquote

from opal_client.data.dst_path import normalize_data_path
from opal_common.schemas.store import JSONPatchAction

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from opal_common.schemas.data import DataSourceEntry, DataUpdate

#: How many entries, replays included, are kept before the updater loads all data sources again
#: instead. Entries can hold their data, and a long outage can bring any number of them.
MAX_PENDING_ENTRIES = 500

type _Path = tuple[str, ...]


def _segments(path: str) -> _Path:
    """The segments of a policy store path, percent-decoded as the store does."""
    return tuple(unquote(segment) for segment in path.split("/") if segment)


def _patched_path(base: _Path, pointer: str) -> _Path:
    """The part of the store that a patch action at the JSON pointer can change."""
    segments = [
        segment.replace("~1", "/").replace("~0", "~") for segment in pointer.split("/") if segment
    ]
    # an item added to a list, or removed from it, moves the items after it
    if segments and (segments[-1] == "-" or segments[-1].isdigit()):
        segments.pop()
    return (*base, *segments)


def _covers(path: _Path, other: _Path) -> bool:
    """Whether ``path`` is ``other``, or a parent of it."""
    return other[: len(path)] == path


def _cover_all(paths: Sequence[_Path], others: Sequence[_Path]) -> bool:
    return all(any(_covers(path, other) for path in paths) for other in others)


def _overlap(paths: Sequence[_Path], others: Sequence[_Path]) -> bool:
    return any(_covers(path, other) or _covers(other, path) for path in paths for other in others)


@dataclass(eq=False, kw_only=True)
class PendingEntry:
    """An entry of an update, from its first attempt until it is saved, replaced or given up."""

    entry: DataSourceEntry
    # the update it came in, with no other entry
    update: DataUpdate
    # its place among the entries, in the order they came
    order: int
    # the load of the data sources configuration it came in, if it came in one
    config_load: int | None = None
    # whether a document for the data root is saved key by key (OPAL_SPLIT_ROOT_DATA)
    split_root_data: bool = False
    # whether the store had it, or refused it, already
    replay: bool = False
    saved: bool = False
    # whether the log says that it is fetched again
    announced: bool = False
    retries: int = 0
    # when to fetch it again, on the event loop's clock
    due: float = 0.0
    path: _Path = field(init=False)
    #: The parts of the store it can change.
    writes: tuple[_Path, ...] = field(init=False)

    def __post_init__(self) -> None:
        """Reads the paths from the entry."""
        self.path = _segments(normalize_data_path(self.entry.dst_path))
        self.writes = (self.path,)
        data = self.entry.data
        if self.is_patch and isinstance(data, list):
            # a PATCH entry takes no data but patch actions
            actions = [action for action in data if isinstance(action, JSONPatchAction)]
            self.writes = tuple(
                _patched_path(self.path, pointer)
                for action in actions
                for pointer in (action.path, action.from_field)
                if pointer is not None
            )

    @property
    def is_patch(self) -> bool:
        """Whether the entry changes a part of what is in the store."""
        return self.entry.save_method != "PUT"

    @property
    def replaced_paths(self) -> tuple[_Path, ...]:
        """The paths that hold nothing older once the entry is saved, as far as is known now."""
        split = self.split_root_data and not self.path
        return () if self.is_patch or split else (self.path,)

    def replaces(self, other: PendingEntry) -> bool:
        """Whether nothing that ``other`` writes is left once this entry is saved after it."""
        return _cover_all(self.replaced_paths, other.writes)

    def same_fetch_as(self, other: PendingEntry) -> bool:
        """Whether both fetch one source to one path: a periodic entry's runs do."""
        mine, others = self.entry, other.entry
        return (
            mine.data is None
            and others.data is None
            and self.path == other.path
            and (mine.url, mine.config, mine.save_method)
            == (others.url, others.config, others.save_method)
        )


class PendingEntries:
    """The entries to fetch again, and the replays to write after them, in the order they came."""

    def __init__(self) -> None:
        self._items: list[PendingEntry] = []
        self._orders = count()
        # how many data sources configurations were loaded
        self.config_load = 0

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, item: PendingEntry) -> bool:
        return item in self._items

    @property
    def too_many(self) -> bool:
        """Whether more entries are kept than may be."""
        return len(self._items) > MAX_PENDING_ENTRIES

    def ready(self) -> list[PendingEntry]:
        """The entries that can be fetched again: all but the replays and those that wait."""
        return [item for item in self._items if not item.replay and not self.must_wait(item)]

    def must_wait(self, item: PendingEntry) -> bool:
        """Whether ``item`` can only be applied once an older entry is saved.

        A PATCH must, when it overlaps another PATCH that is still to be applied, or a PUT
        that is still to be written, or written again, and does not replace all it changes.
        """
        if not item.is_patch:
            return False
        for older in self._older_overlapping(item, item.writes):
            if older.is_patch and older.replay:
                continue
            if not older.replaces(item):
                return True
        return False

    def replays_after(self, item: PendingEntry) -> list[PendingEntry]:
        """The replays to write after ``item``, in order.

        They are those that overlap it, or overlap another of them.
        """
        rewritten = [item]
        for newer in self._items:
            if (
                newer.replay
                and newer.order > item.order
                and any(_overlap(older.writes, newer.writes) for older in rewritten)
            ):
                rewritten.append(newer)
        return rewritten[1:]

    def keep(self, item: PendingEntry) -> list[PendingEntry]:
        """Keeps an entry that was not saved, to be fetched again.

        Returns:
            The older entries it replaces, which are not fetched again.
        """
        # An older replay stays: until item is saved, its data is the newest in the store.
        replaced = [
            older
            for older in self._older(item)
            if not older.replay and (older.same_fetch_as(item) or item.replaces(older))
        ]
        for older in replaced:
            if older.same_fetch_as(item):
                item.retries, item.announced = older.retries, older.announced
        item.replay = False
        self._add(item)
        self._remove(replaced)
        return replaced

    def settle(self, item: PendingEntry, replaced_paths: Iterable[str] = ()) -> list[PendingEntry]:
        """Notes that the store has ``item``, or refused it for good.

        It is kept as a replay while an older entry that it overlaps is kept, and else not.

        Args:
            item: the entry.
            replaced_paths: the store's paths it was written to in place of what they held.

        Returns:
            The older entries it replaces, which are not fetched again.
        """
        written = [_segments(path) for path in replaced_paths]
        replaced = [
            older
            for older in self._older(item)
            if (written and _cover_all(written, older.writes))
            or (item.saved and older.same_fetch_as(item))
        ]
        self._remove(replaced)
        item.retries = 0
        if any(self._older_overlapping(item, written or item.writes)):
            item.replay = True
            self._add(item)
        else:
            self.discard(item)
        return [older for older in replaced if not older.replay]

    def discard(self, item: PendingEntry) -> None:
        """Forgets ``item``."""
        if item in self._items:
            self._remove([item])

    def next_order(self) -> int:
        """The order of an entry that comes now: after all that came before it."""
        return next(self._orders)

    def start_config_load(self) -> int:
        """Forgets the entries never saved of the data sources configurations loaded before.

        Returns:
            The number of the load that replaces them.
        """
        self.config_load += 1
        self._remove(
            [
                item
                for item in self._items
                if item.config_load is not None and not item.replay and not item.saved
            ]
        )
        return self.config_load

    def clear(self) -> None:
        """Forgets every entry."""
        self._items = []

    def _older(self, item: PendingEntry) -> Iterator[PendingEntry]:
        return (older for older in self._items if older.order < item.order)

    def _older_overlapping(
        self, item: PendingEntry, writes: Sequence[_Path]
    ) -> Iterator[PendingEntry]:
        return (older for older in self._older(item) if _overlap(older.writes, writes))

    def _add(self, item: PendingEntry) -> None:
        if item not in self._items:
            insort(self._items, item, key=lambda kept: kept.order)

    def _remove(self, items: Sequence[PendingEntry]) -> None:
        """Forgets ``items``, and the replays that no entry will overwrite any more."""
        if not items:
            return
        kept: list[PendingEntry] = []
        for item in self._items:
            if item in items:
                continue
            if item.replay and not any(_overlap(older.writes, item.writes) for older in kept):
                continue
            kept.append(item)
        self._items = kept
