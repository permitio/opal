"""The data entries that were not saved yet, and the newer data that they must not undo.

The policy store must end as if each entry had been saved when it came, and must never show an
older value after a newer one. So:

- An entry that was not saved is *late*, until it is saved, until newer data that was saved
  replaces all it writes, or until the client gives it up. It gives up no entry of the data
  sources configuration for the time or the room it takes, as no update would bring it.
- A newer entry is saved at once. While an older one that is late could undo it, its data is kept,
  and put into what the older one writes before that is written: see ``Write.merged``.
- Only a patch waits, for an older patch of the same data that is late. It may add to a list, or
  remove an item by its place, which is right only in the order the patches came. It waits until
  ten minutes after the older one came, if that cannot be fetched or the store refuses it: what
  it lacks may never come.
- A patch of data that the store lacks may have come before the data files of the first policy.
  It is late too, until they are stored, and is given up if it is refused after that.
- Each entry of an update takes its place in the order when the update comes, and *waits for its
  turn* until the entries of the update before it were tried. Meanwhile it counts as one that is
  not saved yet, so that an entry of a later update that is saved first is not undone by it. A
  patch also waits until the turn of an older patch of the same data is over, as it would for one
  that is late. So it does for an older document whose fetch is slow, if the store lacks what it
  changes; if not, it goes ahead.
- Of the entries that wait with one document to fetch for one path, the newest is fetched and
  saved in the turn of the oldest, and replaces the others: see
  ``PendingEntries.newest_to_fetch_for``. A burst of updates of one object is one fetch then.
  A patch between them, or data that came with its update, keeps its turn, and so does what came
  after it.
- Two entries of the same data may be fetched at once, when the first fetch is slow. Which of them
  has the newer data is not known then, so the newer entry is written first, and its data is put
  into the older one: see ``PendingEntries.newer_fetches``. If its fetch takes too long to wait
  for, the older one is written after all, and the newer one is fetched again: see
  ``PendingEntries.outdate_fetches``.

The caller holds the lock of an entry's path while it writes the entry, so writes that overlap
come one at a time.
"""

import asyncio
import json
from bisect import bisect_left, insort
from collections import Counter
from dataclasses import dataclass, field
from itertools import count
from typing import TYPE_CHECKING, Any, NamedTuple

from opal_client.data.dst_path import normalize_data_path
from opal_client.policy_store.data_files import (
    ABSENT,
    DataPath,
    parse_action_path,
    parse_data_path,
    wrap_root_list,
)
from opal_client.utils import policy_store_json
from opal_common.synchronization._path_index import PathIndex, path_prefixes

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from opal_common.schemas.data import (
        DataEntryReport,
        DataSourceEntry,
        DataUpdate,
        JsonableValue,
    )

#: How many entries may be late at once, besides those of the data sources configuration, which
#: are as many as it has. Each may hold its data, and a long outage can bring any number.
MAX_LATE_ENTRIES = 1000
#: How much data, as JSON, is kept for entries that are late: newer data, and their own, but for
#: those of the data sources configuration.
MAX_KEPT_BYTES = 32 * 1024 * 1024
# how many times as much there may be before an entry whose data is here is given up: it may
# have waited for a source that was given up, and need no more than the time to be saved
_FETCHED_FACTOR = 2

# what a saved entry that is kept takes besides its data, about
_WRITE_BYTES = 2000


class _Change(NamedTuple):
    """A change of the store's data: ``put``, or the operation of a patch action."""

    op: str
    path: DataPath
    value: Any = None


