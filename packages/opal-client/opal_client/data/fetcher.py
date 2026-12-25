import asyncio
from typing import TYPE_CHECKING, Any, Self

from opal_client.config import opal_client_config
from opal_common.config import opal_common_config
from opal_common.fetcher import FetchingEngine
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from tenacity import stop_after_attempt

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import TracebackType

    from opal_client.policy_store.base_policy_store_client import JsonableValue
    from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
    from opal_common.fetcher.events import FetcherConfig
    from opal_common.fetcher.fetch_targets import EntryFetchGuard


class DataFetcher:
    """Fetches policy data from backend."""

    def __init__(
        self, *, entry_guard: EntryFetchGuard | None = None, one_attempt: bool = False
    ) -> None:
        """Creates the fetching engine, retrying as OPAL_DATA_UPDATER_CONN_RETRY says.

        Args:
            entry_guard (EntryFetchGuard, optional): for a fetcher of data source
                entries, or of the callbacks a data update message names, what
                their requests may not reach; None checks nothing.
            one_attempt (bool, optional): make each fetch once, and leave it to the
                caller to log a failure: for a caller that makes the fetch again itself.
        """
        retry_config: dict[str, Any] = (
            {"stop": stop_after_attempt(1)}
            if one_attempt
            else opal_client_config.DATA_UPDATER_CONN_RETRY.toTenacityConfig()
        )
        retry_config["reraise"] = True  # This is currently not configurable

        # The underlying fetching engine
        self._engine = FetchingEngine(
            worker_count=opal_common_config.FETCHING_WORKER_COUNT,
            callback_timeout=opal_common_config.FETCHING_CALLBACK_TIMEOUT,
            enqueue_timeout=opal_common_config.FETCHING_ENQUEUE_TIMEOUT,
            retry_config=retry_config,
            entry_guard=entry_guard,
            quiet=one_attempt,
        )

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Context handler to terminate internal tasks."""
        await self.stop()

    async def start(self) -> None:
        """Starts the fetching engine's workers."""
        self._engine.start_workers()

    async def stop(self) -> None:
        """Release internal tasks and resources."""
        await self._engine.terminate_workers()

    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None,
        data: JsonableValue | None,
    ) -> JsonableValue | ValidatedData | None:
        """Helper function wrapping self._engine.handle_url.

        A fetch whose config asks for conditional requests returns ValidatedData: see
        opal_common.fetcher.conditional.
        """
        if data is not None:
            logger.info(
                "Data provided inline for url: {url}",
                url=None if url is None else redact_url(url),
            )
            return data

        if url is None:
            logger.error("Invalid data update: no embedded data or URL")
            return None

        logger.info("Fetching data from url: {url}", url=redact_url(url))
        # ask the engine to get our data
        return await self._engine.handle_url(url, config=config)

    async def handle_url_if_modified(
        self,
        url: str,
        config: FetcherConfig | dict[str, Any] | None,
        validators: CacheValidators,
    ) -> JsonableValue | ValidatedData | NotModified:
        """Fetches ``url`` with the validators of the data last fetched from it.

        Args:
            url: where to fetch the data from.
            config: how to fetch it. Only one that asks for conditional requests sends the
                validators: see opal_common.fetcher.conditional.
            validators: those of the data last fetched from ``url``.

        Returns:
            The data with its validators, or NotModified while it is the same as when it had
            ``validators``. A fetch provider that does not make conditional requests returns
            the data alone.
        """
        logger.info("Fetching data from url, if modified: {url}", url=redact_url(url))
        return await self._engine.handle_url(url, config=config, validators=validators)

    async def handle_urls(
        self, urls: Sequence[tuple[str, FetcherConfig, JsonableValue | None]]
    ) -> list[tuple[str, FetcherConfig, Any]]:
        """Fetch data for each given url with the (optional) fetching configuration.

        Returns the resulting data mapped to each URL.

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
        return [
            (url, config, result)
            for (url, config, data), result in zip(urls, results, strict=False)
            if result is not None  # a None result (no data and no url) is left out
        ]
