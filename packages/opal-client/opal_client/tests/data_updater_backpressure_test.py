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
"""

import asyncio
from typing import List, Optional

import pytest
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.base_policy_store_client import (
    BasePolicyStoreClient,
    JsonableValue,
)
from opal_common.schemas.data import DataSourceEntry, DataUpdate

DATA_TOPICS = ["policy_data"]


class _SlowConcurrencyTrackingStore(BasePolicyStoreClient):
    """A slow policy store that records the peak number of concurrent
    writes."""

    def __init__(self, write_delay: float = 0.2):
        super().__init__()
        self._write_delay = write_delay
        self.writes = 0
        self.active = 0
        self.peak_active = 0

    async def _slow_write(self):
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        try:
            await asyncio.sleep(self._write_delay)
            self.writes += 1
        finally:
            self.active -= 1

    async def set_policy_data(self, policy_data, path: str = "", transaction_id=None):
        await self._slow_write()

    async def patch_policy_data(self, policy_data, path: str = "", transaction_id=None):
        await self._slow_write()

    # --- unused abstract surface ---
    async def set_policy(self, *a, **k): ...

    async def get_policy(self, *a, **k): ...

    async def delete_policy(self, *a, **k): ...

    async def get_policy_module_ids(self, *a, **k): ...

    async def set_policies(self, *a, **k): ...

    async def get_policy_version(self, *a, **k):
        return None

    async def get_data(self, *a, **k):
        return {}

    async def delete_policy_data(self, *a, **k): ...

    async def get_data_with_input(self, *a, **k): ...

    async def init_healthcheck_policy(self, *a, **k): ...

    async def log_transaction(self, *a, **k): ...

    async def is_ready(self, *a, **k):
        return True

    async def is_healthy(self, *a, **k):
        return True

    async def full_export(self, *a, **k): ...

    async def full_import(self, *a, **k): ...


class _InstantFetcher:
    """Stand-in DataFetcher that returns a small dataset without real I/O."""

    async def handle_url(self, url: str, config=None, data=None):
        return {"value": url}


def _make_updater(store, cap: int) -> DataUpdater:
    return DataUpdater(
        pubsub_url="ws://localhost:7000/ws",
        policy_store=store,
        data_fetcher=_InstantFetcher(),
        data_topics=DATA_TOPICS,
        should_send_reports=False,
        max_concurrent_data_updates=cap,
    )


@pytest.mark.asyncio
async def test_concurrent_data_updates_are_bounded_by_cap():
    """A burst of N updates must never exceed `cap` concurrent writes, and all
    N must still be applied (no silent dropping)."""
    cap = 3
    burst = 30
    store = _SlowConcurrencyTrackingStore(write_delay=0.2)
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

    # Wait for the whole backlog to drain.
    await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    # No-drop: every triggered update was applied.
    assert store.writes == burst
    # Bounded: concurrency never exceeded the cap (would be ~burst without the gate).
    assert store.peak_active <= cap
    # Sanity: the burst really was larger than the cap, so this is a meaningful bound.
    assert burst > cap


@pytest.mark.asyncio
async def test_cap_actually_throttles_relative_to_burst():
    """With a tiny cap the observed peak concurrency tracks the cap, not the
    burst size — the property that fails if the semaphore is removed."""
    cap = 2
    burst = 20
    store = _SlowConcurrencyTrackingStore(write_delay=0.15)
    updater = _make_updater(store, cap=cap)

    for i in range(burst):
        update = DataUpdate(
            reason="burst",
            entries=[
                DataSourceEntry(
                    url=f"http://example/{i}",
                    topics=DATA_TOPICS,
                    dst_path=f"/p{i}",
                    save_method="PUT",
                )
            ],
        )
        update.id = f"u{i}"
        await updater.trigger_data_update(update)

    await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    assert store.writes == burst
    assert store.peak_active <= cap


class _PathGatedStore(_SlowConcurrencyTrackingStore):
    """A policy store that holds every write to `held_path` until `release`
    is set, and writes any other path at once."""

    def __init__(self, held_path: str):
        super().__init__(write_delay=0)
        self._held_path = held_path
        self.release = asyncio.Event()
        self.other_path_written = asyncio.Event()

    async def set_policy_data(self, policy_data, path: str = "", transaction_id=None):
        if path == self._held_path:
            await self.release.wait()
        else:
            self.other_path_written.set()
        self.writes += 1


def _data_update(update_id: str, dst_path: str) -> DataUpdate:
    update = DataUpdate(
        reason="burst",
        entries=[
            DataSourceEntry(
                url=f"http://example/{update_id}",
                topics=DATA_TOPICS,
                dst_path=dst_path,
                save_method="PUT",
            )
        ],
    )
    update.id = update_id
    return update


@pytest.mark.asyncio
async def test_updates_queued_on_one_path_do_not_hold_back_another_path():
    """Updates that wait for one path's lock hold no slot, so with more of
    them queued than the cap, an update to another path is still written."""
    cap = 10
    store = _PathGatedStore(held_path="/shared")
    updater = _make_updater(store, cap=cap)

    for i in range(cap + 2):
        await updater.trigger_data_update(_data_update(f"shared{i}", "/shared"))
    await updater.trigger_data_update(_data_update("other", "/other"))

    try:
        await asyncio.wait_for(store.other_path_written.wait(), timeout=5)
    except TimeoutError:
        pytest.fail(
            f"the update to /other waited behind {cap + 2} updates queued on /shared"
        )
    finally:
        store.release.set()
        await asyncio.wait_for(updater._tasks.shutdown(), timeout=30)

    assert store.writes == cap + 3


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, -1])
async def test_cap_of_zero_or_less_applies_a_burst_without_a_cap(cap):
    """A cap of 0 or less turns the cap off: every update of a burst is
    written at once, and none waits for a slot that never comes."""
    burst = 12
    store = _SlowConcurrencyTrackingStore(write_delay=0.2)
    updater = _make_updater(store, cap=cap)

    for i in range(burst):
        await updater.trigger_data_update(_data_update(f"u{i}", f"/p{i:02d}"))

    try:
        await asyncio.wait_for(updater._tasks.shutdown(), timeout=5)
    except TimeoutError:
        pytest.fail(f"a burst of {burst} updates did not finish with a cap of {cap}")

    assert store.writes == burst
    assert store.peak_active == burst