class Write:
    """What an entry writes, and which parts of the store's data that changes."""

    def __init__(self, entry: DataSourceEntry, order: int, *, split_root_data: bool) -> None:
        """Reads the paths from the entry, and from its data when that came with it.

        Args:
            entry: the entry.
            order: its place among the entries, in the order they came.
            split_root_data: whether a document for the data root is saved key by key
                (OPAL_SPLIT_ROOT_DATA).
        """
        self.order = order
        self.is_patch = entry.save_method != "PUT"
        self._path = normalize_data_path(entry.dst_path)
        self._base = parse_data_path(self._path)
        self._is_split = split_root_data and not self._base
        self._replaces_root = not (self._base or split_root_data or self.is_patch)
        #: Whether to write it twice leaves the store as to write it once does.
        self.is_repeatable = not self.is_patch
        #: Its data as JSON, when that is kept.
        self.text: str | None = None
        #: The older entries that are late and could undo it.
        self.older: set[PendingEntry] = set()
        # the index that has its entry at its paths, while that is late or waits for its turn
        self._index: PathIndex[PendingEntry] | None = None
        if entry.data is None or not self.know(entry.data):
            self._set_unknown_paths()

    def know(self, data: object) -> bool:
        """Notes what of the store's data the entry's ``data`` changes.

        Returns:
            Whether that can be told. It cannot when the data of a patch is not a patch, which
            the store refuses.
        """
        try:
            changes = list(self._changes(data))
        except KeyError, TypeError:
            return False
        if not self.is_patch:
            paths = [change.path for change in changes]
            self._set_paths(paths, paths)
            return True
        # an item added to a list, or removed from it, moves the items after it
        lists = [change.path[:-1] for change in changes if _may_be_an_item(change.path)]
        keys = [change.path for change in changes if not _may_be_an_item(change.path)]
        self._set_paths([*lists, *keys], keys)
        self.is_repeatable = not lists and all(change.op != "remove" for change in changes)
        return True

    def hold(self, data: object) -> None:
        """Keeps the entry's ``data``."""
        self.know(data)
        self.text = json.dumps(data, default=_as_json)

    def overlaps(self, other: Write) -> bool:
        """Whether both change the same data, or one changes a part of what the other does."""
        return not (self.paths.isdisjoint(other.prefixes) and other.paths.isdisjoint(self.prefixes))

    def replaces(self, other: Write) -> bool:
        """Whether nothing that ``other`` writes is left once this is written after it."""
        # the first part is quick, and answers for most
        return not self.replaced_paths.isdisjoint(other.prefixes) and all(
            any(prefix in self.replaced_paths for prefix in path_prefixes(path))
            for path in other.paths
        )

    def is_same_document_as(self, other: Write) -> bool:
        """Whether both write one whole document to one path."""
        return not (self.is_patch or other.is_patch) and self._base == other._base

    def forget_data(self) -> None:
        """Forgets the entry's data, which is fetched anew: it may change other data then."""
        self.text = None
        self._set_unknown_paths()

    def merged(self, data: object, newer: Sequence[Write]) -> Any:  # noqa: ANN401  # any JSON
        """What to write for the store to end as if ``newer`` had been written after this.

        A change of ``newer`` that does not fit the data is left out, as the store would have
        refused it.

        Args:
            data: the entry's data. It is left as it is: it may be the update's own, which a
                retry writes again and the update's report carries.
            newer: what the store has already, in the order it came.

        Returns:
            The data to write in place of ``data``, and None when nothing of it is left.
        """
        text = self.text if self.text is not None else json.dumps(data, default=_as_json)
        data = json.loads(text)
        if self._replaces_root:
            data = wrap_root_list(data)
        parts = {
            path: merged
            for path, part in self._parts(data).items()
            if (merged := self._merged_part(path, part, newer)) is not ABSENT
        }
        if self._is_split and isinstance(data, dict):
            return {path.removeprefix("/"): part for path, part in parts.items()} or None
        return parts.get(self._path)

    def changes_around(self, path: DataPath) -> list[_Change]:
        """Its changes of what is at ``path``, above it or under it, from the data it keeps."""
        near = path in self.prefixes or any(prefix in self.paths for prefix in path_prefixes(path))
        if not near or self.text is None:
            return []
        return [
            change
            for change in self._changes(json.loads(self.text))
            if _covers(path, change.path) or _covers(change.path, path)
        ]

    def _set_unknown_paths(self) -> None:
        """Until its data is here, all at its path may change, and for all that is known stay."""
        self._set_paths([self._base], [] if self.is_patch or self._is_split else [self._base])

    def _set_paths(self, paths: Sequence[DataPath], replaced: Iterable[DataPath]) -> None:
        self.paths = frozenset(paths)
        self.prefixes = frozenset(prefix for path in paths for prefix in path_prefixes(path))
        # the paths that hold nothing older afterwards, as far as is known
        self.replaced_paths = frozenset(replaced)
        if self._index is not None:
            self._index.move(self.order, self)

    def _parts(self, data: object) -> dict[str, object]:
        """The data of each path that is written to with one request."""
        if self._is_split and isinstance(data, dict):
            return {f"/{key}": part for key, part in data.items() if parse_data_path(str(key))}
        return {self._path: data}

    def _changes(self, data: object) -> Iterator[_Change]:
        for path, part in self._parts(data).items():
            if not self.is_patch:
                yield _Change("put", parse_data_path(path), part)
            elif isinstance(part, list):
                yield from (_patch_change(path, action) for action in part)

    def _merged_part(self, path: str, part: object, newer: Sequence[Write]) -> object:
        """What to write at ``path`` in place of ``part``, or ABSENT for nothing."""
        if not self.is_patch:
            document = _merged(_Change("put", parse_data_path(path), part), newer)
            return ABSENT if document is None else document.value
        if not isinstance(part, list):
            return part
        actions = []
        for action in part:
            change = _patch_change(path, action)
            merged = _merged(change, newer)
            if merged is change:
                actions.append(action)
            elif merged is not None:
                actions.append({**action, "op": merged.op, "value": merged.value})
        return actions or ABSENT


