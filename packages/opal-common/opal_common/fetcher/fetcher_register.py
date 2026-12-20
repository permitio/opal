from opal_common.config import opal_common_config
from opal_common.emport import emport_objects_by_class
from opal_common.fetcher.events import FetchEvent  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.fetch_targets import EntryFetchGuard  # noqa: TC002  # inspect.signature evaluates signatures at runtime
from opal_common.fetcher.logger import get_logger
from opal_common.logging_utils.errors import describe_validation_error
from pydantic import ValidationError

logger = get_logger("opal.fetcher_register")


class FetcherRegisterError(Exception):
    """An error of the fetcher providers register."""


class NoMatchingFetchProviderError(FetcherRegisterError):
    """No fetch provider is registered under the name an event gives."""


class InvalidFetcherConfigError(FetcherRegisterError):
    """An event's config is not a config of its fetch provider."""


class FetcherRegister:
    """A store for fetcher providers."""

    def __init__(
        self,
        config: dict[str, type[BaseFetchProvider]] | None = None,
        entry_guard: EntryFetchGuard | None = None,
    ) -> None:
        """Holds the given fetch providers, or loads those OPAL_FETCH_PROVIDER_MODULES has.

        Args:
            config: The providers by name; None loads OPAL_FETCH_PROVIDER_MODULES.
            entry_guard: Handed to every fetcher made (set_entry_guard), when
                its fetches are of data source entries or of the callbacks a
                data update message names.
        """
        self._entry_guard = entry_guard
        self._config: dict[str, type[BaseFetchProvider]]
        if config is not None:
            self._config = config
        else:
            # load fetchers
            fetchers: list[tuple[str, type[BaseFetchProvider]]] = []
            for module_path in opal_common_config.FETCH_PROVIDER_MODULES:
                try:
                    providers_to_register = emport_objects_by_class(
                        module_path, BaseFetchProvider, ["*"]
                    )
                    for provider_name, provider_class in providers_to_register:
                        logger.info(
                            "Loading FetcherProvider '%s' found at: %r",
                            provider_name,
                            provider_class,
                        )
                    fetchers.extend(providers_to_register)
                except BaseException:
                    logger.exception("Failed to load FetchingProvider module: %s", module_path)
            self._config = dict(fetchers)
        logger.info("Fetcher Register loaded", extra={"config": self._config})

    def register_fetcher(self, name: str, fetcher_class: type[BaseFetchProvider]) -> None:
        """Register ``fetcher_class`` as the fetch provider named ``name``."""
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
            msg = f"Couldn't find a match for - {name} , {event}"
            raise NoMatchingFetchProviderError(msg)
        try:
            fetcher = provider_class(event)
        except ValidationError as error:
            msg = f"The config for {name} is not valid: {describe_validation_error(error)}"
            raise InvalidFetcherConfigError(msg) from error
        if event.retry is not None:
            fetcher.set_retry_config(event.retry)
        if self._entry_guard is not None:
            fetcher.set_entry_guard(self._entry_guard)
        return fetcher

    def get_fetcher_for_event(self, event: FetchEvent) -> BaseFetchProvider:
        """Same as get_fetcher, using the event information to deduce the fetcher class.

        Args:
            event (FetchEvent): Event used to choose and configure the fetcher

        Returns:
            BaseFetchProvider: A fetcher instance
        """
        return self.get_fetcher(event.fetcher, event)
