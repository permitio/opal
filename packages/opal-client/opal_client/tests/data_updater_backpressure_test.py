"""Regression test for data-update backpressure (issues #844 / #770).

Data updates are triggered fire-and-forget into an unbounded task pool, and each
update fetches+writes its dataset. Without a bound, a burst of updates (a reconnect
storm, or frequent periodic updates against a slow policy store) stacks an unbounded
number of in-flight datasets in memory, which the allocator retains as a high-water
mark. DataUpdater caps concurrent fetch+write via an asyncio.Semaphore
(DATA_UPDATER_MAX_CONCURRENT_UPDATES / max_concurrent_data_updates).

This test asserts the cap is honored (peak concurrent writes <= cap) AND that no
update is dropped (every triggered update is applied). It FAILS if the semaphore
is removed: peak concurrent writes then equals the burst size.

It also checks that updates waiting for one path's lock are saved in the order
they arrived, so the newest of them is the value the store keeps, that with
one update slot, updates over a parent path and its children all finish, with
the store as if they were saved in the order they arrived, that an update
gives its slot back when its fetch or save fails or it is cancelled, and that the
cap holds back no update for good after the updater starts in another event loop.
"""

import asyncio
from copy import deepcopy
from typing import Any, override

import pytest
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.base_policy_store_client import (
    BasePolicyStoreClient,
    JsonableValue,
)
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.loop_clock import loop_turns

DATA_TOPICS = ["policy_data"]