def _covers(path: DataPath, other: DataPath) -> bool:
    """Whether ``path`` is ``other``, or above it."""
    return other[: len(path)] == path


def _may_be_an_item(path: DataPath) -> bool:
    """Whether a patch action's path may name an item of a list (``-`` is after its last one)."""
    return bool(path) and (path[-1] == "-" or path[-1].isdecimal())


def _as_json(value: object) -> object:
    """A value that is not JSON, as the client writes it to the policy store."""
    encoded = policy_store_json([value])
    return encoded[0] if isinstance(encoded, list) else None


def _patch_change(path: str, action: object) -> _Change:
    fields = action if isinstance(action, dict) else vars(action)
    return _Change(fields["op"], parse_action_path(path, fields["path"]), fields.get("value"))


def _merged(change: _Change, newer: Sequence[Write]) -> _Change | None:
    """The change to make when those of ``newer`` were made already, or None for no change."""
    later = [
        other
        for write in newer
        for other in write.changes_around(change.path)
        # two items added at the end of a list are two items
        if other.path != change.path or change.path[-1:] != ("-",)
    ]
    if any(_covers(other.path, change.path) for other in later):
        # the store has newer data there
        return None
    held = {} if change.op == "remove" else {"": change.value}
    for other in later:
        _apply(held, ("", *other.path[len(change.path) :]), other)
    if not held:
        return change
    return change._replace(op="add" if change.op == "remove" else change.op, value=held[""])


def _apply(held: dict[str, Any], path: DataPath, change: _Change) -> None:
    """Makes a change at ``path`` of the data that is held, if it fits.

    As in the store, a ``put`` makes the parents of its path, and a patch action does not.
    """
    *parents, name = path
    parent: Any = held
    for key in parents:
        child = _child(parent, key)
        if not isinstance(child, (dict, list)):
            if change.op != "put" or not isinstance(parent, dict):
                return
            child = parent[key] = {}
        parent = child
    if isinstance(parent, list):
        _change_item(parent, name, change)
    elif change.op == "remove":
        parent.pop(name, None)
    elif change.op != "replace" or name in parent:
        parent[name] = change.value


def _change_item(items: list[Any], name: str, change: _Change) -> None:
    is_added = change.op == "add"
    if is_added and name == "-":
        items.append(change.value)
    elif name.isdecimal() and int(name) < len(items) + is_added:
        index = int(name)
        # an added item takes no other's place
        items[index : index + (not is_added)] = [] if change.op == "remove" else [change.value]


def _child(parent: object, key: str) -> object:
    """What ``parent`` has at ``key``, or ABSENT."""
    if isinstance(parent, dict):
        return parent.get(key, ABSENT)
    if isinstance(parent, list) and key.isdecimal() and int(key) < len(parent):
        return parent[int(key)]
    return ABSENT


