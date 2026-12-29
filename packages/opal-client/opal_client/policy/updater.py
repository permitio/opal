import asyncio
import hashlib
import json
from pathlib import PurePosixPath
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

import pydantic
from opal_client.callbacks.register import CallbacksRegister
from opal_client.callbacks.reporter import CallbacksReporter
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy.topics import (
    default_subscribed_policy_directories,
    resolve_policy_source_ids,
)
from opal_client.policy.half_stored import HalfStoredBundles
from opal_client.policy_store.policy_store_client_factory import (
    DEFAULT_POLICY_STORE_GETTER,
)
from opal_client.pubsub_connection import (
    OpalPubSubClient,
    PubSubConnectCallback,
    PubSubDisconnectCallback,
    pubsub_connect_kwargs,
    wait_before_reconnect_reload,
)
from opal_client.update_retry import retry_may_help, run_to_end, store_may_recover
from opal_common.async_utils import TasksPool
from opal_common.config import opal_common_config
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.retry_waits import retry_wait
from opal_common.schemas.data import DataUpdateReport
from opal_common.schemas.policy import PolicyBundle, PolicyUpdateMessage
from opal_common.schemas.store import TransactionType
from opal_common.security.sslcontext import get_custom_ssl_context
from opal_common.topics.utils import (
    pubsub_topics_from_directories,
    pubsub_topics_from_sources,
)
from opal_common.utils import get_authorization_header

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

    from fastapi_websocket_pubsub import PubSubClient
    from fastapi_websocket_rpc.rpc_channel import RpcChannel
    from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
    from opal_client.utils import SslContextKwargs


@dataclass
class _MissedFetch:
    """A policy fetch that failed, or whose bundle was not stored, and is made again."""

    directories: list[str]
    retries: int = 0


