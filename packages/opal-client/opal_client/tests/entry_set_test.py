"""EntrySet finds an entry by what it says, as a list of the entries would."""

import random

import pytest
from opal_client.data._entry_set import EntrySet, with_data_of_their_own
from opal_common.schemas.data import DataSourceEntry, DataSourceEntryWithPollingInterval


def _entry(seed: random.Random) -> DataSourceEntry:
    kind = seed.choice([DataSourceEntry, DataSourceEntryWithPollingInterval])
    return kind(
        url=f"https://data.example/{seed.randrange(2)}",
        dst_path=f"/{seed.randrange(2)}",
        config=seed.choice([None, {"headers": {"X-Tenant": "a"}}, {"headers": {"X-Tenant": "b"}}]),
        topics=seed.choice([["policy_data"], ["other"]]),
    )


@pytest.mark.parametrize("seed", range(20))
def test_it_has_what_a_list_without_repeats_has(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311  # a history to repeat, not a secret
    entries = EntrySet()
    expected: list[DataSourceEntry] = []
    for _ in range(200):
        entry = _entry(rng)
        if rng.random() < 0.6:
            entries.add(entry)
            if entry not in expected:
                expected.append(entry)
        else:
            entries.discard(entry)
            expected = [other for other in expected if other != entry]

        assert len(entries) == len(expected)
        assert bool(entries) is bool(expected)
        assert all(other in expected for other in entries)
        assert (entry in entries) is (entry in expected)


def test_it_has_nothing_else() -> None:
    entry = DataSourceEntry(url="https://data.example/a", dst_path="/a")

    assert "https://data.example/a" not in EntrySet([entry])
    assert list(EntrySet([entry, entry.model_copy()])) == [entry]


@pytest.mark.parametrize(
    ("paths", "own"),
    [
        (["/users", "/log", "/logs"], ["/users", "/log", "/logs"]),
        (["/users", "/users/bob", "/log"], ["/log"]),
        (["/users/bob", "/users", "/log"], ["/log"]),
        (["/a/b/c", "/a", "/a/d"], []),
        (["/", "/users"], []),
        (["", "/users"], []),
        (["/"], ["/"]),
        (["/users", "users/", "/log"], ["/log"]),
        (["/users", "/%75sers/bob", "/log"], ["/log"]),
        (["/users", "/../policies/x"], ["/users"]),
        ([], []),
    ],
)
def test_which_entries_have_data_of_their_own(paths: list[str], own: list[str]) -> None:
    entries = EntrySet(
        DataSourceEntry(url=f"https://data.example/{number}", dst_path=path)
        for number, path in enumerate(paths)
    )

    assert [entry.dst_path for entry in with_data_of_their_own(entries)] == own


def test_an_entry_that_is_there_twice_has_data_of_its_own() -> None:
    entry = DataSourceEntry(url="https://data.example/a", dst_path="/a")

    assert list(with_data_of_their_own(EntrySet([entry, entry.model_copy()]))) == [entry]