@dataclass(eq=False, kw_only=True)
class PendingEntry:
    """An entry of an update, from its turn until it is saved, replaced or given up."""

    entry: DataSourceEntry
    # the update it came in, with no other entry once this one is late
    update: DataUpdate
    write: Write
    # the load of the data sources configuration it came in, if it came in one
    config_load: int | None = None
    # whether a newer load of the configuration came before its turn was over, and ended it
    is_left_out: bool = False
    # for a patch, until when later ones wait for it, on the event loop's clock
    deadline: float | None = None
    # whether its last attempt failed at the store, and not at its source
    failed_at_store: bool = False
    # whether the store refused it
    refused: bool = False
    # whether it is a patch that waits for the store's first policy, which may bring what it lacks
    awaits_policy: bool = False
    # whether it was late before the store had that policy: it has waited for what it may lack
    was_late_before_policy: bool = False
    # when the last fetch of its data began, and when it ended, counted over all entries' fetches
    fetch_began: int = 0
    fetch_ended: int = 0
    # when it began, on the event loop's clock
    fetching_since: float = 0
    # set, and replaced, when that fetch ends, or begins again, and once its data is saved or
    # will not be
    fetch_changed: asyncio.Event = field(default_factory=asyncio.Event)
    # set when that data may be older than what the store has: the hash of the document that the
    # store has at its path, or "" when it has something else there
    outdated_by: str | None = None
    # whether that was so for an answer to it, or may be so for one that its source kept as its
    # early turn failed: its source is asked for a new one from then on
    asks_anew: bool = False
    # whether it is late and need not wait before it is fetched again: its source answers
    is_due: bool = False
    # set once the first report of its update was sent
    reported: asyncio.Event = field(default_factory=asyncio.Event)
    # set once no later patch waits for it
    passed: asyncio.Event = field(default_factory=asyncio.Event)
    # set when an older entry of the same data is late no more
    older_gone: asyncio.Event = field(default_factory=asyncio.Event)
    # whether it is being written to the store, once it is late: that is let end
    is_being_saved: bool = False
    # whether the log says that it is fetched again
    announced: bool = False
    retries: int = 0
    # saves it, once it is late
    task: asyncio.Task[object] | None = None
    # set when it is late no more
    gone: asyncio.Event = field(default_factory=asyncio.Event)
    # set once it no longer waits for its turn: it was saved, is late, or was forgotten
    turn_over: asyncio.Event = field(default_factory=asyncio.Event)
    # what came of its turn, if it had that early, in the turn of an older entry
    early_report: DataEntryReport | None = None

    @property
    def is_fetched(self) -> bool:
        """Whether its data is here: a document is fetched anew for each attempt to save it."""
        return self.entry.data is not None or (self.write.is_patch and self.write.text is not None)

    @property
    def data(self) -> JsonableValue | None:
        """Its data, if it is here."""
        if self.entry.data is not None or not self.is_fetched:
            return self.entry.data
        return json.loads(self.write.text or "")

    @property
    def time_limit(self) -> float | None:
        """Its deadline, while it keeps later patches waiting for more than the store."""
        is_stuck = self.refused or not self.is_fetched
        return self.deadline if is_stuck and not self.passed.is_set() else None

    @property
    def kept_bytes(self) -> int:
        """How much data the client keeps for it alone."""
        if self.config_load is not None or self.write.text is None:
            return 0
        return len(self.write.text)

    @property
    def was_answered(self) -> bool:
        """Whether its last fetch has ended with its data."""
        return self.fetch_ended > self.fetch_began

    def is_outdated(self, data_hash: str) -> bool:
        """Whether what was just fetched for it, with this hash, may be older than the store's data.

        Not when the store has the very same.
        """
        if self.outdated_by is None:
            return False
        return not self.outdated_by or self.outdated_by != data_hash

    def is_same_fetch_as(self, other: PendingEntry) -> bool:
        """Whether one of both can be dropped, since they fetch one document to one path.

        Two patches are two changes, also when they come from one url, but for the runs of one
        periodic entry.
        """
        return self.entry.data is None and (
            self.entry is other.entry or (not self.write.is_patch and self.entry == other.entry)
        )


