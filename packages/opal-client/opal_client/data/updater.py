import asyncio
import hashlib
import json
import uuid
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Self

import aiohttp
from aiohttp.client import ClientError, ClientSession
from opal_client.callbacks.register import CallbacksRegister
from opal_client.callbacks.reporter import CallbacksReporter
from opal_client.config import opal_client_config
from opal_client.data.dst_path import normalize_data_path
from opal_client.data.fetch_providers import refused_fetch_provider
from opal_client.data.fetcher import DataFetcher
from opal_client.data.pending_entries import PendingEntries, PendingEntry
from opal_client.data.rpc import TenantAwareRpcEventClientMethods
from opal_client.policy_store.policy_store_client_factory import (
    DEFAULT_POLICY_STORE_GETTER,
)
from opal_client.pubsub_connection import (
    OpalPubSubClient,
    PubSubConnectCallback,
    PubSubDisconnectCallback,
    pubsub_connect_kwargs,
    pubsub_retry_config,
    wait_before_reconnect_reload,
)
from opal_client.update_retry import retry_may_help, run_to_end, store_may_recover
from opal_common.async_utils import TasksPool, repeated_call
from opal_common.config import opal_common_config
from opal_common.fetcher.fetch_targets import (
    EntryFetchGuard,
    FetchTargetRefusedError,
    refused_host,
    refused_method,
)
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    UnexpectedStatusError,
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
    from collections.abc import Sequence
    from types import TracebackType

    from fastapi_websocket_pubsub import PubSubClient
    from fastapi_websocket_rpc.rpc_channel import RpcChannel
    from opal_client.policy_store.base_policy_store_client import (
        BasePolicyStoreClient,
        JsonableValue,
        PolicyStoreTransactionContextManager,
    )
    from opal_client.utils import SslContextKwargs

#: How many entries that were not saved are fetched again at once.
_RETRIES_AT_ONCE = 5

#: What the log adds for an entry that OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES waits for.
_READY_WAITS = ": /ready answers 503 until it is (OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES)"


