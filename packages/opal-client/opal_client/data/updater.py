import asyncio
import hashlib
import inspect
import json
import re
import time
import uuid
from annotationlib import Format
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    nullcontext,
    suppress,
)
from dataclasses import replace
from functools import partial
from http import HTTPStatus
from itertools import count
from typing import TYPE_CHECKING, Any, Self, cast
from urllib.parse import unquote
from weakref import WeakValueDictionary

import aiohttp
from aiohttp.client import ClientError, ClientSession
from fastapi_websocket_pubsub import PubSubClient
from opal_client.callbacks.register import CallbacksRegister
from opal_client.callbacks.reporter import CallbacksReporter
from opal_client.config import opal_client_config
from opal_client.data._entry_set import EntrySet, with_data_of_their_own
from opal_client.data.conditional_fetches import ConditionalFetches, KeptFetch
from opal_client.data.dst_path import normalize_data_path
from opal_client.data.fetch_providers import DEFAULT_FETCH_PROVIDER, refused_fetch_provider
from opal_client.data.fetcher import DataFetcher
from opal_client.data.pending_entries import PendingEntries, PendingEntry, Write
from opal_client.data.rpc import TenantAwareRpcEventClientMethods
from opal_client.policy_store.policy_store_client_factory import (
    DEFAULT_POLICY_STORE_GETTER,
)
from opal_client.pubsub_connection import (
    PubSubConnectCallback,
    PubSubDisconnectCallback,
    lost_server,
    pubsub_connect_kwargs,
    wait_before_reconnect_reload,
    warn_of_a_message_too_big,
    with_extra_callbacks,
)
from opal_client.update_retry import (
    is_patch_before_its_data,
    retry_may_help,
    store_may_have_it,
    store_may_recover,
)
from opal_common.async_utils import TasksPool, repeated_call
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.fetch_targets import (
    EntryFetchGuard,
    FetchTargetRefusedError,
    refused_host,
    refused_method,
)
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    UnexpectedStatusError,
    get_through_env_proxy,
    is_http_error_response,
    read_limited_json,
    redact_url,
)
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.retry_waits import retry_wait
from opal_common.schemas.data import (
    DataEntryReport,
    DataSourceConfig,
    DataSourceEntry,
    DataUpdate,
    DataUpdateReport,
)
from opal_common.schemas.store import TransactionType
from opal_common.security.sslcontext import get_custom_ssl_context
from opal_common.synchronization.hierarchical_lock import HierarchicalLock
from opal_common.utils import get_authorization_header
from pydantic_core import to_jsonable_python

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Coroutine, Sequence
    from types import TracebackType

    from fastapi_websocket_rpc.rpc_channel import RpcChannel
    from opal_client.policy_store.base_policy_store_client import (
        BasePolicyStoreClient,
        JsonableValue,
        PolicyStoreTransactionContextManager,
    )
    from opal_client.utils import SslContextKwargs

#: How long later entries of a path wait for an entry of it that is being fetched. A fetch that
#: takes longer is slow, and may hang.
_SLOW_FETCH_SECONDS = 0.5
#: They then go ahead of it, but only while no more fetches than this are under way, of all paths
#: together: theirs may hang too, and must leave slots and fetch workers to the other paths.
_MOST_FETCHES_TO_PASS_ONE = 2
#: How long an entry whose data is here waits for a newer one of the same data that is still being
#: fetched, and is to be saved first, as a multiple of _SLOW_FETCH_SECONDS. More than one: the
#: newer fetch began that much later, and takes about as long.
_WAIT_FOR_NEWER = 1.5
#: How many entries that were not saved are fetched again at once.
_RETRIES_AT_ONCE = 5
#: How many of them from one host: one that does not answer must not hold back the others.
_RETRIES_OF_ONE_HOST = 2
#: How long after it came later patches of the same data wait for a patch that cannot be fetched,
#: or that the store refuses.
_PATCH_WAIT_SECONDS = 600
#: How long ``stop`` waits for what is being saved and reported. The client's own limit is longer:
#: what is left of it is for the last backup.
_STOP_SECONDS = 3
#: How many sources whose updates were given up are asked whether they answer again.
_MOST_LOST_SOURCES = 100
#: Stands for the policy store among them.
_POLICY_STORE = ("", "")
#: The validators of data that came with none.
_NO_VALIDATORS = CacheValidators()
#: The kinds of parameter that a keyword argument can be given to.
_BY_KEYWORD = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _handle_url_takes_validators(fetcher: DataFetcher) -> bool:
    """Whether ``fetcher.handle_url`` can be given ``validators`` by keyword.

    A DataFetcher of the caller's may override it as it was before validators. Its annotations
    are not evaluated: they may name types imported only for type checkers.
    """
    signature = inspect.signature(fetcher.handle_url, annotation_format=Format.FORWARDREF)
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        or (parameter.name == "validators" and parameter.kind in _BY_KEYWORD)
        for parameter in signature.parameters.values()
    )


async def _wait_for_any(
    *waits: Coroutine[object, object, object], longest: float | None = None
) -> None:
    """Awaits until one of ``waits`` ends, for ``longest`` seconds at most, and ends the others."""
    tasks = [asyncio.create_task(wait) for wait in waits]
    try:
        await asyncio.wait(tasks, timeout=longest, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)


class _OlderEntryFirstError(Exception):
    """A patch changes data that the store lacks, and that an older entry under way may bring."""


def _source(entry: DataSourceEntry) -> tuple[str, str]:
    """The scheme, and the host and port, of the url of an entry, without credentials."""
    scheme, _, rest = entry.url.partition("://")
    authority = re.sub(r"[/?#].*", "", rest)
    return scheme.lower(), authority.rpartition("@")[2].lower()


def _asking_anew(config: dict[Any, Any] | None) -> dict[Any, Any] | None:
    """An entry's config, with the header that asks its source not to repeat an answer.

    A Cache-Control header of the entry's own stays the only one: whoever wrote the entry knows
    its source, and one that refuses the header can be given another. The config of another
    fetch provider than HttpFetchProvider stays as it is.
    """
    asked = config or {}
    headers = asked.get("headers") or {}
    provider = asked.get("fetcher") or DEFAULT_FETCH_PROVIDER
    if provider != DEFAULT_FETCH_PROVIDER or any(
        str(name).lower() == "cache-control" for name in headers
    ):
        return config
    return {**asked, "headers": {**headers, "Cache-Control": "no-cache"}}