def _is_waited_for(patch: PendingEntry) -> bool:
    """Whether later patches of the same data wait for it."""
    return not patch.passed.is_set()


def _order(item: PendingEntry) -> int:
    return item.write.order


class _NewerData:
    """The data that was saved before older entries that would undo it, kept until none is left."""

    def __init__(self) -> None:
        self._by_path = PathIndex[Write]()
        # what is kept for each of the older entries
        self._for: dict[PendingEntry, dict[Write, None]] = {}
        # for how many entries that wait for their turn each is kept
        self._waiting: dict[Write, int] = {}
        #: How much is kept for late entries alone.
        self.bytes_for_late = 0

    def kept_for(self, item: PendingEntry) -> list[Write]:
        """The data that ``item`` would undo, in order."""
        return sorted(self._for.get(item, ()), key=lambda write: write.order)

    def kept_for_late(self) -> list[Write]:
        """The data that is kept for late entries alone: it goes once they are given up."""
        return [write for write, waiting in self._waiting.items() if not waiting]

    def keep(self, write: Write, *, waiting: int) -> None:
        """Keeps what was saved while one of ``write.older``, its older entries, is left.

        It takes the place of the older data that it replaces.

        Args:
            write: what was saved.
            waiting: how many of its older entries wait for their turn.
        """
        for older in self._by_path.older_under(write.order, write.replaced_paths):
            if write.replaces(older):
                self._forget(older)
        self._by_path.add(write.order, write, write)
        for item in write.older:
            self._for.setdefault(item, {})[write] = None
        self._waiting[write] = waiting
        if not waiting:
            self.bytes_for_late += self._size(write)

    def turn_ended(self, item: PendingEntry) -> None:
        """Notes that ``item`` waits for its turn no more."""
        for write in self._for.get(item, ()):
            self._waiting[write] -= 1
            if not self._waiting[write]:
                self.bytes_for_late += self._size(write)

    def gone(self, item: PendingEntry) -> None:
        """Notes that ``item`` will undo nothing: it is not late, and does not wait for its turn."""
        for write in self._for.pop(item, {}):
            write.older.remove(item)
            if not write.older:
                self._forget(write)

    def _forget(self, write: Write) -> None:
        self._by_path.remove(write.order)
        for item in write.older:
            del self._for[item][write]
        if not self._waiting.pop(write):
            self.bytes_for_late -= self._size(write)

    @staticmethod
    def _size(write: Write) -> int:
        return len(write.text or "") + _WRITE_BYTES


