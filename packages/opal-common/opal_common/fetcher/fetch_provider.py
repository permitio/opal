from typing import Optional

from opal_common.fetcher.events import FetchEvent
from opal_common.fetcher.fetch_targets import EntryFetchGuard, FetchTargetRefusedError
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import FetchCertificateError
from tenacity import (
    retry,
    retry_if_exception_type,
    retry_if_not_exception_type,
    stop,
    wait,
)

logger = get_logger("opal.providers")


class BaseFetchProvider:
    """Base class for data fetching providers.

    - Override self._fetch_ to implement fetching
    - call self.fetch() to retrieve data (wrapped in retries and safe execution guards)
    - override __aenter__ and __aexit__ for async context
    """

    DEFAULT_RETRY_CONFIG = {
        "wait": wait.wait_random_exponential(),
        "stop": stop.stop_after_attempt(200),
        "reraise": True,
    }

    def __init__(self, event: FetchEvent, retry_config=None) -> None:
        """
        Args:
            event (FetchEvent): the event desciring what we should fetch
            retry_config (dict): Tenacity.retry config (@see https://tenacity.readthedocs.io/en/latest/api.html#retry-main-api) for retrying fetching
        """
        # convert the event as needed and save it
        self._event = self.parse_event(event)
        self._url = event.url
        self._retry_config = (
            retry_config if retry_config is not None else self.DEFAULT_RETRY_CONFIG
        )
        self._entry_guard: Optional[EntryFetchGuard] = None

    def parse_event(self, event: FetchEvent) -> FetchEvent:
        """Parse the event (And config within it) into the right object type.

        Args:
            event (FetchEvent): the event to be parsed

        Returns:
            FetchEvent: an event deriving from FetchEvent
        """
        return event

    async def fetch(self):
        """Fetch and return data.

        Calls self._fetch_ with a retry mechanism. A FetchTargetRefusedError
        or a FetchCertificateError is not retried: the same target would be
        refused, or its certificate fail, again.
        """
        config = dict(self._retry_config)
        config["retry"] = retry_if_not_exception_type(
            (FetchTargetRefusedError, FetchCertificateError)
        ) & config.get("retry", retry_if_exception_type())
        attempter = retry(**config)(self._fetch_)
        res = await attempter()
        return res

    async def process(self, data):
        try:
            return await self._process_(data)
        except:
            logger.exception("Failed to process fetched data")
            raise

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type=None, exc_val=None, tb=None):
        pass

    async def _fetch_(self):
        """Internal fetch operation called by self.fetch() Override this method
        to implement a new fetch provider."""
        pass

    async def _process_(self, data):
        return data

    def set_entry_guard(self, guard: Optional[EntryFetchGuard]):
        """Fetch a data source entry, or a callback a data update message
        names: refuse the targets ``guard`` refuses.

        The HTTP and RPC fetch providers check each address they connect
        to, and the HTTP one each redirect's URL; other providers may ignore
        it (the data updater, or the callbacks register, has checked the URL
        as written already).
        """
        self._entry_guard = guard

    def set_retry_config(self, retry_config: dict):
        """Set the configuration for retrying failed fetches.

        @see self.DEFAULT_RETRY_CONFIG

        Args:
            retry_config (dict): Tenacity retry config
        """
        self._retry_config = retry_config
