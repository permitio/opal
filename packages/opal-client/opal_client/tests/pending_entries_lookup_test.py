"""What PendingEntries finds by path is what a look at every entry finds, for a small cost each.

``_Scan`` is told of all that happens to the entries, and answers the same questions by comparing
an entry with each of the others.
"""

import asyncio
import random
from typing import Any, NamedTuple, override
from unittest.mock import AsyncMock

import pydantic
import pytest
from opal_client import data as client_data
from opal_client.data import pending_entries
from opal_client.data.pending_entries import PendingEntries, PendingEntry, Write
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import synchronization
from opal_common.schemas.data import DataSourceConfig, DataSourceEntry, DataUpdate, JsonableValue
from opal_common.schemas.store import JSONPatchAction
from opal_common.tests.loop_clock import loop_turns
from opal_common.tests.work_count import counted_work

# spellings of few paths, so that many of them overlap
PATHS = ["", "/", "/a", "a/", "/a/b", "/a/b/c", "/a%20b", "/ab", "/b", "/b/0", "/c"]
KEYS = ["", "/a", "/b", "/b/c", "/0", "/-", "/a~1b"]
URL = "https://data.example/"
WRITE_BYTES = pending_entries._WRITE_BYTES


class _Kept(NamedTuple):
    write: Write
    older: set[PendingEntry]


class _Scan:
    """The rules of PendingEntries, over plain lists."""

    def __init__(self) -> None:
        self.queued: list[PendingEntry] = []
        self.late: list[PendingEntry] = []
        self.kept: list[_Kept] = []

    def unsaved(self) -> list[PendingEntry]:
        return sorted([*self.late, *self.queued], key=lambda item: item.write.order)

    def older_than(self, item: PendingEntry) -> list[PendingEntry]:
        return [
            other
            for other in self.unsaved()
            if other.write.order < item.write.order and other.write.overlaps(item.write)
        ]

    def patch_before(self, item: PendingEntry) -> PendingEntry | None:
        patches = [
            other
            for other in self.older_than(item)
            if item.write.is_patch and other.write.is_patch and not other.passed.is_set()
        ]
        return patches[-1] if patches else None

    def newer_than(self, item: PendingEntry) -> list[Write]:
        newer = [kept.write for kept in self.kept if item in kept.older]
        return sorted(newer, key=lambda write: write.order)

    def forget(self, *items: PendingEntry) -> None:
        self.queued = [item for item in self.queued if item not in items]
        self.late = [item for item in self.late if item not in items]
        left = [_Kept(write, older.difference(items)) for write, older in self.kept]
        self.kept = [kept for kept in left if kept.older]

    def made_late(self, item: PendingEntry) -> bool:
        same = [late for late in self.late if item.is_same_fetch_as(late)]
        if any(late.write.order > item.write.order for late in same):
            self.forget(item)
            return False
        self.forget(*same)
        self.queued = [queued for queued in self.queued if queued is not item]
        self.late.append(item)
        return True

    def saved(self, item: PendingEntry) -> list[PendingEntry]:
        write = item.write
        older = self.older_than(item)
        replaced = [other for other in older if write.replaces(other.write)]
        self.forget(item, *replaced)
        if len(replaced) < len(older):
            self.kept = [
                kept
                for kept in self.kept
                if kept.write.order > write.order or not write.replaces(kept.write)
            ]
            self.kept.append(_Kept(write, set(older).difference(replaced)))
        return replaced

    def kept_for_late(self) -> list[_Kept]:
        return [kept for kept in self.kept if kept.older.isdisjoint(self.queued)]

    def kept_bytes(self) -> int:
        """How much data is kept that would be free if all late entries were given up."""
        newer = sum(len(kept.write.text or "") + WRITE_BYTES for kept in self.kept_for_late())
        return newer + sum(late.kept_bytes for late in self.late)

    def oldest_with_data(self) -> PendingEntry | None:
        """The oldest late entry whose source did not answer, and that data is kept for."""
        needing = {late for kept in self.kept_for_late() for late in kept.older}
        with_own = [late for late in self.late if late.kept_bytes]
        needing |= {*with_own, *(self.patch_before(late) for late in with_own)}
        late = [item for item in self.unsaved() if item in self.late]
        return next((item for item in late if item in needing and not item.is_fetched), None)