class PendingEntries:
    """The entries that are late or wait for their turn, and the newer data kept for them."""

    def __init__(self) -> None:
        # both in the order they came
        self._late: list[PendingEntry] = []
        self._queued: dict[PendingEntry, None] = {}
        # all of them, by their order. A burst brings thousands of entries at once, and each asks
        # which older ones change the same data: that must not take a look at all the others
        self._patches = PathIndex[PendingEntry]()
        self._documents = PathIndex[PendingEntry]()
        self._newer_data = _NewerData()
        self._orders = count()
        # the fetches of these entries that may still be saved, by when they began
        self._fetches = PathIndex[PendingEntry]()
        self._moments = count(1)
        # how many data sources configurations were loaded
        self.config_load = 0

    def __len__(self) -> int:
        """How many entries are late."""
        return len(self._late)

    def __contains__(self, item: PendingEntry) -> bool:
        """Whether ``item`` is late or waits for its turn."""
        return item.write.order in self._index_of(item)

    def next_order(self) -> int:
        """The order of an entry that comes now: after all that came before it."""
        return next(self._orders)

    def queue(self, item: PendingEntry) -> None:
        """Has ``item``, whose order was just given, wait for its turn."""
        self._queued[item] = None
        self._list(item)

    def is_queued(self, item: PendingEntry) -> bool:
        """Whether ``item`` waits for its turn."""
        return item in self._queued

    def end_turns(self, *items: PendingEntry) -> None:
        """Forgets those of ``items`` that still wait for their turn, as their update ended."""
        self.drop(*(item for item in items if item in self._queued))

    def older_than(self, item: PendingEntry) -> list[PendingEntry]:
        """The entries not saved yet that came before ``item`` and change the same data, in order.

        They are the late ones, and those that wait for their turn.
        """
        write = item.write
        documents = self._documents.older(write.order, write)
        patches = self._patches.older(write.order, write)
        return sorted(documents + patches, key=_order)

    def queued_before(self, item: PendingEntry) -> list[PendingEntry]:
        """Those of the older entries of the same data that wait for their turn, in order."""
        return [older for older in self.older_than(item) if older in self._queued]

    def newest_to_fetch_for(self, item: PendingEntry) -> PendingEntry | None:
        """The entry to fetch and save in the turn of ``item``, as it then replaces that one.

        It is the newest that waits for its turn with the same document, from a url. It does not
        go before a patch of the same data, or before data that came with its update, whether
        those are late or wait for their turn: they are written in the order they came.

        Returns:
            None when there is none, or when ``item`` does not wait for its turn any more.
        """
        if item.entry.data is not None or item not in self._queued:
            return None

        def may_go_first(newer: PendingEntry) -> bool:
            return (
                newer.write.order > item.write.order
                and newer.write.is_same_document_as(item.write)
                and newer.entry.data is None
                and newer in self._queued
                # its own turn has begun, and its fetch is slow
                and not self.is_fetched_to_save(newer)
                # not so for a document whose root keys are saved one by one
                and newer.write.replaces(item.write)
            )

        newest = self._documents.newest(item.write, matches=may_go_first)
        if newest is None:
            return None
        for between in self.older_than(newest):
            is_newer = between.write.order > item.write.order
            if is_newer and (between.write.is_patch or between.entry.data is not None):
                return self._documents.newest(
                    item.write, before=between.write.order, matches=may_go_first
                )
        return newest

    def newer_than(self, item: PendingEntry) -> list[Write]:
        """The saved data that ``item`` would undo, in order."""
        return self._newer_data.kept_for(item)

    def patch_before(self, item: PendingEntry) -> PendingEntry | None:
        """The patch not saved yet that ``item``, a patch, must come after, if there is one."""
        if not item.write.is_patch:
            return None
        return self._patches.newest(item.write, before=item.write.order, matches=_is_waited_for)

    def keep(self, item: PendingEntry) -> bool:
        """Makes ``item`` late, unless a newer late entry makes the same fetch.

        Of two that make the same fetch only the newer one stays, which may have failed first: an
        entry of an earlier update can have its turn after one of a later update.

        Returns:
            Whether ``item`` is late. If not, it is forgotten.
        """
        same = next((late for late in self._late if item.is_same_fetch_as(late)), None)
        if same is not None and same.write.order > item.write.order:
            self.drop(item)
            return False
        self._end_turn(item)
        if same is not None:
            item.retries, item.announced = same.retries, same.announced
            self.drop(same)
        insort(self._late, item, key=_order)
        if item not in self:
            self._list(item)
        return True

    def begin_fetch(self, item: PendingEntry) -> None:
        """Notes that the data of ``item`` is fetched from now on."""
        self.forget_fetch(item)
        item.fetch_began = next(self._moments)
        item.fetching_since = asyncio.get_running_loop().time()
        item.outdated_by = None
        self._fetches.add(item.fetch_began, item, item.write)

    def end_fetch(self, item: PendingEntry) -> None:
        """Notes that the data of ``item`` is here: its source had it before now."""
        item.fetch_ended = next(self._moments)
        self._fetch_changed(item)

    def forget_fetch(self, item: PendingEntry) -> None:
        """Notes that what was last fetched for ``item`` will not be saved, or was."""
        if item.fetch_began in self._fetches:
            self._fetches.remove(item.fetch_began)
            self._fetch_changed(item)

    @staticmethod
    def _fetch_changed(item: PendingEntry) -> None:
        item.fetch_changed.set()
        item.fetch_changed = asyncio.Event()

    def is_fetched_to_save(self, item: PendingEntry) -> bool:
        """Whether what is fetched for ``item``, or was, may still be saved."""
        return item.fetch_began in self._fetches

    def other_fetches(self, item: PendingEntry) -> list[PendingEntry]:
        """The other entries of the same data that were fetched, or are, in a turn not over yet."""
        fetched = self._fetches.older(next(self._moments), item.write)
        return [other for other in fetched if other is not item and self.is_queued(other)]

    def newer_fetches(self, item: PendingEntry) -> list[PendingEntry]:
        """The newer entries of the same data whose fetch began before the one of ``item`` ended.

        Nothing tells which of two such answers the source made first, and a second fetch does
        not always: a source may answer the same request with the same data again. If the newer
        entry is written first, and its data is put into what ``item`` writes, the policy store
        shows no older value whichever it was.

        Two patches are written in the order they came.
        """
        return [
            newer
            for newer in self._fetches.older(item.fetch_ended, item.write)
            if newer.write.order > item.write.order
            and not (newer.write.is_patch and item.write.is_patch)
        ]

    def outdate_fetches(self, item: PendingEntry, data_hash: str) -> None:
        """Notes that ``item`` is about to be written, so that no older data is written after it.

        That is what a newer entry may have when its fetch began before the one of ``item`` had
        ended, and took too long to be written first (see newer_fetches). Such an entry is
        fetched again, unless it has the very document that is written now. Entries older than
        ``item`` need no new fetch, as its data is put into what they write.

        Args:
            item: the entry. It counts from before the write, which may fail after the store took
                the data, or a part of it.
            data_hash: the hash of what is written, or "" when that is not the entry's own data.
        """
        for newer in self._fetches.older(item.fetch_ended, item.write):
            if newer.write.order > item.write.order:
                is_same = newer.write.is_same_document_as(item.write)
                newer.outdated_by = data_hash if is_same else ""

    def prepare(self, item: PendingEntry, data: object) -> None:
        """Keeps the data that is about to be saved, if an older entry could undo it."""
        older = self.older_than(item)
        if older:
            item.write.know(data)
            if not all(item.write.replaces(late.write) for late in older):
                item.write.hold(data)

    def saved(self, item: PendingEntry) -> list[PendingEntry]:
        """Notes that the store has ``item``.

        Returns:
            The older entries that it replaces, which are no longer late or wait for their turn.
        """
        write = item.write
        older = self.older_than(item)
        replaced = [late for late in older if write.replaces(late.write)]
        self.drop(item, *replaced)
        write.older = set(older).difference(replaced)
        if write.older:
            waiting = sum(late in self._queued for late in write.older)
            self._newer_data.keep(write, waiting=waiting)
        return replaced

    def drop(self, *items: PendingEntry) -> None:
        """Forgets entries not saved yet, with the newer data no other needs, and ends their tasks.

        One that is being saved ends by itself: a document can take several requests, and the
        store must not be left with a half of it. One that waits for its turn has no task: its
        update skips it.
        """
        dropped = {item for item in items if item in self}
        if not dropped:
            return
        self._take_out(dropped)
        for item in dropped:
            item.gone.set()
            item.passed.set()
            if item.task is None or item.is_being_saved or item.task is asyncio.current_task():
                continue
            item.task.cancel()

    def make_newest(self, item: PendingEntry) -> None:
        """Has a late entry count as if it came now: nothing waits for it, or is kept for it."""
        self._take_out({item})
        item.write.order = self.next_order()
        if item.entry.data is None:
            # what it fetched may lack the newer data
            item.write.forget_data()
            item.outdated_by = ""
        item.refused = False
        item.passed.set()
        self._late.append(item)
        self._list(item)

    def _index_of(self, item: PendingEntry) -> PathIndex[PendingEntry]:
        return self._patches if item.write.is_patch else self._documents

    def _list(self, item: PendingEntry) -> None:
        index = self._index_of(item)
        index.add(item.write.order, item, item.write)
        item.write._index = index  # noqa: SLF001  # it moves the item when its paths change

    def _unlist(self, item: PendingEntry) -> None:
        self._index_of(item).remove(item.write.order)
        item.write._index = None  # noqa: SLF001  # see _list

    def _end_turn(self, item: PendingEntry) -> None:
        if item in self._queued:
            del self._queued[item]
            self._newer_data.turn_ended(item)
            item.turn_over.set()

    def _take_out(self, items: set[PendingEntry]) -> None:
        for item in items:
            if item in self._queued:
                self._end_turn(item)
            else:
                del self._late[bisect_left(self._late, item.write.order, key=_order)]
            self._unlist(item)
            self.forget_fetch(item)
            self._newer_data.gone(item)
        for late in self._late:
            if late.refused and any(
                item.write.order < late.write.order and item.write.overlaps(late.write)
                for item in items
            ):
                late.older_gone.set()

    def one_too_many(self) -> PendingEntry | None:
        """The entry that too much is kept for, when more is kept than may be.

        It is the oldest whose source did not answer. An entry whose data is here is named
        only when there is still far too much with no such source left.

        Newer data is not counted while an entry that waits for its turn needs it: giving up
        late entries would not free it, and that entry's update brings its turn soon.
        """
        counted = [late for late in self._late if late.config_load is None]
        kept_bytes = sum(late.kept_bytes for late in self._late) + self._newer_data.bytes_for_late
        candidates = counted if len(counted) > MAX_LATE_ENTRIES else []
        if kept_bytes > MAX_KEPT_BYTES:
            candidates = [*candidates, *self._late_with_data()]
        for late in candidates:
            if not late.is_fetched:
                return late
        is_far_too_much = (
            len(counted) > _FETCHED_FACTOR * MAX_LATE_ENTRIES
            or kept_bytes > _FETCHED_FACTOR * MAX_KEPT_BYTES
        )
        return candidates[0] if is_far_too_much and candidates else None

    def _late_with_data(self) -> list[PendingEntry]:
        """The late entries that data is kept for: their own, newer data, or later patches."""
        with_newer = {late for write in self._newer_data.kept_for_late() for late in write.older}
        waited_for = {self.patch_before(late) for late in self._late if late.kept_bytes}
        return [
            late
            for late in self._late
            if late.kept_bytes or late in with_newer or late in waited_for
        ]

    def start_config_load(
        self, entries: Sequence[DataSourceEntry], *, last_lost_load: int = 0
    ) -> int:
        """Forgets the entries of the data sources configurations loaded before not saved yet.

        One of an older load keeps its turn if the newer configuration has the same: the client
        loads all anew on each reconnect, and with a connection that is lost faster than a load
        takes, none would be saved. Of several older loads that have it, only the one that is
        nearest to saving it does, so that they do not all ask its source.

        Args:
            entries: the entries of the newer configuration.
            last_lost_load: the last load that began before the policy store lost its data. None
                of the entries up to it keeps its turn.

        Returns:
            The number of the load that replaces them.
        """
        self.config_load += 1
        of_older_loads = [item for item in self._queued if item.config_load is not None]
        goes_on = self._nearest_of_each(
            item
            for item in of_older_loads
            if (item.config_load or 0) > last_lost_load and item.entry in entries
        )
        left_out = [item for item in of_older_loads if item not in goes_on]
        for item in left_out:
            item.is_left_out = True
        self.drop(*left_out, *(item for item in self._late if item.config_load is not None))
        return self.config_load

    def _nearest_of_each(self, items: Iterable[PendingEntry]) -> list[PendingEntry]:
        """Of the items with the same entry, the one that is likely to be saved first.

        That is one whose fetch has begun, be it in its own turn or in that of an older one. If
        there is none, it is the one whose update has the fewest others before it, as they are
        fetched one after the other. Of two that are as near, it is the one that came first.
        """
        before = Counter[str | None]()
        places: list[tuple[int, PendingEntry]] = []
        for item in items:
            before[item.update.id] += 1
            place = 0 if self.is_fetched_to_save(item) else before[item.update.id]
            places.append((place, item))
        nearest: list[PendingEntry] = []
        for _, item in sorted(places, key=lambda place: place[0]):
            if all(item.entry != other.entry for other in nearest):
                nearest.append(item)
        return nearest

    def clear(self) -> None:
        """Forgets every late entry.

        Those that wait for their turn are forgotten as their update ends: until then, newer
        data that is saved is still put into what they write.
        """
        self.drop(*self._late)
