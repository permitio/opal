import asyncio
import contextlib
import inspect
import logging
import os
import signal
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import aiofiles
import aiofiles.os
import aiohttp
from fastapi import Depends, FastAPI, status
from fastapi.responses import JSONResponse
from opal_client.callbacks.api import init_callbacks_api
from opal_client.callbacks.register import CallbacksRegister
from opal_client.config import PolicyStoreTypes, built_in_update_callback, opal_client_config
from opal_client.connectivity.api import init_connectivity_router
from opal_client.data.api import init_data_router
from opal_client.data.updater import DataUpdater
from opal_client.engine.runner import CedarRunner, OpaRunner
from opal_client.limiter import StartupLoadLimiter
from opal_client.policy.api import init_policy_router
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.api import init_policy_store_router
from opal_client.policy_store.opa_client import OAuthTokenError, OpaClient
from opal_client.policy_store.policy_store_client_factory import (
    PolicyStoreClientFactory,
)
from opal_client.policy_store.restart_watch import OpaRestartWatch
from opal_common.api_docs import add_api_docs_pages
from opal_common.authentication.authz import require_peer_type
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.revoked_token_ids import read_revoked_token_ids
from opal_common.authentication.startup_check import (
    CLIENT_KEY_SETTINGS,
    refuse_to_start_on_auth_settings,
    refuse_to_start_on_public_key,
)
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # FastAPI reads it
from opal_common.authentication.verifier import JWTVerifier, Unauthorized
from opal_common.config import opal_common_config
from opal_common.http_utils import UnexpectedStatusError
from opal_common.logger import configure_logs, logger
from opal_common.logging_utils.errors import describe_error
from opal_common.middleware import configure_middleware
from opal_common.schemas.security import PeerType
from opal_common.security.sslcontext import get_custom_ssl_context
from tenacity import RetryError
from websockets.exceptions import InvalidURI

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence

    from opal_client.engine.options import CedarServerOptions, OpaServerOptions
    from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
    from opal_client.pubsub_connection import PubSubConnectCallback, PubSubDisconnectCallback

# Parent of every stdlib logger fastapi_websocket_rpc and fastapi_websocket_pubsub
# create (e.g. ``fastapi_ws_rpc.RPC_CHANNEL``, ``fastapi_ws_rpc.pubsub.PubSubClient``).
RPC_LIBRARY_LOGGER_NAME = "fastapi_ws_rpc"


def configure_rpc_library_logs() -> None:
    """Apply OPAL_NO_RPC_LOGS to the RPC/pub-sub libraries' loggers.

    At DEBUG those libraries log every RPC message they handle, including
    whole data updates with their entries' fetch headers, and
    configure_logs() forwards stdlib records to loguru at any level. When
    NO_RPC_LOGS is on, their loggers are raised to INFO; their INFO and
    above records are connection lifecycle events and carry no payloads.
    With ``WS_RPC_LOGGING=LOGURU`` they log through loguru directly and are
    not affected.
    """
    if opal_client_config.NO_RPC_LOGS:
        logging.getLogger(RPC_LIBRARY_LOGGER_NAME).setLevel(logging.INFO)


# How long a stop waits for the updates that are being written and the reports that are being sent,
# and in offline mode for the last backup. The engine is stopped after that, for up to
# _LONGEST_STOP_SECONDS of engine/runner.py: together they have to end before gunicorn kills the
# client, GUNICORN_GRACEFUL_TIMEOUT seconds (20 by default) after its SIGTERM.
_LONGEST_LAST_WRITES_SECONDS = 10


async def _run_event_handlers(handlers: Sequence[Callable[[], object]]) -> None:
    """Runs startup or shutdown handlers in order, as FastAPI does for an app without a lifespan.

    A handler may be a plain function or an async one.
    """
    for handler in handlers:
        result = handler()
        if inspect.isawaitable(result):
            await result


