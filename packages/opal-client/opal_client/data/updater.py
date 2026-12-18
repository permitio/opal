import asyncio
import collections
import hashlib
import json
import time
import uuid
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from aiohttp.client import ClientError, ClientSession
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_pubsub.pub_sub_client import PubSubOnConnectCallback
from fastapi_websocket_rpc.rpc_channel import OnDisconnectCallback, RpcChannel
from opal_client.callbacks.register import CallbacksRegister
from opal_client.callbacks.reporter import CallbacksReporter
from opal_client.config import opal_client_config
from opal_client.data.dst_path import normalize_data_path
from opal_client.data.fetch_providers import refused_fetch_provider
from opal_client.data.fetcher import DataFetcher
from opal_client.data.rpc import TenantAwareRpcEventClientMethods
from opal_client.logger import logger
from opal_client.policy_store.base_policy_store_client import (
    BasePolicyStoreClient,
    JsonableValue,
    PolicyStoreTransactionContextManager,
)
from opal_client.policy_store.policy_store_client_factory import (
    DEFAULT_POLICY_STORE_GETTER,
)
from opal_client.pubsub_connection import (
    OpalPubSubClient,
    pubsub_connect_kwargs,
    pubsub_retry_config,
    wait_before_reconnect_reload,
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
    is_http_error_response,
    read_limited_json,
    redact_url,
)
from opal_common.logging_utils.errors import describe_error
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

#: With OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, how long the data updater
#: waits before it fetches again a one-time entry of the data sources
#: configuration that was not saved.
REFETCH_WAIT_SECONDS = 30


#: How many data entries the data updater keeps conditional-fetch validators
#: for. An entry is otherwise dropped only by a full reload, so updates that
#: each name a new entry (a unique header, say) would grow the map without
#: bound; past the cap the least recently used entry goes.
MAX_CONDITIONAL_FETCH_STATES = 1024

_ConditionalFetchKey = Tuple[str, str, str]


@dataclass
class _ConditionalFetchState:
    """What the updater keeps between conditional fetches of a data entry."""

    validators: CacheValidators
    # Hash of the data the validators belong to - reported on "not modified"
    data_hash: str
    # The policy store's instance id when the data was saved (see
    # BasePolicyStoreClient.get_instance_id); None for a store without one
    store_instance_id: Optional[str]
    # For a store without an instance id: a path that holds this entry's data,
    # read before trusting a "not modified"
    store_path: str
    # time.monotonic() of the last full fetch, for the max age
    fetched_at: float


