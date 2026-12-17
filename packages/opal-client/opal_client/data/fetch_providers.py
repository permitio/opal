"""Which fetch providers data updates may use."""

from opal_client.config import opal_client_config

# the provider FetchingEngine.queue_url uses when a config names none
DEFAULT_FETCH_PROVIDER = "HttpFetchProvider"


def refused_fetch_provider(config: object) -> object:
    """The fetch provider a fetcher config names, if it may not be used.

    A config names its provider in ``fetcher`` (a dict key or a model
    field); none means HttpFetchProvider. With OPAL_DATA_UPDATE_FETCH_PROVIDERS
    empty every provider may be used.

    Args:
        config: a data source entry's or callback's fetcher config, or None.

    Returns:
        The provider's name when OPAL_DATA_UPDATE_FETCH_PROVIDERS is set and
        does not list it, else None. The name is returned as the config holds
        it, so a config dict's non-string ``fetcher`` value comes back as is.
    """
    allowed = opal_client_config.DATA_UPDATE_FETCH_PROVIDERS
    if not allowed:
        return None
    if isinstance(config, dict):
        provider = config.get("fetcher")
    else:
        provider = getattr(config, "fetcher", None)
    provider = provider or DEFAULT_FETCH_PROVIDER
    return None if provider in allowed else provider
