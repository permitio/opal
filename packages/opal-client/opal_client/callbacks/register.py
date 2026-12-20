import hashlib
from typing import TYPE_CHECKING, Any, NamedTuple

from opal_client.config import BUILT_IN_CALLBACK_HEADERS, opal_client_config
from opal_client.data.fetch_providers import refused_fetch_provider
from opal_common.fetcher.fetch_targets import EntryFetchGuard, refused_host
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import CallbackEntry
from opal_common.utils import get_authorization_header

if TYPE_CHECKING:
    from collections.abc import Generator

CallbackConfig = tuple[str, HttpFetcherConfig]


class MessageCallbacks(NamedTuple):
    """The callbacks a data update message names, by whose they are.

    Attributes:
        operators: The operator's: url-only callbacks whose url is one of the
            url-only OPAL_DEFAULT_UPDATE_CALLBACKS, with
            DEFAULT_UPDATE_CALLBACK_CONFIG. Sent as the register's are.
        publishers: The publisher's: every other callback. Sent through a
            fetcher with the entry guard (CallbacksReporter).
    """

    operators: list[CallbackConfig]
    publishers: list[CallbackConfig]


def _refused_message_callback(
    url: str, config: HttpFetcherConfig, guard: EntryFetchGuard | None
) -> str | None:
    """Why a message's callback is dropped, or None.

    A callback is dropped for a fetch provider or a host the allow-lists do
    not allow, or, with ``guard``, a host and port it refuses as written.
    """
    provider = refused_fetch_provider(config)
    if provider is not None:
        return f"fetch provider {provider!r} is not in OPAL_DATA_UPDATE_FETCH_PROVIDERS"
    refusal = refused_host(url)
    if refusal is None and guard is not None:
        refusal = guard.refused_url(url)
    return refusal


def _with_client_token(config: HttpFetcherConfig) -> HttpFetcherConfig:
    """A copy of ``config`` with the client's token, or ``config`` itself.

    Itself when the client has no token, or when the operator set the headers.
    """
    token = opal_client_config.CLIENT_TOKEN
    # The setting's default is a placeholder, which no server takes.
    if not token or token == opal_client_config.entries["CLIENT_TOKEN"].default:
        return config
    if config.headers is not None and config.headers != BUILT_IN_CALLBACK_HEADERS:
        return config
    name, value = get_authorization_header(token)
    return config.model_copy(update={"headers": {**(config.headers or {}), name: value}})


