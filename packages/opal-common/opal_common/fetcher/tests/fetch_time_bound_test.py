"""A fetch takes a fetch worker for a bounded time.

Each fetch (the provider's fetch and processing of the result) is given the
engine's callback timeout, the time ``handle_url`` waits for it. A fetch that
runs longer is stopped with a WARNING and reported to the failure handlers,
and its worker takes the next event: one stalled source no longer holds a
worker, and with it every update queued behind it, for good.

The RPC fetch provider connects once per attempt, so the event's retry
configuration (OPAL_DATA_UPDATER_CONN_RETRY in opal-client) bounds its
attempts, instead of the RPC library retrying the connection forever.
"""

import asyncio
import logging
import socket

import pytest
from opal_common.fetcher import FetchingEngine
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.providers.fastapi_rpc_fetch_provider import (
    FastApiRpcFetchProvider,
)
from tenacity import stop_after_attempt, wait_none


class StalledProvider(BaseFetchProvider):
    async def _fetch_(self):
        await asyncio.Event().wait()


class QuickProvider(BaseFetchProvider):
    async def _fetch_(self):
        return "quick result"


def _engine(**kwargs) -> FetchingEngine:
    return FetchingEngine(
        register_config={
            "StalledProvider": StalledProvider,
            "QuickProvider": QuickProvider,
            "FastApiRpcFetchProvider": FastApiRpcFetchProvider,
        },
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_stalled_fetch_frees_its_worker_at_the_callback_timeout(caplog):
    failures = []

    async def on_failure(error, event):
        failures.append((type(error), event.url))

    async with _engine(worker_count=1, callback_timeout=1) as engine:
        engine.register_failure_handler(on_failure)
        with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
            with pytest.raises(asyncio.TimeoutError):
                await engine.handle_url(
                    "https://stalled.example/data",
                    config={"fetcher": "StalledProvider"},
                )
            result = await engine.handle_url(
                "https://quick.example/data", config={"fetcher": "QuickProvider"}
            )

    assert result == "quick result"
    assert failures == [(asyncio.TimeoutError, "https://stalled.example/data")]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "https://stalled.example/data" in r.getMessage()
        and "1 seconds" in r.getMessage()
        for r in warnings
    )


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.asyncio
async def test_an_rpc_fetch_stops_after_the_events_attempts():
    failed = asyncio.Event()
    failures = []

    async def on_failure(error, event):
        failures.append(error)
        failed.set()

    retry = {"stop": stop_after_attempt(2), "wait": wait_none(), "reraise": True}
    async with _engine(worker_count=1, retry_config=retry) as engine:
        engine.register_failure_handler(on_failure)

        async def ignore(result):
            pass

        await engine.queue_url(
            f"ws://127.0.0.1:{_unused_port()}/rpc",
            ignore,
            config={
                "fetcher": "FastApiRpcFetchProvider",
                "rpc_method_name": "get_data",
                "rpc_arguments": {},
            },
        )
        await asyncio.wait_for(failed.wait(), timeout=5)

    assert len(failures) == 1
    assert isinstance(failures[0], OSError)