class _History:
    """Random things that happen to the entries of updates, and to ``_Scan`` as well."""

    def __init__(self, seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
        self._rng = random.Random(seed)  # noqa: S311  # a history to repeat, not a secret
        self._monkeypatch = monkeypatch
        self._is_split = self._rng.random() < 0.5
        self._entries = PendingEntries()
        self._entries.start_config_load([])
        self._scan = _Scan()
        self.replaced = 0
        self.kept = 0

    def _document(self) -> dict[str, JsonableValue]:
        keys = self._rng.sample(["a", "b", "a b", "c"], k=self._rng.randrange(4))
        return {key: {"v": self._rng.randrange(1000)} for key in keys}

    def _actions(self) -> list[dict[str, Any]]:
        return [
            {
                "op": self._rng.choice(["add", "add", "replace", "remove"]),
                "path": self._rng.choice(KEYS),
                "value": self._rng.randrange(1000),
            }
            for _ in range(self._rng.randrange(4))
        ]

    def _new(self) -> PendingEntry:
        """An entry that comes now: a document or a patch, with its data or with a url for it."""
        fields: dict[str, Any] = {"url": f"{URL}{self._rng.randrange(3)}"}
        is_patch = self._rng.random() < 0.5
        if is_patch:
            fields["save_method"] = "PATCH"
        if self._rng.random() < 0.6:
            actions = [JSONPatchAction.model_validate(action) for action in self._actions()]
            fields |= {"url": "", "data": actions if is_patch else self._document()}
        entry = DataSourceEntry(dst_path=self._rng.choice(PATHS), **fields)
        write = Write(entry, self._entries.next_order(), split_root_data=self._is_split)
        is_of_config = self._rng.random() < 0.1
        return PendingEntry(
            entry=entry,
            update=DataUpdate(id=str(write.order), entries=[entry]),
            write=write,
            config_load=self._entries.config_load if is_of_config else None,
        )

    def _data_of(self, item: PendingEntry) -> object:
        """What the item's source answers, which may not be a patch when it should be one."""
        if item.entry.data is not None:
            return item.entry.data
        answers = [self._actions(), self._actions(), [{}], {}]
        return self._rng.choice(answers) if item.write.is_patch else self._document()

    def go_on(self) -> None:
        """Has one thing happen."""
        late, queued = self._scan.late, self._scan.queued
        happens = self._rng.choices(
            ["comes", "is late", "is saved", "is fetched", "is passed", "is dropped", "is newest"],
            weights=[8, 4, 6, 2, 1, 1, 1],
        )[0]
        if happens == "comes":
            item = self._new()
            self._entries.queue(item)
            queued.append(item)
        elif happens == "is late" and queued:
            item = self._rng.choice(queued)
            assert self._entries.keep(item) is self._scan.made_late(item)
        elif happens == "is saved" and (late or queued):
            self._save(self._rng.choice([*late, *queued]))
        elif happens == "is fetched" and late:
            item = self._rng.choice(late)
            item.write.hold(self._data_of(item))
        elif happens == "is passed" and late:
            self._rng.choice(late).passed.set()
        elif happens == "is dropped" and (late or queued):
            self._drop()
        elif happens == "is newest" and late:
            item = self._rng.choice(late)
            self._scan.forget(item)
            self._entries.make_newest(item)
            late = self._scan.late
            late.append(item)

    def _save(self, item: PendingEntry) -> None:
        self._entries.prepare(item, self._data_of(item))
        replaced = self._entries.saved(item)
        assert replaced == self._scan.saved(item)
        self.replaced += len(replaced)

    def _drop(self) -> None:
        how = self._rng.choice(["one", "one", "one", "turns", "config", "all late"])
        if how == "one":
            items = [self._rng.choice([*self._scan.late, *self._scan.queued])]
            self._entries.drop(*items)
        elif how == "turns":
            # only those that wait for their turn are dropped
            asked = self._rng.sample(self._scan.unsaved(), k=min(3, len(self._scan.unsaved())))
            items = [item for item in asked if item in self._scan.queued]
            self._entries.end_turns(*asked)
        elif how == "config":
            of_config = [item for item in self._scan.unsaved() if item.config_load is not None]
            waiting = [item for item in of_config if item in self._scan.queued]
            newer = [item.entry for item in waiting[::2]]
            # of those with the same entry the one that came first goes on
            goes_on = [
                item
                for place, item in enumerate(waiting)
                if item.entry in newer
                and all(item.entry != earlier.entry for earlier in waiting[:place])
            ]
            items = [item for item in of_config if item not in goes_on]
            self._entries.start_config_load(newer)
        else:
            items = list(self._scan.late)
            self._entries.clear()
        self._scan.forget(*items)

    def check(self) -> None:
        """Asks PendingEntries about each entry, and about one that comes now."""
        self.kept += len(self._scan.kept)
        assert len(self._entries) == len(self._scan.late)
        for item in [*self._scan.unsaved(), self._new()]:
            is_queued = item in self._scan.queued
            assert (item in self._entries) is (is_queued or item in self._scan.late)
            assert self._entries.is_queued(item) is is_queued
            assert self._entries.older_than(item) == self._scan.older_than(item)
            assert self._entries.patch_before(item) is self._scan.patch_before(item)
            assert self._entries.newer_than(item) == self._scan.newer_than(item)
        self._check_kept_bytes()

    def _check_kept_bytes(self) -> None:
        """The entries' count of kept data is exact: a limit one byte under it is exceeded."""
        kept_bytes = self._scan.kept_bytes()
        self._monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", kept_bytes)
        assert self._entries.one_too_many() is None
        # of what is only a little too much, no entry whose data is here is given up
        self._monkeypatch.setattr(pending_entries, "_FETCHED_FACTOR", 1000)
        self._monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", kept_bytes - 1)
        assert self._entries.one_too_many() is self._scan.oldest_with_data()


@pytest.mark.asyncio
async def test_the_entries_found_are_those_that_a_scan_finds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replaced = kept = 0
    for seed in range(60):
        history = _History(seed, monkeypatch)
        for _ in range(80):
            history.go_on()
            history.check()
        replaced += history.replaced
        kept += history.kept
    # the histories have enough of what is compared
    assert min(replaced, kept) > 100


def _patch(dst_path: str, key: str) -> DataSourceEntry:
    action = JSONPatchAction(op="add", path=key, value=1)
    return DataSourceEntry(url="", dst_path=dst_path, save_method="PATCH", data=[action])


class _Store(MockPolicyStoreClient):
    """Takes a turn of the event loop for each write, so that the updates wait for one another."""

    @override
    async def patch_policy_data(self, *_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(0)


async def _save_burst(entries: list[DataSourceEntry], *, in_one_update: bool) -> None:
    updater = DataUpdater(
        policy_store=_Store(), data_topics=["policy_data"], should_send_reports=False
    )
    updates = [entries] if in_one_update else [[entry] for entry in entries]
    for update in updates:
        await updater.trigger_data_update(DataUpdate(entries=update, reason="burst"))
    await updater._tasks.shutdown()


@pytest.mark.parametrize("in_one_update", [True, False])
@pytest.mark.parametrize("paths", ["other paths", "other keys", "one key"])
@pytest.mark.asyncio
async def test_twice_as_many_patches_take_about_twice_the_work(
    paths: str, *, in_one_update: bool
) -> None:
    """To compare each patch with all others would take four times the work."""
    steps = []
    for patches in (300, 600):
        entries = [
            _patch(
                f"/t{number}" if paths == "other paths" else "/users",
                f"/u{number}" if paths == "other keys" else "/v",
            )
            for number in range(patches)
        ]
        with counted_work(client_data, synchronization) as work:
            await _save_burst(entries, in_one_update=in_one_update)
        steps.append(work.steps)

    assert 0 < steps[1] < 2.5 * steps[0]


@pytest.mark.asyncio
async def test_a_reload_of_twice_as_many_sources_takes_about_twice_the_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Older loads still wait then, and each entry is looked for in the newer configuration."""
    answers = asyncio.Event()

    async def handle_url(*_args: object, **_kwargs: object) -> dict[str, JsonableValue]:
        await answers.wait()
        return {}

    steps = []
    for sources in (100, 200):
        answers.clear()
        updater = DataUpdater(
            policy_store=_Store(), data_topics=["policy_data"], should_send_reports=False
        )
        monkeypatch.setattr(updater._data_fetcher, "handle_url", handle_url)
        entries = [
            {"url": f"{URL}{number}", "topics": ["policy_data"], "dst_path": f"/t{number}"}
            for number in range(sources)
        ]
        configurations = [DataSourceConfig(entries=entries) for _ in range(3)]
        config = AsyncMock(side_effect=configurations)
        monkeypatch.setattr(updater, "get_policy_data_config", config)
        with counted_work(client_data, pydantic) as work:
            for _ in range(3):
                await updater.get_base_policy_data()
                await loop_turns()
            answers.set()
            await updater._tasks.shutdown()
        assert updater.data_sources_loaded
        steps.append(work.steps)

    assert 0 < steps[1] < 2.5 * steps[0]


@pytest.mark.asyncio
async def test_patches_newer_than_a_late_document_take_little_work_each() -> None:
    """The client keeps the data of each of them, to put it into the document in the end."""
    steps = []
    for patches in (300, 600):
        entries = PendingEntries()

        def came(entry: DataSourceEntry, entries: PendingEntries = entries) -> PendingEntry:
            write = Write(entry, entries.next_order(), split_root_data=False)
            return PendingEntry(entry=entry, update=DataUpdate(entries=[entry]), write=write)

        document = came(DataSourceEntry(url=URL, dst_path="/users"))
        entries.keep(document)
        items = [came(_patch(f"/users/u{number}", "/v")) for number in range(patches)]
        with counted_work(client_data) as work:
            for item in items:
                entries.queue(item)
            for item in items:
                assert entries.patch_before(item) is None
                entries.prepare(item, item.entry.data)
                assert entries.saved(item) == []
                assert entries.one_too_many() is None
        steps.append(work.steps)
        assert entries.newer_than(document) == [item.write for item in items]

    assert 0 < steps[1] < 2.5 * steps[0]
