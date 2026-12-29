"""PathIndex finds what a comparison of the path with every item finds, in the same order."""

import random

from opal_common.synchronization._path_index import KeyPath, PathIndex, path_prefixes


class _Item:
    def __init__(self, number: int, paths: list[KeyPath]) -> None:
        self.number = number
        self.is_open = True
        self.set_paths(paths)

    def set_paths(self, paths: list[KeyPath]) -> None:
        self.paths = frozenset(paths)
        self.prefixes = frozenset(prefix for path in paths for prefix in path_prefixes(path))

    def overlaps(self, other: _Item) -> bool:
        """The rule itself: one of two paths is the start of the other."""
        return any(
            path[: len(other_path)] == other_path[: len(path)]
            for path in self.paths
            for other_path in other.paths
        )


def _is_open(item: _Item) -> bool:
    return item.is_open


def _random_paths(rng: random.Random) -> list[KeyPath]:
    """Mostly one path, sometimes several or none, of few keys so that many of them overlap."""
    count = rng.choice([0, 1, 1, 1, 1, 2, 3])
    return [tuple(rng.choices(["a", "b", "ab"], k=rng.randrange(4))) for _ in range(count)]


def _check(index: PathIndex[_Item], items: dict[int, _Item], asked: _Item) -> None:
    """Asks for what overlaps ``asked``, and compares each answer with a scan of ``items``."""
    in_order = [items[number] for number in sorted(items)]
    overlapping = [item for item in in_order if item.overlaps(asked)]
    older = [item for item in overlapping if item.number < asked.number]
    older_open = [item for item in older if item.is_open]
    under = [
        item
        for item in in_order
        if item.number < asked.number and not item.prefixes.isdisjoint(asked.paths)
    ]

    assert index.older(asked.number, asked) == older
    assert index.newest(asked) is (overlapping[-1] if overlapping else None)
    assert index.newest(asked, before=asked.number) is (older[-1] if older else None)
    assert index.newest(asked, before=asked.number, matches=_is_open) is (
        older_open[-1] if older_open else None
    )
    found_under = index.older_under(asked.number, asked.paths)
    assert sorted(found_under, key=lambda item: item.number) == under


def test_the_index_finds_what_a_scan_finds() -> None:
    rng = random.Random(7)  # noqa: S311  # a repeatable mix, not a secret
    index = PathIndex[_Item]()
    items: dict[int, _Item] = {}
    # numbers are not added in their order: an item can come back with its old one
    numbers = rng.sample(range(10_000), k=3000)
    for number in numbers:
        items[number] = _Item(number, _random_paths(rng))
        index.add(number, items[number], items[number])
        if len(items) > 30:
            gone = rng.choice(list(items))
            index.remove(gone)
            del items[gone]
        changed = items[rng.choice(list(items))]
        changed.is_open = rng.random() < 0.5
        if rng.random() < 0.3:
            changed.set_paths(_random_paths(rng))
            index.move(changed.number, changed)

        assert len(index) == len(items)
        assert number not in index or number in items
        _check(index, items, items[rng.choice(list(items))])
        _check(index, items, _Item(rng.randrange(10_001), _random_paths(rng)))


def test_nothing_is_left_of_removed_items() -> None:
    """The index lives as long as the client: a path it saw once must not stay in it."""
    rng = random.Random(8)  # noqa: S311  # a repeatable mix, not a secret
    index = PathIndex[_Item]()
    for number in range(200):
        item = _Item(number, _random_paths(rng))
        index.add(number, item, item)
        # its owner may change its paths before it is removed
        item.set_paths(_random_paths(rng))
    for number in rng.sample(range(200), k=200):
        assert number in index
        index.remove(number)
        assert number not in index

    assert [index._listed, index._at, index._under] == [{}, {}, {}]