class _SlowConcurrencyTrackingStore(BasePolicyStoreClient):
    """A slow policy store that records the peak number of concurrent writes.

    A write lets every task that is ready run before it ends. With ``hold`` above 0, the writes
    also wait for ``writes_may_end``, and ``holding`` is set once ``hold`` of them are under way
    at once.
    """

    def __init__(self, hold: int = 0) -> None:
        super().__init__()
        self._hold = hold
        self.writes_may_end = asyncio.Event()
        if not hold:
            self.writes_may_end.set()
        self.holding = asyncio.Event()
        self.writes = 0
        self.active = 0
        self.peak_active = 0

    async def _slow_write(self) -> None:
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        if self.active == self._hold:
            self.holding.set()
        try:
            await self.writes_may_end.wait()
            await loop_turns()
            self.writes += 1
        finally:
            self.active -= 1

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        await self._slow_write()

    async def patch_policy_data(self, *_args: Any, **_kwargs: Any) -> None:
        await self._slow_write()

    # --- unused abstract surface ---
    @override
    async def set_policy(self, *a: Any, **k: Any) -> None: ...

    @override
    async def get_policy(self, *a: Any, **k: Any) -> None: ...

    @override
    async def delete_policy(self, *a: Any, **k: Any) -> None: ...

    @override
    async def get_policy_module_ids(self, *a: Any, **k: Any) -> list[str]:
        return []

    @override
    async def set_policies(self, *a: Any, **k: Any) -> None: ...

    @override
    async def get_policy_version(self, *a: Any, **k: Any) -> None:
        return None

    @override
    async def get_data(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    @override
    async def delete_policy_data(self, *a: Any, **k: Any) -> None: ...

    @override
    async def get_data_with_input(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    @override
    async def init_healthcheck_policy(self, *a: Any, **k: Any) -> None: ...

    @override
    async def log_transaction(self, *a: Any, **k: Any) -> None: ...

    @override
    async def is_ready(self, *a: Any, **k: Any) -> bool:
        return True

    @override
    async def is_healthy(self, *a: Any, **k: Any) -> bool:
        return True

    @override
    async def full_export(self, *a: Any, **k: Any) -> None: ...

    @override
    async def full_import(self, *a: Any, **k: Any) -> None: ...


class _InstantFetcher(DataFetcher):
    """Stand-in DataFetcher that returns a small dataset without real I/O."""

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        assert url is not None
        return {"value": url}


def _make_updater(store: BasePolicyStoreClient, cap: int) -> DataUpdater:
    return DataUpdater(
        pubsub_url="ws://localhost:7000/ws",
        policy_store=store,
        data_fetcher=_InstantFetcher(),
        data_topics=DATA_TOPICS,
        should_send_reports=False,
        max_concurrent_data_updates=cap,
    )


@pytest.mark.asyncio
async def test_concurrent_data_updates_are_bounded_by_cap() -> None:
    """A burst of N updates must never exceed `cap` concurrent writes.

    And all N must still be applied (no silent dropping).
    """
    cap = 3
    burst = 30
    store = _SlowConcurrencyTrackingStore(hold=cap)
    updater = _make_updater(store, cap=cap)

    for i in range(burst):
        update = DataUpdate(
            reason="burst",
            entries=[
                DataSourceEntry(
                    url=f"http://example/{i}",
                    topics=DATA_TOPICS,
                    dst_path=f"/p{i}",  # distinct paths -> no lock serialization
                    save_method="PUT",
                )
            ],
        )
        update.id = f"u{i}"
        await updater.trigger_data_update(update)

    # The first writes hold their slots: an update past the cap would start its write meanwhile.
    async with asyncio.timeout(30):
        await store.holding.wait()
    await loop_turns()
    store.writes_may_end.set()
    # Wait for the whole backlog to drain.
    await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    # No-drop: every triggered update was applied.
    assert store.writes == burst
    # Bounded: concurrency never exceeded the cap (would be ~burst without the gate).
    assert store.peak_active <= cap
    # Sanity: the burst really was larger than the cap, so this is a meaningful bound.
    assert burst > cap


def test_updates_past_the_cap_are_applied_after_a_start_in_another_event_loop() -> None:
    """As when the app of the client starts again, and each time updates wait for a slot."""
    store = _SlowConcurrencyTrackingStore()
    updater = _make_updater(store, cap=1)

    async def apply_two() -> None:
        for name in ("one", "two"):
            await updater.trigger_data_update(_data_update(name, f"/{name}"))
        await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    asyncio.run(apply_two())
    assert store.writes == 2
    updater.reset()
    asyncio.run(apply_two())

    assert store.writes == 4
    assert store.peak_active == 1


class _PathGatedStore(_SlowConcurrencyTrackingStore):
    """A policy store that holds every write to `held_path` until `release` is set.

    It writes any other path at once.
    """

    def __init__(self, held_path: str) -> None:
        super().__init__()
        self._held_path = held_path
        self.release = asyncio.Event()
        self.other_path_written = asyncio.Event()

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        if path == self._held_path:
            await self.release.wait()
        else:
            self.other_path_written.set()
        self.writes += 1


def _data_update(update_id: str, *dst_paths: str, brings_data: bool = False) -> DataUpdate:
    """An update of each path. One that brings its data is written, whatever waits after it."""
    url = f"http://example/{update_id}"
    update = DataUpdate(
        reason="burst",
        entries=[
            DataSourceEntry(
                url=url,
                topics=DATA_TOPICS,
                dst_path=dst_path,
                save_method="PUT",
                data={"value": url} if brings_data else None,
            )
            for dst_path in dst_paths
        ],
    )
    update.id = update_id
    return update


@pytest.mark.asyncio
async def test_updates_queued_on_one_path_do_not_hold_back_another_path() -> None:
    """Updates that wait for one path's lock hold no slot.

    So with more of them queued than the cap, an update to another path is still written.
    """
    cap = 10
    store = _PathGatedStore(held_path="/shared")
    updater = _make_updater(store, cap=cap)

    for i in range(cap + 2):
        update = _data_update(f"shared{i}", "/shared", brings_data=True)
        await updater.trigger_data_update(update)
    await updater.trigger_data_update(_data_update("other", "/other"))

    try:
        await asyncio.wait_for(store.other_path_written.wait(), timeout=30)
    except TimeoutError:
        pytest.fail(f"the update to /other waited behind {cap + 2} updates queued on /shared")
    finally:
        store.release.set()
        await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    assert store.writes == cap + 3


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, -1])
async def test_cap_of_zero_or_less_applies_a_burst_without_a_cap(cap: int) -> None:
    """A cap of 0 or less turns the cap off.

    Every update of a burst is written at once, and none waits for a slot that never comes.
    """
    burst = 12
    store = _SlowConcurrencyTrackingStore(hold=burst)
    updater = _make_updater(store, cap=cap)

    for i in range(burst):
        await updater.trigger_data_update(_data_update(f"u{i}", f"/p{i:02d}"))

    try:
        async with asyncio.timeout(30):
            await store.holding.wait()
    except TimeoutError:
        pytest.fail(f"the {burst} updates of a burst were not written at once with a cap of {cap}")
    finally:
        store.writes_may_end.set()
    await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    assert store.writes == burst
    assert store.peak_active == burst


