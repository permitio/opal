import asyncio
import logging
from typing import TYPE_CHECKING, Any

from opal_common.fetcher.engine.base_fetching_engine import BaseFetchingEngine  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.engine.core_callbacks import FetchResultCallback  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.events import FetchEvent  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.fetch_provider import BaseFetchProvider  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.fetch_targets import FetchTargetRefusedError
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import redact_url

if TYPE_CHECKING:
    from opal_common.fetcher.fetcher_register import FetcherRegister

logger = get_logger("fetch_worker")


async def _fetch_and_process(
    fetcher: BaseFetchProvider,
) -> Any:  # noqa: ANN401  # the provider's own data type
    async with fetcher:
        res = await fetcher.fetch()
        return await fetcher.process(res)


async def _report_failure(engine: BaseFetchingEngine, error: Exception, event: FetchEvent) -> None:
    """Hand ``error`` to the engine's failure handlers."""
    await engine._on_failure(error, event)  # noqa: SLF001  # the worker reports to its own engine


async def fetch_worker(
    queue: asyncio.Queue[tuple[FetchEvent, FetchResultCallback]], engine: BaseFetchingEngine
) -> None:
    """The worker task performing items added to the Engine's Queue.

    Each fetch gets ``engine.fetch_timeout`` seconds; one that runs longer is
    stopped and reported to the engine's failure handlers, and the worker
    takes the next event. A fetch that fails is logged, at DEBUG when the
    engine is quiet.

    Args:
        queue (asyncio.Queue): The Queue
        engine (BaseFetchingEngine): The engine itself
    """
    register: FetcherRegister = engine.register
    while True:
        # types
        event: FetchEvent | None
        callback: FetchResultCallback | None
        # get a event from the queue
        event, callback = await queue.get()
        # take care of it
        fetcher = data = None
        try:
            # get fetcher for the event
            fetcher = register.get_fetcher_for_event(event)
            deadline = asyncio.timeout(engine.fetch_timeout)
            try:
                async with deadline:
                    data = await _fetch_and_process(fetcher)
            except TimeoutError as err:
                if not deadline.expired():
                    raise
                logger.log(
                    logging.DEBUG if engine.quiet else logging.WARNING,
                    "Fetch from %s did not complete within %s seconds; stopped it",
                    redact_url(event.url),
                    engine.fetch_timeout,
                )
                await _report_failure(engine, err, event)
                continue
            # callback to event owner
            try:
                await callback(data)
            except Exception as err:
                logger.exception("Fetcher callback - %s failed", callback)
                await _report_failure(engine, err, event)
        except FetchTargetRefusedError as err:
            # the fetch provider has logged the refusal, as a WARNING
            await _report_failure(engine, err, event)
        except Exception as err:
            logger.log(
                logging.DEBUG if engine.quiet else logging.ERROR,
                "Failed to process fetch event",
                exc_info=True,
            )
            await _report_failure(engine, err, event)
        finally:
            # Notify the queue that the "work item" has been processed.
            queue.task_done()
            # Drop references to the processed event and its (potentially large)
            # fetched payload. Otherwise these locals stay bound in the worker's
            # frame while it blocks on the next `queue.get()`, so every idle
            # worker pins its last dataset in memory indefinitely
            # (one retained copy per worker -> a memory high-water mark that only
            # resets on process restart). See issues #770 / #844.
            event = callback = fetcher = data = None