class OpalClient:
    """The OPAL client: keeps a policy store up to date and serves the client's API."""

    def __init__(  # noqa: PLR0915, PLR0917  # one line an attribute; callers may pass these by position
        self,
        policy_store_type: PolicyStoreTypes | None = None,
        policy_store: BasePolicyStoreClient | None = None,
        data_updater: DataUpdater | Literal[False] | None = None,
        data_topics: list[str] | None = None,
        policy_updater: PolicyUpdater | Literal[False] | None = None,
        inline_opa_enabled: bool | None = None,  # noqa: FBT001  # public signature
        inline_opa_options: OpaServerOptions | None = None,
        inline_cedar_enabled: bool | None = None,  # noqa: FBT001  # public signature
        inline_cedar_options: CedarServerOptions | None = None,
        verifier: JWTVerifier | None = None,
        store_backup_path: str | None = None,
        store_backup_interval: int | None = None,
        offline_mode_enabled: bool = False,  # noqa: FBT001, FBT002  # public signature
        shard_id: str | None = None,
        on_data_updater_connect: list[PubSubConnectCallback] | None = None,
        on_data_updater_disconnect: list[PubSubDisconnectCallback] | None = None,
        on_policy_updater_connect: list[PubSubConnectCallback] | None = None,
        on_policy_updater_disconnect: list[PubSubDisconnectCallback] | None = None,
    ) -> None:
        """Inits the OPAL client.

        Internal components (for each pass None for default init, or False to disable):
        policy_store, data_updater and policy_updater.

        Args:
            policy_store_type (PolicyStoreTypes, optional): Defaults to POLICY_STORE_TYPE.
            policy_store (BasePolicyStoreClient, optional): The policy store client. Defaults to
                None.
            data_updater (DataUpdater, optional): Defaults to None.
            data_topics: The topics a new data updater subscribes to. Defaults to DATA_TOPICS.
            policy_updater (PolicyUpdater, optional): Defaults to None.
            inline_opa_enabled: Whether to run OPA inline. Defaults to INLINE_OPA_ENABLED.
            inline_opa_options: The inline OPA's options. Defaults to INLINE_OPA_CONFIG.
            inline_cedar_enabled: Whether to run the Cedar agent inline. Defaults to
                INLINE_CEDAR_ENABLED.
            inline_cedar_options: The inline Cedar agent's options. Defaults to
                INLINE_CEDAR_CONFIG.
            verifier: Verifies the tokens the client's API is called with. Defaults to one made
                from the OPAL_AUTH_* settings.
            store_backup_path: Defaults to STORE_BACKUP_PATH.
            store_backup_interval: Defaults to STORE_BACKUP_INTERVAL.
            offline_mode_enabled: Defaults to OFFLINE_MODE_ENABLED.
            shard_id: The shard a new data updater asks for (the X-Shard-ID header).
            on_data_updater_connect: Extra on-connect callbacks of a new data updater. They run
                while the updater loads the data. After one that raises, the updater connects
                again, once that load has ended.
            on_data_updater_disconnect: Extra on-disconnect callbacks of a new data updater.
            on_policy_updater_connect: Extra on-connect callbacks of a new policy updater. After
                one that raises, the updater connects again, once it has asked for the policy.
            on_policy_updater_disconnect: Extra on-disconnect callbacks of a new policy updater.
        """
        self._shard_id = shard_id
        # defaults
        policy_store_type: PolicyStoreTypes = (
            policy_store_type or opal_client_config.POLICY_STORE_TYPE
        )
        inline_opa_enabled: bool = inline_opa_enabled or opal_client_config.INLINE_OPA_ENABLED
        inline_cedar_enabled: bool = inline_cedar_enabled or opal_client_config.INLINE_CEDAR_ENABLED
        opal_client_identifier: str = (
            opal_client_config.OPAL_CLIENT_STAT_ID or f"CLIENT_{uuid.uuid4().hex}"
        )
        # set logs
        configure_logs()
        configure_rpc_library_logs()
        if verifier is None:
            refuse_to_start_on_auth_settings(CLIENT_KEY_SETTINGS)
            refuse_to_start_on_public_key()

        self.offline_mode_enabled = offline_mode_enabled or opal_client_config.OFFLINE_MODE_ENABLED
        if self.offline_mode_enabled and not inline_opa_enabled:
            logger.warning(
                "Offline mode was enabled, but isn't supported when using an external policy "
                "store (inline OPA is disabled)"
            )
            self.offline_mode_enabled = False

        self.opal_server_connectivity_disabled = (
            self.offline_mode_enabled
            and opal_client_config.DEFAULT_OPAL_SERVER_CONNECTIVITY_DISABLED
        )
        self._updater_tasks: list[asyncio.Task[None]] = []
        self._enable_task: asyncio.Task[None] | None = None
        # the tasks the client starts and does not wait for, kept until done
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._backup_lock = asyncio.Lock()
        # Backs up the policy store from time to time, in offline mode
        self._backup_task: asyncio.Task[None] | None = None
        self._connectivity_lock = asyncio.Lock()

        # Init policy store client
        self.policy_store_type: PolicyStoreTypes = policy_store_type
        self.policy_store: BasePolicyStoreClient = policy_store or PolicyStoreClientFactory.create(
            policy_store_type,
            # an updater that does not run brings nothing to wait for
            data_updater_enabled=False if data_updater is False else None,
            policy_updater_enabled=False if policy_updater is False else None,
            offline_mode_enabled=self.offline_mode_enabled,
        )
        self._expect_backup()
        # callbacks register
        if hasattr(opal_client_config.DEFAULT_UPDATE_CALLBACKS, "callbacks"):
            default_callbacks = opal_client_config.DEFAULT_UPDATE_CALLBACKS.callbacks
        else:
            default_callbacks = []

        # compared with the server's url as it is now: code may change it after the settings load
        built_in_callback = built_in_update_callback(opal_client_config.SERVER_URL)
        self._callbacks_register = CallbacksRegister(
            default_callbacks,
            built_in=built_in_callback == opal_client_config.DEFAULT_UPDATE_CALLBACKS,
        )

        self._startup_wait = (
            StartupLoadLimiter() if opal_client_config.WAIT_ON_SERVER_LOAD else None
        )

        self.policy_updater = self._init_policy_updater(
            policy_updater,
            opal_client_id=opal_client_identifier,
            on_connect=on_policy_updater_connect,
            on_disconnect=on_policy_updater_disconnect,
        )

        # Data updating service
        self.data_updater = self._init_data_updater(
            data_updater,
            data_topics=data_topics,
            opal_client_id=opal_client_identifier,
            on_connect=on_data_updater_connect,
            on_disconnect=on_data_updater_disconnect,
        )

        # Internal services
        # Policy store
        self.engine_runner = self._init_engine_runner(
            inline_opa_enabled=inline_opa_enabled,
            inline_cedar_enabled=inline_cedar_enabled,
            inline_opa_options=inline_opa_options,
            inline_cedar_options=inline_cedar_options,
        )
        # Refills an OPA that the client does not run after it restarts, when that is on
        self._restart_watch = self._init_restart_watch()

        custom_ssl_context = get_custom_ssl_context()
        if (
            opal_common_config.CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED
            and custom_ssl_context is not None
        ):
            logger.warning("OPAL client is configured to trust self-signed certificates")

        self.verifier = self._init_verifier(verifier)
        self._log_what_the_settings_imply()
        self.store_backup_path = store_backup_path or opal_client_config.STORE_BACKUP_PATH
        self.store_backup_interval = (
            store_backup_interval or opal_client_config.STORE_BACKUP_INTERVAL
        )
        # Set when the client is to stop, which ends a start that still runs
        self._stop_requested = asyncio.Event()
        # Whether the backup was loaded into the inline engine since that started
        self._backup_loaded = False
        # Whether the client was ready before a restart of the inline engine
        self._was_ready = False
        # How often the inline engine restarted, which leaves it empty
        self._engine_restarts = 0
        # Whether the inline engine started empty, and may lack what the backup has since
        self._awaits_refill = False
        # What code that embeds the client runs as the app starts and stops
        self._start_hooks: list[Callable[[], Awaitable[None]]] = []
        self._stop_hooks: list[Callable[[], Awaitable[None]]] = []

        # init fastapi app
        self.app: FastAPI = self._init_fast_api_app()

    def _init_policy_updater(
        self,
        policy_updater: PolicyUpdater | Literal[False] | None,
        *,
        opal_client_id: str,
        on_connect: list[PubSubConnectCallback] | None,
        on_disconnect: list[PubSubDisconnectCallback] | None,
    ) -> PolicyUpdater | Literal[False] | None:
        """The policy updater the client runs: the one given, a new one, or None if disabled."""
        if not opal_client_config.POLICY_UPDATER_ENABLED:
            return None
        if policy_updater is not None:
            return policy_updater
        return PolicyUpdater(
            policy_store=self.policy_store,
            callbacks_register=self._callbacks_register,
            opal_client_id=opal_client_id,
            on_connect=on_connect,
            on_disconnect=on_disconnect,
        )

    def _init_data_updater(
        self,
        data_updater: DataUpdater | Literal[False] | None,
        *,
        data_topics: list[str] | None,
        opal_client_id: str,
        on_connect: list[PubSubConnectCallback] | None,
        on_disconnect: list[PubSubDisconnectCallback] | None,
    ) -> DataUpdater | Literal[False] | None:
        """The data updater the client runs: the one given, a new one, or None if disabled."""
        if not opal_client_config.DATA_UPDATER_ENABLED:
            return None
        if data_updater is not None:
            return data_updater
        return DataUpdater(
            policy_store=self.policy_store,
            data_topics=data_topics if data_topics is not None else opal_client_config.DATA_TOPICS,
            callbacks_register=self._callbacks_register,
            opal_client_id=opal_client_id,
            shard_id=self._shard_id,
            on_connect=on_connect,
            on_disconnect=on_disconnect,
        )

    @staticmethod
    def _init_verifier(verifier: JWTVerifier | None) -> JWTVerifier:
        """The verifier of the client API's tokens: the one given, or one from the settings."""
        if verifier is not None:
            return verifier
        return JWTVerifier(
            public_key=opal_common_config.AUTH_PUBLIC_KEY,
            algorithm=opal_common_config.AUTH_JWT_ALGORITHM,
            audience=opal_common_config.AUTH_JWT_AUDIENCE,
            issuer=opal_common_config.AUTH_JWT_ISSUER,
            require_exp=opal_client_config.AUTH_REQUIRE_EXP,
            revoked_token_ids=read_revoked_token_ids(opal_client_config.AUTH_REVOKED_TOKEN_IDS),
            signing_kid=opal_common_config.AUTH_SIGNING_KID,
            verification_keys=opal_common_config.AUTH_VERIFICATION_KEYS,
        )

    def _log_what_the_settings_imply(self) -> None:
        if not self.verifier.enabled:
            logger.warning(
                "The client API's authentication is off (OPAL_AUTH_PUBLIC_KEY is not "
                "set): anyone who can reach the client's port can trigger reloads, read "
                "/policy-store/config, register callbacks and turn the server "
                "connection off. Set OPAL_AUTH_PUBLIC_KEY to the OPAL server's public key."
            )
        if (
            self.policy_store_type == PolicyStoreTypes.OPA
            and not opal_client_config.POLICY_STORE_KEEP_NULLS
        ):
            logger.info(
                "Null values in data are dropped before it is written to OPA; set "
                "OPAL_POLICY_STORE_KEEP_NULLS=true to write data as its source sent it "
                "(this can change policy decisions: see the docs)."
            )

    # The rehydration callbacks read the updaters and the connectivity flag when they run, so they
    # follow an updater replaced after construction and a runtime enable/disable toggle.
    async def _rehydrate_policy(self) -> None:
        updater = self.policy_updater
        if updater is None or not updater:
            return
        updater.require_full_update()
        if not self.opal_server_connectivity_disabled:
            await updater.trigger_update_policy(force_full_update=True)

    async def _rehydrate_data(self) -> None:
        updater = self.data_updater
        if updater is None or not updater or self.opal_server_connectivity_disabled:
            return
        try:
            await updater.get_base_policy_data(data_fetch_reason="policy store rehydration")
        except Exception:  # noqa: BLE001  # the updater has logged it
            # Nothing else loads the data again while the connection to the server is up
            updater.schedule_reload("The data was not loaded after the policy engine restarted")

    def _on_engine_restart(self) -> None:
        self._engine_restarts += 1
        was_ready = self.policy_store.forget_ready() or self._backup_loaded
        self._was_ready = self._was_ready or was_ready
        self._backup_loaded = False
        self._expect_backup()
        if self.data_updater is not None and self.data_updater:
            self.data_updater.forget_loaded_data()
        self._expect_refill()

    def _expect_backup(self) -> None:
        """Lets the store wait for the backup, which offline mode loads as the engine starts."""
        if self.offline_mode_enabled and isinstance(self.policy_store, OpaClient):
            self.policy_store.expect_backup()

    async def _skip_backup(self, restarts: int) -> None:
        """Lets the store no longer wait for the backup, unless the engine restarted meanwhile.

        ``restarts`` is how often it had when the load began: the next load follows the restart.
        """
        if self._engine_restarts == restarts and isinstance(self.policy_store, OpaClient):
            await self.policy_store.skip_backup()

    def _expect_refill(self) -> None:
        """Notes that the engine has no policies until the backup or a full bundle is in it."""
        self._awaits_refill = True
        if self.policy_updater is not None and self.policy_updater:
            self.policy_updater.require_full_update()

    def _updaters_refilled_the_engine(self) -> bool:
        """Whether the server's policy is in the engine, and what else a backup may hold.

        That is the data of every data source. With no backup to lose, the policy is enough: a
        source that never answers must not keep the client without one.
        """
        policy_updater, data_updater = self.policy_updater or None, self.data_updater or None
        if policy_updater is not None and policy_updater.needs_full_update:
            return False
        if not Path(self.store_backup_path).is_file():
            return True
        if data_updater is not None:
            return data_updater.data_sources_loaded
        return policy_updater is not None

    def _may_back_up_the_engine(self) -> bool:
        """Whether the engine holds one whole version of the policy, and no less than the backup.

        It holds a part of a commit while a bundle is written, and after one it did not take
        whole.
        """
        policy_updater = self.policy_updater or None
        if policy_updater is not None and policy_updater.has_half_stored_bundle:
            return False
        if self._awaits_refill:
            self._awaits_refill = not self._updaters_refilled_the_engine()
        return not self._awaits_refill

    async def _rehydrate_store(self) -> None:
        """Refills the engine after it restarts, which leaves it empty.

        The inline engine, or an OPA that the client does not run (see _init_restart_watch).

        Loading the backup replaces all data in the engine, by what can be older than what
        the server has, so policy and data are fetched only once it is loaded, or could not be.

        The health check policy comes first: without it, a query of its ``ready`` rule gets an
        empty answer with status 200, which a probe can take for an engine that is ready.
        """
        try:
            await self.maybe_init_healthcheck_policy()
        except Exception as err:  # noqa: BLE001  # logged: the engine needs policy and data still
            logger.error(  # noqa: TRY400  # no traceback: it can have what describe_error redacts
                "Could not write the health check policy after the policy engine restarted: "
                "{err}. The next update writes it again.",
                err=describe_error(err),
            )
        if self.offline_mode_enabled:
            await self.load_store_from_backup()
        await asyncio.gather(self._rehydrate_policy(), self._rehydrate_data())

    def _init_engine_runner(
        self,
        *,
        inline_opa_enabled: bool,
        inline_cedar_enabled: bool,
        inline_opa_options: OpaServerOptions | None = None,
        inline_cedar_options: CedarServerOptions | None = None,
    ) -> OpaRunner | CedarRunner | Literal[False]:
        if inline_opa_enabled and self.policy_store_type == PolicyStoreTypes.OPA:
            opa_options = inline_opa_options or opal_client_config.INLINE_OPA_CONFIG
            runner = OpaRunner.setup_opa_runner(
                options=opa_options,
                piped_logs_format=opal_client_config.INLINE_OPA_LOG_FORMAT,
                rehydration_callbacks=[self._rehydrate_store],
            )
            runner.register_before_process_restart_callbacks([self._on_engine_restart])
            return runner

        if inline_cedar_enabled and self.policy_store_type == PolicyStoreTypes.CEDAR:
            cedar_options = inline_cedar_options or opal_client_config.INLINE_CEDAR_CONFIG
            runner = CedarRunner.setup_cedar_runner(
                options=cedar_options,
                piped_logs_format=opal_client_config.INLINE_CEDAR_LOG_FORMAT,
                rehydration_callbacks=[self._rehydrate_store],
            )
            runner.register_before_process_restart_callbacks([self._on_engine_restart])
            return runner

        return False

    def _init_restart_watch(self) -> OpaRestartWatch | None:
        """The watch that refills an OPA the client does not run after it restarts, or None.

        Only with POLICY_STORE_REHYDRATION_ENABLED, and only for OPA: the client refills the
        inline engines after each restart already.
        """
        if not opal_client_config.POLICY_STORE_REHYDRATION_ENABLED:
            return None
        if self.engine_runner:
            logger.warning(
                "OPAL_POLICY_STORE_REHYDRATION_ENABLED is ignored: the client refills the inline "
                "engine that it runs after each restart already"
            )
            return None
        if self.policy_store_type != PolicyStoreTypes.OPA or not isinstance(
            self.policy_store, OpaClient
        ):
            logger.warning(
                "OPAL_POLICY_STORE_REHYDRATION_ENABLED is ignored: it is for an OPA policy store "
                "only"
            )
            return None
        return OpaRestartWatch(
            self.policy_store.get_instance_id,
            self._refill_restarted_store,
            interval_seconds=max(1, opal_client_config.POLICY_STORE_REHYDRATION_INTERVAL_SECONDS),
        )

    async def _refill_restarted_store(self) -> None:
        """Refills an OPA that the client does not run, which restarted, as the inline engine.

        The updaters fetch the policy and the data again until they are stored: every policy
        update is a full one until a full bundle is in the store, and the data sources are
        loaded again until the server answers.
        """
        self._on_engine_restart()
        await self._rehydrate_store()

    def _init_fast_api_app(self) -> FastAPI:
        """Inits the fastapi app object.

        With ``API_DOCS_ENABLED`` off, the app serves no ``/docs``,
        ``/redoc`` or ``/openapi.json``.
        """
        docs_enabled = opal_client_config.API_DOCS_ENABLED
        app = FastAPI(
            title="OPAL Client",
            description="OPAL is an administration layer for Open Policy Agent (OPA), detecting "
            "changes to both policy and data and pushing live updates to your agents. The opal "
            "client is deployed alongside a policy-store (e.g: OPA), keeping it up-to-date, by "
            "connecting to an opal-server and subscribing to pub/sub updates for policy and policy "
            "data changes.",
            version="0.1.0",
            docs_url=None,
            redoc_url=None,
            openapi_url="/openapi.json" if docs_enabled else None,
            lifespan=self._lifespan,
        )
        add_api_docs_pages(app)
        configure_middleware(app)
        self._configure_api_routes(app)
        return app

    async def _is_ready(self) -> bool:
        # Data loaded from file or from server
        return self._backup_loaded or await self.policy_store.is_ready()

    async def _answers_ready(self) -> bool:
        """What /ready answers: whether all it waits for is in the policy engine.

        An OPA that the client watches for restarts may have been replaced, and be empty, since
        the client saved it all, so it has to confirm that it is still the same one.
        """
        if not await self._has_saved_what_ready_waits_for():
            return False
        return self._restart_watch is None or await self._restart_watch.confirms_refill()

    async def _has_saved_what_ready_waits_for(self) -> bool:
        """Whether the policy and the data were saved, or the backup was loaded.

        With READY_WAITS_FOR_ALL_DATA_SOURCES on, the data is ready once
        the data updater saved every entry of its data sources
        configuration, rather than once the store saved one data update.
        A loaded backup is ready either way.
        """
        if (
            opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES
            and self.data_updater is not None
            and self.data_updater
            and not self._backup_loaded
        ):
            return (
                self.data_updater.data_sources_loaded and await self.policy_store.is_policy_ready()
            )
        return await self._is_ready()

    def _configure_api_routes(self, app: FastAPI) -> FastAPI:
        """Mounts the api routes on the app object."""
        authenticator = JWTAuthenticator(self.verifier)

        async def require_listener_token(
            claims: Annotated[JWTClaims, Depends(authenticator)],
        ) -> None:
            try:
                require_peer_type(authenticator, claims, PeerType.listener)
            except Unauthorized as e:
                logger.error(  # noqa: TRY400  # a refused caller, logged without a traceback
                    "Unauthorized update trigger: {err}", err=repr(e)
                )
                raise

        # Init api routers with required dependencies
        policy_router = init_policy_router(policy_updater=self.policy_updater or None)
        data_router = init_data_router(data_updater=self.data_updater or None)
        policy_store_router = init_policy_store_router(authenticator)
        callbacks_router = init_callbacks_api(authenticator, self._callbacks_register)
        connectivity_router = init_connectivity_router(client=self, authenticator=authenticator)

        # mount the api routes on the app object
        app.include_router(
            policy_router,
            tags=["Policy Updater"],
            dependencies=[Depends(require_listener_token)],
        )
        app.include_router(
            data_router,
            tags=["Data Updater"],
            dependencies=[Depends(require_listener_token)],
        )
        app.include_router(policy_store_router, tags=["Policy Store"])
        app.include_router(callbacks_router, tags=["Callbacks"])
        app.include_router(connectivity_router, tags=["OPAL Server Connectivity"])

        # top level routes (i.e: healthchecks)
        @app.get("/healthcheck", include_in_schema=False)
        @app.get("/", include_in_schema=False)
        @app.get("/healthy", include_in_schema=False)
        async def healthy() -> JSONResponse:
            """Returns 200 if the client is healthy.

            That is, if updates keep being successfully fetched from the server and applied to
            the policy store, AND the policy store is reachable (when the background liveness
            probe is enabled).
            """
            healthy = await self.policy_store.is_healthy()

            if healthy:
                return JSONResponse(
                    status_code=status.HTTP_200_OK,
                    content={"status": "ok", "online": True},
                )
            if self.offline_mode_enabled and (self._was_ready or await self._is_ready()):
                # Offline Mode is active. That is enabled, client is "ready" (data loaded) but not
                # "healthy" (latest updates failed). It stays so while an engine that restarted is
                # refilled: a liveness probe must not restart the client for that.
                # Open question: if updates were fetched from server, but storing them to OPA
                # wasn't successful, maybe we should return 503 even with offline mode enabled
                return JSONResponse(
                    status_code=status.HTTP_200_OK,
                    content={"status": "ok", "online": False},
                )
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "unavailable"},
            )

        @app.get("/ready", include_in_schema=False)
        async def ready() -> JSONResponse:
            """Returns 200 if the policy store is ready to serve requests.

            An engine that restarted is not, until its policy and data are loaded again: an
            inline one, or an OPA that the client watches for restarts.
            """
            if await self._answers_ready():
                return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ok"})
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "unavailable"},
            )

        return app

    def add_start_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Adds code that runs each time the client's app starts, once the client started.

        For code that embeds the client and adds its own routes to the client's app. Start hooks
        run in the order they were added, after the client launched its background tasks, which
        go on starting meanwhile: a hook does not wait for the policy store or the server. A
        hook that raises fails the app's start; the client stops then, and no stop hook runs.

        Use it instead of ``app.on_event("startup")``, which FastAPI deprecates. Handlers added
        that way, or with ``app.router.add_event_handler``, still run, after the start hooks.

        Args:
            hook: An async function without arguments.
        """
        self._start_hooks.append(hook)

    def add_stop_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Adds code that runs each time the client's app stops, while the client still runs.

        Stop hooks run in the order they were added, before the client stops, so they can still
        use it. Each one runs even if one before it raised; the client stops after them in any
        case, and the app's stop then fails with an ExceptionGroup of what they raised. They do
        not run when the app's start failed.

        Use it instead of ``app.on_event("shutdown")``, which FastAPI deprecates. Handlers added
        that way, or with ``app.router.add_event_handler``, still run, after the client stopped.

        Args:
            hook: An async function without arguments.
        """
        self._stop_hooks.append(hook)

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app: FastAPI) -> AsyncGenerator[None]:
        """The app's lifespan: the client runs while the app serves.

        FastAPI runs no startup or shutdown handler of an app that has a lifespan, and code that
        embeds the client adds its own to this app: the lifespan runs them, where the client's
        own handlers ran before.
        """
        if self._stop_requested.is_set():  # the app ran before, and its stop ended the updaters
            self._stop_requested.clear()
            self._reset_updaters()
        self._start_background_task(self.start_client_background_tasks())
        try:
            for hook in self._start_hooks:
                await hook()
            await _run_event_handlers(self.app.router.on_startup)
        except BaseException:
            # the app does not start: the client must not run on
            await self.stop_client_background_tasks()
            raise
        try:
            yield
        finally:
            try:
                await self._run_stop_hooks()
            finally:
                try:
                    await self.stop_client_background_tasks()
                finally:
                    await _run_event_handlers(self.app.router.on_shutdown)

    async def _run_stop_hooks(self) -> None:
        """Runs every stop hook, and raises what those that failed raised.

        Raises:
            ExceptionGroup: Of the exceptions that stop hooks raised.
        """
        errors: list[Exception] = []
        for hook in self._stop_hooks:
            try:
                await hook()
            except Exception as error:  # noqa: BLE001  # raised below, once the others ran
                errors.append(error)
        if errors:
            msg = "opal-client stop hooks failed"
            raise ExceptionGroup(msg, errors)

    def _start_background_task(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Runs the coroutine in a task the client keeps a reference to until it is done."""
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _run_or_delay_for_engine_runner(
        self, callback: Callable[[], Awaitable[None]]
    ) -> None:
        if self.engine_runner:
            # runs the callback after policy store is up
            self.engine_runner.register_process_initial_start_callbacks([callback])
            async with self.engine_runner:
                await self.engine_runner.wait_until_done()
            return

        # we do not run the policy store in the same container
        # therefore we can immediately run the callback
        await callback()

    async def start_client_background_tasks(self) -> None:
        """Launch OPAL client long-running tasks.

        - Policy Store runner (e.g: Opa Runner)
        - Policy Updater
        - Data Updater

        If there is a policy store to run, we wait until its up before launching dependent tasks.
        """
        if self.offline_mode_enabled:
            self._expect_refill()
        if self._startup_wait and not (
            self.opal_server_connectivity_disabled and Path(self.store_backup_path).is_file()  # noqa: ASYNC240  # a local check, inline
        ):
            await self._startup_wait()

        await self._run_or_delay_for_engine_runner(self.launch_policy_store_dependent_tasks)

    async def stop_client_background_tasks(self) -> None:
        """Stops all background tasks (as the app stops), in offline mode with a backup.

        The engine is stopped last: it still takes the updates that are being written, and the
        backup has them. The periodic backup ends before that, as it would ask an engine that is
        gone. One that is being written is given up, and the last backup stays as it is until the
        one of the stop replaces it.
        """
        logger.info("stopping background tasks...")
        self._stop_requested.set()

        # a refill now would go to updaters that stop
        if self._restart_watch is not None:
            await self._restart_watch.stop()

        # stop the policy store's background liveness probe, if any
        try:
            await self.policy_store.stop_liveness_probe()
        except Exception:
            logger.exception("error while stopping policy store liveness probe")

        # cancel pending enable task if any
        if self._enable_task and not self._enable_task.done():
            self._enable_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._enable_task
            self._enable_task = None

        if self._backup_task is not None:
            self._backup_task.cancel()
            await asyncio.gather(self._backup_task, return_exceptions=True)
            self._backup_task = None

        # stopping updater tasks (each updater runs a pub/sub client)
        logger.info("trying to shutdown DataUpdater and PolicyUpdater gracefully...")
        await self._finish_updates()

        # stopping opa runner
        if self.engine_runner:
            await self.engine_runner.stop()

        # what is left: a start or last updates that did not get to their end
        for task in self._background_tasks:
            task.cancel()
        await asyncio.gather(*self._background_tasks, return_exceptions=True)

    async def load_store_from_backup(self) -> bool:
        """Imports the backup file, if exists, to the policy store.

        Returns:
            Whether it was imported. An engine that restarted meanwhile lost a part of it, and
            gets it again once it is up.
        """
        restarts = self._engine_restarts
        try:
            if Path(self.store_backup_path).is_file():  # noqa: ASYNC240  # a local check, inline
                async with aiofiles.open(self.store_backup_path) as backup_file:
                    logger.info("importing policy store from backup file...")
                    await self.policy_store.full_import(backup_file)
                    logger.debug("import completed")
                    if self._engine_restarts == restarts:
                        self._backup_loaded = True
                        self._awaits_refill = False
                    return True
            logger.warning("policy store backup file wasn't found")
            await self._skip_backup(restarts)
        except Exception:
            logger.exception("failed to load backup data to policy store")
            self._expect_refill()
            if self.data_updater is not None and self.data_updater:
                # The data the updater brings is then all there is to wait for. With no updater,
                # nothing fills the engine.
                await self._skip_backup(restarts)
        return False

    async def backup_store(self) -> None:
        """Exports the policy store's data to a backup file.

        The last backup is kept while the engine has less than one whole policy: it started or
        restarted, and neither the backup nor the server's policy is in it yet, or it has only
        a part of the last commit.
        """
        try:
            async with self._backup_lock:
                if not self._may_back_up_the_engine():
                    logger.warning(
                        "not backing up the policy store, and keeping the last backup if there "
                        "is one: the policy engine does not have the whole policy and data yet"
                    )
                    return
                await self._replace_backup()
        except Exception:
            logger.exception("failed to backup policy store")

    async def _replace_backup(self) -> None:
        restarts = self._engine_restarts
        # os.path.dirname: Path.parent of a bare file name is "." where dirname is ""
        backup_dir = os.path.dirname(self.store_backup_path)  # noqa: PTH120  # see above
        await aiofiles.os.makedirs(backup_dir, exist_ok=True)
        tmp_backup_path = ""
        try:
            async with aiofiles.tempfile.NamedTemporaryFile(
                "w",
                delete=False,
                dir=backup_dir,
                suffix=".json.tmp",
            ) as backup_file:
                # A named temporary file's name is its path.
                tmp_backup_path = cast("str", backup_file.name)
                logger.debug("exporting policy store to backup file...")
                await self.policy_store.full_export(backup_file)
                logger.debug("export completed")

            if self._engine_restarts != restarts or not self._may_back_up_the_engine():
                logger.warning(
                    "keeping the last policy store backup: the policy engine restarted, or "
                    "its policy changed, while a new one was written"
                )
                return
            # Atomically replace the previous backup (only after the new one is ready)
            await aiofiles.os.replace(tmp_backup_path, self.store_backup_path)
        finally:
            # not there any more once it replaced the backup
            if tmp_backup_path:
                Path(tmp_backup_path).unlink(missing_ok=True)  # noqa: ASYNC240  # a local file

    async def periodically_backup_store(self) -> None:
        """Backs up the policy store every STORE_BACKUP_INTERVAL seconds, until it is cancelled."""
        # Backup store periodically
        while True:
            await asyncio.sleep(self.store_backup_interval)
            await self.backup_store()

    async def _start_updaters(self, *, shutdown_on_failure: bool = True) -> None:
        """Start policy and data updaters as tracked background tasks.

        Args:
            shutdown_on_failure: If True (default, used at startup), trigger
                SIGTERM on failure, unless it is a server URL that is not valid
                and the policy store has the backup. Then, and if False (used
                from runtime enable), revert to disconnected state and let the
                client continue serving.
        """
        if self.opal_server_connectivity_disabled:
            logger.debug("_start_updaters: skipping because OPAL server connectivity is disabled")
            return
        try:
            tasks = []
            if self.policy_updater is not None and self.policy_updater:
                tasks.append(asyncio.create_task(self.launch_policy_updater()))
            if self.data_updater is not None and self.data_updater:
                tasks.append(asyncio.create_task(self.launch_data_updater()))
            self._updater_tasks = tasks
            for task in asyncio.as_completed(tasks):
                await task
        except asyncio.CancelledError:
            self._cancel_unfinished(tasks)
            raise
        except Exception as error:
            self._cancel_unfinished(tasks)
            runs_on = not shutdown_on_failure
            if isinstance(error, InvalidURI):
                # a restart cannot help here, as it may after another failure
                runs_on = runs_on or self._backup_loaded
                logger.error(  # noqa: TRY400  # a wrong setting, which the message names
                    "The URL of the OPAL server is not valid: {reason}. OPAL_SERVER_URL has to "
                    "start with http:// or https://, and OPAL_SERVER_WS_URL and "
                    "OPAL_SERVER_PUBSUB_URL, when they are set, with ws:// or wss://",
                    reason=error.msg,
                )
            else:
                logger.exception("Failed to launch background task")
            if runs_on:
                logger.warning(
                    "The client runs on without the OPAL server: it serves what the policy store "
                    "has, and gets no updates"
                )
            else:
                self._trigger_shutdown()
            # the connectivity can be enabled again only once both updaters have stopped
            await asyncio.gather(*tasks, return_exceptions=True)
            if runs_on:
                self.opal_server_connectivity_disabled = True

    @staticmethod
    def _cancel_unfinished(tasks: list[asyncio.Task[None]]) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()

    def _reset_updaters(self) -> None:
        """Lets the updaters start again after they were stopped."""
        if self.policy_updater is not None and self.policy_updater:
            self.policy_updater.reset()
        if self.data_updater is not None and self.data_updater:
            self.data_updater.reset()

    async def _stop_updaters(self) -> None:
        """Stop running updaters and cancel their tasks."""
        tasks = []
        if self.data_updater is not None and self.data_updater:
            tasks.append(asyncio.create_task(self.data_updater.stop()))
        if self.policy_updater is not None and self.policy_updater:
            tasks.append(asyncio.create_task(self.policy_updater.stop()))
        try:
            await asyncio.gather(*tasks)
        except Exception:
            logger.exception("exception while shutting down updaters")

        for task in self._updater_tasks:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._updater_tasks = []

    async def _finish_updates(self) -> asyncio.Task[None]:
        """Stops the updaters, and in offline mode backs up what they stored.

        Returns:
            The task that does it. It is cancelled, but may not have ended yet, when it took
            longer than _LONGEST_LAST_WRITES_SECONDS, as with an engine that does not answer.
        """

        async def stop_and_back_up() -> None:
            await self._stop_updaters()
            if self.offline_mode_enabled:
                await self.backup_store()

        finishing = self._start_background_task(stop_and_back_up())
        _, late = await asyncio.wait({finishing}, timeout=_LONGEST_LAST_WRITES_SECONDS)
        if late:
            logger.warning(
                "The updates, reports and backup that were being written did not end within "
                "{seconds} seconds: cancelling them",
                seconds=_LONGEST_LAST_WRITES_SECONDS,
            )
            finishing.cancel()
        return finishing

    async def disable_opal_server_connectivity(self) -> bool:
        """Runtime disable: stop updaters, enter isolated mode.

        Returns:
            True if connectivity was disabled, False if it was already disabled.
        """
        async with self._connectivity_lock:
            if self.opal_server_connectivity_disabled:
                return False
            logger.warning("Disabling OPAL server connectivity at runtime")
            self.opal_server_connectivity_disabled = True
            if self._enable_task and not self._enable_task.done():
                self._enable_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._enable_task
                self._enable_task = None
            await asyncio.wait({await self._finish_updates()})
            return True

    async def enable_opal_server_connectivity(self) -> bool:
        """Runtime enable: restart updaters, trigger rehydration.

        Returns:
            True if connectivity was enabled, False if it was already enabled.
        """
        async with self._connectivity_lock:
            if not self.opal_server_connectivity_disabled:
                return False
            logger.warning("Enabling OPAL server connectivity at runtime")
            self.opal_server_connectivity_disabled = False
            self._reset_updaters()
            self._enable_task = asyncio.create_task(self._start_updaters(shutdown_on_failure=False))
            return True

    async def launch_policy_store_dependent_tasks(self) -> None:
        """Starts what needs the policy store up: the liveness probe, backups and the updaters."""
        try:
            await self.maybe_init_healthcheck_policy()
        except Exception:  # noqa: BLE001  # logged as critical, and the client shuts down
            logger.critical("healthcheck policy enabled but could not be initialized!")
            self._trigger_shutdown()
            return

        # Start the background liveness probe alongside the policy/data updater
        # tasks. At this point the engine runner (if any) has already confirmed
        # the policy store is up, but for external engines we have no such
        # guarantee — `start_liveness_probe` runs an initial probe synchronously
        # so the first reported reachability reflects reality, not the
        # optimistic default.
        try:
            await self.policy_store.start_liveness_probe()
        except Exception:
            # Non-fatal: keep booting, but warn loudly so operators know
            # /healthy will fall back to the transaction-only signal until
            # they intervene.
            logger.error(  # noqa: TRY400  # the next line logs the traceback
                "Policy store liveness probe failed to start; "
                "/healthy will not reflect engine reachability."
            )
            logger.exception("liveness probe start failure detail")

        if self._stop_requested.is_set():
            await self.policy_store.stop_liveness_probe()
            return

        if self.offline_mode_enabled:
            # Immediately attempt loading from backup (waiting for failure loading from server
            # would delay availability)
            imported = await self.load_store_from_backup()
            if self._stop_requested.is_set():
                return
            self._backup_task = self._start_background_task(self.periodically_backup_store())

            if self.opal_server_connectivity_disabled:
                if imported:
                    logger.warning(
                        "Offline mode: OPAL server connectivity disabled and backup loaded, "
                        "the client will not receive any updates and is in complete isolated mode"
                    )
                    return

                logger.warning(
                    "Offline mode: OPAL server connectivity disabled but a valid backup could not "
                    "be loaded, falling back to server connection"
                )
                self.opal_server_connectivity_disabled = False

        if self._restart_watch is not None:
            # before the first load, so that a restart while it runs is noticed
            await self._restart_watch.start()
            if self._stop_requested.is_set():
                await self._restart_watch.stop()
                return

        await self._start_updaters()

    async def maybe_init_healthcheck_policy(self) -> None:
        """This function only runs if OPA_HEALTH_CHECK_POLICY_ENABLED is true.

        Puts the healthcheck policy in opa cache and inits the
        transaction log used by the policy. If any action fails as the
        client starts, opal client will shutdown.
        """
        if not opal_client_config.OPA_HEALTH_CHECK_POLICY_ENABLED:
            return  # skip

        healthcheck_policy_relpath = opal_client_config.OPA_HEALTH_CHECK_POLICY_PATH

        here = Path(__file__).parent.absolute()
        healthcheck_policy_path = str(here / healthcheck_policy_relpath)
        if not Path(healthcheck_policy_path).exists():  # noqa: ASYNC240  # a small local file
            logger.error(
                "Critical: OPA health-check policy is enabled, but cannot find policy at {path}",
                path=healthcheck_policy_path,
            )
            msg = "OPA health check policy not found!"
            raise ValueError(msg)

        try:
            with Path(healthcheck_policy_path).open() as file:  # noqa: ASYNC230  # a small local file
                healthcheck_policy_code = file.read()
        except OSError as err:
            logger.error(  # noqa: TRY400  # re-raised: the caller logs and shuts down
                "Critical: Cannot read healthcheck policy: {err}", err=repr(err)
            )
            raise

        try:
            await self.policy_store.init_healthcheck_policy(
                policy_id=healthcheck_policy_relpath,
                policy_code=healthcheck_policy_code,
            )
        # what OPA refused is not made again, so it comes without a RetryError around it
        except (aiohttp.ClientError, RetryError, UnexpectedStatusError, OAuthTokenError) as err:
            logger.error(  # noqa: TRY400  # re-raised: the caller logs and shuts down
                "Failed to connect to OPA agent while init healthcheck policy -- {err}",
                err=describe_error(err),
            )
            raise

    def _trigger_shutdown(self) -> None:
        """This will send SIGTERM (Keyboard interrupt) to the worker.

        That makes uvicorn send "lifespan.shutdown" event to Starlette via the ASGI
        lifespan interface.

        The app's lifespan then stops the client (self.stop_client_background_tasks()),
        which gracefully shuts down the background processes, and only then is the worker
        terminated.
        """
        logger.info("triggering shutdown with SIGTERM...")
        os.kill(os.getpid(), signal.SIGTERM)

    async def launch_policy_updater(self) -> None:
        """Runs the policy updater, if any, until it is done."""
        if self.policy_updater is not None and self.policy_updater:
            async with self.policy_updater:
                await self.policy_updater.wait_until_done()

    async def launch_data_updater(self) -> None:
        """Runs the data updater, if any, until it is done."""
        if self.data_updater is not None and self.data_updater:
            async with self.data_updater:
                await self.data_updater.wait_until_done()
