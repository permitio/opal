from typing import Dict, Optional, Type

from opal_common.config import opal_common_config
from opal_common.fetcher.events import FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.fetch_targets import EntryFetchGuard
from opal_common.fetcher.logger import get_logger
from opal_common.fetcher.providers.http_fetch_provider import HttpFetchProvider

logger = get_logger("opal.fetcher_register")


class FetcherRegisterException(Exception):
    pass


class NoMatchingFetchProviderException(FetcherRegisterException):
    pass


class FetcherRegister:
    """A store for fetcher providers."""

    # Builtin fetchers
    BASIC_CONFIG = {
        "HttpFetchProvider": HttpFetchProvider,
    }

    def __init__(
        self,
        config: Optional[Dict[str, BaseFetchProvider]] = None,
        entry_guard: Optional[EntryFetchGuard] = None,
    ) -> None:
        """
        Args:
            config: The providers by name; None loads OPAL_FETCH_PROVIDER_MODULES.
            entry_guard: Handed to every fetcher made (set_entry_guard), when
                its fetches are of data source entries or of the callbacks a
                data update message names.
        """
        self._entry_guard = entry_guard
        if config is not None:
            self._config = config
        else:
            from opal_common.emport import emport_objects_by_class

            # load fetchers
            fetchers = []
            for module_path in opal_common_config.FETCH_PROVIDER_MODULES:
                try:
                    providers_to_register = emport_objects_by_class(
                        module_path, BaseFetchProvider, ["*"]
                    )
                    for provider_name, provider_class in providers_to_register:
                        logger.info(
                            f"Loading FetcherProvider '{provider_name}' found at: {repr(provider_class)}"
                        )
                    fetchers.extend(providers_to_register)
                except:
                    logger.exception(
                        f"Failed to load FetchingProvider module: {module_path}"
                    )
            self._config = {name: fetcher for name, fetcher in fetchers}
        logger.info("Fetcher Register loaded", extra={"config": self._config})

    def register_fetcher(self, name: str, fetcher_class: Type[BaseFetchProvider]):
        self._config[name] = fetcher_class

    def get_fetcher(self, name: str, event: FetchEvent) -> BaseFetchProvider:
        """Init a fetcher instance from a registered fetcher class name.

        Args:
            name (str): Name of a registered fetcher
            event (FetchEvent): Event used to configure the fetcher

        Returns:
            BaseFetchProvider: A fetcher instance
        """
        provider_class = self._config.get(name, None)
        if provider_class is None:
            raise NoMatchingFetchProviderException(
                f"Couldn't find a match for - {name} , {event}"
            )
        fetcher = provider_class(event)
        if event.retry is not None:
            fetcher.set_retry_config(event.retry)
        if self._entry_guard is not None:
            fetcher.set_entry_guard(self._entry_guard)
        return fetcher

    def get_fetcher_for_event(self, event: FetchEvent) -> BaseFetchProvider:
        """Same as get_fetcher, using the event information to deduce the
        fetcher class.

        Args:
            event (FetchEvent): Event used to choose and configure the fetcher

        Returns:
            BaseFetchProvider: A fetcher instance
        """
        return self.get_fetcher(event.fetcher, event)
