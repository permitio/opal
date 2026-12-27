"""An engine with no enqueue timeout queues a fetch at once and returns its event."""

import asyncio
from typing import override

import pytest
from opal_common.fetcher import FetchingEngine
from opal_common.fetcher.fetch_provider import BaseFetchProvider


class _Echo(BaseFetchProvider):
    @override
    async def _fetch_(self) -> str:
        return self._url


@pytest.mark.asyncio
async def test_a_fetch_is_queued_and_its_event_returned() -> None:
    results: asyncio.Queue[object] = asyncio.Queue()

    async with FetchingEngine({"_Echo": _Echo}, enqueue_timeout=None) as engine:
        event = await engine.queue_url("echo://here", results.put, fetcher="_Echo")
        async with asyncio.timeout(30):
            result = await results.get()

    assert event.url == "echo://here"
    assert event.id is not None
    assert result == "echo://here"
