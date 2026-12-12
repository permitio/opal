"""A fetch takes a fetch worker for a bounded time.

Each fetch (the provider's fetch and processing of the result) is given the
engine's callback timeout, the time ``handle_url`` waits for it. A fetch that
runs longer is stopped with a WARNING and reported to the failure handlers,
and its worker takes the next event: one stalled source no longer holds a
worker, and with it every update queued behind it, for good.

``handle_url`` waits on the fetch's outcome: a fetch that fails raises its own
error to the caller as soon as it fails, and only a fetch that runs out the
callback timeout raises TimeoutError. A wait that ends early, at its timeout
or by a cancel, takes its waiter with it; a result or an error the fetch ends
with afterwards is dropped, and the worker takes the next event.

The RPC fetch provider connects once per attempt, so the event's retry
configuration (OPAL_DATA_UPDATER_CONN_RETRY in opal-client) bounds its
attempts, instead of the RPC library retrying the connection forever.
"""

import asyncio
import gc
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


class FailingProvider(BaseFetchProvider):
    async def _fetch_(self):
        raise LookupError("no table named t1")


def _engine(**kwargs) -> FetchingEngine:
    return FetchingEngine(
        register_config={
            "StalledProvider": StalledProvider,
            "QuickProvider": QuickProvider,
            "FailingProvider": FailingProvider,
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


@pytest.mark.asyncio
async def test_a_failed_fetch_raises_its_own_error_at_once():
    once = {"stop": stop_after_attempt(1), "reraise": True}
    async with _engine(worker_count=1, callback_timeout=5, retry_config=once) as engine:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(LookupError, match="no table named t1"):
            await engine.handle_url(
                "https://failing.example/data", config={"fetcher": "FailingProvider"}
            )
        waited = loop.time() - started

    assert waited < 1


_HELD_URL = "https://held.example/data"
_QUICK_URL = "https://quick.example/data"


class _HeldFetch:
    """A fetch that starts, then ends when the test releases it: with a result,
    or, when it ``fails``, with an error the fetch worker logs as an ERROR."""

    def __init__(self, fails: bool):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.error = LookupError("no table named t1") if fails else None
        # what the engine's failure handlers get
        self.failures = []
        self.expected_failures = [self.error] if fails else []
        self.expected_errors = ["Failed to process fetch event"] if fails else []
        held = self

        class HeldProvider(BaseFetchProvider):
            async def _fetch_(self):
                held.started.set()
                await held.release.wait()
                if held.error is not None:
                    raise held.error
                return "late result"

        self.provider = HeldProvider


def _held_engine(held: _HeldFetch) -> FetchingEngine:
    """One worker, so the next event waits for the held fetch to end. The
    worker's own bound on a fetch is longer than the test runs."""
    once = {"stop": stop_after_attempt(1), "reraise": True}
    engine = _engine(worker_count=1, callback_timeout=5, retry_config=once)
    engine.register.register_fetcher("HeldProvider", held.provider)

    async def on_failure(error, event):
        held.failures.append(error)

    engine.register_failure_handler(on_failure)
    return engine


def _errors(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["late-result", "late-error"])
async def test_a_fetch_that_ends_after_its_wait_timed_out_is_dropped(caplog, fails):
    """The wait times out and takes its waiter with it. The fetch's late result
    is dropped, its late error goes to the failure handlers only, and the
    worker takes the next event."""
    held = _HeldFetch(fails)
    async with _held_engine(held) as engine:
        with caplog.at_level(logging.WARNING):
            with pytest.raises(TimeoutError):
                await engine.handle_url(
                    _HELD_URL, timeout=0.1, config={"fetcher": "HeldProvider"}
                )
            assert held.started.is_set()
            assert engine._waiters == {}
            held.release.set()
            result = await engine.handle_url(
                _QUICK_URL, config={"fetcher": "QuickProvider"}
            )

    assert result == "quick result"
    assert engine._waiters == {}
    assert held.failures == held.expected_failures
    assert _errors(caplog) == held.expected_errors


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["result", "error"])
@pytest.mark.parametrize("first", ["cancel", "fetch-end"])
async def test_a_cancelled_wait_leaves_no_waiter(caplog, fails, first):
    """The caller is cancelled as its fetch ends. The worker gets to the
    fetch's outcome after the cancel, before the cancelled call has cleaned up
    ("cancel"), or settles the outcome before the cancel ("fetch-end"). Either
    way the outcome is dropped, the fetch's own error is the only ERROR, the
    waiter goes, and the worker takes the next event."""
    held = _HeldFetch(fails)
    async with _held_engine(held) as engine:
        with caplog.at_level(logging.WARNING):
            caller = asyncio.create_task(
                engine.handle_url(_HELD_URL, config={"fetcher": "HeldProvider"})
            )
            await held.started.wait()
            (waiter,) = engine._waiters.values()
            # wakes the worker before any task woken after this line
            held.release.set()
            if first == "fetch-end":
                await asyncio.sleep(0)
            caller.cancel()
            assert waiter.done()
            assert waiter.cancelled() == (first == "cancel")
            await asyncio.wait([caller])
            assert caller.cancelled()
            assert engine._waiters == {}
            # asyncio reports an error no one took from a future when the
            # future is collected
            del caller, waiter
            gc.collect()
            result = await engine.handle_url(
                _QUICK_URL, config={"fetcher": "QuickProvider"}
            )

    assert result == "quick result"
    assert held.failures == held.expected_failures
    assert _errors(caplog) == held.expected_errors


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
