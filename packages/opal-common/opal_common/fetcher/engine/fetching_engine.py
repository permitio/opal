import asyncio
import uuid
from types import TracebackType  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from typing import Any, Self, cast, override

from opal_common.fetcher.conditional import CacheValidators  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.engine.base_fetching_engine import BaseFetchingEngine
from opal_common.fetcher.engine.core_callbacks import FetchFailureCallback, FetchResultCallback  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.engine.fetch_worker import fetch_worker
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.fetch_targets import EntryFetchGuard  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.fetcher_register import FetcherRegister
from opal_common.fetcher.logger import get_logger
from opal_common.logging_utils.errors import describe_error

logger = get_logger("engine")


class FetchingEngine(BaseFetchingEngine):
    """A Task queue manager for fetching events.

    - Configure with different fetcher providers - via __init__'s register_config or via
      self.register.register_fetcher()
    - Use queue_url() to fetch a given URL with the default FetchProvider
    - Use queue_fetch_event() to fetch data using a configured FetchProvider
    - Use with 'async with' to terminate tasks
    """

    DEFAULT_WORKER_COUNT = 6
    DEFAULT_CALLBACK_TIMEOUT = 10
    DEFAULT_ENQUEUE_TIMEOUT = 10

    @staticmethod
    def gen_uid() -> str:
        """A new unique id for an event."""
        return uuid.uuid4().hex

    def __init__(
        self,
        register_config: dict[str, type[BaseFetchProvider]] | None = None,
        worker_count: int = DEFAULT_WORKER_COUNT,
        callback_timeout: int = DEFAULT_CALLBACK_TIMEOUT,
        enqueue_timeout: float | None = DEFAULT_ENQUEUE_TIMEOUT,
        retry_config: dict[str, Any] | None = None,
        *,
        entry_guard: EntryFetchGuard | None = None,
        quiet: bool = False,
    ) -> None:
        # The internal task queue (created at start_workers)
        self._queue: asyncio.Queue[tuple[FetchEvent, FetchResultCallback]] | None = None
        # Worker working the queue
        self._tasks: list[asyncio.Task[None]] = []
        # register of the fetch providers workers can use; with entry_guard,
        # the engine fetches data source entries or a message's callbacks, and
        # its fetchers refuse what the guard refuses
        self._fetcher_register = FetcherRegister(register_config, entry_guard=entry_guard)
        # core event callback registers
        self._failure_handlers: list[FetchFailureCallback] = []
        # the outcome each handle_url call waits on, by the id of its event
        self._waiters: dict[str, asyncio.Future[Any]] = {}
        # how many workers to run
        self._worker_count: int = worker_count
        # time in seconds before timeout on a fetch callback
        self._callback_timeout = callback_timeout
        # time in seconds before time out on adding a task to queue (when full)
        self._enqueue_timeout = enqueue_timeout
        self._retry_config = retry_config
        self._quiet = quiet

    def start_workers(self) -> None:
        """Create the queue and its workers, unless they run already."""
        if self._queue is None:
            self._queue = asyncio.Queue()
            # create worker tasks
            for _ in range(self._worker_count):
                self.create_worker()

    def _started_queue(self) -> asyncio.Queue[tuple[FetchEvent, FetchResultCallback]]:
        """The queue start_workers made.

        Raises:
            RuntimeError: the workers have not started, or were terminated.
        """
        if self._queue is None:
            msg = "The fetching engine's workers are not running: call start_workers first"
            raise RuntimeError(msg)
        return self._queue

    @property
    @override
    def register(self) -> FetcherRegister:
        """The fetcher providers register."""
        return self._fetcher_register

    @property
    @override
    def fetch_timeout(self) -> float | None:
        """A worker stops a fetch after the callback timeout.

        By then handle_url has given up on it.
        """
        return self._callback_timeout

    @property
    @override
    def quiet(self) -> bool:
        """Whether the workers log a fetch that failed at DEBUG."""
        return self._quiet

    @override
    async def __aenter__(self) -> Self:
        """Async Context manager to cancel tasks on exit."""
        self.start_workers()
        return self

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is not None:
            # Not repr(exc): for aiohttp errors it includes the request headers.
            # The traceback renders str(exc), which does not.
            logger.error(
                "Error occurred within FetchingEngine context: %s",
                describe_error(exc),
                exc_info=(exc_type if exc_type is not None else type(exc), exc, tb),
            )
        await self.terminate_workers()

    async def terminate_workers(self) -> None:
        """Cancel and wait on the internal worker tasks."""
        # Cancel our worker tasks.
        for task in self._tasks:
            task.cancel()
        # Wait until all worker tasks are cancelled.
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        # reset queue
        self._queue = None

    async def handle_url(
        self,
        url: str,
        timeout: float | None = None,  # noqa: ASYNC109  # a public parameter
        **kwargs: Any,
    ) -> Any:  # noqa: ANN401  # the provider's own data type
        """Same as self.queue_url, but returns the fetch's result instead of calling a callback.

        Instead of using a callback, you can wait on this coroutine for the result as a return
        value.

        Args:
            url (str): the URL to fetch from
            timeout (float, optional): time in seconds to wait on the queued fetch task.
                Defaults to self._callback_timeout.
            kwargs: additional args passed to self.queue_url.

        Raises:
            asyncio.TimeoutError: if the given timeout has expired
            the fetch's own error, as soon as the fetch fails (the error the
                engine's failure handlers get)
            also - @see self.queue_fetch_event
        """
        timeout = self._callback_timeout if timeout is None else timeout
        outcome = asyncio.get_running_loop().create_future()

        async def waiter_callback(answer: object) -> None:
            # a result that comes after this call gave up is dropped
            if not outcome.done():
                outcome.set_result(answer)

        event = await self.queue_url(url, waiter_callback, **kwargs)
        # queue_fetch_event gave the event its id
        event_id = cast("str", event.id)
        # no worker can have taken the event yet: queue_url does not give way
        # to other tasks after it puts the event on the queue
        self._waiters[event_id] = outcome
        try:
            return await asyncio.wait_for(outcome, timeout)
        finally:
            del self._waiters[event_id]

    @override
    async def queue_url(
        self,
        url: str,
        callback: FetchResultCallback,
        config: FetcherConfig | dict[Any, Any] | None = None,
        fetcher: str = "HttpFetchProvider",
        validators: CacheValidators | None = None,
    ) -> FetchEvent:
        """Simplified default fetching handler for queuing a fetch task.

        Args:
            url (str): the URL to fetch from
            callback (Coroutine): a callback to call with the fetched result
            config (FetcherConfig, optional): Configuration to be used by the fetcher.
                Defaults to None.
            fetcher (str, optional): Which fetcher class to use. Defaults to "HttpFetchProvider".
            validators (CacheValidators, optional): the validators of the data last fetched
                from the url, for a conditional fetch (see opal_common.fetcher.conditional).
                Defaults to None.

        Returns:
            the queued event (which will be mutated to at least have an Id)

        Raises:
            @see self.queue_fetch_event
        """
        # override default fetcher with (potential) override value from FetcherConfig
        if isinstance(config, dict) and config.get("fetcher", None) is not None:
            # FetchEvent validates that it is a str
            fetcher = config["fetcher"]  # ty: ignore[unsound-assignment]
        elif isinstance(config, FetcherConfig) and config.fetcher is not None:
            fetcher = config.fetcher

        # init a URL event
        event = FetchEvent(
            url=url, fetcher=fetcher, config=config, retry=self._retry_config, validators=validators
        )
        return await self.queue_fetch_event(event, callback)

    @override
    async def queue_fetch_event(
        self,
        event: FetchEvent,
        callback: FetchResultCallback,
        enqueue_timeout: float | None = None,
    ) -> FetchEvent:
        """Basic handler to queue a fetch event for a fetcher class.

        Waits if the queue is full until enqueue_timeout seconds; if enqueue_timeout is None
        returns immediately or raises QueueFull.

        Args:
            event (FetchEvent): the fetch event to queue as a task
            callback (Coroutine): a callback to call with the fetched result
            enqueue_timeout (float): timeout in seconds or None for no timeout, Defaults to
                self.DEFAULT_ENQUEUE_TIMEOUT

        Returns:
            the queued event (which will be mutated to at least have an Id)

        Raises:
            asyncio.QueueFull: if the queue is full and enqueue_timeout is set as None
            asyncio.TimeoutError: if enqueue_timeout is not None, and the queue is full and
                hasn't cleared by the timeout time
            RuntimeError: the workers are not running (see start_workers)
        """
        enqueue_timeout = enqueue_timeout if enqueue_timeout is not None else self._enqueue_timeout
        # Assign a unique identifier for the event
        event.id = self.gen_uid()
        # add to the queue for handling
        # if no timeout we return immediately or raise QueueFull
        if enqueue_timeout is None:
            self._started_queue().put_nowait((event, callback))
        # if timeout
        else:
            await asyncio.wait_for(
                self._started_queue().put((event, callback)),
                enqueue_timeout,
            )
        return event

    def create_worker(self) -> asyncio.Task[None]:
        """Create an asyncio worker to work the engine's queue.

        Engine init starts several workers according to given configuration.

        Raises:
            RuntimeError: start_workers has not made the queue yet.
        """
        task = asyncio.create_task(fetch_worker(self._started_queue(), self))
        self._tasks.append(task)
        return task

    @override
    def register_failure_handler(self, callback: FetchFailureCallback) -> None:
        """Register a callback to be called with exception and original event in case of failure.

        Args:
            callback (FetchFailureCallback): callback to register
        """
        self._failure_handlers.append(callback)

    async def _management_event_handler(
        self, handlers: list[FetchFailureCallback], *args: Any, **kwargs: Any
    ) -> None:
        """Generic management event subscriber caller.

        Args:
            handlers (List[Coroutine]): callback coroutines.
            args: positional arguments each handler is called with.
            kwargs: keyword arguments each handler is called with.
        """
        await asyncio.gather(*(callback(*args, **kwargs) for callback in handlers))

    @override
    async def _on_failure(self, error: Exception, event: FetchEvent) -> None:
        """End the wait of a handle_url call on the event with the error.

        Then call event failure subscribers.

        Args:
            error (Exception): thrown exception
            event (FetchEvent): event which was being handled
        """
        waiter = self._waiters.get(event.id)
        if waiter is not None and not waiter.done():
            waiter.set_exception(error)
        await self._management_event_handler(self._failure_handlers, error, event)