class CallbacksRegister:
    """A store for callbacks to other services, invoked on OPA state changes.

    Every time OPAL client successfully finishes a transaction to update
    OPA state, all the callbacks in this register will be called.
    """

    def __init__(
        self,
        initial_callbacks: list[str | CallbackConfig] | None = None,
        *,
        built_in: bool = False,
    ) -> None:
        """Registers the initial callbacks.

        Args:
            initial_callbacks: The client's DEFAULT_UPDATE_CALLBACKS.
            built_in: Whether nobody set them, so that they are the OPAL server's own callback
                route. Only then are they sent with the client's token.
        """
        self._callbacks: dict[str, CallbackConfig] = {}
        # url-only initial callbacks: the urls DEFAULT_UPDATE_CALLBACK_CONFIG is for
        self._default_config_urls: set[str] = set()
        if initial_callbacks is not None:
            self._load_initial_callbacks(initial_callbacks)
        # The callback itself, not its key: POST /callbacks can put another url under that key.
        self._built_in = next(iter(self._callbacks.values()), None) if built_in else None
        logger.info("Callbacks register loaded")

    def _load_initial_callbacks(self, initial_callbacks: list[str | CallbackConfig]) -> None:
        self._default_config_urls = {
            callback for callback in initial_callbacks if isinstance(callback, str)
        }
        normalized_callbacks = self.normalize_callbacks(initial_callbacks)
        for callback in normalized_callbacks:
            url, config = callback
            key = self.calc_hash(url, config)
            self._register(key, url, config)

    def normalize_callbacks(self, callbacks: list[str | CallbackConfig]) -> list[CallbackConfig]:
        """Returns a (url, config) pair for each callback.

        A url-only callback gets DEFAULT_UPDATE_CALLBACK_CONFIG; a callback of
        any other type than a url or a (url, config) pair is left out with a
        warning.
        """
        normalized_callbacks: list[CallbackConfig] = []
        for callback in callbacks:
            if isinstance(callback, str):
                url = callback
                config = opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
                normalized_callbacks.append((url, config))
                continue
            if isinstance(callback, tuple):
                normalized_callbacks.append(callback)
                continue
            logger.warning("Unsupported type for callback config: {}", type(callback).__name__)

        return normalized_callbacks

    def normalize_message_callbacks(
        self, callbacks: list[str | CallbackConfig], guard: EntryFetchGuard
    ) -> MessageCallbacks:
        """Normalizes the callbacks a data update message names.

        It tells the operator's from the publisher's. A url-only callback whose
        url is one of the url-only callbacks the register was created with
        (the operator's DEFAULT_UPDATE_CALLBACKS) is the operator's, and gets
        DEFAULT_UPDATE_CALLBACK_CONFIG. Every other callback is the
        publisher's: a url-only one gets that config without its headers,
        except Content-Type, so the headers the operator set (typically auth)
        go only to the operator's own callback urls, and a (url, config) one
        keeps its config.

        A callback whose config names a fetch provider that
        OPAL_DATA_UPDATE_FETCH_PROVIDERS does not allow, or whose host
        OPAL_DATA_UPDATE_ALLOWED_HOSTS does not, is dropped with a WARNING,
        and so is a publisher's callback that ``guard`` refuses as written:
        one on a local host, unless OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is
        on, or on the policy store.

        Args:
            callbacks: the ``callback.callbacks`` of a data update message.
            guard: What a data source entry may not reach.

        Returns:
            A (url, config) pair for each callback kept, the operator's and
            the publisher's apart.
        """
        kept = MessageCallbacks(operators=[], publishers=[])
        for callback in callbacks:
            normalized: str | CallbackConfig = callback
            if isinstance(callback, str) and callback in self._default_config_urls:
                kept_as, checked_by = kept.operators, None
            else:
                kept_as, checked_by = kept.publishers, guard
                if isinstance(callback, str):
                    normalized = (callback, self._default_config_without_headers())
            for url, config in self.normalize_callbacks([normalized]):
                refusal = _refused_message_callback(url, config, checked_by)
                if refusal is None:
                    kept_as.append((url, config))
                    continue
                logger.warning(
                    "Refused callback {url}: {reason}",
                    url=redact_url(url),
                    reason=refusal,
                )
        return kept

    @staticmethod
    def _default_config_without_headers() -> HttpFetcherConfig:
        default_config: HttpFetcherConfig | dict[str, Any] = (
            opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
        )
        if isinstance(default_config, dict):
            default_config = HttpFetcherConfig(**default_config)
        content_type = {
            name: value
            for name, value in (default_config.headers or {}).items()
            if name.lower() == "content-type"
        }
        return default_config.model_copy(update={"headers": content_type})

    def _register(self, key: str, url: str, config: HttpFetcherConfig) -> None:
        self._callbacks[key] = (url, config)

    def calc_hash(self, url: str, config: HttpFetcherConfig) -> str:
        """Gets a unique hash key from a callback url and config."""
        m = hashlib.sha256()
        m.update(url.encode())
        m.update(config.model_dump_json().encode())
        return m.hexdigest()

    def get(self, key: str) -> CallbackEntry | None:
        """Gets a registered callback by its key, or None if no such key found in register."""
        callback = self._callbacks.get(key, None)
        if callback is None:
            return None
        (url, config) = callback
        return CallbackEntry(key=key, url=url, config=config)

    def put(
        self,
        url: str,
        config: HttpFetcherConfig | None = None,
        key: str | None = None,
    ) -> str:
        """Puts a callback in the register.

        if no config is provided, the default callback config will be
        used. if no key is provided, the key will be calculated by
        hashing the url and config.
        """
        default_config: HttpFetcherConfig | dict[str, Any] = (
            opal_client_config.DEFAULT_UPDATE_CALLBACK_CONFIG
        )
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

    def remove(self, key: str) -> None:
        """Removes a callback from the register, if exists."""
        if key in self._callbacks:
            del self._callbacks[key]

    def to_send(self) -> list[CallbackConfig]:
        """Each registered callback's url, and the config it is sent with.

        The client's token is added here, to the built-in default callback, and not kept in the
        register: GET /callbacks shows what the register holds.
        """
        callbacks: list[CallbackConfig] = []
        for callback in self._callbacks.values():
            url, config = callback
            if callback is self._built_in:
                config = _with_client_token(config)
            callbacks.append((url, config))
        return callbacks

    def all(self) -> Generator[CallbackEntry]:
        """A generator yielding all the callback configs currently registered.

        Yields:
            the next callback config found
        """
        for key, (url, config) in iter(self._callbacks.items()):
            yield CallbackEntry(key=key, url=url, config=config)
