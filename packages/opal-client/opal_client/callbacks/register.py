import hashlib
from typing import Dict, Generator, List, Optional, Set, Tuple, Union, cast

from opal_client.config import opal_client_config
from opal_client.data.fetch_providers import refused_fetch_provider
from opal_common.fetcher.fetch_targets import refused_host
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import CallbackEntry

CallbackConfig = Tuple[str, HttpFetcherConfig]


class CallbacksRegister:
    """A store for callbacks to other services, invoked on OPA state changes.

    Every time OPAL client successfully finishes a transaction to update
    OPA state, all the callbacks in this register will be called.
    """

    def __init__(
        self, initial_callbacks: Optional[List[Union[str, CallbackConfig]]] = None
    ) -> None:
        self._callbacks: Dict[str, CallbackConfig] = {}
        # url-only initial callbacks: the urls DEFAULT_UPDATE_CALLBACK_CONFIG is for
        self._default_config_urls: Set[str] = set()
        if initial_callbacks is not None:
            self._load_initial_callbacks(initial_callbacks)
        logger.info("Callbacks register loaded")

    def _load_initial_callbacks(
        self, initial_callbacks: List[Union[str, CallbackConfig]]
    ) -> None:
        self._default_config_urls = {
            callback for callback in initial_callbacks if isinstance(callback, str)
        }
        normalized_callbacks = self.normalize_callbacks(initial_callbacks)
        for callback in normalized_callbacks:
            url, config = callback
            key = self.calc_hash(url, config)
            self._register(key, url, config)

    def normalize_callbacks(
        self, callbacks: List[Union[str, CallbackConfig]]
    ) -> List[CallbackConfig]:
        normalized_callbacks = []
        for callback in callbacks:
            if isinstance(callback, str):
                url = callback
                config = cast(
                    HttpFetcherConfig, opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
                )
                normalized_callbacks.append((url, config))
                continue
            elif isinstance(callback, tuple):
                normalized_callbacks.append(callback)
                continue
            logger.warning(
                f"Unsupported type for callback config: {type(callback).__name__}"
            )

        return normalized_callbacks

    def normalize_message_callbacks(
        self, callbacks: List[Union[str, CallbackConfig]]
    ) -> List[CallbackConfig]:
        """Normalizes the callbacks a data update message names.

        A url-only callback gets DEFAULT_UPDATE_CALLBACK_CONFIG only when
        its url is one of the url-only callbacks the register was created
        with (the operator's DEFAULT_UPDATE_CALLBACKS). Any other url gets
        that config without its headers, except Content-Type, so the
        headers the operator set (typically auth) go only to the
        operator's own callback urls. A (url, config) callback keeps its
        config. A callback whose config names a fetch provider that
        OPAL_DATA_UPDATE_FETCH_PROVIDERS does not allow, or whose host
        OPAL_DATA_UPDATE_ALLOWED_HOSTS does not, is dropped.

        Args:
            callbacks: the ``callback.callbacks`` of a data update message.

        Returns:
            A (url, config) pair for each supported callback.
        """
        message_callbacks: List[Union[str, CallbackConfig]] = []
        for callback in callbacks:
            if isinstance(callback, str) and callback not in self._default_config_urls:
                message_callbacks.append(
                    (callback, self._default_config_without_headers())
                )
            else:
                message_callbacks.append(callback)
        allowed_callbacks = []
        for url, config in self.normalize_callbacks(message_callbacks):
            provider = refused_fetch_provider(config)
            refusal = refused_host(url)
            if provider is not None:
                refusal = (
                    f"fetch provider {provider!r} is not in "
                    "OPAL_DATA_UPDATE_FETCH_PROVIDERS"
                )
            if refusal is None:
                allowed_callbacks.append((url, config))
                continue
            logger.warning(
                "Refused callback {url}: {reason}",
                url=redact_url(url),
                reason=refusal,
            )
        return allowed_callbacks

    @staticmethod
    def _default_config_without_headers() -> HttpFetcherConfig:
        default_config = opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
        if isinstance(default_config, dict):
            default_config = HttpFetcherConfig(**default_config)
        content_type = {
            name: value
            for name, value in (default_config.headers or {}).items()
            if name.lower() == "content-type"
        }
        return default_config.model_copy(update={"headers": content_type})

    def _register(self, key: str, url: str, config: HttpFetcherConfig):
        self._callbacks[key] = (url, config)

    def calc_hash(self, url: str, config: HttpFetcherConfig) -> str:
        """Gets a unique hash key from a callback url and config."""
        m = hashlib.sha256()
        m.update(url.encode())
        m.update(config.model_dump_json().encode())
        return m.hexdigest()

    def get(self, key: str) -> Optional[CallbackEntry]:
        """Gets a registered callback by its key, or None if no such key found
        in register."""
        callback = self._callbacks.get(key, None)
        if callback is None:
            return None
        (url, config) = callback
        return CallbackEntry(key=key, url=url, config=config)

    def put(
        self,
        url: str,
        config: Optional[HttpFetcherConfig] = None,
        key: Optional[str] = None,
    ) -> str:
        """Puts a callback in the register.

        if no config is provided, the default callback config will be
        used. if no key is provided, the key will be calculated by
        hashing the url and config.
        """
        default_config = opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
        if isinstance(default_config, dict):
            default_config = HttpFetcherConfig(**default_config)

        callback_config = config or default_config
        auto_key = self.calc_hash(url, callback_config)
        callback_key = key or auto_key
        # if the same callback is already registered with another key - remove that callback.
        # there is no point in calling the same callback twice.
        self.remove(auto_key)
        # register the callback under the intended key (auto-generated or provided)
        self._register(callback_key, url, callback_config)
        return callback_key

    def remove(self, key: str):
        """Removes a callback from the register, if exists."""
        if key in self._callbacks:
            del self._callbacks[key]

    def all(self) -> Generator[CallbackEntry, None, None]:
        """A generator yielding all the callback configs currently registered.

        Yields:
            the next callback config found
        """
        for key, (url, config) in iter(self._callbacks.items()):
            yield CallbackEntry(key=key, url=url, config=config)
