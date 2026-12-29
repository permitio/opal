"""Regression test for fetch-worker frame retention (issues #770 / #844).

A fetch worker loops `while True: event, callback = await queue.get(); ...`. Python
keeps a frame's locals bound until they are reassigned or the frame exits, so an
idle worker blocked on the next `queue.get()` used to keep the PREVIOUS fetch's
locals (`event`, `fetcher`, `res`, `data`) alive — pinning the last fetched
dataset (and its HTTP response) in memory, one retained copy per worker, until
process restart. This test fails if that cleanup is removed.
"""

import asyncio
import gc
import weakref
from typing import Never, override

import pytest
from opal_common.fetcher import FetchEvent, FetchingEngine
from opal_common.fetcher.fetch_provider import BaseFetchProvider


class _Payload:
    """A weakref-able stand-in for a large fetched dataset."""


class _SentinelProvider(BaseFetchProvider):
    @override
    async def _fetch_(self) -> _Payload:
        return _Payload()

    @override
    async def _process_(self, data: _Payload) -> _Payload:
        return data


async def _worker_idle(engine: FetchingEngine) -> None:
    """Wait until the engine's worker has handled every event.

    It reports the last one done and blocks on the next ``queue.get()`` in one loop turn.
    """
    queue = engine._queue
    assert queue is not None
    await asyncio.wait_for(queue.join(), 30)


@pytest.mark.asyncio
async def test_idle_worker_does_not_retain_last_payload() -> None:
    async with FetchingEngine(worker_count=1) as engine:
        engine.register.register_fetcher("SentinelProvider", _SentinelProvider)

        result = await engine.handle_url("sentinel://x", fetcher="SentinelProvider")
        assert isinstance(result, _Payload)

        ref = weakref.ref(result)
        del result  # drop the caller's reference

        # The single worker is now idle, blocked on the next queue.get(). Its frame
        # must not still bind the payload from the fetch it just completed. The
        # event loop itself lets go of it within a few turns.
        await _worker_idle(engine)
        collected = False
        for _ in range(20):
            await asyncio.sleep(0)
            gc.collect()
            if ref() is None:
                collected = True
                break

        assert collected, (
            "fetch worker retained the last fetched payload in its frame while idle "
            "-> per-worker memory high-water mark (regression of #770/#844 fix)"
        )


@pytest.mark.asyncio
async def test_worker_releases_the_payload_when_the_callback_fails() -> None:
    failures: list[tuple[type[Exception], str]] = []
    refs: list[weakref.ref[object]] = []

    async def on_failure(error: Exception, event: FetchEvent) -> None:
        failures.append((type(error), event.url))

    async def failing_callback(answer: object) -> Never:
        refs.append(weakref.ref(answer))
        # pytest keeps the failure's log record, whose traceback holds this frame.
        del answer
        msg = "callback failed"
        raise RuntimeError(msg)

    async with FetchingEngine(worker_count=1) as engine:
        engine.register.register_fetcher("SentinelProvider", _SentinelProvider)
        engine.register_failure_handler(on_failure)
        await engine.queue_url("sentinel://x", failing_callback, fetcher="SentinelProvider")
        await _worker_idle(engine)
        assert failures == [(RuntimeError, "sentinel://x")]

        for _ in range(20):
            await asyncio.sleep(0)
            gc.collect()
            if refs[0]() is None:
                break
        assert refs[0]() is None, (
            "fetch worker retained the payload of a fetch whose callback failed"
        )
