import asyncio
from typing import Any, List, Optional, Tuple

from opal_client.config import opal_client_config
from opal_client.policy_store.base_policy_store_client import JsonableValue
from opal_common.config import opal_common_config
from opal_common.fetcher import FetchingEngine
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.fetcher.fetch_targets import EntryFetchGuard
from opal_common.http_utils import redact_url
from opal_common.logger import logger


class DataFetcher:
    """Fetches policy data from backend."""

    def __init__(self, *, entry_guard: Optional[EntryFetchGuard] = None):
        """
        Args:
            entry_guard (EntryFetchGuard, optional): for a fetcher of data source
                entries, or of the callbacks a data update message names, what
                their requests may not reach; None checks nothing.
        """
        retry_config = opal_client_config.DATA_UPDATER_CONN_RETRY.toTenacityConfig()
        retry_config["reraise"] = True  # This is currently not configurable

        # The underlying fetching engine
        self._engine = FetchingEngine(
            worker_count=opal_common_config.FETCHING_WORKER_COUNT,
            callback_timeout=opal_common_config.FETCHING_CALLBACK_TIMEOUT,
            enqueue_timeout=opal_common_config.FETCHING_ENQUEUE_TIMEOUT,
            retry_config=retry_config,
            entry_guard=entry_guard,
        )

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        """Context handler to terminate internal tasks."""
        await self.stop()

    async def start(self):
        self._engine.start_workers()

    async def stop(self):
        """Release internal tasks and resources."""
        await self._engine.terminate_workers()

    async def handle_url(
        self,
        url: str,
        config: dict,
        data: Optional[JsonableValue],
        validators: Optional[CacheValidators] = None,
    ) -> Optional[JsonableValue]:
        """Helper function wrapping self._engine.handle_url.

        ``validators`` are passed on for a conditional fetch; see
        ``opal_common.fetcher.conditional``.
        """
        if data is not None:
            logger.info("Data provided inline for url: {url}", url=redact_url(url))
            return data

        if url is None:
            logger.error("Invalid data update: no embedded data or URL")
            return None

        logger.info("Fetching data from url: {url}", url=redact_url(url))
        try:
            # ask the engine to get our data
            # Only pass validators when there are some, so an engine whose
            # queue_url predates them keeps working
            extra_kwargs = {"validators": validators} if validators is not None else {}
            response = await self._engine.handle_url(url, config=config, **extra_kwargs)
            return response
        except asyncio.TimeoutError:
            logger.exception("Timeout while fetching url: {url}", url=redact_url(url))
            raise

    async def handle_urls(
        self, urls: List[Tuple[str, FetcherConfig, Optional[JsonableValue]]]
    ) -> List[Tuple[str, FetcherConfig, Any]]:
        """Fetch data for each given url with the (optional) fetching
        configuration; return the resulting data mapped to each URL.

        Args:
            urls (List[Tuple[str, FetcherConfig, Optional[JsonableValue]]]): Urls
                (with their fetching configuration and any inline data) to fetch.

        Returns:
            List[Tuple[str,FetcherConfig, Any]]: urls mapped to their resulting fetched data
        """

        # tasks
        tasks = []
        # create a task for each url
        for url, config, data in urls:
            tasks.append(self.handle_url(url, config, data))
        # wait for all data fetches to complete
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Map results with their matching urls and config
        results_with_url_and_config = [
            (url, config, result)
            for (url, config, data), result in zip(urls, results)
            if result is not None  # FIXME ignores None results
        ]

        return results_with_url_and_config
