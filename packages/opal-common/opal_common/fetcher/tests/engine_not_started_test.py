"""A fetching engine whose workers are not running refuses to queue or to add a worker."""

import pytest
from opal_common.fetcher import FetchingEngine


async def _no_callback(_result: object) -> None:
    pass


@pytest.mark.asyncio
async def test_a_url_is_not_queued_before_the_workers_start() -> None:
    engine = FetchingEngine()

    with pytest.raises(RuntimeError, match="call start_workers first"):
        await engine.queue_url("https://data.example.test", _no_callback)


@pytest.mark.asyncio
async def test_a_worker_is_not_added_before_the_workers_start() -> None:
    engine = FetchingEngine()

    with pytest.raises(RuntimeError, match="call start_workers first"):
        engine.create_worker()


@pytest.mark.asyncio
async def test_a_url_is_not_queued_after_the_workers_stop() -> None:
    engine = FetchingEngine()
    engine.start_workers()
    await engine.terminate_workers()

    with pytest.raises(RuntimeError, match="call start_workers first"):
        await engine.queue_url("https://data.example.test", _no_callback)