class _FirstWriteGatedStore(_SlowConcurrencyTrackingStore):
    """A policy store that holds its first write until `release` is set.

    It records the data of every write in the order it was saved.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.first_write_started = asyncio.Event()
        self.saved: list[dict[str, Any]] = []

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        if not self.first_write_started.is_set():
            self.first_write_started.set()
            await self.release.wait()
        assert isinstance(policy_data, dict), "the fetcher returns a document"
        self.saved.append(policy_data)


async def _let_tasks_run() -> None:
    """Give every task that is ready a turn on the event loop."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, 1, 10])
@pytest.mark.parametrize(
    ("brings_data", "written"),
    [
        pytest.param(True, ["slow", "first", "second", "third"], id="with-data"),
        # only the newest of those that wait is fetched, as it replaces the others
        pytest.param(False, ["slow", "third"], id="from-a-url"),
    ],
)
@pytest.mark.parametrize(
    "spellings",
    [
        ("/shared", "/shared", "/shared", "/shared"),
        ("/shared", "shared", "/shared/", "//shared"),
    ],
    ids=["one-spelling", "spellings-of-one-path"],
)
async def test_updates_queued_on_one_path_are_saved_in_the_order_they_arrived(
    cap: int, spellings: tuple[str, str, str, str], written: list[str], *, brings_data: bool
) -> None:
    """A slow update writes /shared.

    One update to /shared arrives while it writes and two more in the loop turn its write
    ends. The three are saved in the order they arrived, or only the last of them when they
    are to be fetched, so the last to arrive is the value kept. This holds with no cap, with
    one update slot, and with slots to spare, and for dst_paths that spell /shared
    differently.
    """
    names = ("slow", "first", "second", "third")
    slow, first, second, third = (
        _data_update(name, spelling, brings_data=brings_data)
        for name, spelling in zip(names, spellings, strict=True)
    )
    store = _FirstWriteGatedStore()
    updater = _make_updater(store, cap=cap)

    await updater.trigger_data_update(slow)
    await asyncio.wait_for(store.first_write_started.wait(), timeout=30)
    await updater.trigger_data_update(first)
    await _let_tasks_run()
    store.release.set()
    await updater.trigger_data_update(second)
    await updater.trigger_data_update(third)
    await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    assert [data["value"] for data in store.saved] == [f"http://example/{name}" for name in written]


def _put(document: dict[str, Any], path: str, data: JsonableValue) -> None:
    """Writes ``data`` at ``path`` of ``document``, with the parents it needs, as OPA does."""
    *parents, name = [segment for segment in path.split("/") if segment]
    for segment in parents:
        document = document.setdefault(segment, {})
    document[name] = deepcopy(data)


class _DocumentStore(_SlowConcurrencyTrackingStore):
    """A slow policy store that keeps the document it is written."""

    def __init__(self) -> None:
        super().__init__()
        self.document: dict[str, Any] = {}

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        await self._slow_write()
        _put(self.document, path, policy_data)