class DataUpdater:
    """The DataUpdater is responsible for synchronizing data sources with the
    policy store (e.g. OPA). It listens to Pub/Sub topics for data updates,
    fetches the updated data, and writes it into the policy store. The updater
    also supports a "base fetch" flow on startup or reconnection, pulling data
    from a configuration endpoint.

    Key Responsibilities:
      - Subscribe to data update topics.
      - Fetch new or changed data (using Fetchers, e.g. HTTP)
      - Write updates to the policy store, ensuring concurrency safety.
      - Periodically poll data sources (if configured).
      - Report or callback the outcome of data updates (if configured).
    """

    def __init__(
        self,
        token: str = None,
        pubsub_url: str = None,
        data_sources_config_url: str = None,
        fetch_on_connect: bool = True,
        data_topics: List[str] = None,
        policy_store: BasePolicyStoreClient = None,
        should_send_reports: Optional[bool] = None,
        data_fetcher: Optional[DataFetcher] = None,
        callbacks_register: Optional[CallbacksRegister] = None,
        opal_client_id: str = None,
        shard_id: Optional[str] = None,
        on_connect: List[PubSubOnConnectCallback] = None,
        on_disconnect: List[OnDisconnectCallback] = None,
        max_concurrent_data_updates: Optional[int] = None,
    ):
        """Initializes the DataUpdater with the necessary configuration and
        clients.

        Args:
            token (str, optional): Auth token to include in connections to OPAL server. Defaults to CLIENT_TOKEN.
            pubsub_url (str, optional): URL for Pub/Sub updates for data. Defaults to OPAL_SERVER_PUBSUB_URL.
            data_sources_config_url (str, optional): URL to retrieve base data configuration. Defaults to DEFAULT_DATA_SOURCES_CONFIG_URL.
            fetch_on_connect (bool, optional): Whether to fetch all data immediately upon connection.
            data_topics (List[str], optional): Pub/Sub topics to subscribe to. Defaults to DATA_TOPICS.
            policy_store (BasePolicyStoreClient, optional): The client used to store data. Defaults to DEFAULT_POLICY_STORE.
            should_send_reports (bool, optional): Whether to report on data updates to callbacks. Defaults to SHOULD_REPORT_ON_DATA_UPDATES.
            data_fetcher (DataFetcher, optional): Custom data fetching engine.
            callbacks_register (CallbacksRegister, optional): Manages user-defined callbacks.
            opal_client_id (str, optional): A unique identifier for this OPAL client.
            shard_id (str, optional): A partition/shard identifier. Translates to an HTTP header.
            on_connect (List[PubSubOnConnectCallback], optional): Extra on-connect callbacks.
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
                data_sources_config_url
                or opal_client_config.DEFAULT_DATA_SOURCES_CONFIG_URL
            )
        else:
            data_sources_config_url = (
                f"{opal_client_config.SERVER_URL}/scopes/{self._scope_id}/data"
            )
            # Namespacing the data topics for the specific scope
            self._data_topics = [
                f"{self._scope_id}:data:{topic}" for topic in self._data_topics
            ]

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
        self._client: Optional[PubSubClient] = None
        self._subscriber_task: Optional[asyncio.Task] = None

        # Where data source entries, and the callbacks a message names, may not
        # make this client send requests
        self._entry_guard = EntryFetchGuard(opal_client_config.POLICY_STORE_URL)
        # DataFetcher is a helper that can handle different data sources (HTTP, local, etc.)
        self._data_fetcher = data_fetcher or DataFetcher(entry_guard=self._entry_guard)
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
        if self._token is not None:
            self._extra_headers.append(get_authorization_header(self._token))
        if self._shard_id is not None:
            self._extra_headers.append(("X-Shard-ID", self._shard_id))
        if len(self._extra_headers) == 0:
            self._extra_headers = None

        self._stopping = False
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context else {}
        )

        # TaskGroup to manage data updates and callbacks background tasks (with graceful shutdown)
        self._tasks = TasksPool()

        # Lock to prevent multiple concurrent writes to the same path
        self._dst_lock = HierarchicalLock()

        # Bound how many data update entries may fetch+write concurrently. Updates
        # are triggered fire-and-forget into an unbounded task pool, so without this
        # gate a burst (reconnect storm, frequent periodic updates, slow store) could
        # stack an unbounded number of in-flight datasets in memory. 0 or less turns
        # the gate off: asyncio.Semaphore(0) would hold every update for good.
        if max_concurrent_data_updates is None:
            max_concurrent_data_updates = (
                opal_client_config.DATA_UPDATER_MAX_CONCURRENT_UPDATES
            )
        self._update_slot: AbstractAsyncContextManager = (
            asyncio.Semaphore(max_concurrent_data_updates)
            if max_concurrent_data_updates > 0
            else nullcontext()
        )

        # References to repeated polling tasks (periodic data fetch)
        self._polling_update_tasks = []
        # Full reloads (get_base_policy_data) run one at a time
        self._base_data_lock = asyncio.Lock()
        # The entries of the loaded data sources configuration not saved yet (None
        # before one is loaded), and whether they all were: see data_sources_loaded
        self._unsaved_config_entries: Optional[List[DataSourceEntry]] = None
        self._config_entries_saved = False

        # Validators for conditional fetches, keyed by _conditional_fetch_key().
        # Kept here since a fetch provider is created per fetch.
        self._conditional_fetch_states: collections.OrderedDict[
            _ConditionalFetchKey, _ConditionalFetchState
        ] = collections.OrderedDict()

        # Optional user-defined hooks for connection lifecycle
        self._on_connect_callbacks = on_connect or []
        self._on_disconnect_callbacks = on_disconnect or []
        # Whether this run has been connected before (a connect is then a reconnect)
        self._has_connected = False
        # Set by stop(): ends a wait before a reconnect reload at once
        self._stop_requested = asyncio.Event()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if not self._stopping:
            await self.stop()

    async def _update_policy_data_callback(self, data: Optional[dict] = None, topic=""):
        """Callback invoked by the Pub/Sub client whenever a data update is
        published on one of our subscribed topics.

        Calls trigger_data_update() with the DataUpdate object extracted
        from 'data'.
        """
        if data is not None:
            reason = data.get("reason", "")
        else:
            reason = "Periodic update"

        logger.info("Updating policy data, reason: {reason}", reason=reason)
        update = DataUpdate.model_validate(data)
        await self.trigger_data_update(update)

    async def trigger_data_update(self, update: DataUpdate):
        """Queues up a data update to run in the background. If no update ID is
        provided, generate one for tracking/logging.

        Note:
            We spin off the data update in the background so that multiple updates
            can run concurrently. Internally, the `_update_policy_data` method uses
            a hierarchical lock to avoid race conditions when multiple updates try
            to write to the same destination path.
        """
        # Ensure we have a unique update ID
        if update.id is None:
            update.id = uuid.uuid4().hex

        logger.info("Triggering data update with id: {id}", id=update.id)

        # Run the update in the background concurrently with other updates
        # The TaskGroup will manage the lifecycle of this task,
        # managing graceful shutdown of the updater without losing running data updates
        self._tasks.add_task(self._update_policy_data(update))

    async def get_policy_data_config(self, url: str = None) -> DataSourceConfig:
        """Fetches the DataSourceConfig (list of DataSourceEntry) from the
        provided URL.

        Args:
            url (str, optional): The URL to fetch data sources config from. Defaults to
                                 self._data_sources_config_url if None is given.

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
        try:
            async with ClientSession(
                headers=self._extra_headers, trust_env=True
            ) as session:
                response = await session.get(url, **self._ssl_context_kwargs)
                body = await read_limited_json(response, url, limit)
                if response.status == 200:
                    return DataSourceConfig.model_validate(body)
                else:
                    raise ClientError(
                        f"Fetch data sources failed with status code {response.status}, error: {body}"
                    )
        except FetchedResponseTooLargeError as e:
            logger.warning("{error}", error=str(e))
            raise
        except:
            logger.exception("Failed to load data sources config")
            raise

    async def get_base_policy_data(
        self, config_url: str = None, data_fetch_reason="Initial load"
    ):
        """Fetches an initial (or base) set of data from the configuration URL
        and stores it in the policy store.

        This method also sets up any periodic data polling tasks for entries
        that specify a 'periodic_update_interval'. The polling tasks already
        running are replaced only once the configuration was fetched: when
        the fetch fails, they keep running. Calls run one at a time.

        Args:
            config_url (str, optional): A specific config URL to fetch from. If not given,
                                        uses self._data_sources_config_url.
            data_fetch_reason (str, optional): Reason for logging this fetch. Defaults to
                                               "Initial load".
        """
        async with self._base_data_lock:
            await self._load_base_policy_data(config_url, data_fetch_reason)

    async def _load_base_policy_data(self, config_url: str, data_fetch_reason: str):
        logger.info(
            "Performing data configuration, reason: {reason}", reason=data_fetch_reason
        )

        # The policy store may have been reset (initial load, reconnect, inline
        # engine rehydration, manual trigger) - fetch everything in full
        self._conditional_fetch_states.clear()

        # Fetch the base config with all data entries
        sources_config = await self.get_policy_data_config(url=config_url)
        if not self._config_entries_saved:
            self._wait_for_config_entries(sources_config.entries)

        # Only now that the config is in hand, stop the old periodic tasks
        await self._stop_polling_update_tasks()

        init_entries, periodic_entries = [], []
        for entry in sources_config.entries:
            if entry.periodic_update_interval is not None:
                periodic_entries.append(entry)
            else:
                init_entries.append(entry)

        # Process one-time entries now
        update = DataUpdate(reason=data_fetch_reason, entries=init_entries)
        await self.trigger_data_update(update)

        # Schedule repeated processing (polling) of periodic entries
        async def _trigger_update_with_entry(entry: DataSourceEntry):
            await self.trigger_data_update(
                DataUpdate(reason="Periodic Update", entries=[entry])
            )

        for entry in periodic_entries:
            repeat_process_entry = repeated_call(
                partial(_trigger_update_with_entry, entry),
                entry.periodic_update_interval,
                logger=logger,
            )
            self._polling_update_tasks.append(asyncio.create_task(repeat_process_entry))

    @property
    def data_sources_loaded(self) -> bool:
        """Whether every entry of the data sources configuration this updater
        loaded, a periodic entry's first run included, has been fetched and
        saved. Entries for topics the client does not subscribe to do not
        count, and a configuration without entries is loaded at once.

        Once True, it stays True: the reloads that follow (on a reconnect,
        say) do not count again. A reload before then waits for the entries
        of the configuration it loaded instead. Until then, with
        OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, a one-time entry that was
        not saved is fetched again every REFETCH_WAIT_SECONDS.
        """
        return self._config_entries_saved

    def _wait_for_config_entries(self, entries: List[DataSourceEntry]):
        self._unsaved_config_entries = [
            entry for entry in entries if self._subscribed_to(entry)
        ]
        if not self._unsaved_config_entries:
            self._all_config_entries_saved()

    def _is_unsaved_config_entry(self, entry: DataSourceEntry) -> bool:
        """Whether ``entry`` is an entry of the loaded configuration not saved
        yet.

        The updates built from the configuration carry its entry objects
        themselves, so an entry is matched by identity: an entry of another
        update, or of a configuration loaded before, is not one of them.
        """
        unsaved = self._unsaved_config_entries
        return unsaved is not None and any(pending is entry for pending in unsaved)

    def _record_config_entry(self, entry: DataSourceEntry, saved: bool, refused: bool):
        """Records whether a configuration entry was saved.

        With OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, a one-time entry
        that was not saved, and not refused, is fetched again after
        REFETCH_WAIT_SECONDS: a periodic entry's next run fetches it anyway,
        and an entry the client refused would be refused again.
        """
        if not self._is_unsaved_config_entry(entry):
            return
        if not saved:
            if opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES:
                refetch = (
                    not refused
                    and entry.periodic_update_interval is None
                    and not self._stopping
                )
                logger.warning(
                    "Data source entry for url {url} was not saved: /ready answers 503 "
                    "until it is (OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES){refetch}",
                    url=redact_url(entry.url),
                    refetch=(
                        f"; fetching it again in {REFETCH_WAIT_SECONDS} seconds"
                        if refetch
                        else ""
                    ),
                )
                if refetch:
                    self._tasks.add_task(self._refetch_config_entry(entry))
            return
        self._unsaved_config_entries = [
            pending for pending in self._unsaved_config_entries if pending is not entry
        ]
        if not self._unsaved_config_entries:
            self._all_config_entries_saved()

    async def _refetch_config_entry(self, entry: DataSourceEntry):
        """Fetches ``entry`` again after REFETCH_WAIT_SECONDS, unless it was
        saved, a reload replaced the configuration, or the updater stops
        meanwhile."""
        try:
            await asyncio.wait_for(
                self._stop_requested.wait(), timeout=REFETCH_WAIT_SECONDS
            )
        except TimeoutError:
            pass
        if self._stopping or not self._is_unsaved_config_entry(entry):
            return
        await self.trigger_data_update(
            DataUpdate(
                reason="Fetching again a data source entry that was not saved",
                entries=[entry],
            )
        )

    def _all_config_entries_saved(self):
        self._unsaved_config_entries = None
        self._config_entries_saved = True
        if opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES:
            logger.info("Every entry of the data sources configuration was saved")

    async def on_connect(self, client: PubSubClient, channel: RpcChannel):
        """Invoked when the Pub/Sub client establishes a connection to the
        server.

        By default, this re-fetches base policy data, after a random
        wait when it is a reconnect (see wait_before_reconnect_reload).
        Also publishes a statistic event if statistics are enabled.
        """
        logger.info("Connected to server")
        reconnected = self._has_connected
        self._has_connected = True
        if self._fetch_on_connect:
            if reconnected and not await wait_before_reconnect_reload(
                self._stop_requested, channel
            ):
                return
            await self.get_base_policy_data()
        if opal_common_config.STATISTICS_ENABLED:
            # Publish stats about the newly connected client
            await self._client.wait_until_ready()
            await self._client.publish(
                [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
                data={
                    "topics": self._data_topics,
                    "client_id": self._opal_client_id,
                    "rpc_id": channel.id,
                },
            )

    async def on_disconnect(self, channel: RpcChannel):
        """Invoked when the Pub/Sub client disconnects from the server."""
        logger.info("Disconnected from server")

    def reset(self):
        """Resets internal state so the updater can be started again after
        being stopped."""
        self._stopping = False
        self._has_connected = False
        self._stop_requested.clear()
        self._tasks.restart()

    async def start(self):
        """Starts the DataUpdater:

        - Begins listening for Pub/Sub data update events.
        - Starts the callbacks reporter for asynchronous callback tasks.
        - Starts the DataFetcher if not already running.
        """
        logger.info("Launching data updater")
        await self._callbacks_reporter.start()

        if self._subscriber_task is None:
            # The subscriber task runs in the background, receiving data update events
            self._subscriber_task = asyncio.create_task(self._subscriber())
            await self._data_fetcher.start()

    async def _subscriber(self):
        """The main loop for subscribing to Pub/Sub topics.

        Waits for data update notifications and dispatches them to our
        callback.
        """
        logger.info("Subscribing to topics: {topics}", topics=self._data_topics)
        self._client = OpalPubSubClient(
            self._data_topics,
            self._update_policy_data_callback,
            methods_class=TenantAwareRpcEventClientMethods,
            on_connect=[self.on_connect, *self._on_connect_callbacks],
            on_disconnect=[self.on_disconnect, *self._on_disconnect_callbacks],
            additional_headers=self._extra_headers,
            keep_alive=opal_client_config.KEEP_ALIVE_INTERVAL,
            retry_config=pubsub_retry_config(self._server_url),
            server_uri=self._server_url,
            **pubsub_connect_kwargs(),
            **self._ssl_context_kwargs,
        )
        async with self._client:
            await self._client.wait_until_done()

    async def _stop_polling_update_tasks(self):
        """Cancels all periodic polling tasks (if any).

        Used on reconnection or shutdown to ensure we don't have stale
        tasks still running.
        """
        if self._polling_update_tasks:
            for task in self._polling_update_tasks:
                task.cancel()
            await asyncio.gather(*self._polling_update_tasks, return_exceptions=True)
            self._polling_update_tasks = []

    async def stop(self):
        """
        Cleanly shuts down the DataUpdater:
          - Disconnects the Pub/Sub client.
          - Stops polling tasks.
          - Cancels the subscriber background task.
          - Stops the data fetcher and callback reporter.
        """
        self._stopping = True
        self._stop_requested.set()
        logger.info("Stopping data updater")

        if self._client is not None:
            try:
                await asyncio.wait_for(self._client.disconnect(), timeout=3)
            except asyncio.TimeoutError:
                logger.debug(
                    "Timeout waiting for DataUpdater pubsub client to disconnect"
                )

        await self._stop_polling_update_tasks()

        # Cancel the subscriber task
        if self._subscriber_task is not None:
            logger.debug("Cancelling DataUpdater subscriber task")
            self._subscriber_task.cancel()
            try:
                await self._subscriber_task
            except asyncio.CancelledError as exc:
                logger.debug(
                    "DataUpdater subscriber task was force-cancelled: {exc}",
                    exc=repr(exc),
                )
            self._subscriber_task = None
            logger.debug("DataUpdater subscriber task was cancelled")

        # Stop the DataFetcher
        logger.debug("Stopping data fetcher")
        await self._data_fetcher.stop()

        # Stop the callbacks reporter
        await self._callbacks_reporter.stop()

        # Exit the TaskGroup context
        await self._tasks.shutdown()

    async def wait_until_done(self):
        """Blocks until the Pub/Sub subscriber task completes.

        Typically, this runs indefinitely unless a stop/shutdown event
        occurs.
        """
        if self._subscriber_task is not None:
            await self._subscriber_task

    @staticmethod
    def calc_hash(data: JsonableValue) -> str:
        """Calculates a SHA-256 hash of the given data to be used to identify
        the updates (e.g. in logging reports on the transactions)  . If 'data'
        is not a string, it is first serialized to JSON. Returns an empty
        string on failure.

        Args:
            data (JsonableValue): The data to be hashed.

        Returns:
            str: The hexadecimal representation of the SHA-256 hash.
        """
        try:
            if not isinstance(data, str):
                data = json.dumps(data, default=to_jsonable_python)
            return hashlib.sha256(data.encode("utf-8")).hexdigest()
        except Exception:
            # Don't interpolate ``data`` - it may be an inline credential-bearing
            # payload. logger.exception already records the traceback.
            logger.exception("Failed to calculate hash for data")
            return ""

    async def _update_policy_data(self, update: DataUpdate) -> None:
        """Performs the core data update process for the given DataUpdate
        object.

        Steps:
          1. Iterate over the DataUpdate entries.
          2. For each entry, check if any of its topics match our client's topics.
          3. Acquire a lock for the destination path, so we don't fetch and overwrite concurrently.
             - Note: This means that fetches that can technically happen concurrently wait on one another.
                          This can be improved with  a Fetcher-Writer Lock ( a la Reader-Writer Lock ) pattern
          4. Take one of the DATA_UPDATER_MAX_CONCURRENT_UPDATES slots, so at most that many
             entries hold fetched data at once. The slot is taken after the lock, so entries
             waiting for a busy path hold no slot.
          5. Fetch the data from the source (if applicable).
          6. Write the data into the policy store.
          7. Collect a report (success/failure, hash of the data, etc.), and record
             whether an entry of the loaded data sources configuration was saved
             (see data_sources_loaded).
          8. Send a consolidated report after processing all entries.

        Args:
            update (DataUpdate): The data update instructions (entries, reason, etc.).

        Returns:
            None
        """
        reports: list[DataEntryReport] = []

        for entry in update.entries:
            if not self._subscribed_to(entry):
                logger.debug(
                    "Data entry for url {url} has no topics matching the data topics, skipping",
                    url=redact_url(entry.url),
                )
                continue

            transaction_context = self._policy_store.transaction_context(
                update.id, transaction_type=TransactionType.data
            )

            # The per-destination lock keeps writes to one path from overlapping. The
            # slot, which caps the peak in-flight working set, is taken after it, so
            # entries queued on one busy path cannot use up the slots and hold back
            # entries for other paths.
            async with (
                transaction_context as store_transaction,
                self._dst_lock.lock(self._lock_path(entry)),
                self._update_slot,
            ):
                report, refused = await self._fetch_and_save_data(
                    entry, store_transaction
                )

            reports.append(report)
            self._record_config_entry(entry, report.saved, refused)

        await self._send_reports(reports, update)

    @staticmethod
    def _lock_path(entry: DataSourceEntry) -> str:
        """The path an entry's update locks: the policy store path it writes,
        so that two spellings of one path (``users``, ``/users/``) wait for
        each other. An entry whose dst_path is refused writes nothing and
        locks the dst_path as written."""
        try:
            return normalize_data_path(entry.dst_path)
        except ValueError:
            return entry.dst_path

    def _subscribed_to(self, entry: DataSourceEntry) -> bool:
        """Whether one of the entry's topics is one of this client's data
        topics: the client applies no other entry."""
        return not set(entry.topics).isdisjoint(self._data_topics)

    async def _send_reports(self, reports: list[DataEntryReport], update: DataUpdate):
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
            # Asynchronously send the report to any configured callbacks
            self._tasks.add_task(
                self._callbacks_reporter.report_update_results(
                    whole_report,
                    extra_callbacks=callbacks.publishers,
                    operator_callbacks=callbacks.operators,
                )
            )

    async def _fetch_and_save_data(
        self,
        entry: DataSourceEntry,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> tuple[DataEntryReport, bool]:
        """Orchestrates fetching data from a source and saving it into the
        policy store.

        Flow:
          1. Attempt to fetch data via the data fetcher (e.g., HTTP).
          2. If data is fetched successfully, store it in the policy store.
          3. Return a DataEntryReport indicating success/failure of each step.

        Args:
            entry (DataSourceEntry): The configuration details of the data source entry.
            store_transaction (PolicyStoreTransactionContextManager): An active
                transaction to the policy store.

        Returns:
            tuple[DataEntryReport, bool]: The report, with whether data was fetched,
                saved, and the computed hash for the data if successfully saved;
                and whether the client refused the entry, as written or at its
                fetch (it would refuse it again).
        """
        refusal = self._refusal_reason(entry)
        if refusal is not None:
            logger.warning(
                "Refused data entry for url {url}: {reason}",
                url=redact_url(entry.url),
                reason=refusal,
            )
            store_transaction._update_remote_status(
                url=redact_url(entry.url), status=False, error=refusal
            )
            return DataEntryReport(entry=entry, fetched=False, saved=False), True

        key = self._conditional_fetch_key(entry)
        state = self._get_conditional_fetch_state(key)
        try:
            # Only pass validators when there are some, so subclasses that
            # override _fetch_data with the old signature keep working
            result = await (
                self._fetch_data(entry, validators=state.validators)
                if state is not None
                else self._fetch_data(entry)
            )
            if isinstance(result, NotModified) and not await self._still_stored(
                entry, state
            ):
                # The source didn't change, but the policy store may no longer
                # hold the data (e.g. an external OPA restarted) - fetch it in full
                self._conditional_fetch_states.pop(key, None)
                state = None
                result = await self._fetch_data(entry)
                if isinstance(result, NotModified):
                    raise Exception(
                        f"Got 'not modified' for an unconditional fetch of {redact_url(entry.url)}"
                    )
        except Exception as e:
            # Keep no validators for an entry whose fetch failed: the next fetch
            # is a full one, and a DataFetcher with the old handle_url signature
            # is not passed validators again
            self._conditional_fetch_states.pop(key, None)
            # url is persisted into the transaction log and the OPA-failed error
            # log; redact it (and the exception text) - the functional fetch
            # already used the real entry.url above.
            store_transaction._update_remote_status(
                url=redact_url(entry.url),
                status=False,
                error=describe_error(e, entry.url),
            )
            refused = isinstance(e.__cause__, FetchTargetRefusedError)
            return DataEntryReport(entry=entry, fetched=False, saved=False), refused

        if isinstance(result, NotModified):
            # Only reached with the validators of ``state`` sent and its data
            # still in the store.
            logger.info(
                "Data for url {url} not modified, keeping the data in the policy store",
                url=redact_url(entry.url),
            )
            state.validators = result.validators
            store_transaction._update_remote_status(
                url=redact_url(entry.url), status=True, error=""
            )
            return (
                DataEntryReport(
                    entry=entry,
                    hash=state.data_hash,
                    fetched=True,
                    saved=True,
                    not_modified=True,
                ),
                False,
            )

        validators = None
        if isinstance(result, ValidatedData):
            validators, result = result.validators, result.data
        # Drop the old validators until the new data is saved
        self._conditional_fetch_states.pop(key, None)

        try:
            await self._store_fetched_data(entry, result, store_transaction)
        except Exception as e:
            # logger.exception already records the traceback; don't bind the raw
            # exception (str(e) can carry a credentialed URL).
            logger.exception("Failed to save data update to policy-store")
            store_transaction._update_remote_status(
                url=redact_url(entry.url),
                status=False,
                error=f"Failed to save data to policy store: "
                f"{describe_error(e, entry.url)}",
            )
            return (
                DataEntryReport(
                    entry=entry, hash=self.calc_hash(result), fetched=True, saved=False
                ),
                False,
            )
        else:
            store_transaction._update_remote_status(
                url=redact_url(entry.url), status=True, error=""
            )
            data_hash = self.calc_hash(result)
            if validators is not None and not validators.is_empty():
                await self._keep_conditional_fetch_state(
                    key, entry, validators, data_hash, result
                )
            return (
                DataEntryReport(entry=entry, hash=data_hash, fetched=True, saved=True),
                False,
            )

    def _refusal_reason(self, entry: DataSourceEntry) -> Optional[str]:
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
                return (
                    f"fetch provider {provider!r} is not in "
                    "OPAL_DATA_UPDATE_FETCH_PROVIDERS"
                )
            method = (entry.config or {}).get("method")
            return (
                refused_host(entry.url)
                or self._entry_guard.refused_url(entry.url)
                or refused_method(method)
            )
        return None

    @staticmethod
    def _conditional_fetch_key(entry: DataSourceEntry) -> _ConditionalFetchKey:
        """Identifies an entry's validators: its url, destination and config.

        The config can hold auth headers, so the key holds a hash of it.
        """
        config = json.dumps(entry.config, sort_keys=True, default=to_jsonable_python)
        return (
            entry.url or "",
            entry.dst_path or "",
            hashlib.sha256(config.encode("utf-8")).hexdigest(),
        )

    def _get_conditional_fetch_state(
        self, key: _ConditionalFetchKey
    ) -> Optional[_ConditionalFetchState]:
        """Returns the stored validators for a key, dropping them once they are
        older than DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS."""
        state = self._conditional_fetch_states.get(key)
        if state is None:
            return None
        max_age = opal_client_config.DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS
        if max_age is not None and time.monotonic() - state.fetched_at >= max_age:
            del self._conditional_fetch_states[key]
            return None
        self._conditional_fetch_states.move_to_end(key)
        return state

    async def _keep_conditional_fetch_state(
        self,
        key: _ConditionalFetchKey,
        entry: DataSourceEntry,
        validators: CacheValidators,
        data_hash: str,
        data: JsonableValue,
    ) -> None:
        """Keeps the validators of data just saved, with what is needed to
        trust a later "not modified": the store's instance id, or for a store
        without one, a path that holds the data. When the store has an instance
        id but it can't be read, keeps nothing - the next fetch is a full one."""
        try:
            instance_id = await self._policy_store.get_instance_id()
        except NotImplementedError:
            instance_id = None
        except Exception as e:
            logger.warning(
                "Could not read the policy store's instance id, the next fetch of {url} is a full one: {err}",
                url=redact_url(entry.url),
                err=describe_error(e),
            )
            return
        self._conditional_fetch_states[key] = _ConditionalFetchState(
            validators=validators,
            data_hash=data_hash,
            store_instance_id=instance_id,
            store_path=self._stored_data_path(entry, data),
            fetched_at=time.monotonic(),
        )
        self._conditional_fetch_states.move_to_end(key)
        while len(self._conditional_fetch_states) > MAX_CONDITIONAL_FETCH_STATES:
            self._conditional_fetch_states.popitem(last=False)

    async def _still_stored(
        self, entry: DataSourceEntry, state: Optional[_ConditionalFetchState]
    ) -> bool:
        """Whether a "not modified" for ``entry`` can be trusted: the policy
        store still holds the data saved with ``state``'s validators.

        With a store instance id (OPA's, see OpaClient.get_instance_id), the
        same id means the same store process, which still holds what it was
        given; a new id means a restarted, empty store. That catches a restart
        between two fetches without reading any data, which on OPA would
        evaluate every policy for a root entry and can't tell this entry's data
        from another entry's or a policy's. A store without an instance id
        (Cedar) is asked whether it has data at the entry's path. Anything that
        can't be confirmed counts as missing.
        """
        if state is None:
            return False
        if state.store_instance_id is None:
            stored = await self._has_stored_data(state.store_path)
            if not stored:
                logger.info(
                    "Data for url {url} not modified, but missing from the policy store at '{path}', fetching it again",
                    url=redact_url(entry.url),
                    path=state.store_path or "/",
                )
            return stored
        try:
            instance_id = await self._policy_store.get_instance_id()
        except Exception as e:
            logger.warning(
                "Data for url {url} not modified, but the policy store's instance id could not be read, fetching it again: {err}",
                url=redact_url(entry.url),
                err=describe_error(e),
            )
            return False
        if instance_id != state.store_instance_id:
            logger.info(
                "Data for url {url} not modified, but the policy store restarted since it was saved, fetching it again",
                url=redact_url(entry.url),
            )
            return False
        return True

    async def _has_stored_data(self, path: str) -> bool:
        """Whether the policy store still has data at path (for a store
        without an instance id).

        Only a positive answer lets a "not modified" skip the write, so
        an empty document or a store that can't be queried at that path
        counts as missing.
        """
        try:
            return bool(await self._policy_store.get_data(path))
        except Exception as e:
            logger.warning(
                "Could not read policy store data at '{path}': {err}",
                path=path or "/",
                err=describe_error(e),
            )
            return False

    @staticmethod
    def _stored_data_path(entry: DataSourceEntry, result: JsonableValue) -> str:
        """A policy store path that holds data of this entry once saved (see
        _store_fetched_data)."""
        path = normalize_data_path(entry.dst_path or "")
        if (
            opal_client_config.SPLIT_ROOT_DATA
            and path in ("/", "")
            and isinstance(result, dict)
            and result
        ):
            # the root also holds other entries' data - look at one of ours.
            # The save normalized the same key, so this doesn't refuse it.
            try:
                return normalize_data_path(next(iter(result)))
            except ValueError:
                return path
        return path

    async def _fetch_data(
        self, entry: DataSourceEntry, validators: Optional[CacheValidators] = None
    ) -> JsonableValue:
        """Fetches data from a data source using the configured data fetcher.
        Handles fetch errors, HTTP errors, and empty responses.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to fetch data.
            validators (CacheValidators, optional): Validators from the previous fetch,
                for a conditional fetch.

        Returns:
            JsonableValue: The fetched data, as a JSON-serializable object - or
                ``ValidatedData`` / ``NotModified`` for a conditional fetch.
        """
        # Only pass validators when there are some, so custom DataFetchers that
        # predate them keep working
        extra_kwargs = {"validators": validators} if validators is not None else {}
        try:
            result = await self._data_fetcher.handle_url(
                url=entry.url,
                config=entry.config,
                data=entry.data,
                **extra_kwargs,
            )
        except Exception as e:
            # A refusal was logged by the fetch provider, as one WARNING.
            # Otherwise logger.exception records the active traceback; don't bind
            # the raw exception into the message - str(e) on a 3rd-party error
            # (e.g. aiohttp) can carry a credentialed URL and would be serialized
            # verbatim under LOG_SERIALIZE.
            if not isinstance(e, FetchTargetRefusedError):
                logger.exception(
                    "Failed to fetch data for entry url {url}",
                    url=redact_url(entry.url),
                )
            raise Exception(
                f"Failed to fetch data for entry {redact_url(entry.url)}: "
                f"{describe_error(e, entry.url)}"
            ) from e

        # Look inside ValidatedData too: aiohttp decodes an empty JSON body to
        # None, which must be refused like an unconditional fetch's is, not
        # saved as null
        data = result.data if isinstance(result, ValidatedData) else result
        if data is None:
            raise Exception(f"Fetched data is empty for entry {redact_url(entry.url)}")

        if isinstance(result, aiohttp.ClientResponse) and is_http_error_response(
            result
        ):
            error_content = await result.text()
            logger.error(
                "Failed to decode response from url: '{url}', got response code {status} with response: {error}",
                url=redact_url(entry.url),
                status=result.status,
                error=error_content,
            )
            raise Exception(
                f"Failed to decode response from url: '{redact_url(entry.url)}', got response code {result.status} with response: {error_content}"
            )

        return result

    async def _store_fetched_data(
        self,
        entry: DataSourceEntry,
        result: JsonableValue,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> None:
        """Decides how to store fetched data (entirely or split by root keys)
        in the policy store based on the configuration.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to store data.
            result (JsonableValue): The fetched data to be stored.
            store_transaction (PolicyStoreTransactionContextManager): The policy store
                transaction under which to perform the write operations.

        Raises:
            Exception: If storing data fails for any reason.
        """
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
            )
        else:
            await self._set_policy_data(
                store_transaction,
                url=entry.url,
                path=policy_store_path,
                save_method=entry.save_method,
                data=result,
            )

    async def _set_split_policy_data(
        self,
        tx: PolicyStoreTransactionContextManager,
        url: str,
        save_method: str,
        data: Dict[str, Any],
    ):
        """Splits data writes for root path ("/") so we don't overwrite
        existing keys.

        For each top-level key in the dictionary, we create a sub-path under "/<key>"
        and save the corresponding value.

        Args:
            tx (PolicyStoreTransactionContextManager): The active store transaction.
            url (str): The data source URL (used for logging/reporting).
            save_method (str): Either "PUT" (full overwrite) or "PATCH" (merge).
            data (Dict[str, Any]): The dictionary to be split and stored.
        """
        logger.info("Splitting root data to {n} keys", n=len(data))

        for prefix, obj in data.items():
            try:
                path = normalize_data_path(f"/{prefix}")
                if path == "/":
                    raise ValueError(f"key {prefix!r} names the data root")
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
            )

    async def _set_policy_data(
        self,
        tx: PolicyStoreTransactionContextManager,
        url: str,
        path: str,
        save_method: str,
        data: JsonableValue,
    ):
        """Persists data to a specific path in the policy store.

        Args:
            tx (PolicyStoreTransactionContextManager): The active store transaction.
            url (str): The URL of the source data (used for logging/reporting).
            path (str): The policy store path where data will be stored (e.g. "/roles").
            save_method (str): Either "PUT" (full overwrite) or "PATCH" (partial merge).
            data (JsonableValue): The data to be written.
        """
        logger.info(
            "Saving fetched data to policy-store: source url='{url}', destination path='{path}'",
            url=redact_url(url),
            path=path or "/",
        )
        if save_method == "PUT":
            await tx.set_policy_data(data, path=path)
        else:
            await tx.patch_policy_data(data, path=path)

    @property
    def callbacks_reporter(self) -> CallbacksReporter:
        """Provides external access to the CallbacksReporter instance, so that
        users of DataUpdater can register custom callbacks or manipulate
        reporting flows.

        Returns:
            CallbacksReporter: The internal callbacks reporter.
        """
        return self._callbacks_reporter
