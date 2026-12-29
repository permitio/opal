from types import TracebackType  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from typing import Any, Self

from opal_common.fetcher.conditional import CacheValidators  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.engine.core_callbacks import FetchFailureCallback, FetchResultCallback  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.events import FetcherConfig, FetchEvent  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.fetcher_register import FetcherRegister  # noqa: TC002  # inspect.signature evaluates signatures at runtime


class BaseFetchingEngine:
    """An interface base class for a task queue manager used for fetching events."""

    @property
    def register(self) -> FetcherRegister:
        """Access to the underlying fetcher providers register."""
        raise NotImplementedError

    @property
    def fetch_timeout(self) -> float | None:
        """Seconds a worker gives one fetch before it stops it (None: no limit)."""
        return None

    @property
    def quiet(self) -> bool:
        """Whether a fetch that failed is logged at DEBUG, by a worker, and not as an error.

        For an engine whose caller logs what its fetches raise, and makes them again itself.
        """
        return False

    async def __aenter__(self) -> Self:
        """Async Context manager to cancel tasks on exit."""
        raise NotImplementedError

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        raise NotImplementedError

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
        """
        raise NotImplementedError

    async def queue_fetch_event(
        self, event: FetchEvent, callback: FetchResultCallback
    ) -> FetchEvent:
        """Basic handler to queue a fetch event for a fetcher class.

        Waits if the queue is full.

        Args:
            event (FetchEvent): the fetch event to queue as a task
            callback (Coroutine): a callback to call with the fetched result
        Returns:
            the queued event (which will be mutated to at least have an Id)
        """
        raise NotImplementedError

    def register_failure_handler(self, callback: FetchFailureCallback) -> None:
        """Register a callback to be called with exception and original event in case of failure.

        Args:
            callback (FetchFailureCallback): callback to register
        """
        raise NotImplementedError

    async def _on_failure(self, error: Exception, event: FetchEvent) -> None:
        """Call event failure subscribers.

        Args:
            error (Exception): thrown exception
            event (FetchEvent): event which was being handled
        """
        raise NotImplementedError