class DataUpdater:
    """The DataUpdater is responsible for synchronizing data sources with the policy store.

    The policy store is e.g. OPA. It listens to Pub/Sub topics for data updates,
    fetches the updated data, and writes it into the policy store. The updater
    also supports a "base fetch" flow on startup or reconnection, pulling data
    from a configuration endpoint.

    Key Responsibilities:
      - Subscribe to data update topics.
      - Fetch new or changed data (using Fetchers, e.g. HTTP)
      - Write updates to the policy store, ensuring concurrency safety.
      - Periodically poll data sources (if configured).
      - Fetch an entry that was not saved again, until it is saved or newer data
        replaces it.
      - Report or callback the outcome of data updates (if configured).
    """

    def __init__(  # noqa: PLR0915, PLR0917  # one line an attribute; callers may pass these by position
        self,
        token: str | None = None,
        pubsub_url: str | None = None,
        data_sources_config_url: str | None = None,
        fetch_on_connect: bool = True,  # noqa: FBT001, FBT002  # public signature
        data_topics: list[str] | None = None,
        policy_store: BasePolicyStoreClient | None = None,
        should_send_reports: bool | None = None,  # noqa: FBT001  # public signature
        data_fetcher: DataFetcher | None = None,
        callbacks_register: CallbacksRegister | None = None,
        opal_client_id: str | None = None,
        shard_id: str | None = None,
        on_connect: list[PubSubConnectCallback] | None = None,
        on_disconnect: list[PubSubDisconnectCallback] | None = None,
        max_concurrent_data_updates: int | None = None,
    ) -> None:
        """Initializes the DataUpdater with the necessary configuration and clients.

        Args:
            token (str, optional): Auth token to include in connections to OPAL server.
                Defaults to CLIENT_TOKEN.
            pubsub_url (str, optional): URL for Pub/Sub updates for data. Defaults to
                OPAL_SERVER_PUBSUB_URL.
            data_sources_config_url (str, optional): URL to retrieve base data configuration.
                Defaults to DEFAULT_DATA_SOURCES_CONFIG_URL.
            fetch_on_connect (bool, optional): Whether to fetch all data immediately upon
                connection.
            data_topics (List[str], optional): Pub/Sub topics to subscribe to. Defaults to
                DATA_TOPICS.
            policy_store (BasePolicyStoreClient, optional): The client used to store data.
                Defaults to DEFAULT_POLICY_STORE.
            should_send_reports (bool, optional): Whether to report on data updates to callbacks.
                Defaults to SHOULD_REPORT_ON_DATA_UPDATES.
            data_fetcher (DataFetcher, optional): Custom data fetching engine.
            callbacks_register (CallbacksRegister, optional): Manages user-defined callbacks.
            opal_client_id (str, optional): A unique identifier for this OPAL client.
            shard_id (str, optional): A partition/shard identifier. Translates to an HTTP header.
            on_connect (List[PubSubOnConnectCallback], optional): Extra on-connect callbacks. They
                run while the updater loads the data. After one that raises, the updater connects
                again, once that load has ended.
            on_disconnect (List[OnDisconnectCallback], optional): Extra on-disconnect callbacks.
            max_concurrent_data_updates (int, optional): Max data update entries that may
                fetch+write concurrently; 0 or less sets no limit. Defaults to
                DATA_UPDATER_MAX_CONCURRENT_UPDATES.
        """
        # Defaults
        token: str = token or opal_client_config.CLIENT_TOKEN
        pubsub_url: str = pubsub_url or opal_client_config.SERVER_PUBSUB_URL
        self._scope_id = opal_client_config.SCOPE_ID
        self._data_topics = (
            data_topics if data_topics is not None else opal_client_config.DATA_TOPICS
        )

        if self._scope_id == "default":
            data_sources_config_url: str = (
                data_sources_config_url or opal_client_config.DEFAULT_DATA_SOURCES_CONFIG_URL
            )
        else:
            data_sources_config_url = (
                f"{opal_client_config.SERVER_URL}/scopes/{self._scope_id}/data"
            )
            # Namespacing the data topics for the specific scope
            self._data_topics = [f"{self._scope_id}:data:{topic}" for topic in self._data_topics]

        # Should the client fetch data when it first connects (or reconnects)
        self._fetch_on_connect = fetch_on_connect
        # Policy store client
        self._policy_store = policy_store or DEFAULT_POLICY_STORE_GETTER()

        self._should_send_reports = (
            should_send_reports
            if should_send_reports is not None
            else opal_client_config.SHOULD_REPORT_ON_DATA_UPDATES
        )

        # Will be set once we subscribe and connect
        self._client: PubSubClient | None = None
        self._subscriber_task: asyncio.Task[None] | None = None

        # Where data source entries, and the callbacks a message names, may not
        # make this client send requests
        self._entry_guard = EntryFetchGuard(opal_client_config.POLICY_STORE_URL)
        # DataFetcher is a helper that can handle different data sources (HTTP, local, etc.)
        self._data_fetcher = data_fetcher or DataFetcher(entry_guard=self._entry_guard)
        # Fetches again the entries that were not saved, each with one request
        self._retry_fetcher = data_fetcher or DataFetcher(
            entry_guard=self._entry_guard, one_attempt=True
        )
        self._callbacks_register = callbacks_register or CallbacksRegister()
        self._callbacks_reporter = CallbacksReporter(
            self._callbacks_register,
            message_fetcher=DataFetcher(entry_guard=self._entry_guard),
        )

        self._token = token
        self._shard_id = shard_id
        self._server_url = pubsub_url
        self._data_sources_config_url = data_sources_config_url
        self._opal_client_id = opal_client_id

        # Prepare any extra headers (token, shard id, etc.)
        self._extra_headers = []
        if self._token is not None:  # ty: ignore[redundant-condition-strict]  # code may set CLIENT_TOKEN to None
            self._extra_headers.append(get_authorization_header(self._token))
        if self._shard_id is not None:
            self._extra_headers.append(("X-Shard-ID", self._shard_id))
        if len(self._extra_headers) == 0:
            self._extra_headers = None

        self._stopping = False
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs: SslContextKwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context else {}
        )

        # TaskGroup to manage data updates and callbacks background tasks (with graceful shutdown)
        self._tasks = TasksPool()

        # Held by the entry of a path that is fetched and saved, but no longer than its fetch is
        # quick, so that a later entry need not wait for a source that hangs
        self._fetch_lock = HierarchicalLock()
        # Lock to prevent multiple concurrent writes to the same path
        self._dst_lock = HierarchicalLock()

        if max_concurrent_data_updates is None:
            max_concurrent_data_updates = opal_client_config.DATA_UPDATER_MAX_CONCURRENT_UPDATES
        self._max_concurrent_data_updates = max_concurrent_data_updates
        self._make_slots()

        # References to repeated polling tasks (periodic data fetch)
        self._polling_update_tasks: list[asyncio.Task[None]] = []
        # Full loads (get_base_policy_data) replace the pollers and the entries one at a time
        self._base_data_lock = asyncio.Lock()
        # How many of them asked for the data sources configuration, and which of these requests
        # brought the one that was loaded last
        self._config_requests = 0
        self._loaded_config_request = 0
        # The entries of the loaded data sources configuration not saved yet (None
        # before one is loaded), and whether they all were: see data_sources_loaded
        self._unsaved_config_entries: EntrySet | None = None
        self._config_entries_saved = False
        # Those that were saved, by this load of it or an older one, the paths that more than one
        # entry of a configuration wrote to, and the last load that began before the store lost
        # its data
        self._saved_config_entries = EntrySet()
        self._shared_config_paths: set[str] = set()
        self._last_lost_load = 0
        # The entries that were not saved. Each has a task that tries again, and takes
        # a slot for it: whoever waits longest goes first.
        self._pending = PendingEntries()
        # What updates were given up for since the data sources configuration was loaded: the
        # store, or a source, with the task that asks it. Once it is back, all is loaded again
        self._lost: dict[tuple[str, str], asyncio.Task[object] | None] = {}
        # Loads all data sources again, while that is due: unless another load is made
        # after the one that was the last when this was asked for
        self._reload_task: asyncio.Task[None] | None = None
        self._load_before_reload = 0
        # The validators of the entries fetched with conditional requests, and whether the log
        # said that the store's instance id, which they need, could not be read
        self._conditional_fetches = ConditionalFetches()
        self._told_unknown_instance_id = False
        # Whether each fetcher's handle_url takes validators (see _takes_validators)
        self._fetchers_taking_validators: dict[DataFetcher, bool] = {}

        # Optional user-defined hooks for connection lifecycle
        self._on_connect_callbacks = on_connect or []
        self._on_disconnect_callbacks = on_disconnect or []
        # Whether this run has been connected before (a connect is then a reconnect)
        self._has_connected = False
        # Set by stop(): ends a wait before a reconnect reload at once
        self._stop_requested = asyncio.Event()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._stopping:
            await self.stop()

    async def _update_policy_data_callback(
        self,
        data: dict[str, Any] | None = None,
        topic: str = "",  # noqa: ARG002  # the pub/sub client passes it by name
    ) -> None:
        """Callback invoked by the Pub/Sub client on a data update.

        It runs whenever a data update is published on one of our subscribed topics.

        Calls trigger_data_update() with the DataUpdate object extracted
        from 'data'.
        """
        reason = data.get("reason", "") if data is not None else "Periodic update"

        logger.info("Updating policy data, reason: {reason}", reason=reason)
        update = DataUpdate.model_validate(data)
        await self.trigger_data_update(update)

    async def trigger_data_update(
        self, update: DataUpdate, *, config_load: int | None = None
    ) -> None:
        """Queues up a data update to run in the background.

        If no update ID is provided, generate one for tracking/logging.

        Args:
            update (DataUpdate): The update.
            config_load (int, optional): For an update of entries of the data sources
                configuration, which load of it they came in.

        Note:
            We spin off the data update in the background so that multiple updates
            can run concurrently. Internally, the `_update_policy_data` method uses
            hierarchical locks to avoid race conditions when multiple updates try
            to write to the same destination path. Its entries take their place in
            the order as its task starts, before it waits for anything: the tasks
            start in the order the updates came.
        """
        # Ensure we have a unique update ID
        if update.id is None:
            update.id = uuid.uuid4().hex

        logger.info("Triggering data update with id: {id}", id=update.id)

        # Run the update in the background concurrently with other updates
        # The TaskGroup will manage the lifecycle of this task,
        # managing graceful shutdown of the updater without losing running data updates
        self._tasks.add_task(self._update_policy_data(update, config_load))

    async def get_policy_data_config(self, url: str | None = None) -> DataSourceConfig:
        """Fetches the DataSourceConfig (list of DataSourceEntry) from the provided URL.

        Args:
            url (str, optional): The URL to fetch data sources config from. Defaults to
                                 self._data_sources_config_url if None is given.

        With the client's token, the session has no ``trust_env``, which would also read
        ``~/.netrc`` for the server's host and refuse the request when it has credentials there
        beside the Authorization header. Each URL requested takes the proxy that the environment
        gives it, as ``trust_env`` takes it (see ``get_through_env_proxy``): the server redirects
        the request to the ``external_source_url`` of its configuration, on another host. Without
        a token, ``trust_env`` sends the netrc file's credentials for the server's host, as
        before.

        Raises:
            ClientError: If the server responds with an error status.

        Returns:
            DataSourceConfig: The parsed config containing data entries.
        """
        if url is None:
            url = self._data_sources_config_url
        logger.info(
            "Getting data-sources configuration from '{source}'",
            source=redact_url(url),
        )

        limit = opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES
        headers = dict(self._extra_headers or ())
        try:
            async with ClientSession(trust_env="Authorization" not in headers) as session:
                response = await get_through_env_proxy(
                    session, url, headers, **self._ssl_context_kwargs
                )
                body = await read_limited_json(response, url, limit)
                if response.status == HTTPStatus.OK:
                    return DataSourceConfig.model_validate(body)
                msg = f"Fetch data sources failed with status code {response.status}, error: {body}"
                raise ClientError(msg) from UnexpectedStatusError(msg, response.status)
        except FetchedResponseTooLargeError as e:
            logger.warning("{error}", error=str(e))
            raise

    async def get_base_policy_data(
        self, config_url: str | None = None, data_fetch_reason: str = "Initial load"
    ) -> None:
        """Fetches an initial (or base) set of data from the configuration URL.

        It stores the data in the policy store.

        This method also sets up any periodic data polling tasks for entries
        that specify a 'periodic_update_interval'. The polling tasks already
        running are replaced only once the configuration was fetched: when
        the fetch fails, they keep running. Calls may overlap: a request for
        the configuration that gets no answer holds back no later call, and
        its answer is ignored once a later one was loaded.

        Args:
            config_url (str, optional): A specific config URL to fetch from. If not given,
                                        uses self._data_sources_config_url.
            data_fetch_reason (str, optional): Reason for logging this fetch. Defaults to
                                               "Initial load".
        """
        try:
            await self._load_base_policy_data(config_url, data_fetch_reason)
        except FetchedResponseTooLargeError:
            # logged as a WARNING
            raise
        except Exception as error:
            if lost_server(error):
                logger.warning(
                    "Failed to load data sources config: the connection to the server "
                    "failed ({error})",
                    error=describe_error(error),
                )
            else:
                logger.exception("Failed to load data sources config")
            raise

    def schedule_reload(self, reason: str) -> None:
        """Loads all data sources again in a while, and again until the server answers.

        Args:
            reason (str): Why, for the log.
        """
        self._load_before_reload = self._pending.config_load
        if self._stopping or (self._reload_task is not None and not self._reload_task.done()):
            return
        logger.warning(
            "{reason}: loading all data sources again. An update of data that the data sources "
            "configuration does not cover must be sent again.",
            reason=reason,
        )
        self._reload_task = asyncio.create_task(self._reload())

    async def _reload(self) -> None:
        """Loads all data sources again, if nothing else did, until the server answers."""
        for retries in count():
            await asyncio.sleep(retry_wait(retries))
            if self._loaded_since_reload_was_due():
                return
            try:
                await self._load_base_policy_data(
                    None, "Loading all data sources again", is_reload=True
                )
            except Exception as error:  # noqa: BLE001  # whatever failed, the next may not
                if not retry_may_help(error):
                    logger.warning(
                        "No longer loading all data sources again: {error}",
                        error=describe_error(error),
                    )
                    return
                logger.info(
                    "Retry {retries} of loading all data sources failed: {error}",
                    retries=retries + 1,
                    error=describe_error(error),
                )
            if self._loaded_since_reload_was_due():
                return

    def _loaded_since_reload_was_due(self) -> bool:
        """Whether a full load, this reload's or another, began after the last schedule_reload."""
        return self._pending.config_load != self._load_before_reload

    async def _load_base_policy_data(
        self, config_url: str | None, data_fetch_reason: str, *, is_reload: bool = False
    ) -> None:
        """Loads all data sources, unless a later request's configuration was loaded meanwhile.

        A reload (``is_reload``) loads them only if no other load did since it was scheduled.
        """
        logger.info("Performing data configuration, reason: {reason}", reason=data_fetch_reason)
        # every entry is fetched in full: the store may have lost its data
        self._conditional_fetches.clear()

        # Fetch the base config with all data entries. Not under the lock: a server that goes away
        # may never answer, and the load after the reconnect must not wait for that.
        self._config_requests += 1
        request = self._config_requests
        try:
            sources_config = await self.get_policy_data_config(url=config_url)
        except Exception as error:
            if request > self._loaded_config_request:
                raise
            logger.info(
                "The data sources config of a later request was loaded, so this one's failure "
                "does not matter: {error}",
                error=describe_error(error),
            )
            return
        async with self._base_data_lock:
            if self._stopping:
                return
            if request < self._loaded_config_request or (
                is_reload and self._loaded_since_reload_was_due()
            ):
                logger.info("All data sources were loaded by another request meanwhile")
                return
            self._loaded_config_request = request
            await self._load_config_entries(sources_config, data_fetch_reason)

    async def _load_config_entries(
        self, sources_config: DataSourceConfig, data_fetch_reason: str
    ) -> None:
        """Fetches and polls the entries of a data sources configuration, not any older one's.

        It waits for nothing before all of them are on their way: a load that is cancelled, as its
        connection is lost, has either done all of that or nothing.
        """
        # Only now that the config is in hand, stop the old periodic tasks
        old_polling_tasks, self._polling_update_tasks = self._polling_update_tasks, []
        for task in old_polling_tasks:
            task.cancel()

        # This load fetches every source anew, and again until its data is saved
        config_load = self._pending.start_config_load(sources_config.entries)
        self._forget_lost(*self._lost)
        if not self._config_entries_saved:
            self._wait_for_config_entries(sources_config.entries)

        init_entries, periodic_entries = [], []
        for entry in sources_config.entries:
            if entry.periodic_update_interval is not None:
                periodic_entries.append(entry)
            else:
                init_entries.append(entry)

        # Process one-time entries now
        update = DataUpdate(reason=data_fetch_reason, entries=init_entries)
        await self.trigger_data_update(update, config_load=config_load)

        # Schedule repeated processing (polling) of periodic entries
        async def _trigger_update_with_entry(entry: DataSourceEntry) -> None:
            await self.trigger_data_update(
                DataUpdate(reason="Periodic Update", entries=[entry]), config_load=config_load
            )

        for entry in periodic_entries:
            repeat_process_entry = repeated_call(
                partial(_trigger_update_with_entry, entry),
                entry.periodic_update_interval,
                logger=logger,
            )
            self._polling_update_tasks.append(asyncio.create_task(repeat_process_entry))

        await asyncio.gather(*old_polling_tasks, return_exceptions=True)

    @property
    def data_sources_loaded(self) -> bool:
        """Whether every entry of the data sources configuration this updater loaded was saved.

        Every entry, a periodic entry's first run included, has been fetched and
        saved. Entries for topics the client does not subscribe to do not
        count, and a configuration without entries is loaded at once.

        Once True, it stays True, until forget_loaded_data: the reloads that
        follow (on a reconnect, say) do not count again. A reload before then
        waits for the entries of the configuration it loaded instead, but for
        those that an older load saved, or saves yet. An older load does not
        count for an entry whose path is, or was, under or above another one's:
        the newer load may write over what it saved, or bring more.
        """
        return self._config_entries_saved

    def forget_loaded_data(self) -> None:
        """Has data_sources_loaded wait for every entry again, as the store lost its data.

        Every entry is then fetched in full, without the validators of a conditional fetch.
        """
        self._config_entries_saved = False
        self._unsaved_config_entries = None
        self._saved_config_entries = EntrySet()
        self._shared_config_paths = set()
        self._last_lost_load = self._pending.config_load
        self._conditional_fetches.clear()

    def _wait_for_config_entries(self, entries: Sequence[DataSourceEntry]) -> None:
        configured = EntrySet(entry for entry in entries if self._subscribed_to(entry))
        separate = with_data_of_their_own(configured)
        self._shared_config_paths |= {e.dst_path for e in configured if e not in separate}
        # What another entry of this configuration, or of an older one, writes too may be written
        # over yet. So may one that a configuration in between lacked.
        saved = EntrySet(
            entry
            for entry in self._saved_config_entries
            if entry in configured and entry.dst_path not in self._shared_config_paths
        )
        self._saved_config_entries = saved
        self._unsaved_config_entries = EntrySet(entry for entry in configured if entry not in saved)
        if not self._unsaved_config_entries:
            self._all_config_entries_saved()

    def _config_entry_saved(self, entry: DataSourceEntry) -> None:
        """Notes that an entry was saved, when data_sources_loaded waits for it.

        An entry of another update is none of the configuration's: those have a type of
        their own, so that they differ also when they say the same.
        """
        if self._unsaved_config_entries is None or entry not in self._unsaved_config_entries:
            return
        self._saved_config_entries.add(entry)
        self._unsaved_config_entries.discard(entry)
        if not self._unsaved_config_entries:
            self._all_config_entries_saved()

    def _holds_back_ready(self, entry: DataSourceEntry) -> bool:
        """Whether /ready answers 503 until ``entry`` is saved."""
        return opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES and (
            entry in (self._unsaved_config_entries or ())
        )

    def _ready_waits(self, entry: DataSourceEntry) -> str:
        """What the log adds for an entry that was not saved and holds back /ready."""
        if not self._holds_back_ready(entry):
            return ""
        return ". /ready answers 503 until it is saved (OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES)"

    def _all_config_entries_saved(self) -> None:
        self._unsaved_config_entries = None
        self._config_entries_saved = True
        if opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES:
            logger.info("Every entry of the data sources configuration was saved")

    async def on_connect(self, client: PubSubClient, channel: RpcChannel) -> None:
        """Invoked when the Pub/Sub client establishes a connection to the server.

        By default, this re-fetches base policy data. On a reconnect it
        may wait a random time first (see wait_before_reconnect_reload).
        Also publishes a statistic event if statistics are enabled.
        """
        logger.info("Connected to server")
        reconnected = self._has_connected
        self._has_connected = True
        if self._fetch_on_connect:
            if reconnected and not await wait_before_reconnect_reload(self._stop_requested):
                return
            await self.get_base_policy_data()
        if opal_common_config.STATISTICS_ENABLED:
            # Publish stats about the newly connected client (the pub/sub client
            # calls this with itself: self._client)
            await client.wait_until_ready()
            await client.publish(
                [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
                data={
                    "topics": self._data_topics,
                    "client_id": self._opal_client_id,
                    "rpc_id": channel.id,
                },
            )

    async def on_disconnect(self, channel: RpcChannel) -> None:
        """Invoked when the Pub/Sub client disconnects from the server."""
        # the client ends the connection itself when it stops
        level = "INFO" if self._stopping else "WARNING"
        logger.log(level, "Disconnected from server")
        warn_of_a_message_too_big(channel)

    def reset(self) -> None:
        """Resets internal state so the updater can be started again after being stopped."""
        self._stopping = False
        self._has_connected = False
        # New ones: each belongs to the event loop it was awaited in, and the updater may be
        # started in another one
        self._stop_requested = asyncio.Event()
        self._make_slots()
        if not self._base_data_lock.locked():  # a load that a caller awaits outlives the stop
            self._base_data_lock = asyncio.Lock()
        self._tasks.restart()

    def _make_slots(self) -> None:
        # Bound how many data update entries may fetch+write concurrently. Updates
        # are triggered fire-and-forget into an unbounded task pool, so without this
        # gate a burst (reconnect storm, frequent periodic updates, slow store) could
        # stack an unbounded number of in-flight datasets in memory. 0 or less turns
        # the gate off: asyncio.Semaphore(0) would hold every update for good.
        self._update_slot: AbstractAsyncContextManager[None] = (
            asyncio.Semaphore(self._max_concurrent_data_updates)
            if self._max_concurrent_data_updates > 0
            else nullcontext()
        )
        # The fetches of entries that have a slot, and how many there may be for later entries to go
        # ahead of a slow one: with one more for each, two slots and two workers are still free
        self._fetches: set[asyncio.Task[ValidatedData | NotModified]] = set()
        self._few_fetches = asyncio.Event()
        self._few_fetches.set()
        at_once = opal_common_config.FETCHING_WORKER_COUNT
        if self._max_concurrent_data_updates > 0:
            at_once = min(at_once, self._max_concurrent_data_updates)
        self._most_fetches_to_pass_one = min(_MOST_FETCHES_TO_PASS_ONE, at_once // 2 - 1)
        # For the tasks that fetch the entries that were not saved again (see _retry_slot)
        self._retry_slots = asyncio.Semaphore(_RETRIES_AT_ONCE)
        # by host and port, while a retry there runs or waits
        self._host_slots = WeakValueDictionary[str, asyncio.Semaphore]()

    async def start(self) -> None:
        """Starts the DataUpdater.

        - Begins listening for Pub/Sub data update events.
        - Starts the callbacks reporter for asynchronous callback tasks.
        - Starts the DataFetcher if not already running.
        """
        logger.info("Launching data updater")
        await self._callbacks_reporter.start()

        if self._subscriber_task is None:
            # The subscriber task runs in the background, receiving data update events
            self._subscriber_task = asyncio.create_task(self._subscriber())
            for fetcher in {self._data_fetcher, self._retry_fetcher}:
                await fetcher.start()

    async def _subscriber(self) -> None:
        """The main loop for subscribing to Pub/Sub topics.

        Waits for data update notifications and dispatches them to our
        callback.
        """
        logger.info("Subscribing to topics: {topics}", topics=self._data_topics)
        self._client = PubSubClient(
            self._data_topics,
            self._update_policy_data_callback,
            methods_class=TenantAwareRpcEventClientMethods,
            on_connect=[with_extra_callbacks(self.on_connect, self._on_connect_callbacks)],
            on_disconnect=[self.on_disconnect, *self._on_disconnect_callbacks],
            additional_headers=self._extra_headers,
            keep_alive=opal_client_config.KEEP_ALIVE_INTERVAL,
            server_uri=self._server_url,
            **pubsub_connect_kwargs(),
            **self._ssl_context_kwargs,
        )
        async with self._client:
            await self._client.wait_until_done()

    async def _stop_polling_update_tasks(self) -> None:
        """Cancels all periodic polling tasks (if any).

        Used on reconnection or shutdown to ensure we don't have stale
        tasks still running.
        """
        if self._polling_update_tasks:
            for task in self._polling_update_tasks:
                task.cancel()
            await asyncio.gather(*self._polling_update_tasks, return_exceptions=True)
            self._polling_update_tasks = []

    async def stop(self) -> None:
        """Cleanly shuts down the DataUpdater.

        - Ends the retries of entries that were not saved, and a reload that is due.
        - Disconnects the Pub/Sub client.
        - Stops polling tasks.
        - Cancels the subscriber background task.
        - Stops the data fetcher.
        - Gives what is being saved and reported some seconds, and then cancels it, as it does
          when this is cancelled.
        - Stops the callback reporter.
        """
        self._stopping = True
        self._stop_requested.set()
        logger.info("Stopping data updater")

        self._pending.clear()
        self._forget_lost(*self._lost)
        if self._reload_task is not None:
            self._reload_task.cancel()
            await asyncio.gather(self._reload_task, return_exceptions=True)

        if self._client is not None:
            try:
                await asyncio.wait_for(self._client.disconnect(), timeout=3)
            except TimeoutError:
                logger.debug("Timeout waiting for DataUpdater pubsub client to disconnect")

        await self._stop_polling_update_tasks()

        # Cancel the subscriber task
        if self._subscriber_task is not None:
            logger.debug("Cancelling DataUpdater subscriber task")
            self._subscriber_task.cancel()
            # wait_until_done raises the error of one that failed
            [outcome] = await asyncio.gather(self._subscriber_task, return_exceptions=True)
            self._subscriber_task = None
            logger.debug("DataUpdater subscriber task ended: {outcome}", outcome=repr(outcome))

        # Stop the DataFetcher
        logger.debug("Stopping data fetcher")
        for fetcher in {self._data_fetcher, self._retry_fetcher}:
            await fetcher.stop()

        try:
            # Wait for the updates and the reports that run: these need the callbacks reporter
            async with asyncio.timeout(_STOP_SECONDS):
                await self._tasks.shutdown()
        except TimeoutError:
            logger.warning(
                "Stopped data updates or reports that did not end within {seconds} seconds",
                seconds=_STOP_SECONDS,
            )
        finally:
            await self._tasks.shutdown(force=True)
            await self._callbacks_reporter.stop()

    async def wait_until_done(self) -> None:
        """Blocks until the Pub/Sub subscriber task completes.

        Typically, this runs indefinitely unless a stop/shutdown event
        occurs.
        """
        if self._subscriber_task is not None:
            await self._subscriber_task

    @staticmethod
    def calc_hash(data: JsonableValue) -> str:
        """Calculates a SHA-256 hash of the given data.

        The hash is used to identify the updates (e.g. in logging reports on the
        transactions). If 'data' is not a string, it is first serialized to JSON.
        Returns an empty string on failure.

        Args:
            data (JsonableValue): The data to be hashed.

        Returns:
            str: The hexadecimal representation of the SHA-256 hash.
        """
        return DataUpdater._hash_and_size(data)[0]

    @staticmethod
    def _hash_and_size(data: JsonableValue) -> tuple[str, int | None]:
        """The hash that calc_hash returns, and the size in bytes of the text it hashes.

        Both come from one serialization: the data whose size matters is the data that is
        slow to serialize.

        Returns:
            tuple[str, int | None]: The hash and the size, or ``""`` and None on failure.
        """
        try:
            text = data if isinstance(data, str) else json.dumps(data, default=to_jsonable_python)
            encoded = text.encode("utf-8")
        except Exception:
            # Don't interpolate ``data`` - it may be an inline credential-bearing
            # payload. logger.exception already records the traceback.
            logger.exception("Failed to calculate hash for data")
            return "", None
        return hashlib.sha256(encoded).hexdigest(), len(encoded)

    @staticmethod
    def _warn_if_large(entry: DataSourceEntry, size: int | None) -> None:
        """Logs a WARNING that names the entry, if its data is very large.

        Called before each attempt to save the data, whichever fetch provider brought it,
        so that a policy store that runs out of memory storing it can be traced to the
        entry. The data is saved all the same.

        Args:
            entry (DataSourceEntry): The entry the data is for.
            size (int, optional): The size of the data, from _hash_and_size.
        """
        limit = opal_client_config.DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES
        if size is not None and 0 < limit < size:
            logger.warning(
                "Data entry for {entry} has {size} bytes of data, more than "
                "OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES ({limit} bytes): a policy store "
                "can run out of memory storing that much data",
                entry=DataUpdater._name(entry),
                size=size,
                limit=limit,
            )

    async def _update_policy_data(self, update: DataUpdate, config_load: int | None = None) -> None:
        """Performs the core data update process for the given DataUpdate object.

        Steps:
          1. Give each entry whose topics match the client's topics its place in the order,
             as the update comes. An entry of a later update may be saved before the last
             entries of this one have their turn, and they must not undo it: until its turn
             is over, an entry counts as not saved yet (see pending_entries).
          2. For each entry in turn, when it is a patch, wait while an older patch of the
             same data waits for its turn: patches are applied in the order they came.
          3. Acquire the fetch lock of the destination path, so that entries of one path are
             fetched and saved one after the other, in the order they came.
          4. Take one of the DATA_UPDATER_MAX_CONCURRENT_UPDATES slots, so at most that many
             entries hold fetched data at once. The slot is taken after the fetch lock, so
             entries waiting for a busy path hold no slot.
          5. Fetch the data from the source (if applicable), unless newer data that was saved
             replaces all the entry writes. If later updates of the same document wait too,
             the newest of them has its turn now, and replaces this entry and the others
             (see _give_turn_to_newest). A fetch that is slow gives up the fetch lock,
             unless many are under way, and goes on beside the later ones of its path. Of those
             that were fetched at once the newest is saved first: the others wait for it, less
             than a second for one that is still being fetched.
          6. Acquire the lock for writes to the path, and look again at what may have changed
             since the fetch began: newer data may have replaced the entry, or an older entry
             may have been written with newer data. Then the entry is fetched again, without
             that lock.
          7. Write the data into the policy store. A patch of data that the store lacks waits,
             without a lock or a slot, while an older entry that may bring it is under way.
          8. Collect a report (success/failure, hash of the data, etc.). An entry that was
             not saved is fetched again later (see _retry), and reported once more when it
             is saved.
          9. Send a consolidated report after processing all entries.

        Who holds the lock for writes waits for the policy store alone. Who holds a slot waits
        for its source, for a newer entry that holds one too, and for that lock, and never for a
        fetch lock: so no two entries wait for each other.

        Once a newer data sources configuration was loaded, an update of an older one goes on with
        entries that the newer one has too (see PendingEntries.start_config_load). The newer ones
        come after them, and are fetched themselves.

        Args:
            update (DataUpdate): The data update instructions (entries, reason, etc.).
            config_load (int, optional): For entries of the data sources configuration,
                which load of it they came in.

        Returns:
            None
        """
        reports: list[DataEntryReport] = []
        # Set once they are sent: an entry that is saved later is reported after them
        reported = asyncio.Event()
        turns = self._queue_entries(update, config_load, reported)
        try:
            for entry, turn in turns:
                if isinstance(turn, PendingEntry):
                    await self._wait_for_older_patches(turn)
                if self._is_left_out(turn, config_load):
                    continue

                async with self._policy_store.transaction_context(
                    update.id,
                    transaction_type=TransactionType.data,
                ) as store_transaction:
                    report = await self._take_turn(entry, turn, config_load, store_transaction)
                if report is not None:
                    reports.append(report)
        finally:
            self._pending.end_turns(*(turn for _, turn in turns if isinstance(turn, PendingEntry)))
        # newer data kept for this update's entries while they waited may now be for late ones alone
        self._make_room()

        try:
            await self._send_reports(reports, update)
        finally:
            reported.set()

    def _queue_entries(
        self, update: DataUpdate, config_load: int | None, reported: asyncio.Event
    ) -> list[tuple[DataSourceEntry, PendingEntry | str]]:
        """Gives each entry of an update that comes now its place in the order.

        Args:
            update (DataUpdate): The update.
            config_load (int, optional): For entries of the data sources configuration,
                which load of it they came in.
            reported (asyncio.Event): Set once the update's first report was sent.

        Returns:
            Each entry whose topics match the client's topics, in the update's order, with the
            entry that waits for its turn, or with why the client refuses it.
        """
        turns: list[tuple[DataSourceEntry, PendingEntry | str]] = []
        for entry in update.entries:
            if not self._subscribed_to(entry):
                logger.debug(
                    "Data entry for url {url} has no topics matching the data topics, skipping",
                    url=redact_url(entry.url),
                )
                continue
            refusal = self._refusal_reason(entry)
            if refusal is not None:
                turns.append((entry, refusal))
                continue
            write = Write(
                entry,
                self._pending.next_order(),
                split_root_data=opal_client_config.SPLIT_ROOT_DATA,
            )
            item = PendingEntry(
                entry=entry,
                update=update,
                write=write,
                config_load=config_load,
                reported=reported,
            )
            turns.append((entry, item))
        # once nothing can fail: each waits for its turn until its update ends it
        for _, turn in turns:
            if isinstance(turn, PendingEntry):
                self._pending.queue(turn)
        return turns

    async def _take_turn(
        self,
        entry: DataSourceEntry,
        turn: PendingEntry | str,
        config_load: int | None,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport | None:
        """Fetches and saves an entry, or refuses it, in its turn.

        The slot, which caps the peak in-flight working set, is taken after the fetch lock, so
        entries queued on one busy path cannot use up the slots and hold back entries for other
        paths.

        Returns:
            The entry's report. None if a newer load of the data sources configuration ended it.
        """
        while True:
            async with AsyncExitStack() as fetch_lock:
                await fetch_lock.enter_async_context(self._fetch_lock.lock(self._lock_path(entry)))
                async with self._update_slot:
                    newest = None
                    if isinstance(turn, PendingEntry):
                        newest = await self._give_turn_to_newest(turn)
                    if self._is_left_out(turn, config_load):
                        return None
                    if isinstance(turn, str):
                        return self._refuse(entry, turn, store_transaction)
                    if turn.early_report is not None:
                        return turn.early_report
                    with suppress(_OlderEntryFirstError):
                        report = await self._fetch_and_save_data(
                            turn, store_transaction, fetch_lock
                        )
                        self._pending.end_turns(turn)
                        is_saved = report.fetched is True and report.saved is True
                        if is_saved and newest is not None and newest in self._pending:
                            # its source may have kept an answer from before what was just saved
                            newest.asks_anew = True
                        return report
            await self._wait_for_older_entry(turn, store_transaction)

    async def _give_turn_to_newest(self, item: PendingEntry) -> PendingEntry | None:
        """Fetches and saves the newest entry of the same document that waits, before ``item``.

        Once it is saved, ``item`` and all others that it replaces need no fetch. It has its
        whole turn, with its own url and config, and its update reports what came of it. If it
        is not saved, ``item`` goes on with its turn, and the newest is late or was given up.

        It keeps the fetch lock that ``item`` holds, also when its fetch is slow: nobody else can
        begin its turn meanwhile. An entry that would be fetched conditionally goes on itself:
        its source may answer without the data.

        Returns:
            The newest, if there is one. It is pending still if it is to be tried again.
        """
        newest = self._pending.newest_to_fetch_for(item)
        if newest is None or self._kept_fetch(item) is not None:
            return None
        logger.info(
            "Data entry for {entry} of update {newest} is fetched in the turn of update {older}: "
            "it is the newest of those that wait for this path",
            entry=self._name(newest.entry),
            newest=newest.update.id,
            older=item.update.id,
        )
        try:
            # its own: that of ``item`` must not count as failed if only this one fails
            async with self._policy_store.transaction_context(
                newest.update.id, transaction_type=TransactionType.data
            ) as store_transaction:
                newest.early_report = await self._fetch_and_save_data(
                    newest, store_transaction, AsyncExitStack()
                )
        finally:
            if newest.early_report is None:
                # it has its own turn yet, and nobody waits for this fetch until then
                self._pending.forget_fetch(newest)
        self._pending.end_turns(newest)
        return newest

    async def _wait_for_older_entry(
        self, item: PendingEntry, store_transaction: PolicyStoreTransactionContextManager
    ) -> None:
        """Waits until an older entry of the same data had its turn, or ``item`` was replaced.

        Any of them may have brought what the store lacks. The wait holds no lock and no slot, as
        they need both.
        """
        older = self._pending.queued_before(item)
        self._pending.forget_fetch(item)
        if item.entry.data is None:
            # it is fetched anew, and may change other data then
            item.write.forget_data()
        store_transaction._forget_actions()  # noqa: SLF001  # a public name would go to the store
        if older:
            logger.info(
                "Data entry for {entry} changes data that the policy store does not have yet: it "
                "waits for data entry for {older}",
                entry=self._name(item.entry),
                older=self._name(older[0].entry),
            )
            await _wait_for_any(
                item.turn_over.wait(), *(earlier.turn_over.wait() for earlier in older)
            )

    async def _wait_for_older_patches(self, item: PendingEntry) -> None:
        """Waits while an older patch of the same data waits for its turn, if ``item`` is a patch.

        The older patch's turn comes soon, and it needs the lock of its path, so this waits
        before ``item`` takes a lock. A late one is waited for as late patches are (see
        _keep_late).
        """
        while True:
            older = self._pending.patch_before(item)
            if older is None or not self._pending.is_queued(older):
                return
            await older.turn_over.wait()

    def _is_left_out(self, turn: PendingEntry | str, config_load: int | None) -> bool:
        """Whether an entry needs no turn, as a newer data sources configuration was loaded.

        One that is refused needs none then, as the newer load refuses its own.
        """
        if isinstance(turn, PendingEntry):
            return turn.is_left_out
        return self._is_replaced(config_load)

    def _is_replaced(self, config_load: int | None) -> bool:
        """Whether a newer data sources configuration was loaded after ``config_load``."""
        return config_load not in (None, self._pending.config_load)

    @staticmethod
    def _lock_path(entry: DataSourceEntry) -> str:
        """The path an entry's update locks.

        It is the policy store path it writes, so that two spellings of one path
        (``users``, ``/users/``, ``/%75sers``) wait for each other. An entry whose dst_path
        is refused writes nothing and locks the dst_path as written.
        """
        try:
            return unquote(normalize_data_path(entry.dst_path))
        except ValueError:
            return entry.dst_path

    def _subscribed_to(self, entry: DataSourceEntry) -> bool:
        """Whether one of the entry's topics is one of this client's data topics.

        The client applies no other entry.
        """
        return not set(entry.topics).isdisjoint(self._data_topics)

    async def _send_reports(self, reports: list[DataEntryReport], update: DataUpdate) -> None:
        """Handles the reporting of completed data updates back to callbacks.

        Args:
            reports (List[DataEntryReport]): List of individual entry reports.
            update (DataUpdate): The overall DataUpdate object (contains reason, etc.).
        """
        if self._should_send_reports:
            # Merge into a single DataUpdateReport
            whole_report = DataUpdateReport(update_id=update.id, reports=reports)
            callbacks = self._callbacks_register.normalize_message_callbacks(
                update.callback.callbacks, self._entry_guard
            )
            await self._callbacks_reporter.report_update_results(
                whole_report,
                extra_callbacks=callbacks.publishers,
                operator_callbacks=callbacks.operators,
            )

    @staticmethod
    def _not_fetched(
        entry: DataSourceEntry, error: str, store_transaction: PolicyStoreTransactionContextManager
    ) -> DataEntryReport:
        """Notes in the store's transaction that an entry was not fetched, and reports it."""
        # url is persisted into the transaction log and the OPA-failed error
        # log; redact it - the functional fetch uses the real entry.url.
        store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
            url=redact_url(entry.url), status=False, error=error
        )
        return DataEntryReport(entry=entry, fetched=False, saved=False)

    def _refuse(
        self,
        entry: DataSourceEntry,
        refusal: str,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport:
        """Logs and reports an entry the client will not apply, for the reason ``refusal``."""
        logger.warning(
            "Refused data entry for {entry}: {reason}{ready}",
            entry=self._name(entry),
            reason=refusal,
            ready=self._ready_waits(entry),
        )
        return self._not_fetched(entry, refusal, store_transaction)

    async def _fetch_and_save_data(
        self,
        item: PendingEntry,
        store_transaction: PolicyStoreTransactionContextManager,
        fetch_lock: AsyncExitStack[bool | None],
    ) -> DataEntryReport:
        """Orchestrates fetching data from a source and saving it into the policy store.

        Flow:
          1. If newer data that was saved before the entry's turn replaces all it writes,
             report it as saved: the store is as if it had been saved when it came.
          2. Attempt to fetch data via the data fetcher (e.g., HTTP), with the validators of
             the last fetch for an entry whose config asks for conditional requests.
          3. If data is fetched successfully, store it in the policy store. If it was not
             modified since the store saved it, leave the store as it is. If it may be older
             than what the store has by now, fetch it again first.
          4. If either failed, and may succeed later, have the entry fetched again.
          5. Return a DataEntryReport indicating success/failure of each step.

        Args:
            item (PendingEntry): The entry whose turn it is.
            store_transaction (PolicyStoreTransactionContextManager): An active
                transaction to the policy store.
            fetch_lock (AsyncExitStack): Holds the fetch lock of the entry's path, which it
                gives up when the fetch is slow.

        Returns:
            DataEntryReport: Whether data was fetched, saved, and the computed hash for the
                data if it was fetched.

        Raises:
            _OlderEntryFirstError: It is to be tried again after an older entry (see _save_data).
        """
        entry = item.entry
        if item.gone.is_set():
            return DataEntryReport(entry=entry, fetched=False, saved=True)
        if item.write.is_patch:
            item.deadline = asyncio.get_running_loop().time() + _PATCH_WAIT_SECONDS
        if self._pending.patch_before(item) is not None:
            self._keep_late(item)
            return self._not_fetched(
                entry, "an earlier update of the same data is not saved yet", store_transaction
            )
        while True:
            kept = self._kept_fetch(item)
            try:
                fetched = await self._fetch_for_save(item, kept, fetch_lock)
            except Exception as e:
                # A refusal was logged by the fetch provider, as one WARNING.
                # Otherwise logger.exception records the active traceback; don't bind
                # the raw exception into the message - str(e) on a 3rd-party error
                # (e.g. aiohttp) can carry a credentialed URL and would be serialized
                # verbatim under LOG_SERIALIZE.
                if not isinstance(e.__cause__, FetchTargetRefusedError):
                    logger.exception(
                        "Failed to fetch data for entry url {url}", url=redact_url(entry.url)
                    )
                if item.gone.is_set() and not item.is_left_out:
                    # newer data that was saved meanwhile replaces it
                    return DataEntryReport(entry=entry, fetched=False, saved=True)
                self._conditional_fetches.forget(entry)
                self._after_failed_fetch(item, e)
                return self._not_fetched(entry, describe_error(e, entry.url), store_transaction)
            await self._let_newer_go_first(item, fetch_lock)
            async with self._dst_lock.lock(self._lock_path(entry)):
                report = await self._save_fetched(item, kept, fetched, store_transaction)
            if report is not None:
                return report

    async def _let_newer_go_first(
        self, item: PendingEntry, fetch_lock: AsyncExitStack[bool | None] | None = None
    ) -> None:
        """Waits until newer entries that were fetched at the same time as ``item`` were saved.

        One of them that is still being fetched, or that is late, is waited for only shortly: it
        may hang. One whose data is here waits for the policy store alone, or for one that is
        newer still, and those are few (see _fetch_for_save). ``fetch_lock``, if ``item`` still
        holds it, is given up meanwhile.
        """
        here_since = asyncio.get_running_loop().time()
        for newer in self._pending.newer_fetches(item):
            if fetch_lock is not None:
                await fetch_lock.aclose()
            while self._pending.is_fetched_to_save(newer):
                until = None
                if not (newer.was_answered and self._pending.is_queued(newer)):
                    since = max(here_since, newer.fetching_since)
                    until = since + _WAIT_FOR_NEWER * _SLOW_FETCH_SECONDS
                try:
                    async with asyncio.timeout_at(until):
                        await newer.fetch_changed.wait()
                except TimeoutError:
                    break

    async def _save_fetched(
        self,
        item: PendingEntry,
        kept: KeptFetch | None,
        fetched: ValidatedData | NotModified,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport | None:
        """Saves what was fetched for an entry, if that is still right.

        Others may have been saved since the fetch began. The caller holds the lock for writes to
        the entry's path, so none is saved from here on.

        Returns:
            The entry's report. None when it must be fetched again: an older entry was saved
            since the fetch began, or the store no longer has what was not modified.
        """
        entry = item.entry
        if item.is_left_out:
            return DataEntryReport(entry=entry, fetched=True, saved=False)
        if item.gone.is_set():
            return DataEntryReport(entry=entry, fetched=True, saved=True)
        if isinstance(fetched, NotModified):
            # only the answer to the validators of what was kept (see _fetch)
            kept = cast("KeptFetch", kept)
            if await self._still_stored(item, kept):
                return self._keep_unchanged(item, kept, fetched, store_transaction)
            logger.info(
                "Data for {entry} was not modified, but the policy store may not have it any "
                "more: fetching it again",
                entry=self._name(entry),
            )
            if self._conditional_fetches.is_current(entry, kept):
                self._conditional_fetches.forget(entry)
            return None
        data_hash, size = self._hash_and_size(fetched.data)
        if item.is_outdated(data_hash):
            self._ask_anew(item)
            return None
        self._warn_if_large(entry, size)
        return await self._save_validated(item, fetched, data_hash, store_transaction)

    def _ask_anew(self, item: PendingEntry) -> None:
        """Has each further fetch of an entry ask for a new answer: its last one is outdated.

        A source that keeps its answers would repeat that one, and it would be written over the
        newer data this time.
        """
        item.asks_anew = True
        logger.info(
            "Data for {entry} may be older than what was saved while it was fetched: fetching it "
            "again",
            entry=self._name(item.entry),
        )

    def _kept_fetch(self, item: PendingEntry) -> KeptFetch | None:
        """What was kept of the last fetch of an entry, for a conditional fetch of it.

        Nothing while an older entry of the same data is not saved yet, be it late or waiting
        for its turn: the data of this one may have to be put into what that one writes, and a
        "not modified" answer brings no data.
        """
        if item.entry.data is not None or not self._conditional_fetches:
            return None
        kept = self._conditional_fetches.get(item.entry)
        if kept is None or self._pending.older_than(item):
            return None
        return kept

    async def _fetch_for_save(
        self, item: PendingEntry, kept: KeptFetch | None, fetch_lock: AsyncExitStack[bool | None]
    ) -> ValidatedData | NotModified:
        """Fetches an entry's data to save it, conditionally with the validators of ``kept``.

        A fetch that is slow gives up ``fetch_lock``, once few are under way, and goes on. Few
        others of the same data may wait to be saved then: each waits for the newer ones, so in
        a steady stream of updates none would ever be saved.

        Returns:
            The data, with the validators that came with it. NotModified only for a fetch with
            ``kept``.
        """
        entry = item.entry
        if entry.data is not None:
            return await self._fetch(entry, self._data_fetcher, None)
        self._pending.begin_fetch(item)
        validators = None if kept is None else kept.validators
        # a task of its own: only the task that took the lock can give it up
        fetch = asyncio.create_task(
            self._fetch(entry, self._data_fetcher, validators, asks_anew=item.asks_anew)
        )
        self._note_fetch(fetch)
        try:
            await asyncio.wait({fetch}, timeout=_SLOW_FETCH_SECONDS)
            while not fetch.done():
                others = self._pending.other_fetches(item)
                if not self._few_fetches.is_set():
                    may_be_few = [self._few_fetches.wait()]
                elif len(others) >= _MOST_FETCHES_TO_PASS_ONE:
                    may_be_few = [other.fetch_changed.wait() for other in others]
                else:
                    await fetch_lock.aclose()
                    break
                await _wait_for_any(asyncio.wait({fetch}), *may_be_few)
            fetched = await fetch
        except asyncio.CancelledError:
            fetch.cancel()
            # it may have failed just now, and asyncio logs an error that nobody takes
            await asyncio.gather(fetch, return_exceptions=True)
            raise
        self._pending.end_fetch(item)
        return fetched

    def _note_fetch(self, fetch: asyncio.Task[ValidatedData | NotModified]) -> None:
        """Counts a fetch until it ends, to tell whether few are under way."""

        def end(ended: asyncio.Task[ValidatedData | NotModified]) -> None:
            self._fetches.discard(ended)
            if len(self._fetches) <= self._most_fetches_to_pass_one:
                self._few_fetches.set()

        self._fetches.add(fetch)
        fetch.add_done_callback(end)
        if len(self._fetches) > self._most_fetches_to_pass_one:
            self._few_fetches.clear()

    async def _still_stored(self, item: PendingEntry, kept: KeptFetch) -> bool:
        """Whether the store still has the data that was saved with ``kept``.

        It does while ``kept`` was not forgotten and the store did not restart since, as its
        instance id tells. A store that restarted lost what was saved for every entry before,
        so all that was kept with its old id is forgotten. A store that has no instance id is
        asked for the data instead.
        """
        entry = item.entry
        if not self._conditional_fetches.is_current(entry, kept) or self._pending.older_than(item):
            return False
        try:
            if kept.instance_id is None:
                stored = bool(await self._policy_store.get_data(self._read_path(entry)))
            else:
                instance_id = await self._policy_store.get_instance_id()
                stored = instance_id == kept.instance_id
                if not stored:
                    self._conditional_fetches.forget_other_instances(instance_id)
        except Exception as error:  # noqa: BLE001  # any failure means that it may not
            logger.info(
                "Could not tell whether the policy store still has the data of {entry}: {error}",
                entry=self._name(entry),
                error=describe_error(error),
            )
            return False
        # a reload of all data sources, or a refill of the store, may have forgotten it meanwhile
        return stored and self._conditional_fetches.is_current(entry, kept)

    @staticmethod
    def _read_path(entry: DataSourceEntry) -> str:
        """The path to read an entry's data at: "" for the data root, as every store reads it."""
        path = normalize_data_path(entry.dst_path)
        return "" if path == "/" else path

    def _keep_unchanged(
        self,
        item: PendingEntry,
        kept: KeptFetch,
        not_modified: NotModified,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport:
        """Leaves the store as it is for an entry whose data was not modified since it was saved.

        It counts as saved, and its report has the hash of the data that was saved.
        """
        entry = item.entry
        # a 304 has the validators of the data that was saved, maybe new ones
        self._conditional_fetches.keep(entry, replace(kept, validators=not_modified.validators))
        # it is as good as a write of that data
        self._pending.outdate_fetches(item, kept.data_hash)
        self._after_save(item)
        store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
            url=redact_url(entry.url), status=True, error=""
        )
        logger.info(
            "Data for {entry} was not modified since it was saved: the policy store keeps it",
            entry=self._name(entry),
        )
        return DataEntryReport(
            entry=entry, hash=kept.data_hash, fetched=True, saved=True, not_modified=True
        )

    async def _save_validated(
        self,
        item: PendingEntry,
        fetched: ValidatedData,
        data_hash: str,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport:
        """Saves fetched data, and keeps the validators that came with it for the next fetch.

        None are kept when the data of later updates, saved before the entry's turn, is put
        into what is written: the store then has other data than the source's. Nor when all
        that is kept is forgotten while the data is saved, as when the store is refilled.
        """
        entry = item.entry
        # those kept before are of other data
        self._conditional_fetches.forget(entry)
        keeps = not fetched.validators.is_empty() and not self._pending.newer_than(item)
        generation = self._conditional_fetches.generation
        instance_id = None
        if keeps:
            try:
                # read before the data is written: once the store restarts, it has another
                # one, whether that was before the write or after it
                instance_id = await self._store_instance_id()
            except Exception as error:  # noqa: BLE001  # any failure means no conditional fetch
                keeps = False
                self._log_unknown_instance_id(error)
        fetched_at = time.monotonic()
        report = await self._save_data(item, fetched.data, data_hash, store_transaction)
        if keeps and report.saved is True and self._conditional_fetches.generation == generation:
            kept = KeptFetch(
                validators=fetched.validators,
                data_hash=report.hash or "",
                write=self._written_over(entry, fetched.data),
                instance_id=instance_id,
                fetched_at=fetched_at,
            )
            self._conditional_fetches.keep(entry, kept)
        return report

    async def _store_instance_id(self) -> str | None:
        """The policy store's instance id (see get_instance_id), or None for a store with none."""
        try:
            return await self._policy_store.get_instance_id()
        except NotImplementedError:
            return None

    def _log_unknown_instance_id(self, error: Exception) -> None:
        """Logs that the store's instance id could not be read: as a warning the first time."""
        level = "DEBUG" if self._told_unknown_instance_id else "WARNING"
        self._told_unknown_instance_id = True
        logger.log(
            level,
            "Could not read the policy store's instance id, so data source entries with "
            "conditional_requests are fetched in full: {error}",
            error=describe_error(error),
        )

    @staticmethod
    def _written_over(entry: DataSourceEntry, data: object) -> Write:
        """What saving ``data`` for ``entry`` writes over.

        For a patch, that is all at its dst_path and under it, as a move or a copy changes its
        from path too.
        """
        write = Write(
            entry.model_copy(update={"data": None}),
            0,
            split_root_data=opal_client_config.SPLIT_ROOT_DATA,
        )
        if not write.is_patch:
            write.know(data)
        return write

    async def _save_data(
        self,
        item: PendingEntry,
        result: JsonableValue,
        data_hash: str,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport:
        """Saves the data fetched for an entry, or has it tried again when that failed.

        Raises:
            _OlderEntryFirstError: It is a patch of data that the store lacks, and an older entry
                under way may bring it. The store has nothing of the patch.
        """
        entry = item.entry
        saved, error = True, ""
        may_come_first = False
        if item.write.is_patch:
            item.write.know(result)
            may_come_first = bool(self._pending.queued_before(item))
        if may_come_first and self._may_be_saved_in_part(item, result):
            raise _OlderEntryFirstError
        try:
            # the store need not try again for data that waits for this path's lock
            await self._save_with_newer(
                item, result, data_hash, store_transaction, data_may_come=not may_come_first
            )
        except Exception as e:
            if may_come_first and is_patch_before_its_data(e):
                raise _OlderEntryFirstError from e
            # No raw exception in the message: str(e) can carry a credentialed URL.
            logger.exception("Failed to save data update to policy-store")
            saved = False
            error = f"Failed to save data to policy store: {describe_error(e, entry.url)}"
            self._after_failed_save(item, result, e)
        else:
            self._after_save(item)
        store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
            url=redact_url(entry.url), status=saved, error=error
        )
        return DataEntryReport(entry=entry, hash=data_hash, fetched=True, saved=saved)

    async def _save_with_newer(
        self,
        item: PendingEntry,
        data: JsonableValue,
        data_hash: str,
        store_transaction: PolicyStoreTransactionContextManager,
        *,
        data_may_come: bool,
    ) -> bool:
        """Saves the data of an entry, with the newer data that it would undo put into it.

        Args:
            item (PendingEntry): The entry.
            data (JsonableValue): Its data.
            data_hash (str): The hash of ``data``.
            store_transaction (PolicyStoreTransactionContextManager): The store's transaction.
            data_may_come (bool): Whether what a patch lacks may arrive a moment later.

        Returns:
            bool: Whether it was written. It is not when newer data replaced all of it.
        """
        self._pending.prepare(item, data)
        newer = self._pending.newer_than(item)
        if newer:
            # in a thread: there may be much of it
            data = await asyncio.to_thread(item.write.merged, data, newer)
            if data is None:
                return False
        self._pending.outdate_fetches(item, "" if newer else data_hash)
        await self._store_fetched_data(
            item.entry,
            data,
            store_transaction,
            data_may_come=data_may_come,
        )
        return True

    def _after_save(self, item: PendingEntry) -> None:
        """Ends the retries of an entry that was saved, and of the older ones it replaces."""
        replaced = self._pending.saved(item)
        for older in replaced:
            # a burst leaves thousands, and as many lines would hold up the event loop
            logger.log(
                "INFO" if len(replaced) == 1 else "DEBUG",
                "Data entry for {entry} was not saved, and newer data replaces it",
                entry=self._name(older.entry),
            )
            # what the newest configuration lacks may still end its write, but stands for nothing
            if not item.is_left_out:
                self._count_saved(older)
            # one that failed in an early turn has not reported that yet, and counts as saved now
            older.early_report = None
        if len(replaced) > 1:
            logger.info(
                "{count} data entries were not saved, and the newer data for {entry} replaces them",
                count=len(replaced),
                entry=self._name(item.entry),
            )
        self._count_saved(item)
        self._make_room()

    def _count_saved(self, item: PendingEntry) -> None:
        """Notes for /ready that an entry was saved, or newer data than its own.

        An entry of a load that a newer one replaced counts too. With a connection that is lost
        faster than a load takes, no other would. It does not count when

        - the load began before the store lost its data: newer data that the store lost with it
          may have been left out of it.
        - another entry of the configuration writes the same data, or a part of it: the newer load
          may write that one over it, and bring its data only later, or not at all. Or one of a
          configuration since the store lost its data did: what that one brought may come from
          this entry's source now, which the older load asked too early for that.
        """
        load = item.config_load
        if load is not None:
            is_older = load < self._pending.config_load
            if load <= self._last_lost_load or (
                is_older and item.entry.dst_path in self._shared_config_paths
            ):
                return
        self._config_entry_saved(item.entry)

    def _after_failed_fetch(self, item: PendingEntry, error: Exception) -> None:
        """Has an entry fetched again, unless the fetch would be refused again.

        An entry that /ready waits for is fetched again whatever its source answered.
        """
        self._pending.forget_fetch(item)
        item.failed_at_store = False
        refused_here = isinstance(error.__cause__, FetchTargetRefusedError)
        if retry_may_help(error) or (self._holds_back_ready(item.entry) and not refused_here):
            self._keep_late(item)
        else:
            self._give_up(item, describe_error(error, item.entry.url))

    def _after_failed_save(self, item: PendingEntry, data: JsonableValue, error: Exception) -> None:
        """Has an entry tried again, unless the policy store would refuse it again.

        It may take later what it refused while an older entry is late, or before its first
        policy: a patch may change data that is not there yet.
        """
        self._pending.forget_fetch(item)
        item.failed_at_store = True
        item.refused = not store_may_recover(error)
        item.older_gone.clear()
        item.write.know(data)
        item.awaits_policy = self._policy_may_bring_data_for(item, data, error)
        if item.refused and not (
            item.awaits_policy
            or self._pending.older_than(item)
            or self._holds_back_ready(item.entry)
        ):
            self._give_up(item, describe_error(error, item.entry.url))
            return
        if not item.write.is_repeatable and store_may_have_it(error):
            self._give_up(item, "the policy store may have it, as only the answer was lost")
            return
        if item.write.is_patch and not item.is_fetched:
            item.write.hold(data)
        elif not item.is_fetched:
            # a document is fetched anew, as its source has it then
            item.write.forget_data()
        self._keep_late(item)

    def _policy_may_bring_data_for(
        self, item: PendingEntry, data: JsonableValue, error: Exception
    ) -> bool:
        """Whether the store lacks what a patch changes, and its first policy is still to come."""
        return (
            item.write.is_patch
            and is_patch_before_its_data(error)
            and not self._may_be_saved_in_part(item, data)
            and self._policy_store.awaits_policy()
        )

    @staticmethod
    def _may_be_saved_in_part(item: PendingEntry, data: JsonableValue) -> bool:
        """Whether the store may have a part of a patch that it refused, and must not get it twice.

        That is one that is split by root key, if to write it twice could change the data twice.
        """
        return isinstance(data, dict) and not item.write.is_repeatable

    def _keep_late(self, item: PendingEntry) -> None:
        """Has an entry that was not saved tried again, unless its task does that already.

        Nor is it when a newer entry that makes the same fetch is tried again: that one brings all
        that this one would.
        """
        if self._policy_store.awaits_policy():
            item.was_late_before_policy = True
        if self._stopping or self._is_replaced(item.config_load) or item.task is not None:
            return
        if item.entry.data is not None:
            item.write.hold(item.entry.data)
        if not self._pending.keep(item):
            return
        # its report is of this entry alone, and the data of the others need not be kept for it
        item.update = item.update.model_copy(update={"entries": [item.entry]})
        if not item.announced:
            item.announced = True
            older = self._pending.patch_before(item)
            logger.warning(
                "Data entry for {entry} was not saved; fetching it again until it is saved or "
                "newer data replaces it{limit}{older}{policy}{ready}",
                entry=self._name(item.entry),
                limit=", for ten minutes at most" if self._is_given_up_in_time(item) else "",
                older=""
                if older is None
                else f". It waits for data entry for {self._name(older.entry)}",
                policy=". It waits for the policy, which may bring the data that it changes"
                if item.awaits_policy
                else "",
                ready=self._ready_waits(item.entry),
            )
        item.task = self._tasks.add_task(self._retry(item))
        self._make_room()

    def _give_up(self, item: PendingEntry, reason: str) -> None:
        """Forgets an entry that was not saved."""
        self._pending.drop(item)
        logger.warning(
            "Data entry for {entry} is not tried again: {reason}{ready}",
            entry=self._name(item.entry),
            reason=reason,
            ready=self._ready_waits(item.entry),
        )

    def _lose(self, item: PendingEntry, reason: str) -> None:
        """Gives up an update's entry that could be saved later, for the room or time it takes.

        The data sources configuration may cover its data, so all is loaded again once what
        the entry failed at is back: the policy store, or its source. The source is asked for
        that, as the client may have nothing else to fetch there.
        """
        if item.is_fetched or item.failed_at_store:
            source, is_back = _POLICY_STORE, "the policy store takes data"
        else:
            source, is_back = _source(item.entry), "its source answers"
        self._give_up(item, f"{reason}. All data sources are loaded again once {is_back} again")
        self._forget_lost(source)
        asking = None
        if source != _POLICY_STORE:
            asking = self._tasks.add_task(self._ask_lost_source(item))
        self._lost[source] = asking
        if len(self._lost) > _MOST_LOST_SOURCES:
            self._forget_lost(next(iter(self._lost)))

    def _forget_lost(self, *sources: tuple[str, str]) -> None:
        for source in sources:
            task = self._lost.pop(source, None)
            if task is not None and task is not asyncio.current_task():
                task.cancel()

    def _is_back(self, source: tuple[str, str]) -> None:
        """Loads all data sources again, if updates were given up for a source that failed."""
        if source in self._lost:
            self._forget_lost(source)
            self.schedule_reload("What data updates were given up for is back")

    async def _ask_lost_source(self, item: PendingEntry) -> None:
        """Fetches an entry that was given up until its source answers, be it with a refusal."""
        while True:
            await asyncio.sleep(retry_wait(item.retries))
            async with self._retry_slot(item):
                item.retries += 1
                try:
                    await self._fetch_data(item.entry, self._retry_fetcher)
                except Exception as error:  # noqa: BLE001  # any failure is looked into
                    if retry_may_help(error):
                        continue
            self._is_back(_source(item.entry))
            return

    def _make_room(self) -> None:
        """Gives up late entries while more is kept than may be.

        An entry of the configuration is not given up, as no update would bring it. Only the
        newer data that is kept for it is: the entry's own replaces it in the end, as it does
        when all data sources are loaded again.
        """
        while (item := self._pending.one_too_many()) is not None:
            if item.config_load is None:
                self._lose(item, "too many updates wait to be saved, or too much data")
                continue
            self._pending.make_newest(item)
            logger.warning(
                "Data entry for {entry} will replace the newer updates of its data once it is "
                "saved, as there are too many to keep. An update of data that the data sources "
                "configuration does not cover must be sent again.",
                entry=self._name(item.entry),
            )

    @staticmethod
    def _is_given_up_in_time(item: PendingEntry) -> bool:
        """Whether it is given up at its deadline: a patch that its update's source does not give.

        One of the configuration is fetched again for as long as it takes, as a document is, for
        no update would bring it. And data that is here is not given up for what it lacks.
        """
        return item.write.is_patch and item.config_load is None and not item.is_fetched

    def _end_wait_for(self, item: PendingEntry) -> None:
        """Lets later patches go on without a patch, at its deadline."""
        if self._is_given_up_in_time(item):
            self._lose(item, "it could not be fetched for ten minutes")
            return
        item.passed.set()
        logger.warning(
            "Data entry for {entry} was not saved for ten minutes; later patches of the same data "
            "no longer wait for it{ready}",
            entry=self._name(item.entry),
            ready=self._ready_waits(item.entry),
        )

    @staticmethod
    def _name(entry: DataSourceEntry) -> str:
        """An entry's url and path, for the log."""
        return f"url {redact_url(entry.url) or '(inline)'} (path {entry.dst_path or '/'})"

    async def _retry(self, item: PendingEntry) -> None:
        """Tries to save a late entry until it is saved, replaced or given up."""
        report = None
        while not item.gone.is_set():
            try:
                async with asyncio.timeout_at(item.time_limit) as limit:
                    await self._wait_until_due(item)
                    async with nullcontext() if item.is_fetched else self._retry_slot(item):
                        item.retries += 1
                        data = await self._fetch_again(item)
                        if data is not None:
                            limit.reschedule(None)
                            report = await self._save_late(item, data)
            except TimeoutError:
                self._end_wait_for(item)
            except Exception:
                logger.exception(
                    "Failed to try data entry for {entry} again", entry=self._name(item.entry)
                )
        if report is not None:
            # the last report of an update is the one that is true
            await item.reported.wait()
            await self._send_reports([report], item.update)

    @asynccontextmanager
    async def _retry_slot(self, item: PendingEntry) -> AsyncGenerator[None]:
        """Waits until a late entry may be fetched: few are at once, and fewer of one host."""
        _scheme, host = _source(item.entry)
        of_host = self._host_slots.setdefault(host, asyncio.Semaphore(_RETRIES_OF_ONE_HOST))
        async with of_host, self._retry_slots:
            yield

    async def _wait_until_due(self, item: PendingEntry) -> None:
        """Waits until a late entry is to be tried again."""
        if item.is_due:
            item.is_due = False
        elif item.is_fetched and self._pending.patch_before(item) is not None:
            while (older := self._pending.patch_before(item)) is not None:
                await older.passed.wait()
        elif item.awaits_policy:
            await self._wait_for_policy_or_older(item)
            item.awaits_policy = False
        elif item.is_fetched and item.refused and self._pending.older_than(item):
            # only an older entry may bring what it lacks
            await item.older_gone.wait()
        else:
            await asyncio.sleep(retry_wait(item.retries))

    async def _wait_for_policy_or_older(self, item: PendingEntry) -> None:
        """Waits until the store's first policy, or an older entry, may have brought what it lacks.

        One that /ready waits for does not wait longer than for any other retry: newer data may
        bring it as well.
        """
        longest = retry_wait(item.retries) if self._holds_back_ready(item.entry) else None
        await _wait_for_any(
            self._policy_store.wait_for_policy(), item.older_gone.wait(), longest=longest
        )

    async def _fetch_again(self, item: PendingEntry) -> JsonableValue | None:
        """Fetches the data of a late entry, with one request, unless it is here."""
        if item.is_fetched:
            return item.data
        self._pending.begin_fetch(item)
        try:
            data = await self._fetch_data(item.entry, self._retry_fetcher, asks_anew=item.asks_anew)
        except Exception as error:  # noqa: BLE001  # any failure is looked into
            self._log_failed_retry(item, error)
            self._after_failed_fetch(item, error)
            return None
        self._pending.end_fetch(item)
        if not item.failed_at_store:
            self._is_back(_source(item.entry))
        return data

    async def _save_late(self, item: PendingEntry, data: JsonableValue) -> DataEntryReport | None:
        """Saves the data of a late entry, as if it had been saved when the entry came.

        A retry that fails is no transaction of the store: its last one, and with
        OPAL_HEALTH_REFLECTS_LAST_UPDATE /healthy, still says that the entry was not saved.

        Returns:
            DataEntryReport, optional: The report of the entry, if it was saved.
        """
        is_just_fetched = not item.is_fetched
        if item.write.is_patch and is_just_fetched:
            item.write.hold(data)
            if self._pending.patch_before(item) is not None:
                self._make_room()
                return None
        if is_just_fetched:
            await self._let_newer_go_first(item)
        data_hash, size = self._hash_and_size(data)
        path = self._lock_path(item.entry)
        # in the order in which every entry takes them (see _update_policy_data)
        async with self._fetch_lock.lock(path), self._update_slot, self._dst_lock.lock(path):
            if is_just_fetched and item.is_outdated(data_hash):
                self._ask_anew(item)
                item.write.forget_data()
                item.is_due = True
                return None
            self._warn_if_large(item.entry, size)
            store_transaction = self._policy_store.transaction_context(
                item.update.id, transaction_type=TransactionType.data
            )
            item.is_being_saved = True
            try:
                is_written = await self._save_with_newer(
                    item,
                    data,
                    data_hash,
                    store_transaction,
                    data_may_come=not item.was_late_before_policy,
                )
            except Exception as error:  # noqa: BLE001  # any failure is looked into
                item.is_being_saved = False
                self._log_failed_retry(item, error)
                self._after_failed_save(item, data, error)
                return None
            self._after_save(item)
            if not is_written:
                return None
            self._is_back(_POLICY_STORE)
            async with store_transaction:
                store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
                    url=redact_url(item.entry.url), status=True, error=""
                )
        logger.info("Data entry for {entry} was saved at last", entry=self._name(item.entry))
        return DataEntryReport(entry=item.entry, hash=data_hash, fetched=True, saved=True)

    def _log_failed_retry(self, item: PendingEntry, error: Exception) -> None:
        logger.info(
            "Retry {retries} of data entry for {entry} failed: {error}",
            retries=item.retries,
            entry=self._name(item.entry),
            error=describe_error(error, item.entry.url),
        )

    def _refusal_reason(self, entry: DataSourceEntry) -> str | None:
        """Why the client will not apply a data entry, or None.

        Its dst_path must stay under the policy store's data API, and an
        entry to fetch must use a provider, host and method that
        OPAL_DATA_UPDATE_FETCH_PROVIDERS, OPAL_DATA_UPDATE_ALLOWED_HOSTS
        and OPAL_DATA_UPDATE_ALLOWED_METHODS allow, and a host and port the
        entry guard allows: not this client's host or link unless
        OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is on, and never the policy
        store's.
        """
        try:
            normalize_data_path(entry.dst_path)
        except ValueError as e:
            return str(e)
        if entry.data is None:
            provider = refused_fetch_provider(entry.config)
            if provider is not None:
                return f"fetch provider {provider!r} is not in OPAL_DATA_UPDATE_FETCH_PROVIDERS"
            method = (entry.config or {}).get("method")
            return (
                refused_host(entry.url)
                or self._entry_guard.refused_url(entry.url)
                or refused_method(method)
            )
        return None

    async def _fetch_data(
        self, entry: DataSourceEntry, fetcher: DataFetcher, *, asks_anew: bool = False
    ) -> JsonableValue:
        """Fetches data from a data source, in full.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to fetch data.
            fetcher (DataFetcher): What to fetch it with.
            asks_anew (bool): Whether to ask the source for a new answer (see _ask_anew).

        Raises:
            Exception: for a fetch error, an HTTP error or an empty response. Its message
                holds no credentials.

        Returns:
            JsonableValue: The fetched data, as a JSON-serializable object.
        """
        fetched = await self._fetch(entry, fetcher, None, asks_anew=asks_anew)
        # a fetch without validators brings data (see _fetch)
        return cast("ValidatedData", fetched).data

    async def _fetch(
        self,
        entry: DataSourceEntry,
        fetcher: DataFetcher,
        validators: CacheValidators | None,
        *,
        asks_anew: bool = False,
    ) -> ValidatedData | NotModified:
        """Fetches data from a data source, conditionally with ``validators``.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to fetch data.
            fetcher (DataFetcher): What to fetch it with. One whose handle_url takes no
                validators is not asked for a conditional fetch (see _takes_validators).
            validators (CacheValidators, optional): Those of the data last fetched for the entry.
            asks_anew (bool): Whether to ask the source for a new answer (see _ask_anew).

        Raises:
            Exception: for a fetch error, an HTTP error, an empty response, or a "not modified"
                to a fetch without validators. Its message holds no credentials.

        Returns:
            The fetched data, with the validators that came with it: none but from a fetch whose
            config asks for conditional requests. NotModified only for a fetch with validators.
        """
        # the entry stays as it is: what is kept of its last fetch is found by its config
        config = _asking_anew(entry.config) if asks_anew else entry.config
        conditional = validators is not None or bool((config or {}).get("conditional_requests"))
        if conditional and not self._takes_validators(fetcher):
            validators = None
            # with it, super().handle_url() would return a ValidatedData in place of the data
            config = {
                name: value
                for name, value in (config or {}).items()
                if name != "conditional_requests"
            }
        try:
            if validators is None:
                # a fetcher of the caller's may override handle_url without validators
                result = await fetcher.handle_url(url=entry.url, config=config, data=entry.data)
            else:
                result = await fetcher.handle_url(
                    url=entry.url, config=config, data=entry.data, validators=validators
                )
        except Exception as e:
            msg = (
                f"Failed to fetch data for entry {redact_url(entry.url)}: "
                f"{describe_error(e, entry.url)}"
            )
            raise Exception(msg) from e  # noqa: TRY002  # its type name is in the report

        if isinstance(result, NotModified):
            if validators is None:
                msg = f"Fetched 'not modified' without validators for entry {redact_url(entry.url)}"
                raise Exception(msg)  # noqa: TRY002  # its type name is in the report
            return result
        fetched = (
            result
            if isinstance(result, ValidatedData)
            else ValidatedData(data=result, validators=_NO_VALIDATORS)
        )
        data = fetched.data

        if data is None:
            msg = f"Fetched data is empty for entry {redact_url(entry.url)}"
            raise Exception(msg)  # noqa: TRY002  # its type name is in the report

        if isinstance(data, aiohttp.ClientResponse) and is_http_error_response(data):
            error_content = await data.text()
            msg = (
                f"Failed to decode response from url: '{redact_url(entry.url)}', got response "
                f"code {data.status} with response: {error_content}"
            )
            raise Exception(msg) from UnexpectedStatusError(msg, data.status)  # noqa: TRY002  # its type name is in the report

        return fetched

    def _takes_validators(self, fetcher: DataFetcher) -> bool:
        """Whether ``fetcher.handle_url`` takes validators, as checked once for each fetcher.

        One that does not, as a caller's override written before validators, is given none, and
        a config without conditional_requests: it gets the data as before, in full, and one
        warning names its class.
        """
        takes = self._fetchers_taking_validators.get(fetcher)
        if takes is None:
            takes = _handle_url_takes_validators(fetcher)
            self._fetchers_taking_validators[fetcher] = takes
            if not takes:
                logger.warning(
                    "{fetcher}.handle_url takes no validators, so the data source entries with "
                    "conditional_requests are fetched in full: conditional requests need "
                    "handle_url to take validators and pass it on to super().handle_url()",
                    fetcher=f"{type(fetcher).__module__}.{type(fetcher).__qualname__}",
                )
        return takes

    async def _store_fetched_data(
        self,
        entry: DataSourceEntry,
        result: JsonableValue,
        store_transaction: PolicyStoreTransactionContextManager,
        *,
        data_may_come: bool,
    ) -> None:
        """Decides how to store fetched data in the policy store based on the configuration.

        The data is stored entirely or split by root keys.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to store data.
            result (JsonableValue): The fetched data to be stored.
            store_transaction (PolicyStoreTransactionContextManager): The policy store
                transaction under which to perform the write operations.
            data_may_come (bool): Whether what a patch lacks may arrive a moment later.

        Raises:
            Exception: If storing data fails for any reason.
        """
        if self._conditional_fetches:
            # the validators of data that this writes over are of data the store may lack now
            self._conditional_fetches.forget_overlapping(self._written_over(entry, result))
        policy_store_path = normalize_data_path(entry.dst_path)

        # If splitting root-level data is enabled and the path is "/", each top-level key
        # is stored individually to avoid overwriting the entire data root.
        if (
            opal_client_config.SPLIT_ROOT_DATA
            and policy_store_path in ("/", "")
            and isinstance(result, dict)
        ):
            await self._set_split_policy_data(
                store_transaction,
                url=entry.url,
                save_method=entry.save_method,
                data=result,
                data_may_come=data_may_come,
            )
        else:
            await self._set_policy_data(
                store_transaction,
                url=entry.url,
                path=policy_store_path,
                save_method=entry.save_method,
                data=result,
                data_may_come=data_may_come,
            )

    async def _set_split_policy_data(
        self,
        tx: PolicyStoreTransactionContextManager,
        url: str,
        save_method: str,
        data: dict[str, Any],
        *,
        data_may_come: bool,
    ) -> None:
        """Splits data writes for root path ("/") so we don't overwrite existing keys.

        For each top-level key in the dictionary, we create a sub-path under "/<key>"
        and save the corresponding value.

        Args:
            tx (PolicyStoreTransactionContextManager): The active store transaction.
            url (str): The data source URL (used for logging/reporting).
            save_method (str): Either "PUT" (full overwrite) or "PATCH" (merge).
            data (Dict[str, Any]): The dictionary to be split and stored.
            data_may_come (bool): Whether what a patch lacks may arrive a moment later.
        """
        logger.info("Splitting root data to {n} keys", n=len(data))

        for prefix, obj in data.items():
            try:
                path = self._root_key_path(prefix)
            except ValueError as e:
                logger.warning(
                    "Refused data key from url {url}: {reason}",
                    url=redact_url(url),
                    reason=str(e),
                )
                continue
            await self._set_policy_data(
                tx,
                url=url,
                path=path,
                save_method=save_method,
                data=obj,
                data_may_come=data_may_come,
            )

    @staticmethod
    def _root_key_path(prefix: str) -> str:
        """The policy store path a root data key is written to.

        Raises:
            ValueError: if the key's path is refused, or is the data root.
        """
        path = normalize_data_path(f"/{prefix}")
        if path == "/":
            msg = f"key {prefix!r} names the data root"
            raise ValueError(msg)
        return path

    async def _set_policy_data(
        self,
        tx: PolicyStoreTransactionContextManager,
        url: str,
        path: str,
        save_method: str,
        data: JsonableValue,
        *,
        data_may_come: bool,
    ) -> None:
        """Persists data to a specific path in the policy store.

        Args:
            tx (PolicyStoreTransactionContextManager): The active store transaction.
            url (str): The URL of the source data (used for logging/reporting).
            path (str): The policy store path where data will be stored (e.g. "/roles").
            save_method (str): Either "PUT" (full overwrite) or "PATCH" (partial merge).
            data (JsonableValue): The data to be written.
            data_may_come (bool): Whether what a patch lacks may arrive a moment later.
        """
        logger.info(
            "Saving fetched data to policy-store: source url='{url}', destination path='{path}'",
            url=redact_url(url),
            path=path or "/",
        )
        if save_method == "PUT":
            await tx.set_policy_data(data, path=path)
        elif data_may_come or not self._store_can_try_once():
            await tx.patch_policy_data(data, path=path)
        else:
            await tx.patch_policy_data(data, path=path, data_may_come=False)

    def _store_can_try_once(self) -> bool:
        """Whether the store's patch_policy_data takes ``data_may_come`` (see awaits_policy)."""
        # not in the interface of every store
        patch = cast("Any", self._policy_store).patch_policy_data
        signature = inspect.signature(patch, annotation_format=Format.FORWARDREF)
        return "data_may_come" in signature.parameters

    @property
    def callbacks_reporter(self) -> CallbacksReporter:
        """Provides external access to the CallbacksReporter instance.

        So that users of DataUpdater can register custom callbacks or manipulate
        reporting flows.

        Returns:
            CallbacksReporter: The internal callbacks reporter.
        """
        return self._callbacks_reporter
