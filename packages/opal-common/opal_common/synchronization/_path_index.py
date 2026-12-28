"""Finds which of many items overlap a path, without comparing the path with each of them.

A path is the tuple of its keys, and () is the root. Its prefixes are the path itself and each
path above it. Two paths overlap when they are the same or one is above the other, that is, when
one is a prefix of the other. So /users overlaps /users/alice and the root, but not /user.

``PathIndex`` lists each item at its paths, and also at each path above them. What overlaps a path
is then what is at the path or above it, and what is listed there for a path under it. That takes
a few lookups for each key of the path, however many items there are.
"""

from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator  # noqa: TC003  # annotations are evaluated
from collections.abc import Set as AbstractSet  # noqa: TC003  # annotations are evaluated
from operator import itemgetter
from typing import NamedTuple, Protocol

type KeyPath = tuple[str, ...]
# items with their numbers, the oldest first
type _Items[T] = list[tuple[int, T]]


def path_prefixes(path: KeyPath) -> Iterator[KeyPath]:
    """The path, and each path above it."""
    return (path[:end] for end in range(len(path) + 1))


class HasPaths(Protocol):
    """What has paths, with all the prefixes of them."""

    @property
    def paths(self) -> AbstractSet[KeyPath]: ...

    @property
    def prefixes(self) -> AbstractSet[KeyPath]: ...


class _Listed[T](NamedTuple):
    item: T
    # where it is listed: the paths of its owner may change before it is removed
    paths: AbstractSet[KeyPath]
    above: AbstractSet[KeyPath]


class PathIndex[T]:
    """Items, each with its paths and a number that no other has: a lower number is older."""

    def __init__(self) -> None:
        self._listed: dict[int, _Listed[T]] = {}
        # the items that have a path, and those that have one under it
        self._at: dict[KeyPath, _Items[T]] = {}
        self._under: dict[KeyPath, _Items[T]] = {}

    def __len__(self) -> int:
        return len(self._listed)

    def __contains__(self, number: int) -> bool:
        return number in self._listed

    def add(self, number: int, item: T, where: HasPaths) -> None:
        """Lists ``item`` at the paths of ``where``."""
        # a path of the item that is above another one of it finds the item in any case
        listed = _Listed(item, where.paths, where.prefixes - where.paths)
        self._listed[number] = listed
        _insert(self._at, listed.paths, (number, item))
        _insert(self._under, listed.above, (number, item))

    def remove(self, number: int) -> None:
        """Forgets the item with this number."""
        listed = self._listed.pop(number)
        _delete(self._at, listed.paths, number)
        _delete(self._under, listed.above, number)

    def move(self, number: int, where: HasPaths) -> None:
        """Lists the item with this number at the paths of ``where`` in place of its old ones."""
        item = self._listed[number].item
        self.remove(number)
        self.add(number, item, where)

    def older(self, number: int, where: HasPaths) -> list[T]:
        """The items older than ``number`` that overlap a path of ``where``, the oldest first."""
        found: dict[int, T] = {}
        for items in self._overlapping(where):
            found.update(items[: _count_older(items, number)])
        return [found[older] for older in sorted(found)]

    def newest(
        self,
        where: HasPaths,
        *,
        before: int | None = None,
        matches: Callable[[T], bool] | None = None,
    ) -> T | None:
        """The newest item that overlaps a path of ``where``, if there is one.

        Args:
            where: what has the paths.
            before: a number that the item must be older than.
            matches: tells whether an item counts.
        """
        newest: tuple[int, T] | None = None
        for items in self._overlapping(where):
            end = len(items) if before is None else _count_older(items, before)
            for index in reversed(range(end)):
                number, item = items[index]
                if newest is not None and number <= newest[0]:
                    break
                if matches is None or matches(item):
                    newest = number, item
                    break
        return None if newest is None else newest[1]

    def older_under(self, number: int, paths: Iterable[KeyPath]) -> list[T]:
        """The items older than ``number`` with a path that is one of ``paths`` or under it."""
        found: dict[int, T] = {}
        for path in paths:
            for lists in (self._at, self._under):
                items = lists.get(path, [])
                found.update(items[: _count_older(items, number)])
        return list(found.values())

    def _overlapping(self, where: HasPaths) -> list[_Items[T]]:
        """Lists that hold, together, the items that overlap a path of ``where``.

        An item can be in several of them.
        """
        if not self._listed:
            return []
        at_or_above = [self._at[path] for path in where.prefixes if path in self._at]
        return at_or_above + [self._under[path] for path in where.paths if path in self._under]


_number = itemgetter(0)


def _count_older[T](items: _Items[T], number: int) -> int:
    """How many of ``items`` are older than ``number``."""
    # quick for the oldest item, which is mostly the first to leave
    if not items or items[0][0] >= number:
        return 0
    return bisect_left(items, number, key=_number)


def _insert[T](
    lists: dict[KeyPath, _Items[T]], paths: Iterable[KeyPath], numbered: tuple[int, T]
) -> None:
    for path in paths:
        items = lists.get(path)
        if items is None:
            lists[path] = [numbered]
        elif items[-1][0] < numbered[0]:
            items.append(numbered)
        else:
            items.insert(_count_older(items, numbered[0]), numbered)


def _delete[T](lists: dict[KeyPath, _Items[T]], paths: Iterable[KeyPath], number: int) -> None:
    for path in paths:
        items = lists[path]
        if len(items) == 1:
            del lists[path]
        else:
            del items[_count_older(items, number)]