@pytest.mark.asyncio
async def test_a_cap_of_one_applies_updates_that_cross_parent_and_child_paths() -> None:
    """With one update slot, updates over a parent path and its children all finish.

    With one update slot, updates whose entries write a parent path and its children, in
    different orders, all finish: each update waits for its turn at one path at a time, and
    then for the slot, and none waits for a turn while it holds the slot. The store ends as
    if every entry had been saved in the order its update came, though an entry of a later
    update may have its turn first: an earlier entry that it replaces is not written.
    """
    path_orders = [
        ["/users", "/users/alice", "/groups"],
        ["/users/alice", "/users"],
        ["/groups", "/users/bob", "/users"],
        ["/users/bob", "/groups", "/users/alice"],
    ]
    rounds = 5
    store = _DocumentStore()
    updater = _make_updater(store, cap=1)
    expected: dict[str, Any] = {}

    for round_number in range(rounds):
        for index, dst_paths in enumerate(path_orders):
            update = _data_update(f"r{round_number}u{index}", *dst_paths)
            for entry in update.entries:
                _put(expected, entry.dst_path, {"value": entry.url})
            await updater.trigger_data_update(update)

    try:
        await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)
    except TimeoutError:
        pytest.fail("updates over parent and child paths did not finish with a cap of 1")

    assert store.document == expected
    assert store.peak_active == 1


class _FailingFetcher(DataFetcher):
    """Stand-in DataFetcher whose fetch of a url ending in /fail raises."""

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        assert url is not None
        if url.endswith("/fail"):
            msg = f"cannot reach {url}"
            raise ConnectionError(msg)
        return {"value": url}


class _RecordingStore(_SlowConcurrencyTrackingStore):
    """A policy store that refuses every write to /bad.

    It holds every write to /slow until `release` is set, and records the paths it saved
    (`saved` is set once it saved one).
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.slow_write_started = asyncio.Event()
        self.saved_paths: list[str] = []
        self.saved = asyncio.Event()

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        if path == "/bad":
            msg = "the store refused the write"
            raise RuntimeError(msg)
        if path == "/slow":
            self.slow_write_started.set()
            await self.release.wait()
        self.saved_paths.append(path)
        self.saved.set()


@pytest.mark.asyncio
async def test_a_failed_fetch_or_save_gives_its_slot_back() -> None:
    """A failed fetch or save gives its update slot back.

    With one update slot, an entry whose fetch fails and one whose save fails each give the
    slot back: an update after them is saved.
    """
    store = _RecordingStore()
    updater = _make_updater(store, cap=1)
    updater._data_fetcher = _FailingFetcher()

    for name in ("fail", "bad", "ok"):
        await updater.trigger_data_update(_data_update(name, f"/{name}"))

    try:
        async with asyncio.timeout(30):
            await store.saved.wait()
    except TimeoutError:
        pytest.fail("an update after a failed fetch and a failed save never ran")
    finally:
        await updater.stop()
    assert store.saved_paths == ["/ok"]


@pytest.mark.asyncio
async def test_cancelled_updates_give_their_slot_back() -> None:
    """Cancelled updates give their update slot back.

    With one update slot, an update that holds it in a slow write and one that waits for it
    are both cancelled: a later update is saved.
    """
    store = _RecordingStore()
    updater = _make_updater(store, cap=1)

    holding = asyncio.create_task(updater._update_policy_data(_data_update("slow", "/slow")))
    await asyncio.wait_for(store.slow_write_started.wait(), timeout=30)
    waiting = asyncio.create_task(updater._update_policy_data(_data_update("gone", "/gone")))
    await _let_tasks_run()
    for task in (waiting, holding):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await updater.trigger_data_update(_data_update("ok", "/ok"))

    try:
        await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)
    except TimeoutError:
        pytest.fail("an update after cancelled ones never got the slot")
    assert store.saved_paths == ["/ok"]
