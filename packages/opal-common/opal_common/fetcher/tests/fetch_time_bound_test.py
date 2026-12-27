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
from typing import Any, Never, override

import pytest
from opal_common.fetcher import FetchEvent, FetchingEngine
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.providers.fastapi_rpc_fetch_provider import (
    FastApiRpcFetchProvider,
)
from opal_common.tests.keyless_start import free_port as _unused_port
from opal_common.tests.loop_clock import LoopClock
from tenacity import stop_after_attempt, wait_none

# A bound on a fetch that runs out only once a test moves the loop's clock past it.
CALLBACK_TIMEOUT = 3600
# Longer than any wait a test expects to end.
STUCK_AFTER = 30


class QuickProvider(BaseFetchProvider):
    @override
    async def _fetch_(self) -> str:
        return "quick result"


class FailingProvider(BaseFetchProvider):
    @override
    async def _fetch_(self) -> Never:
        msg = "no table named t1"
        raise LookupError(msg)


def _engine(**kwargs: Any) -> FetchingEngine:
    return FetchingEngine(
        register_config={
            "QuickProvider": QuickProvider,
            "FailingProvider": FailingProvider,
            "FastApiRpcFetchProvider": FastApiRpcFetchProvider,
        },
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_failed_fetch_raises_its_own_error_at_once() -> None:
    """Not at the callback timeout, which does not run out here."""
    once = {"stop": stop_after_attempt(1), "reraise": True}
    async with _engine(
        worker_count=1, callback_timeout=CALLBACK_TIMEOUT, retry_config=once
    ) as engine:
        with pytest.raises(LookupError, match="no table named t1"):
            async with asyncio.timeout(STUCK_AFTER):
                await engine.handle_url(
                    "https://failing.example/data",
                    config={"fetcher": "FailingProvider"},
                )


@pytest.mark.asyncio
async def test_a_quiet_engine_leaves_a_failed_fetch_to_its_caller_to_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    once = {"stop": stop_after_attempt(1), "reraise": True}
    async with _engine(
        worker_count=1, callback_timeout=CALLBACK_TIMEOUT, retry_config=once, quiet=True
    ) as engine:
        with (
            caplog.at_level(logging.INFO, logger="opal.fetcher"),
            pytest.raises(LookupError, match="no table named t1"),
        ):
            async with asyncio.timeout(STUCK_AFTER):
                await engine.handle_url(
                    "https://failing.example/data",
                    config={"fetcher": "FailingProvider"},
                )

    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


_HELD_URL = "https://held.example/data"
_QUICK_URL = "https://quick.example/data"


class _HeldFetch:
    """A fetch that starts, then ends when the test releases it.

    It ends with a result, or, when it ``fails``, with an error the fetch worker logs as an ERROR.
    """

    def __init__(self, *, fails: bool) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.error = LookupError("no table named t1") if fails else None
        # what the engine's failure handlers get
        self.failures: list[Exception] = []
        self.expected_failures: list[Exception | None] = [self.error] if fails else []
        self.expected_errors: list[str] = ["Failed to process fetch event"] if fails else []
        held = self

        class HeldProvider(BaseFetchProvider):
            @override
            async def _fetch_(self) -> str:
                held.started.set()
                await held.release.wait()
                if held.error is not None:
                    raise held.error
                return "late result"

        self.provider = HeldProvider


def _held_engine(held: _HeldFetch) -> FetchingEngine:
    """One worker, so the next event waits for the held fetch to end."""
    once = {"stop": stop_after_attempt(1), "reraise": True}
    engine = _engine(worker_count=1, callback_timeout=CALLBACK_TIMEOUT, retry_config=once)
    engine.register.register_fetcher("HeldProvider", held.provider)

    async def on_failure(error: Exception, _event: FetchEvent) -> None:
        held.failures.append(error)

    engine.register_failure_handler(on_failure)
    return engine


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_a_stalled_fetch_frees_its_worker_at_the_callback_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = LoopClock()
    failures: list[tuple[type[Exception], str]] = []

    async def on_failure(error: Exception, event: FetchEvent) -> None:
        failures.append((type(error), event.url))

    stalled = _HeldFetch(fails=False)
    async with _held_engine(stalled) as engine:
        engine.register_failure_handler(on_failure)
        with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
            caller = asyncio.create_task(
                engine.handle_url(_HELD_URL, config={"fetcher": "HeldProvider"})
            )
            await asyncio.wait_for(stalled.started.wait(), STUCK_AFTER)
            clock.advance(CALLBACK_TIMEOUT)
            with pytest.raises(TimeoutError):
                await caller
            async with asyncio.timeout(STUCK_AFTER):
                result = await engine.handle_url(_QUICK_URL, config={"fetcher": "QuickProvider"})

    assert result == "quick result"
    assert failures == [(TimeoutError, _HELD_URL)]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        _HELD_URL in message and f"{CALLBACK_TIMEOUT} seconds" in message for message in warnings
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["late-result", "late-error"])
async def test_a_fetch_that_ends_after_its_wait_timed_out_is_dropped(
    caplog: pytest.LogCaptureFixture, *, fails: bool
) -> None:
    """The wait times out and takes its waiter with it.

    The fetch's late result is dropped, its late error goes to the failure handlers only, and
    the worker takes the next event.
    """
    clock = LoopClock()
    held = _HeldFetch(fails=fails)
    async with _held_engine(held) as engine:
        with caplog.at_level(logging.WARNING):
            caller = asyncio.create_task(
                engine.handle_url(
                    _HELD_URL,
                    timeout=CALLBACK_TIMEOUT / 2,
                    config={"fetcher": "HeldProvider"},
                )
            )
            await asyncio.wait_for(held.started.wait(), STUCK_AFTER)
            clock.advance(CALLBACK_TIMEOUT / 2)
            with pytest.raises(TimeoutError):
                await caller
            assert engine._waiters == {}
            held.release.set()
            result = await engine.handle_url(_QUICK_URL, config={"fetcher": "QuickProvider"})

    assert result == "quick result"
    assert engine._waiters == {}
    assert held.failures == held.expected_failures
    assert _errors(caplog) == held.expected_errors


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["result", "error"])
@pytest.mark.parametrize("first", ["cancel", "fetch-end"])
async def test_a_cancelled_wait_leaves_no_waiter(
    caplog: pytest.LogCaptureFixture, first: str, *, fails: bool
) -> None:
    """The caller is cancelled as its fetch ends.

    The worker gets to the fetch's outcome after the cancel, before the cancelled call has
    cleaned up ("cancel"), or settles the outcome before the cancel ("fetch-end"). Either way
    the outcome is dropped, the fetch's own error is the only ERROR, the waiter goes, and the
    worker takes the next event.
    """
    held = _HeldFetch(fails=fails)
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
            result = await engine.handle_url(_QUICK_URL, config={"fetcher": "QuickProvider"})

    assert result == "quick result"
    assert held.failures == held.expected_failures
    assert _errors(caplog) == held.expected_errors


@pytest.mark.asyncio
async def test_an_rpc_fetch_stops_after_the_events_attempts() -> None:
    failed = asyncio.Event()
    failures: list[Exception] = []

    async def on_failure(error: Exception, _event: FetchEvent) -> None:
        failures.append(error)
        failed.set()

    retry = {"stop": stop_after_attempt(2), "wait": wait_none(), "reraise": True}
    # The callback timeout's TimeoutError is an OSError too: it must not end the fetch first.
    async with _engine(
        worker_count=1, callback_timeout=CALLBACK_TIMEOUT, retry_config=retry
    ) as engine:
        engine.register_failure_handler(on_failure)

        async def ignore(_result: object) -> None:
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
        await asyncio.wait_for(failed.wait(), STUCK_AFTER)

    assert len(failures) == 1
    assert isinstance(failures[0], OSError)