@dataclass
class _Retries:
    """The retries of what failed: the pending entries, and a full reload when one is due."""

    # runs while there is something to retry
    task: asyncio.Task[None] | None = None
    # set when what the task waits for has changed
    wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    # when to load all data sources again, on the event loop's clock
    reload_due: float | None = None
    failed_reloads: int = 0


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
      - Fetch an entry that was not saved again, until it is saved or a newer update
        replaces it.
      - Report or callback the outcome of data updates (if configured).
    """

    def __init__(  # noqa: PLR0917  # public signature, callers may pass these by position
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

        # Lock to prevent multiple concurrent writes to the same path
        self._dst_lock = HierarchicalLock()

        # Bound how many data update entries may fetch+write concurrently. Updates
        # are triggered fire-and-forget into an unbounded task pool, so without this
        # gate a burst (reconnect storm, frequent periodic updates, slow store) could
        # stack an unbounded number of in-flight datasets in memory. 0 or less turns
        # the gate off: asyncio.Semaphore(0) would hold every update for good.
        if max_concurrent_data_updates is None:
            max_concurrent_data_updates = opal_client_config.DATA_UPDATER_MAX_CONCURRENT_UPDATES
        self._update_slot: AbstractAsyncContextManager[None] = (
            asyncio.Semaphore(max_concurrent_data_updates)
            if max_concurrent_data_updates > 0
            else nullcontext()
        )

        # References to repeated polling tasks (periodic data fetch)
        self._polling_update_tasks: list[asyncio.Task[None]] = []
        # Full reloads (get_base_policy_data) run one at a time
        self._base_data_lock = asyncio.Lock()
        # The entries of the loaded data sources configuration not saved yet (None
        # before one is loaded), and whether they all were: see data_sources_loaded
        self._unsaved_config_entries: list[DataSourceEntry] | None = None
        self._config_entries_saved = False
        # The entries that were not saved, and the retries of them
        self._pending = PendingEntries()
        self._retries = _Retries()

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
        self._tasks.add_task(self._update_policy_data(update, config_load))

    async def get_policy_data_config(self, url: str | None = None) -> DataSourceConfig:
        """Fetches the DataSourceConfig (list of DataSourceEntry) from the provided URL.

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
            async with ClientSession(headers=self._extra_headers, trust_env=True) as session:
                response = await session.get(url, **self._ssl_context_kwargs)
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
        the fetch fails, they keep running. Calls run one at a time.

        Args:
            config_url (str, optional): A specific config URL to fetch from. If not given,
                                        uses self._data_sources_config_url.
            data_fetch_reason (str, optional): Reason for logging this fetch. Defaults to
                                               "Initial load".
        """
        async with self._base_data_lock:
            try:
                await self._load_base_policy_data(config_url, data_fetch_reason)
            except FetchedResponseTooLargeError:
                # logged as a WARNING
                raise
            except Exception:
                logger.exception("Failed to load data sources config")
                raise

    def schedule_reload(self, reason: str) -> None:
        """Loads all data sources again in a while, and again until the server answers.

        Args:
            reason (str): Why, for the log.
        """
        if self._stopping or self._retries.reload_due is not None:
            return
        logger.log(
            "INFO" if self._retries.failed_reloads else "WARNING",
            "{reason}: loading all data sources again. An update of data that the data sources "
            "configuration does not cover must be sent again.",
            reason=reason,
        )
        self._retries.reload_due = asyncio.get_running_loop().time() + retry_wait(
            self._retries.failed_reloads
        )
        self._wake_retries()

    async def _load_base_policy_data(self, config_url: str | None, data_fetch_reason: str) -> None:
        logger.info("Performing data configuration, reason: {reason}", reason=data_fetch_reason)

        # Fetch the base config with all data entries
        sources_config = await self.get_policy_data_config(url=config_url)
        # This load fetches every source anew
        self._retries.reload_due = None
        config_load = self._pending.start_config_load()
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

    @property
    def data_sources_loaded(self) -> bool:
        """Whether every entry of the data sources configuration this updater loaded was saved.

        Every entry, a periodic entry's first run included, has been fetched and
        saved. Entries for topics the client does not subscribe to do not
        count, and a configuration without entries is loaded at once.

        Once True, it stays True, until forget_loaded_data: the reloads that
        follow (on a reconnect, say) do not count again. A reload before then
        waits for the entries of the configuration it loaded instead.
        """
        return self._config_entries_saved

    def forget_loaded_data(self) -> None:
        """Has data_sources_loaded wait for every entry again, as the store lost its data."""
        self._config_entries_saved = False
        self._unsaved_config_entries = None

    def _wait_for_config_entries(self, entries: Sequence[DataSourceEntry]) -> None:
        self._unsaved_config_entries = [entry for entry in entries if self._subscribed_to(entry)]
        if not self._unsaved_config_entries:
            self._all_config_entries_saved()

    def _is_unsaved_config_entry(self, entry: DataSourceEntry) -> bool:
        """Whether ``entry`` is an entry of the loaded configuration not saved yet.

        The updates built from the configuration carry its entry objects
        themselves, so an entry is matched by identity: an entry of another
        update, or of a configuration loaded before, is not one of them.
        """
        unsaved = self._unsaved_config_entries
        return unsaved is not None and any(pending is entry for pending in unsaved)

    def _config_entry_saved(self, entry: DataSourceEntry) -> None:
        """Notes that an entry was saved, when data_sources_loaded waits for it."""
        unsaved = self._unsaved_config_entries
        if unsaved is None or not self._is_unsaved_config_entry(entry):
            return
        self._unsaved_config_entries = [pending for pending in unsaved if pending is not entry]
        if not self._unsaved_config_entries:
            self._all_config_entries_saved()

    def _holds_back_ready(self, entry: DataSourceEntry) -> bool:
        """Whether /ready answers 503 until ``entry`` is saved."""
        return opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES and (
            self._is_unsaved_config_entry(entry)
        )

    def _all_config_entries_saved(self) -> None:
        self._unsaved_config_entries = None
        self._config_entries_saved = True
        if opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES:
            logger.info("Every entry of the data sources configuration was saved")

    async def on_connect(self, client: PubSubClient, channel: RpcChannel) -> None:
        """Invoked when the Pub/Sub client establishes a connection to the server.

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

    async def on_disconnect(
        self,
        channel: RpcChannel,  # noqa: ARG002  # the pub/sub library passes it
    ) -> None:
        """Invoked when the Pub/Sub client disconnects from the server."""
        # the client ends the connection itself when it stops
        level = "INFO" if self._stopping else "WARNING"
        logger.log(level, "Disconnected from server")

    def reset(self) -> None:
        """Resets internal state so the updater can be started again after being stopped."""
        self._stopping = False
        self._has_connected = False
        self._stop_requested.clear()
        self._tasks.restart()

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
        self._client = OpalPubSubClient(
            self._data_topics,
            self._update_policy_data_callback,
            methods_class=TenantAwareRpcEventClientMethods,  # ty: ignore[invalid-argument-type]  # the library annotates the class as an instance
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

        - Disconnects the Pub/Sub client.
        - Stops polling tasks.
        - Cancels the subscriber background task.
        - Stops the data fetcher.
        - Ends the retries of entries that were not saved.
        - Waits for what is being saved and reported, and cancels it when this is cancelled.
        - Stops the callback reporter.
        """
        self._stopping = True
        self._stop_requested.set()
        logger.info("Stopping data updater")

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
            await self._stop_retries()
            # Wait for the updates and the reports that run: these need the callbacks reporter
            await self._tasks.shutdown()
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
        try:
            text = data if isinstance(data, str) else json.dumps(data, default=to_jsonable_python)
            return hashlib.sha256(text.encode("utf-8")).hexdigest()
        except Exception:
            # Don't interpolate ``data`` - it may be an inline credential-bearing
            # payload. logger.exception already records the traceback.
            logger.exception("Failed to calculate hash for data")
            return ""

    async def _update_policy_data(self, update: DataUpdate, config_load: int | None = None) -> None:
        """Performs the core data update process for the given DataUpdate object.

        Steps:
          1. Iterate over the DataUpdate entries.
          2. For each entry, check if any of its topics match our client's topics.
          3. Acquire a lock for the destination path, so we don't fetch and overwrite
             concurrently.
             - Note: This means that fetches that can technically happen concurrently wait on
               one another. This can be improved with  a Fetcher-Writer Lock ( a la
               Reader-Writer Lock ) pattern
          4. Take one of the DATA_UPDATER_MAX_CONCURRENT_UPDATES slots, so at most that many
             entries hold fetched data at once. The slot is taken after the lock, so entries
             waiting for a busy path hold no slot.
          5. Fetch the data from the source (if applicable).
          6. Write the data into the policy store.
          7. Collect a report (success/failure, hash of the data, etc.). An entry that was
             not saved is fetched again later (see _run_retries), and reported once more
             when it is saved.
          8. Send a consolidated report after processing all entries.

        Args:
            update (DataUpdate): The data update instructions (entries, reason, etc.).
            config_load (int, optional): For entries of the data sources configuration,
                which load of it they came in.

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
                update.id,
                transaction_type=TransactionType.data,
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
                reports.append(
                    await self._fetch_and_save_data(entry, update, config_load, store_transaction)
                )

        if config_load == self._pending.config_load and self._retries.reload_due is None:
            self._retries.failed_reloads = 0
        await self._send_reports(reports, update)

    @staticmethod
    def _lock_path(entry: DataSourceEntry) -> str:
        """The path an entry's update locks.

        It is the policy store path it writes, so that two spellings of one path
        (``users``, ``/users/``) wait for each other. An entry whose dst_path is refused
        writes nothing and locks the dst_path as written.
        """
        try:
            return normalize_data_path(entry.dst_path)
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
        update: DataUpdate,
        config_load: int | None,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport:
        """Orchestrates fetching data from a source and saving it into the policy store.

        Flow:
          1. Attempt to fetch data via the data fetcher (e.g., HTTP).
          2. If data is fetched successfully, store it in the policy store.
          3. If either failed, and may succeed later, have the entry fetched again.
          4. Return a DataEntryReport indicating success/failure of each step.

        Args:
            entry (DataSourceEntry): The configuration details of the data source entry.
            update (DataUpdate): The update the entry came in.
            config_load (int, optional): For an entry of the data sources configuration,
                which load of it the entry came in.
            store_transaction (PolicyStoreTransactionContextManager): An active
                transaction to the policy store.

        Returns:
            DataEntryReport: Whether data was fetched, saved, and the computed hash for the
                data if it was fetched.
        """

        def not_fetched(error: str) -> DataEntryReport:
            # url is persisted into the transaction log and the OPA-failed error
            # log; redact it - the functional fetch uses the real entry.url.
            store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
                url=redact_url(entry.url), status=False, error=error
            )
            return DataEntryReport(entry=entry, fetched=False, saved=False)

        refusal = self._refusal_reason(entry)
        if refusal is not None:
            logger.warning(
                "Refused data entry for url {url}: {reason}",
                url=redact_url(entry.url),
                reason=refusal,
            )
            self._warn_if_ready_waits(entry)
            return not_fetched(refusal)

        item = PendingEntry(
            entry=entry,
            update=update.model_copy(update={"entries": [entry]}),
            order=self._pending.next_order(),
            config_load=config_load,
            split_root_data=opal_client_config.SPLIT_ROOT_DATA,
        )
        if self._pending.must_wait(item):
            self._fetch_again_later(item)
            return not_fetched("an earlier update of the same data is not saved yet")
        try:
            result = await self._fetch_data(entry, self._data_fetcher)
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
            self._after_failed_fetch(item, e)
            return not_fetched(describe_error(e, entry.url))
        return await self._save_data(item, result, store_transaction)

    async def _save_data(
        self,
        item: PendingEntry,
        result: JsonableValue,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> DataEntryReport:
        """Saves the data fetched for an entry, or has it fetched again when that failed."""
        entry = item.entry
        saved, error = True, ""
        try:
            replaced_paths = await self._store_fetched_data(entry, result, store_transaction)
        except Exception as e:  # noqa: BLE001  # any failure is the entry's failed report
            # No raw exception in the message: str(e) can carry a credentialed URL.
            logger.opt(exception=item.retries == 0).log(
                "INFO" if item.retries else "ERROR", "Failed to save data update to policy-store"
            )
            saved = False
            error = f"Failed to save data to policy store: {describe_error(e, entry.url)}"
            self._after_failed_save(item, e)
        else:
            self._after_save(item, replaced_paths)
        store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
            url=redact_url(entry.url), status=saved, error=error
        )
        return DataEntryReport(entry=entry, hash=self.calc_hash(result), fetched=True, saved=saved)

    def _after_save(self, item: PendingEntry, replaced_paths: list[str]) -> None:
        """Ends the retries of an entry that was saved, and of the older ones it replaces."""
        item.saved, item.announced = True, False
        self._log_replaced(self._pending.settle(item, replaced_paths))
        self._config_entry_saved(item.entry)
        if len(self._pending) > 0:
            self._wake_retries()

    def _after_failed_fetch(self, item: PendingEntry, error: Exception) -> None:
        """Has an entry fetched again, unless the fetch would be refused again.

        An entry that /ready waits for is fetched again whatever its source answered.
        """
        refused_here = isinstance(error.__cause__, FetchTargetRefusedError)
        if retry_may_help(error) or (self._holds_back_ready(item.entry) and not refused_here):
            self._fetch_again_later(item)
        else:
            self._give_up(item, error)

    def _after_failed_save(self, item: PendingEntry, error: Exception) -> None:
        """Has an entry fetched again, unless the policy store would refuse it again."""
        if store_may_recover(error) or self._holds_back_ready(item.entry):
            self._fetch_again_later(item)
            return
        # An older entry that is still to be saved may be what it needs: a PATCH may name
        # a path that is in no data yet. It is then tried once more after that entry.
        self._pending.settle(item)
        if item not in self._pending:
            self._give_up(item, error)

    def _fetch_again_later(self, item: PendingEntry) -> None:
        """Keeps an entry that was not saved, for the retry task."""
        # The newer entries to write after it were dropped with it
        dropped = item.retries > 0 and item not in self._pending
        replaced_by_reload = (
            item.config_load not in (None, self._pending.config_load) and not item.saved
        )
        if self._stopping or dropped or replaced_by_reload:
            self._pending.discard(item)
            return
        self._log_replaced(self._pending.keep(item))
        if self._pending.too_many:
            self._pending.clear()
            self.schedule_reload("Too many data entries are waiting to be fetched again")
            return
        now = asyncio.get_running_loop().time()
        # one that waits for an older entry is due as soon as that one is saved
        item.due = now if self._pending.must_wait(item) else now + retry_wait(item.retries)
        if not item.announced:
            item.announced = True
            logger.warning(
                "Data entry for url {url} (path {path}) was not saved{ready}; fetching it again "
                "until it is saved or a newer update replaces it",
                url=redact_url(item.entry.url),
                path=item.entry.dst_path or "/",
                ready=_READY_WAITS if self._holds_back_ready(item.entry) else "",
            )
        self._wake_retries()

    def _give_up(self, item: PendingEntry, error: Exception) -> None:
        """Forgets an entry that would be refused again."""
        self._pending.discard(item)
        if item.announced:
            logger.warning(
                "No longer fetching data entry for url {url} (path {path}) again: {error}",
                url=redact_url(item.entry.url),
                path=item.entry.dst_path or "/",
                error=describe_error(error, item.entry.url),
            )
        self._warn_if_ready_waits(item.entry)

    def _warn_if_ready_waits(self, entry: DataSourceEntry) -> None:
        """Logs that /ready waits for an entry that is not fetched again."""
        if self._holds_back_ready(entry):
            logger.warning(
                "Data entry for url {url} was not saved{ready}",
                url=redact_url(entry.url),
                ready=_READY_WAITS,
            )

    @staticmethod
    def _log_replaced(entries: list[PendingEntry]) -> None:
        for item in entries:
            logger.info(
                "A newer update replaces data entry for url {url} (path {path}), which was not "
                "saved yet",
                url=redact_url(item.entry.url),
                path=item.entry.dst_path or "/",
            )

    def _wake_retries(self) -> None:
        """Has the retry task look at what is pending now, starting it if it does not run."""
        if self._stopping:
            return
        self._retries.wakeup.set()
        if self._retries.task is None or self._retries.task.done():
            self._retries.task = asyncio.create_task(self._run_retries())

    async def _stop_retries(self) -> None:
        """Ends the retry task, once the entry it is writing is written, and forgets the rest."""
        try:
            if self._retries.task is not None:
                self._retries.task.cancel()
                await asyncio.gather(self._retries.task, return_exceptions=True)
        finally:
            self._pending.clear()
            self._retries = _Retries()

    async def _run_retries(self) -> None:
        """Fetches again what is pending, as it comes due, until nothing is."""
        loop = asyncio.get_running_loop()
        while True:
            self._retries.wakeup.clear()
            ready = self._pending.ready()
            due_times = [item.due for item in ready]
            if self._retries.reload_due is not None:
                due_times.append(self._retries.reload_due)
            if not due_times:
                return
            now = loop.time()
            if min(due_times) > now:
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(min(due_times)):
                        await self._retries.wakeup.wait()
            elif self._retries.reload_due is not None and self._retries.reload_due <= now:
                await self._retry_reload()
            else:
                due = [item for item in ready if item.due <= now]
                await asyncio.gather(*(self._retry_entry(item) for item in due[:_RETRIES_AT_ONCE]))

    async def _retry_reload(self) -> None:
        """Loads all data sources again, and schedules the next attempt if that fails."""
        self._retries.failed_reloads += 1
        self._retries.reload_due = asyncio.get_running_loop().time() + retry_wait(
            self._retries.failed_reloads
        )
        try:
            async with self._base_data_lock:
                await self._load_base_policy_data(None, "Loading all data sources again")
        except Exception as error:  # noqa: BLE001  # whatever failed, the next attempt may not
            if retry_may_help(error):
                logger.info(
                    "Retry {retries} of loading all data sources failed: {error}",
                    retries=self._retries.failed_reloads,
                    error=describe_error(error),
                )
            else:
                self._retries.reload_due = None
                self._retries.failed_reloads = 0
                logger.warning(
                    "No longer loading all data sources again: {error}",
                    error=describe_error(error),
                )

    async def _retry_entry(self, item: PendingEntry) -> None:
        """Fetches a pending entry again, and saves it as if it had been saved when it came.

        The newer entries whose data it overwrites are written again after it. All are
        fetched first, so that the store goes without the newer data for as short as can be.
        A fetch that fails is no transaction of the store: its last one, and with
        OPAL_HEALTH_REFLECTS_LAST_UPDATE /healthy, still says that the entry was not saved.
        """
        try:
            async with self._dst_lock.lock(self._lock_path(item.entry)), self._update_slot:
                # It may have been replaced while it waited for the path
                if item not in self._pending or self._pending.must_wait(item):
                    return
                item.retries += 1
                item.due = asyncio.get_running_loop().time() + retry_wait(item.retries)
                fetched = await self._fetch_in_order(item)
                # It may have been dropped for a full reload while it was fetched
                if fetched and item in self._pending:
                    await run_to_end(self._write_in_order(fetched))
        except Exception:
            logger.exception(
                "Failed to fetch data again for entry url {url}", url=redact_url(item.entry.url)
            )

    async def _fetch_in_order(self, item: PendingEntry) -> list[tuple[PendingEntry, JsonableValue]]:
        """Fetches a pending entry, and the newer ones to write after it.

        Returns:
            list[tuple[PendingEntry, JsonableValue]]: Each with its data, in the order to write
                them in. None of them when one could not be fetched.
        """
        fetched = []
        for current in (item, *self._pending.replays_after(item)):
            try:
                data = await self._fetch_data(current.entry, self._retry_fetcher)
            except Exception as error:  # noqa: BLE001  # any failure is looked into below
                logger.info(
                    "Retry {retries} of data entry for url {url} failed: {error}",
                    retries=item.retries,
                    url=redact_url(item.entry.url),
                    error=describe_error(error, current.entry.url),
                )
                if item not in self._pending:
                    return []
                if current is item:
                    self._after_failed_fetch(item, error)
                elif not retry_may_help(error):
                    if not current.saved:
                        self._give_up(current, error)
                        continue
                    # The store has the newer data, and the older entry would undo it for good
                    self._pending.discard(item)
                    self.schedule_reload(
                        "A data entry cannot be fetched again without undoing a newer one"
                    )
                return []
            fetched.append((current, data))
        return fetched

    async def _write_in_order(self, fetched: list[tuple[PendingEntry, JsonableValue]]) -> None:
        """Writes a pending entry, and the newer ones it overwrites after it."""
        (item, data), *newer = fetched
        written = []
        if await self._save_again(item, data):
            written.append(item)
        elif item in self._pending:
            # It is written again later, and they after it
            return
        # A refused item may be there in part, with SPLIT_ROOT_DATA: what is newer is
        # written again either way.
        for replay, replay_data in newer:
            if replay.is_patch and not any(put.replaces(replay) for put in written):
                # Nothing undid it, and it must not be applied twice
                self._pending.settle(replay)
            elif self._pending.must_wait(replay):
                self._fetch_again_later(replay)
            elif await self._save_again(replay, replay_data):
                written.append(replay)

    async def _save_again(self, item: PendingEntry, data: JsonableValue) -> bool:
        """Saves an entry that came before, and reports it if it was not saved until now."""
        saved_before = item.saved
        async with self._policy_store.transaction_context(
            item.update.id, transaction_type=TransactionType.data
        ) as store_transaction:
            report = await self._save_data(item, data, store_transaction)
        if item.saved and not saved_before:
            logger.info(
                "Data entry for url {url} (path {path}) was saved at last",
                url=redact_url(item.entry.url),
                path=item.entry.dst_path or "/",
            )
            await self._send_reports([report], item.update)
        return bool(report.saved)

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

    async def _fetch_data(self, entry: DataSourceEntry, fetcher: DataFetcher) -> JsonableValue:
        """Fetches data from a data source.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to fetch data.
            fetcher (DataFetcher): What to fetch it with.

        Raises:
            Exception: for a fetch error, an HTTP error or an empty response. Its message
                holds no credentials.

        Returns:
            JsonableValue: The fetched data, as a JSON-serializable object.
        """
        try:
            result = await fetcher.handle_url(
                url=entry.url,
                config=entry.config,
                data=entry.data,
            )
        except Exception as e:
            msg = (
                f"Failed to fetch data for entry {redact_url(entry.url)}: "
                f"{describe_error(e, entry.url)}"
            )
            raise Exception(msg) from e  # noqa: TRY002  # its type name is in the report

        if result is None:
            msg = f"Fetched data is empty for entry {redact_url(entry.url)}"
            raise Exception(msg)  # noqa: TRY002  # its type name is in the report

        if isinstance(result, aiohttp.ClientResponse) and is_http_error_response(result):
            error_content = await result.text()
            msg = (
                f"Failed to decode response from url: '{redact_url(entry.url)}', got response "
                f"code {result.status} with response: {error_content}"
            )
            raise Exception(msg) from UnexpectedStatusError(msg, result.status)  # noqa: TRY002  # its type name is in the report

        return result

    async def _store_fetched_data(
        self,
        entry: DataSourceEntry,
        result: JsonableValue,
        store_transaction: PolicyStoreTransactionContextManager,
    ) -> list[str]:
        """Decides how to store fetched data in the policy store based on the configuration.

        The data is stored entirely or split by root keys.

        Args:
            entry (DataSourceEntry): The configuration specifying how and where to store data.
            result (JsonableValue): The fetched data to be stored.
            store_transaction (PolicyStoreTransactionContextManager): The policy store
                transaction under which to perform the write operations.

        Returns:
            list[str]: The policy store paths that hold the data in place of what they held.
                None for a PATCH.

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
            written_paths = await self._set_split_policy_data(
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
            written_paths = [policy_store_path]
        return written_paths if entry.save_method == "PUT" else []

    async def _set_split_policy_data(
        self,
        tx: PolicyStoreTransactionContextManager,
        url: str,
        save_method: str,
        data: dict[str, Any],
    ) -> list[str]:
        """Splits data writes for root path ("/") so we don't overwrite existing keys.

        For each top-level key in the dictionary, we create a sub-path under "/<key>"
        and save the corresponding value.

        Args:
            tx (PolicyStoreTransactionContextManager): The active store transaction.
            url (str): The data source URL (used for logging/reporting).
            save_method (str): Either "PUT" (full overwrite) or "PATCH" (merge).
            data (Dict[str, Any]): The dictionary to be split and stored.

        Returns:
            list[str]: The sub-paths written.
        """
        logger.info("Splitting root data to {n} keys", n=len(data))

        written_paths = []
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
            )
            written_paths.append(path)
        return written_paths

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
    ) -> None:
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
        """Provides external access to the CallbacksReporter instance.

        So that users of DataUpdater can register custom callbacks or manipulate
        reporting flows.

        Returns:
            CallbacksReporter: The internal callbacks reporter.
        """
        return self._callbacks_reporter