def merge_source_policy_bundles(
    source_bundles: dict[str, PolicyBundle],
) -> PolicyBundle:
    policy_modules = []
    data_modules = []
    manifest = []
    module_paths = {}
    package_names = {}
    data_destinations = []

    for source_id in source_bundles:
        bundle = source_bundles[source_id]
        for module in bundle.policy_modules:
            previous_source = module_paths.get(module.path)
            if previous_source is not None and previous_source != source_id:
                raise ValueError(
                    f"Policy module path '{module.path}' is shared by sources "
                    f"'{previous_source}' and '{source_id}'"
                )
            module_paths[module.path] = source_id

            if module.package_name:
                previous_source = package_names.get(module.package_name)
                if previous_source is not None and previous_source != source_id:
                    raise ValueError(
                        f"Rego package '{module.package_name}' is shared by sources "
                        f"'{previous_source}' and '{source_id}'"
                    )
                package_names[module.package_name] = source_id

        for module in bundle.data_modules:
            destination = PurePosixPath(module.path)
            for previous_destination, previous_source in data_destinations:
                if previous_source != source_id and (
                    destination == previous_destination
                    or destination in previous_destination.parents
                    or previous_destination in destination.parents
                ):
                    raise ValueError(
                        f"Data destinations '{previous_destination}' and "
                        f"'{destination}' overlap between sources "
                        f"'{previous_source}' and '{source_id}'"
                    )
            data_destinations.append((destination, source_id))

        policy_modules.extend(bundle.policy_modules)
        data_modules.extend(bundle.data_modules)
        manifest.extend(bundle.manifest)

    source_hashes = {
        source_id: source_bundles[source_id].hash
        for source_id in sorted(source_bundles)
    }
    combined_hash = hashlib.sha256(
        json.dumps(source_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return PolicyBundle(
        manifest=list(dict.fromkeys(manifest)),
        hash=combined_hash,
        old_hash=None,
        data_modules=data_modules,
        policy_modules=policy_modules,
    )


class PolicyUpdater:
    """Keeps policy-stores (e.g. OPA) up to date with relevant policy code and static data.

    The policy code is e.g. rego, and the static data e.g. data.json files like
    in OPA bundles. Uses Pub/Sub to subscribe to specific directories in the policy code
    repository (i.e: git), and fetches bundles containing updated policy
    code.
    """

    def __init__(  # noqa: PLR0917  # public signature, callers may pass these by position
        self,
        token: str | None = None,
        pubsub_url: str | None = None,
        subscription_directories: list[str] | None = None,
        policy_store: BasePolicyStoreClient | None = None,
        data_fetcher: DataFetcher | None = None,
        callbacks_register: CallbacksRegister | None = None,
        opal_client_id: str | None = None,
        on_connect: list[PubSubConnectCallback] | None = None,
        on_disconnect: list[PubSubDisconnectCallback] | None = None,
    ) -> None:
        """Inits the policy updater.

        Args:
            token (str, optional): Auth token to include in connections to OPAL server.
                Defaults to CLIENT_TOKEN.
            pubsub_url (str, optional): URL for Pub/Sub updates for policy. Defaults to
                OPAL_SERVER_PUBSUB_URL.
            subscription_directories (List[str], optional): directories in the policy source
                repo to subscribe to. Defaults to POLICY_SUBSCRIPTION_DIRS. every time the
                directory is updated by a commit we will receive a message on its respective
                topic. we dedups directories with ancestral relation, and will only receive one
                message for each updated file.
            policy_store (BasePolicyStoreClient, optional): Policy store client to use to store
                policy code. Defaults to DEFAULT_POLICY_STORE.
            data_fetcher (DataFetcher, optional): Started and stopped with the updater.
                Defaults to a new DataFetcher.
            callbacks_register (CallbacksRegister, optional): The callbacks the policy updates
                are reported to. Defaults to an empty register.
            opal_client_id (str, optional): The client's id in the statistics the server keeps.
            on_connect (list, optional): Extra on-connect callbacks.
            on_disconnect (list, optional): Extra on-disconnect callbacks.
        """
        # defaults
        token: str = token or opal_client_config.CLIENT_TOKEN
        pubsub_url: str = pubsub_url or opal_client_config.SERVER_PUBSUB_URL
        self._subscription_directories: list[str] = (
            subscription_directories or opal_client_config.POLICY_SUBSCRIPTION_DIRS
        )
        self._opal_client_id = opal_client_id
        self._scope_id = opal_client_config.SCOPE_ID
        self._source_ids = resolve_policy_source_ids(
            opal_client_config.POLICY_SOURCE_ID,
            opal_client_config.POLICY_SOURCE_IDS,
        )
        self._multi_source = len(self._source_ids) > 1
        if self._multi_source and self._scope_id != "default":
            raise ValueError(
                "POLICY_SOURCE_IDS is not supported with OPAL_SCOPE_ID; use default policy mode"
            )
        self._source_bundles: dict[str, PolicyBundle] = {}
        self._source_hashes: dict[str, str] = {}

        # The policy store we'll save policy modules into (i.e: OPA)
        self._policy_store = policy_store or DEFAULT_POLICY_STORE_GETTER()
        # pub/sub server url and authentication data
        self._server_url = pubsub_url
        self._token = token
        if self._token is None:  # ty: ignore[redundant-condition-strict]  # code may set CLIENT_TOKEN to None
            self._extra_headers = None
        else:
            self._extra_headers = [get_authorization_header(self._token)]
        # Pub/Sub topics we subscribe to for policy updates
        if self._scope_id == "default":
            if self._source_ids:
                self._topics = pubsub_topics_from_sources(
                    self._subscription_directories, self._source_ids
                )
            else:
                self._topics = pubsub_topics_from_directories(
                    self._subscription_directories
                )
        else:
            self._topics = [f"{self._scope_id}:policy:."]
        # The pub/sub client for data updates
        self._client = None
        # The task running the Pub/Sub subscribing client
        self._subscriber_task = None
        self._policy_update_task = None
        self._stopping = False
        # policy fetcher - fetches policy bundles
        self._policy_fetcher = PolicyFetcher(
            source_id=self._source_ids[0] if len(self._source_ids) == 1 else None
        )
        # callbacks on policy changes
        self._data_fetcher = data_fetcher or DataFetcher()
        self._callbacks_register = callbacks_register or CallbacksRegister()
        self._callbacks_reporter = CallbacksReporter(self._callbacks_register)
        self._should_send_reports = opal_client_config.SHOULD_REPORT_ON_DATA_UPDATES or False
        # custom SSL context (for self-signed certificates)
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs: SslContextKwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context is not None else {}
        )
        self._policy_update_queue: asyncio.Queue[
            tuple[list[str] | None, bool, str | None]
        ] = asyncio.Queue()
        self._multi_source_retry_task: asyncio.Task[None] | None = None
        self._tasks = TasksPool()
        self._on_connect_callbacks = on_connect or []
        self._on_disconnect_callbacks = on_disconnect or []
        # Whether the store needs a full bundle, whatever version it says it has
        self._needs_full_update = False
        # How often one was required, which tells whether it was while a bundle was stored
        self._full_updates_required = 0
        # The fetch to make again, until the policy is stored
        self._missed_fetch: _MissedFetch | None = None
        # Kept when the updater stops: the store keeps what they left in it
        self._half_stored = HalfStoredBundles()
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

    async def _update_policy_callback(
        self, data: dict[str, Any] | None = None, topic: str = "", **_kwargs: Any
    ) -> None:
        """Pub/Sub callback - triggering policy updates.

        Will run when we get notifications on the policy topic. i.e: when the
        source repository changes (new commits).
        """
        if data is None:
            logger.warning("got policy update message without data, skipping policy update!")
            return

        try:
            message = PolicyUpdateMessage(**data)
        except pydantic.ValidationError as e:
            logger.warning(
                "Got invalid policy update message from server: {err}",
                err=describe_error(e),
            )
            return

        logger.info(
            "Received policy update: topic={topic}, message={message}",
            topic=topic,
            message=message.model_dump(),
        )

        if self._source_ids and message.source_id not in self._source_ids:
            logger.warning(
                "Ignoring policy update for unselected source {source_id}; "
                "selected sources are {configured_source_ids}",
                source_id=message.source_id,
                configured_source_ids=self._source_ids,
            )
            return

        # A delta bundle advances the store's hash for every subscribed directory;
        # fetch them together even when the server splits a notification by directory.
        directories = list(self._subscription_directories)
        await self.trigger_update_policy(directories, source_id=message.source_id)

    async def trigger_update_policy(
        self,
        directories: list[str] | None = None,
        force_full_update: bool = False,
        source_id: str | None = None,
    ) -> None:
        """Queue a policy update for directories and, optionally, one source."""
        await self._policy_update_queue.put((directories, force_full_update, source_id))

    def require_full_update(self) -> None:
        """Makes every update a full one, until a full bundle is in the store.

        For a store that lost its policies: a diff from the version it had
        would leave it without them. A bundle that is being stored was cut in two by
        that, so it counts as not stored.

        The server cannot tell which commit the client has from a request for a full
        bundle. One that has not fetched the newest commit yet then gives an older one,
        until it has.
        """
        self._needs_full_update = True
        self._full_updates_required += 1

    @property
    def needs_full_update(self) -> bool:
        """Whether a full bundle was required and none is in the store since."""
        return self._needs_full_update

    @property
    def has_half_stored_bundle(self) -> bool:
        """Whether a bundle is being stored, or failed with no whole one stored since."""
        return bool(self._half_stored)

    async def _on_connect(self, client: PubSubClient, channel: RpcChannel) -> None:
        """Pub/Sub on_connect callback.

        On connection to backend, whether its the first connection, or
        reconnecting after downtime, refetch the state opa needs.

        As long as the connection is alive we know we are in sync with
        the server, when the connection is lost we assume we need to
        start from scratch. On a reconnect the refetch waits a random
        time first (see wait_before_reconnect_reload).
        """
        logger.info("Connected to server")
        reconnected = self._has_connected
        self._has_connected = True
        if reconnected and not await wait_before_reconnect_reload(self._stop_requested, channel):
            return
        await self.trigger_update_policy(force_full_update=self._multi_source)
        if opal_common_config.STATISTICS_ENABLED:
            # the pub/sub client calls this with itself: self._client
            await client.wait_until_ready()
            # publish statistics to the server about new connection from client (only if
            # STATISTICS_ENABLED is True, default to False)
            await client.publish(
                [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
                data={
                    "topics": self._topics,
                    "client_id": self._opal_client_id,
                    "rpc_id": channel.id,
                },
            )

    async def _on_disconnect(self, _channel: RpcChannel) -> None:
        """Pub/Sub on_disconnect callback."""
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
        """Launches the policy updater."""
        logger.info("Launching policy updater")
        await self._callbacks_reporter.start()
        if self._policy_update_task is None:
            self._policy_update_task = asyncio.create_task(self.handle_policy_updates())
        if self._subscriber_task is None:
            self._subscriber_task = asyncio.create_task(self._subscriber())
            await self._data_fetcher.start()

    async def stop(self) -> None:
        """Stops the policy updater, once the bundle that is being stored is in the store.

        When this is cancelled while it waits for that, or for the reports that are being sent,
        it cancels them too.
        """
        self._stopping = True
        self._stop_requested.set()
        logger.info("Stopping policy updater")

        if self._multi_source_retry_task is not None:
            self._multi_source_retry_task.cancel()
            try:
                await self._multi_source_retry_task
            except asyncio.CancelledError:
                pass
            self._multi_source_retry_task = None

        # disconnect from Pub/Sub
        if self._client is not None:
            try:
                await asyncio.wait_for(self._client.disconnect(), timeout=3)
            except TimeoutError:
                logger.debug("Timeout waiting for PolicyUpdater pubsub client to disconnect")

        # stop subscriber task
        if self._subscriber_task is not None:
            logger.debug("Cancelling PolicyUpdater subscriber task")
            self._subscriber_task.cancel()
            # wait_until_done raises the error of one that failed
            [outcome] = await asyncio.gather(self._subscriber_task, return_exceptions=True)
            self._subscriber_task = None
            logger.debug("PolicyUpdater subscriber task ended: {outcome}", outcome=repr(outcome))

        await self._data_fetcher.stop()

        try:
            # stop queue handling
            if self._policy_update_task is not None:
                self._policy_update_task.cancel()
                await asyncio.gather(self._policy_update_task, return_exceptions=True)
            # the reports that are sent need the callbacks reporter
            await self._tasks.shutdown()
        finally:
            self._policy_update_task = None
            self._missed_fetch = None
            await self._tasks.shutdown(force=True)
            await self._callbacks_reporter.stop()

    async def wait_until_done(self) -> None:
        """Waits until the pub/sub subscriber task ends."""
        if self._subscriber_task is not None:
            await self._subscriber_task

    async def _subscriber(self) -> None:
        """Listens in the background for policy update events.

        Coroutine meant to be spunoff with create_task to listen in the
        background for policy update events and pass them to the
        update_policy() callback (which will fetch the relevant policy bundle
        from the server and update the policy store).
        """
        logger.info("Subscribing to topics: {topics}", topics=self._topics)
        self._client = OpalPubSubClient(
            topics=self._topics,
            callback=self._update_policy_callback,
            on_connect=[self._on_connect, *self._on_connect_callbacks],
            on_disconnect=[self._on_disconnect, *self._on_disconnect_callbacks],
            additional_headers=self._extra_headers,
            keep_alive=opal_client_config.KEEP_ALIVE_INTERVAL,
            server_uri=self._server_url,
            **pubsub_connect_kwargs(self._server_url),
            **self._ssl_context_kwargs,
        )
        async with self._client:
            await self._client.wait_until_done()

    async def update_policy(
        self,
        directories: list[str] | None,
        force_full_update: bool,  # noqa: FBT001  # public signature
        source_id: str | None = None,
    ) -> None:
        """Fetches policy (code, e.g: rego) from backend and stores it in the policy store.

        When the fetch fails, or the store cannot take the bundle for now, handle_policy_updates
        makes the fetch again. Until then, each update fetches the directories of the one that
        failed too: its bundle moves the store to a newer commit, and the next diff starts there.

        Args:
            directories (List[str], optional): specific source directories we want. Defaults to
                POLICY_SUBSCRIPTION_DIRS.
            force_full_update (bool, optional): if true, ignore stored hash and fetch full policy
                bundle. When this fails, the next updates are full too.

        Raises:
            Exception: the policy store did not take the bundle. A failed fetch is not raised.
        """
        if self._multi_source:
            return await self._update_multiple_source_policies(
                directories, force_full_update, source_id
            )

        directories = (
            directories if directories is not None else default_subscribed_policy_directories()
        )
        missed = [] if self._missed_fetch is None else self._missed_fetch.directories
        directories = list(dict.fromkeys([*missed, *self._half_stored.directories, *directories]))
        if force_full_update:
            self.require_full_update()
        if self._needs_full_update:
            logger.info("full update was forced (ignoring stored hash if exists)")
        base_hash = await self._bundle_base_hash()
        if base_hash is None:
            logger.info("Refetching policy code (full bundle)")
        else:
            logger.info(
                "Refetching policy code (delta bundle), base hash: '{base_hash}'",
                base_hash=base_hash,
            )
        try:
            bundle = await self._fetch_bundle(
                self._policy_fetcher.fetch_policy_bundle, directories, base_hash
            )
        except Exception as err:  # noqa: BLE001  # any failure is the transaction's remote status
            bundle_error = describe_error(err)
            if retry_may_help(err):
                self._fetch_again_later(directories, "fetched")
        else:
            await run_to_end(self._store_fetched_bundle(bundle, directories))
            return
        await self._store_bundle(None, bundle_error)

    async def _bundle_base_hash(self) -> str | None:
        """The commit to ask for the changes since, or None to ask for the full bundle."""
        if self._needs_full_update:
            return None
        return await self._policy_store.get_policy_version()

    async def _fetch_bundle(
        self,
        fetch: Callable[..., Awaitable[PolicyBundle]],
        directories: list[str],
        base_hash: str | None,
    ) -> PolicyBundle:
        """Fetches what brings the policy store to the newest commit.

        After a bundle that was not stored whole, the diff may leave some of its files out (see
        HalfStoredBundles). Only those are taken from a full bundle: storing all of it would
        write every data file, over the data updates under its path.
        """
        bundle = await fetch(directories, base_hash=base_hash)
        if bundle.old_hash is None or self._half_stored.covered_by(bundle):
            return bundle
        full = await fetch(directories, base_hash=None)
        if full.hash != bundle.hash:
            msg = "the server moved to another commit between the two requests of a policy update"
            raise RuntimeError(msg)
        return self._half_stored.add_left_out(bundle, full)

    def _fetch_again_later(self, directories: list[str], failed_step: str) -> None:
        """Has handle_policy_updates fetch the policy of the directories again."""
        if self._missed_fetch is not None:
            self._missed_fetch.directories = directories
            return
        self._missed_fetch = _MissedFetch(directories)
        logger.warning(
            "The policy was not {failed_step}: fetching it again until it is stored",
            failed_step=failed_step,
        )

    def _end_retries(self) -> None:
        """Notes that the policy was stored."""
        if self._missed_fetch is not None:
            logger.info(
                "The policy was stored at last, after {retries} retries",
                retries=self._missed_fetch.retries,
            )
            self._missed_fetch = None

    async def _retry_missed_fetch(self, missed: _MissedFetch) -> None:
        """Makes a missed fetch again, without the attempts of OPAL_POLICY_UPDATER_CONN_RETRY.

        A fetch that fails is no new transaction: the store's last one, and with
        OPAL_HEALTH_REFLECTS_LAST_UPDATE /healthy, still says that the update failed.
        """
        missed.retries += 1
        base_hash = await self._bundle_base_hash()
        try:
            bundle = await self._fetch_bundle(
                self._policy_fetcher.fetch_policy_bundle_once, missed.directories, base_hash
            )
        except Exception as err:  # noqa: BLE001  # whatever failed, the next retry may not
            if retry_may_help(err):
                logger.info(
                    "Retry {retries} of the policy fetch failed: {err}",
                    retries=missed.retries,
                    err=describe_error(err),
                )
            else:
                self._missed_fetch = None
                logger.warning(
                    "No longer fetching the policy again until the next update: {err}",
                    err=describe_error(err),
                )
            return
        try:
            await run_to_end(self._store_fetched_bundle(bundle, missed.directories))
        except Exception as err:
            if self._missed_fetch is None:
                raise
            logger.info(
                "Retry {retries} of the policy update failed, the policy was not stored: {err}",
                retries=missed.retries,
                err=describe_error(err),
            )

    async def _store_fetched_bundle(self, bundle: PolicyBundle, directories: list[str]) -> None:
        """Stores the bundle fetched for the directories.

        When the store cannot take it for now, it is fetched again rather than kept: a newer
        commit may be there by then. One that the store refuses would be refused again, so the
        next update is what brings another.
        """
        self._half_stored.add(bundle, directories)
        if bundle.old_hash is None:
            # it also deletes files that it does not name, which only a full one brings back
            self.require_full_update()
        try:
            await self._store_bundle(bundle)
        except Exception as err:
            if store_may_recover(err):
                self._fetch_again_later(directories, "stored")
            else:
                self._missed_fetch = None
                logger.warning(
                    "The policy store did not take the whole policy of commit {commit_hash}, and "
                    "would refuse it again: {err}. It keeps the files it refused as they were, "
                    "next to those it took. The policy is not fetched again until the next "
                    "update, such as a commit that fixes it",
                    commit_hash=bundle.hash,
                    err=describe_error(err),
                )
            raise
        self._half_stored.clear()
        self._end_retries()

    async def _store_bundle(self, bundle: PolicyBundle | None, error: str | None = None) -> None:
        """Stores a fetched bundle, or records the error its fetch failed with."""
        if bundle:
            self._log_bundle(bundle)

        # store policy bundle in OPA cache
        # We wrap our interaction with the policy store with a transaction, so that
        # if the write-op fails, we will mark the transaction as failed.
        async with self._policy_store.transaction_context(
            None if bundle is None else bundle.hash,
            transaction_type=TransactionType.policy,
        ) as store_transaction:
            store_transaction._update_remote_status(  # noqa: SLF001  # a public name would go to the store
                url=self._policy_fetcher.policy_endpoint_url,
                status=error is None,
                error=error,
            )
            if bundle:
                required_before = self._full_updates_required
                await store_transaction.set_policies(bundle)
                if self._full_updates_required != required_before:
                    msg = "the policy engine restarted while the policy was written to it"
                    raise ConnectionError(msg)
                # if we got here, we did not throw during the transaction
                if bundle.old_hash is None:
                    self._needs_full_update = False
                if self._should_send_reports:
                    # spin off reporting (no need to wait on it)
                    report = DataUpdateReport(policy_hash=bundle.hash, reports=[])
                    self._tasks.add_task(self._callbacks_reporter.report_update_results(report))

    async def _update_multiple_source_policies(
        self,
        directories: list[str] | None,
        force_full_update: bool,
        source_id: str | None,
    ) -> None:
        directories = default_subscribed_policy_directories(
            self._subscription_directories
        )
        if source_id is not None and source_id not in self._source_ids:
            logger.warning(
                "Ignoring update for unselected policy source {source_id}",
                source_id=source_id,
            )
            return

        source_ids = (
            self._source_ids if force_full_update or source_id is None else [source_id]
        )
        updated_bundles = {}
        source_errors = {}
        for current_source_id in source_ids:
            try:
                bundle = await self._policy_fetcher.fetch_policy_bundle(
                    directories,
                    base_hash=None,
                    source_id=current_source_id,
                )
            except Exception as exc:
                source_errors[current_source_id] = repr(exc)
                logger.exception(
                    "Failed to fetch policy source {source_id}",
                    source_id=current_source_id,
                )
                continue
            if bundle is not None:
                updated_bundles[current_source_id] = bundle

        if not updated_bundles:
            self._schedule_multi_source_retry()
            return

        available_bundles = {**self._source_bundles, **updated_bundles}
        candidate_bundles = {
            current_source_id: available_bundles[current_source_id]
            for current_source_id in self._source_ids
            if current_source_id in available_bundles
        }
        missing_sources = set(self._source_ids).difference(candidate_bundles)
        if missing_sources:
            logger.warning(
                "Skipping aggregate policy update until every selected source has a full "
                "snapshot; missing: {source_ids}",
                source_ids=sorted(missing_sources),
            )
            self._schedule_multi_source_retry()
            return

        try:
            aggregate_bundle = merge_source_policy_bundles(candidate_bundles)
        except ValueError as exc:
            logger.error(
                "Rejecting conflicting policy sources: {error}", error=str(exc)
            )
            return

        try:
            async with self._policy_store.transaction_context(
                aggregate_bundle.hash, transaction_type=TransactionType.policy
            ) as store_transaction:
                for current_source_id in source_ids:
                    store_transaction._update_remote_status(
                        url=(
                            f"{self._policy_fetcher.policy_endpoint_url}"
                            f"?source_id={current_source_id}"
                        ),
                        status=current_source_id not in source_errors,
                        error=source_errors.get(current_source_id),
                    )
                await store_transaction.set_policies(aggregate_bundle)
        except Exception:
            logger.exception("Failed to apply aggregate policy bundle")
            self._schedule_multi_source_retry()
            return

        self._source_bundles = candidate_bundles
        self._source_hashes.update(
            {
                current_source_id: bundle.hash
                for current_source_id, bundle in updated_bundles.items()
            }
        )
        if source_errors:
            self._schedule_multi_source_retry()
        if self._should_send_reports:
            report = DataUpdateReport(policy_hash=aggregate_bundle.hash, reports=[])
            self._tasks.add_task(self._callbacks_reporter.report_update_results(report))

    def _schedule_multi_source_retry(self):
        if self._stopping:
            return
        if (
            self._multi_source_retry_task is None
            or self._multi_source_retry_task.done()
        ):
            self._multi_source_retry_task = asyncio.create_task(
                self._retry_multi_source_refresh()
            )

    async def _retry_multi_source_refresh(self):
        try:
            await asyncio.sleep(5)
            if not self._stopping:
                await self.trigger_update_policy(force_full_update=True)
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _log_bundle(bundle: PolicyBundle) -> None:
        if bundle.old_hash is None:
            logger.info(
                "Got policy bundle with {rego_files} rego files, {data_files} data files, "
                "commit hash: '{commit_hash}'",
                rego_files=len(bundle.policy_modules),
                data_files=len(bundle.data_modules),
                commit_hash=bundle.hash,
                manifest=bundle.manifest,
            )
        else:
            deleted_files = (
                None if bundle.deleted_files is None else bundle.deleted_files.model_dump()
            )
            logger.info(
                "got policy bundle (delta): '{diff_against_hash}' -> '{commit_hash}', "
                "manifest: {manifest}, deleted: {deleted}",
                commit_hash=bundle.hash,
                diff_against_hash=bundle.old_hash,
                manifest=bundle.manifest,
                deleted=deleted_files,
            )

    async def handle_policy_updates(self) -> None:
        """Runs the queued policy updates, one at a time, until cancelled.

        While a policy is not fetched or not stored, and no update is queued, it is fetched
        again, with a growing wait between the attempts.
        """
        while True:
            try:
                missed = self._missed_fetch
                wait = None if missed is None else retry_wait(missed.retries)
                try:
                    async with asyncio.timeout(wait):
                        update = await self._policy_update_queue.get()
                except TimeoutError:
                    update = None
                if update is not None:
                    directories, force_full_update, source_id = update
                    await self.update_policy(directories, force_full_update, source_id)
                elif missed is not None:
                    await self._retry_missed_fetch(missed)
            except asyncio.CancelledError:
                logger.debug("PolicyUpdater policy update task was cancelled")
                break
            except Exception:
                logger.exception("Failed to update policy")

    @property
    def topics(self) -> list[str]:
        """The pub/sub topics the updater subscribes to."""
        return self._topics

    @property
    def callbacks_reporter(self) -> CallbacksReporter:
        """Reports the policy updates to the callbacks."""
        return self._callbacks_reporter
