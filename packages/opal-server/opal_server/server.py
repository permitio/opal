import asyncio
import logging
import os
import signal
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI
from opal_common.api_docs import add_api_docs_pages
from opal_common.authentication.deps import JWTAuthenticator, StaticBearerAuthenticator
from opal_common.authentication.revoked_token_ids import read_revoked_token_ids
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.startup_check import (
    SERVER_KEY_SETTINGS,
    refuse_to_start_on_auth_settings,
    refuse_to_start_on_public_key,
)
from opal_common.confi.confi import load_conf_if_none
from opal_common.config import opal_common_config
from opal_common.logger import configure_logs, logger
from opal_common.logging_utils.errors import describe_error
from opal_common.middleware import configure_middleware
from opal_common.monitoring import apm, metrics
from opal_common.synchronization.named_lock import NamedLock
from opal_common.topics.publisher import (
    PeriodicPublisher,
    ServerSideTopicPublisher,
    TopicPublisher,
)
from opal_server.config import opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.debug_stats import register_internal_stats_route
from opal_server.git_cli import remove_dead_key_dirs
from opal_server.health import (
    WorkerHealth,
    register_health_routes,
    running_leader_heartbeat,
)
from opal_server.loadlimiting import init_loadlimit_router
from opal_server.loop_watchdog import LoopWatchdog
from opal_server.metrics_setup import configure_server_metrics
from opal_server.middleware import configure_request_body_limit
from opal_server.policy.bundles.api import (
    PolicyPullAsker,
    refuse_scoped_and_listener_tokens,
)
from opal_server.policy.bundles.api import router as bundles_router
from opal_server.policy.watcher.factory import setup_watcher_task
from opal_server.policy.webhook.api import init_git_webhook_router
from opal_server.publisher import setup_broadcaster_keepalive_task
from opal_server.pubsub import PubSub
from opal_server.redis_utils import RedisDB
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.last_policy import note_start_from_disk
from opal_server.scopes.loader import load_scopes
from opal_server.scopes.missing_scope import MissingScopeMode, missing_scope_mode
from opal_server.scopes.policy_copies import PolicyCopies
from opal_server.scopes.purge import subscribe_worker_purge_handler
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_changes import SourceChanges
from opal_server.scopes.source_url import allowed_hosts
from opal_server.scopes.token_cutoffs import TokenCutoffs
from opal_server.security.api import init_security_router
from opal_server.security.jwks import JwksStaticEndpoint
from opal_server.startup_checks import (
    check_scopes_settings,
    check_webhook_secret,
    refuse_to_start_on_policy_repo_ssh,
)
from opal_server.statistics import OpalStatistics, init_statistics_router

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi_websocket_pubsub.event_broadcaster import EventBroadcasterContextManager
    from opal_common.schemas.data import ServerDataSourceConfig
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

# Upper bound on the shutdown drain of the DELETE floor's clone purges. Same
# rationale and same order of magnitude as the watcher's _PURGE_DRAIN_TIMEOUT:
# stop() runs while k8s's terminationGracePeriodSeconds (30s default) is
# counting down, so blocking longer just converts a clean exit into a SIGKILL.
_SCOPES_DRAIN_TIMEOUT = 5.0

# How long a worker whose broadcaster gave up waits for its clients to be closed with
# 1013 before it restarts anyway: the libraries close them all at once, and give each
# close 10 seconds (fastapi_websocket_pubsub's CLOSE_TIMEOUT).
_GIVE_UP_CLOSE_WAIT_SECONDS = 11.0
# How often it looks whether they are closed.
_GIVE_UP_CLOSE_POLL_SECONDS = 0.05
# The shortest time between two restarts of a worker whose broadcaster gives up, counted
# from when the worker began reading the backbone. A restart costs a worker's start and a
# reconnect and reload of each of its clients, far more than an attempt to reach the
# backbone, so this does not get shorter with BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS. A
# longer value of that setting takes its place.
_GIVE_UP_RESTART_INTERVAL_SECONDS = 30.0

# Parent of every stdlib logger fastapi_websocket_rpc and fastapi_websocket_pubsub
# create (e.g. ``fastapi_ws_rpc.RPC_CHANNEL``, ``fastapi_ws_rpc.pubsub.EventNotifier``).
RPC_LIBRARY_LOGGER_NAME = "fastapi_ws_rpc"


def configure_rpc_library_logs() -> None:
    """Apply OPAL_NO_RPC_LOGS to the RPC/pub-sub libraries' loggers.

    At DEBUG those libraries log every RPC message they handle, including
    the published payload (e.g. a DataUpdate's fetcher config headers), and
    configure_logs() forwards stdlib records to loguru at any level. When
    NO_RPC_LOGS is on, their loggers are raised to INFO; their INFO and
    above records are connection lifecycle events and carry no payloads.

    This covers the libraries' default (stdlib) logging mode. With
    ``WS_RPC_LOGGING=LOGURU`` they log through loguru directly and are not
    affected.
    """
    if opal_server_config.NO_RPC_LOGS:
        logging.getLogger(RPC_LIBRARY_LOGGER_NAME).setLevel(logging.INFO)


async def _cancelled(task: asyncio.Task[None]) -> None:
    """Cancel ``task``, and wait until it ended."""
    task.cancel()
    await asyncio.wait({task})


def _log_statistics_failure(task: asyncio.Task[None]) -> None:
    """Log why the task that starts the statistics failed.

    Nothing awaits the task, and asyncio reports a failure only once the task is
    freed, which the server, holding it, puts off until the process ends.
    """
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.opt(exception=error).error(
            "The statistics of this worker could not start, and stay incomplete until it "
            "restarts: {err}",
            err=describe_error(error),
        )


def _redirects_missing_scopes() -> bool:
    """Whether ``GET /scopes/{scope_id}/data`` redirects for a scope that is not stored.

    It redirects to the external data config source, with the caller's token in the URL.
    """
    return (
        bool(opal_server_config.DATA_CONFIG_SOURCES.external_source_url)
        and not opal_server_config.DATA_CONFIG_EXTERNAL_SOURCE_FETCH
        and not opal_server_config.SCOPES_MISSING_SCOPE_DATA_NOT_FOUND
        and missing_scope_mode() is not MissingScopeMode.not_found
    )


class OpalServer:
    """The OPAL server: its FastAPI app, its pub/sub endpoint and its background tasks.

    The server can run in multiple workers (by gunicorn or uvicorn).

    Every worker of the server launches the following internal components:
        publisher (PubSubClient): a client that is used to publish updates to the client.
        data_update_publisher (DataUpdatePublisher): a specialized publisher for data updates.

    Besides the components above, the works are also deciding among themselves
    on a *leader* worker (the first worker to obtain a file-lock) that also
    launches the following internal components:

        watcher (PolicyWatcherTask): run by the leader, monitors the policy git repository
        by polling on it or by being triggered by the callback subscribed on the "webhook"
        topic. upon being triggered, will detect updates to the policy (new commits) and
        will update the opal client via pubsub.
    """

    def __init__(
        self,
        *,
        init_policy_watcher: bool | None = None,
        policy_remote_url: str | None = None,  # noqa: ARG002  # kept for callers that pass it
        init_publisher: bool | None = None,
        data_sources_config: ServerDataSourceConfig | None = None,
        broadcaster_uri: str | None = None,
        signer: JWTSigner | None = None,
        enable_jwks_endpoint: bool = True,
        jwks_url: str | None = None,
        jwks_static_dir: str | None = None,
        master_token: str | None = None,
        loadlimit_notation: str | None = None,
        loadlimit_per_token_notation: str | None = None,
    ) -> None:
        """Create the server and its app, from these arguments or the settings.

        Args:
            init_policy_watcher (bool, optional): whether the leader worker runs the
                policy watcher. Defaults to REPO_WATCHER_ENABLED.
            policy_remote_url (str, optional): the url of the repo watched by policy
                watcher. Not read: the watcher reads POLICY_REPO_URL.
            init_publisher (bool, optional): whether or not to launch a publisher pub/sub client.
                this publisher is used by the server processes to publish data to the client.
                Defaults to PUBLISHER_ENABLED.
            data_sources_config (ServerDataSourceConfig, optional): base data configuration,
                that opal clients should get the data from. Defaults to DATA_CONFIG_SOURCES.
            broadcaster_uri (str, optional): Which server/medium should the PubSub use for
                broadcasting. Defaults to BROADCAST_URI. With neither, or a blank one, there
                is no broadcasting.
            signer (JWTSigner, optional): signs and verifies the tokens. Defaults to one
                the AUTH_* settings give.
            enable_jwks_endpoint (bool): whether the app serves the signer's JWKS.
            jwks_url (str, optional): the route of the JWKS. Defaults to AUTH_JWKS_URL.
            jwks_static_dir (str, optional): the directory the JWKS file is written to.
                Defaults to AUTH_JWKS_STATIC_DIR.
            master_token (str, optional): the token POST /token takes. Defaults to
                AUTH_MASTER_TOKEN.
            loadlimit_notation (str, optional): The rate limit of GET /loadlimit, which
                opal-client with WAIT_ON_SERVER_LOAD asks before it connects, in `limits`
                notation (e.g. '10 per second'). Defaults to CLIENT_LOAD_LIMIT_NOTATION;
                with neither, the route is not limited. /ws is never limited.
            loadlimit_per_token_notation (str, optional): The rate limit of GET
                /loadlimit for each token, checked before loadlimit_notation, in the
                same notation. Defaults to CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION; with
                neither, or with authentication off, there is no per-token limit.
        """
        # load defaults
        init_publisher: bool = load_conf_if_none(
            init_publisher, opal_server_config.PUBLISHER_ENABLED
        )
        broadcaster_uri = load_conf_if_none(broadcaster_uri, opal_server_config.BROADCAST_URI)
        jwks_url: str = load_conf_if_none(jwks_url, opal_server_config.AUTH_JWKS_URL)
        jwks_static_dir: str = load_conf_if_none(
            jwks_static_dir, opal_server_config.AUTH_JWKS_STATIC_DIR
        )
        master_token = load_conf_if_none(master_token, opal_server_config.AUTH_MASTER_TOKEN)
        self._init_policy_watcher: bool = load_conf_if_none(
            init_policy_watcher, opal_server_config.REPO_WATCHER_ENABLED
        )
        self.loadlimit_notation: str | None = load_conf_if_none(
            loadlimit_notation, opal_server_config.CLIENT_LOAD_LIMIT_NOTATION
        )
        self.loadlimit_per_token_notation: str | None = load_conf_if_none(
            loadlimit_per_token_notation,
            opal_server_config.CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION,
        )

        self._configure_monitoring()
        # Once logging is configured, so that what they log never goes out
        # through loguru's default handler (no gunicorn master configured it
        # when uvicorn runs the server on its own).
        if signer is None:
            refuse_to_start_on_auth_settings(SERVER_KEY_SETTINGS)
            refuse_to_start_on_public_key()
        check_scopes_settings()
        refuse_to_start_on_policy_repo_ssh(init_policy_watcher=self._init_policy_watcher)
        if opal_server_config.SCOPES:
            self._prepare_for_git()
        metrics.increment("startup")

        self.data_sources_config: ServerDataSourceConfig = (
            data_sources_config
            if data_sources_config is not None
            else opal_server_config.DATA_CONFIG_SOURCES
        )

        self.broadcaster_uri = broadcaster_uri
        self.master_token = master_token

        self.signer = signer if signer is not None else self._signer_from_settings()
        self._log_auth_mode()

        self.jwks_endpoint: JwksStaticEndpoint | None = (
            JwksStaticEndpoint(
                signer=self.signer, jwks_url=jwks_url, jwks_static_dir=jwks_static_dir
            )
            if enable_jwks_endpoint
            else None
        )

        check_webhook_secret()
        if opal_server_config.DATA_UPDATE_MAX_BYTES <= 0:
            logger.warning(
                "OPAL_DATA_UPDATE_MAX_BYTES is off: a data update of any size is "
                "published, and a client whose websocket limit it exceeds drops its "
                "connection and reloads all its data. Unset it (983040 by default) "
                "when clients keep opal-client's default 1 MiB limit "
                "(OPAL_PUBSUB_MAX_MESSAGE_BYTES), or set it to their limit less 64 KiB."
            )

        self.pubsub = PubSub(signer=self.signer, broadcaster_uri=broadcaster_uri)
        self._wire_broadcaster_give_up()

        self.publisher: TopicPublisher | None = None
        self.broadcast_keepalive: PeriodicPublisher | None = None
        if init_publisher:
            self.publisher = ServerSideTopicPublisher(self.pubsub.endpoint)

            if (
                opal_server_config.BROADCAST_KEEPALIVE_INTERVAL > 0
                and self.pubsub.broadcaster is not None
            ):
                self.broadcast_keepalive = setup_broadcaster_keepalive_task(
                    self.publisher,
                    time_interval=opal_server_config.BROADCAST_KEEPALIVE_INTERVAL,
                    topic=opal_server_config.BROADCAST_KEEPALIVE_TOPIC,
                )

        self.opal_statistics: OpalStatistics | None = (
            OpalStatistics(self.pubsub.endpoint, self.pubsub.worker_id)
            if opal_common_config.STATISTICS_ENABLED
            else None
        )

        # A worker's backbone READER (EventBroadcaster listening context) is
        # otherwise only entered while a WebSocket client is connected to that
        # worker: server-side subscriptions on a worker with zero clients hear
        # nothing from the fleet. Two features need every worker listening for
        # its own sake, not its clients':
        #   - statistics: workers synchronise their own view over the backbone
        #   - scopes: the fleet purge broadcast (scopes/purge.py) must reach
        #     EVERY worker so it drops its GitPolicyFetcher caches for a
        #     deleted/repointed source. With ~23 WS conns over 16 workers, 5
        #     of 8 workers per pod never received a single purge and kept
        #     stale repo_locks entries for the life of the process.
        # So the "global" listening context is held whenever either is on and a
        # broadcaster exists (single-process deployments have nothing to read).
        self.broadcast_listening_context: EventBroadcasterContextManager | None = None
        wants_reader_for_scopes = self._arm_listening_context()

        self.watcher: BasePolicyWatcherTask | None = None
        self.leadership_lock: NamedLock | None = None

        # Only in scopes mode, like the task that keeps this worker's copy current.
        self._token_cutoffs: TokenCutoffs | None = None
        self._token_cutoffs_task: asyncio.Task[None] | None = None
        if opal_server_config.SCOPES:
            self._connect_scopes()

        # Set BEFORE _init_fast_api_app(): _configure_api_routes assigns it,
        # and it must exist even when SCOPES is off (shutdown reads it).
        self._scopes_service: ScopesService | None = None

        # Started with the background tasks of each worker, stopped at shutdown.
        self._loop_watchdog = LoopWatchdog(opal_server_config.EVENT_LOOP_STALL_DUMP_SECONDS)
        # The background tasks and the statistics run, once started: held, so
        # that neither is collected while it runs.
        self._task: asyncio.Task[None] | None = None
        self._statistics_task: asyncio.Task[None] | None = None

        # What the health routes read; the background task fills in the rest.
        self.health = WorkerHealth(
            expects_scopes_leader=bool(opal_server_config.SCOPES)
            and bool(self._init_policy_watcher)
            and self.publisher is not None,
            expects_backbone_subscription=wants_reader_for_scopes and self.publisher is not None,
        )

        # init fastapi app
        self.app: FastAPI = self._init_fast_api_app()

    @staticmethod
    def _prepare_for_git() -> None:
        """Do what comes before any git of a scopes worker."""
        # SSH key files of a worker that died (SIGKILL, an OOM kill) before
        # it could remove them; the pre-fork preload sweeps them too.
        remove_dead_key_dirs()
        # Changes nothing where the pre-fork preload noted it. Not left to the
        # watcher's start: that listens for requests to sync a scope first.
        note_start_from_disk()

    @staticmethod
    def _signer_from_settings() -> JWTSigner:
        """The token signer the AUTH_* settings give."""
        revoked_token_ids = read_revoked_token_ids(opal_server_config.AUTH_REVOKED_TOKEN_IDS)
        return JWTSigner(
            private_key=opal_server_config.AUTH_PRIVATE_KEY,
            public_key=opal_common_config.AUTH_PUBLIC_KEY,
            algorithm=opal_common_config.AUTH_JWT_ALGORITHM,
            audience=opal_common_config.AUTH_JWT_AUDIENCE,
            issuer=opal_common_config.AUTH_JWT_ISSUER,
            require_exp=opal_server_config.AUTH_REQUIRE_EXP,
            revoked_token_ids=revoked_token_ids,
            signing_kid=opal_common_config.AUTH_SIGNING_KID,
            verification_keys=opal_common_config.AUTH_VERIFICATION_KEYS,
        )

    def _log_auth_mode(self) -> None:
        """Log whether the server verifies tokens, and what weakens the verification."""
        if self.signer.enabled:
            logger.info(
                "OPAL is running in secure mode - will verify API requests with JWT tokens."
            )
            if not self.signer.requires_exp:
                logger.warning(
                    "Tokens without an exp claim are accepted: such a token never "
                    "expires. Tokens from POST /token always carry one; to refuse "
                    "tokens without it, set OPAL_AUTH_REQUIRE_EXP=true or leave it "
                    "unset (on by default)."
                )
            if self.master_token in (None, ""):
                logger.warning(
                    "OPAL_AUTH_MASTER_TOKEN is not set: POST /token will refuse every "
                    "request. Set OPAL_AUTH_MASTER_TOKEN to a random secret to issue "
                    "tokens through the server."
                )
        else:
            logger.warning(
                "Authentication is off: OPAL_AUTH_PUBLIC_KEY is not set and "
                "OPAL_AUTH_DISABLED=true, so every route and /ws take requests "
                "without a token. To require tokens, unset OPAL_AUTH_DISABLED, set "
                "OPAL_AUTH_PUBLIC_KEY and OPAL_AUTH_PRIVATE_KEY, and give each "
                "opal-client the public key too, which protects its own API."
            )
            if not opal_server_config.WS_ALLOWED_ORIGINS:
                logger.warning(
                    "Authentication is off and OPAL_WS_ALLOWED_ORIGINS is empty: a "
                    "browser lets any web page it opens connect to /ws and publish "
                    "updates to every client. Set OPAL_WS_ALLOWED_ORIGINS to the web "
                    "origins that may open /ws; opal-client sends no Origin and is "
                    "not affected."
                )

    def _arm_listening_context(self) -> bool:
        """Set this worker's broadcast listening context when it needs a reader of its own.

        Entering it never waits long nor raises when the backbone is down: the library's
        reader keeps trying in the background.

        Returns:
            Whether scopes mode holds the context for this worker's backbone subscription.
        """
        broadcaster = self.pubsub.broadcaster
        if broadcaster is None:
            return False
        wants_reader_for_scopes = bool(opal_server_config.SCOPES)
        if opal_common_config.STATISTICS_ENABLED or wants_reader_for_scopes:
            self.broadcast_listening_context = broadcaster.get_listening_context()
        return wants_reader_for_scopes

    def _connect_scopes(self) -> None:
        """Connect to the scopes repository, and warn of the scopes settings that need it."""
        self._redis_db = RedisDB(opal_server_config.REDIS_URL)
        self._scopes = ScopeRepository(self._redis_db)
        self._token_cutoffs = TokenCutoffs(
            self._redis_db, on_change=self.pubsub.close_refused_peers
        )
        self.signer.set_cutoff_check(self._token_cutoffs.refuses)
        logger.info("OPAL Scopes: server is connected to scopes repository")
        if opal_server_config.SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES and allowed_hosts() is None:
            logger.warning(
                "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES is on and "
                "OPAL_SCOPES_GIT_ALLOWED_HOSTS is empty: a scope's source may be "
                "on any host the server can reach, private addresses included "
                "(10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fc00::/7), so "
                "whoever can write a scope can have the server connect to any "
                "of them. Set OPAL_SCOPES_GIT_ALLOWED_HOSTS to the hosts of your "
                "git servers when scope writers are not fully trusted."
            )
        if self.signer.enabled and _redirects_missing_scopes():
            logger.warning(
                "OPAL_DATA_CONFIG_SOURCES has an external_source_url: a client that asks for "
                "the data of a scope that is not stored is redirected there with its token in "
                "the URL, where proxy and access logs record it. Set "
                "OPAL_SCOPES_MISSING_SCOPE_DATA_NOT_FOUND=true or "
                "OPAL_SCOPES_MISSING_SCOPE=not_found to answer 404 instead, or "
                "OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=true to have the server fetch the "
                "config itself, with the token in a header."
            )
        if not self._init_policy_watcher:
            # The flag's name reads as "single-repo watcher", but in scopes
            # mode it gates setup_watcher_task() -> ScopesPolicyWatcherTask:
            # the periodic sync_scopes pass, the leader's post-leadership
            # sync-all and the fleet purger. It does NOT gate the gunicorn
            # master's pre-fork preload (gunicorn_conf.py when_ready ->
            # preload_scopes), which clones/fetches every registered scope
            # on every boot regardless - the flag cannot mean "no git
            # activity", only "no ongoing sync". With it off the leader
            # parks on the keepalive forever and the pods still report
            # Ready. A WARNING rather than a hard refusal: an existing
            # deployment must not stop booting on upgrade over a flag it may
            # have set deliberately (e.g. a read-only replica behind another
            # OPAL that does the syncing).
            logger.warning(
                "OPAL_REPO_WATCHER_ENABLED is off while OPAL_SCOPES is on: the "
                "leader worker will never SYNC or PURGE scopes (no periodic "
                "sync_scopes pass, no post-leadership sync-all, no fleet "
                "purge, no orphan sweep). NOTE the gunicorn master's PRE-FORK "
                "PRELOAD still "
                "clones/fetches every registered scope on every boot - this "
                "flag does not gate it, so git traffic and clone-tree growth "
                "at boot are expected regardless. If ongoing sync is "
                "intended, set OPAL_REPO_WATCHER_ENABLED=true."
            )

    def _init_fast_api_app(self) -> FastAPI:
        """Inits the fastapi app object.

        With ``API_DOCS_ENABLED`` off, the app serves no ``/docs``,
        ``/redoc`` or ``/openapi.json``.
        """
        docs_enabled = opal_server_config.API_DOCS_ENABLED
        app = FastAPI(
            title="Opal Server",
            description="OPAL is an administration layer for Open Policy Agent (OPA), detecting "
            "changes to both policy and data and pushing live updates to your agents. The opal "
            "server creates a pub/sub channel clients can subscribe to (i.e: acts as coordinator). "
            "The server also tracks a git repository (via webhook) for updates to policy (or "
            "static data) and accepts continuous data update notifications via REST api, which are "
            "then pushed to clients.",
            version="0.1.0",
            docs_url=None,
            redoc_url=None,
            openapi_url="/openapi.json" if docs_enabled else None,
            lifespan=self._lifespan,
        )
        add_api_docs_pages(app)

        configure_request_body_limit(app, opal_server_config.MAX_REQUEST_BODY_BYTES)
        # configure_middleware adds CORS after the body limit, so CORS wraps it
        # and a refused request's answer carries the CORS headers too.
        configure_middleware(app)
        self._configure_api_routes(app)

        return app

    def _configure_monitoring(self) -> None:
        configure_logs()
        configure_rpc_library_logs()

        apm.configure_apm(opal_server_config.ENABLE_DATADOG_APM, "opal-server")

        configure_server_metrics()

    def _configure_api_routes(self, app: FastAPI) -> FastAPI:
        """Mounts the api routes on the app object."""
        authenticator = JWTAuthenticator(self.signer)

        data_update_publisher: DataUpdatePublisher | None = None
        if self.publisher is not None:
            data_update_publisher = DataUpdatePublisher(self.publisher)

        # Init api routers with required dependencies
        data_updates_router = init_data_updates_router(
            data_update_publisher, self.data_sources_config, authenticator
        )
        webhook_router = init_git_webhook_router(self.pubsub.endpoint, authenticator)
        security_router = init_security_router(
            self.signer, StaticBearerAuthenticator(self.master_token)
        )
        statistics_router = init_statistics_router(self.opal_statistics, authenticator)
        loadlimit_router = init_loadlimit_router(
            self.loadlimit_notation,
            authenticator,
            per_token_notation=self.loadlimit_per_token_notation,
        )

        # GET /policy asks for a pull on the webhook's own topic, for a client
        # that holds a commit this server's clone has not reached.
        app.state.policy_pull = PolicyPullAsker(self._ask_repo_watchers_to_pull)

        # mount the api routes on the app object
        app.include_router(
            bundles_router,
            tags=["Bundle Server"],
            dependencies=[Depends(refuse_scoped_and_listener_tokens(authenticator))],
        )
        app.include_router(data_updates_router, tags=["Data Updates"])
        app.include_router(webhook_router, tags=["Github Webhook"])
        app.include_router(security_router, tags=["Security"])
        app.include_router(self.pubsub.pubsub_router, tags=["Pub/Sub"])
        app.include_router(
            self.pubsub.api_router,
            tags=["Pub/Sub"],
            dependencies=[Depends(authenticator)],
        )
        app.include_router(
            statistics_router,
            tags=["Server Statistics"],
            dependencies=[Depends(authenticator)],
        )
        app.include_router(
            loadlimit_router,
            tags=["Client Load Limiting"],
        )

        if opal_server_config.SCOPES:
            source_changes = SourceChanges(self._redis_db)
            scopes_service = ScopesService(
                base_dir=Path(opal_server_config.BASE_DIR),
                scopes=self._scopes,
                pubsub_endpoint=self.pubsub.endpoint,
                source_changes=source_changes,
            )
            # Held so shutdown can drain it. THIS is the instance DELETE runs on
            # (api.py -> scopes_service.delete_scope), so this is the one whose
            # _local_purges accumulates the backgrounded clone-dir purges. The
            # watcher builds its own separate ScopesService and only ever syncs
            # with it — draining that one drains an empty set. The watcher is
            # also leader-only, and a DELETE usually lands on a non-leader, so
            # it could not be the drain point even if it shared the object.
            self._scopes_service = scopes_service
            app.include_router(
                init_scope_router(
                    self._scopes,
                    authenticator,
                    self.pubsub.endpoint,
                    scopes_service,
                    token_cutoffs=self._token_cutoffs,
                    source_changes=source_changes,
                    policy_copies=PolicyCopies.if_on(self._scopes, scopes_service),
                ),
                tags=["Scopes"],
                prefix="/scopes",
            )

        if self.jwks_endpoint is not None:
            # mount jwts (static) route
            self.jwks_endpoint.configure_app(app)

        # top level routes (i.e: healthchecks)
        @app.get("/", include_in_schema=False, response_model=None)
        def root() -> dict[str, str]:
            # Liveness / process-up: trivially ok as long as the process serves.
            return {"status": "ok"}

        register_health_routes(app, self)

        register_internal_stats_route(
            app,
            enabled=opal_server_config.DEBUG_INTERNAL_STATS,
            authenticator=authenticator,
        )

        return app

    async def _ask_repo_watchers_to_pull(self) -> None:
        """Publish POLICY_REPO_WEBHOOK_TOPIC, as a push webhook does.

        The leader's repo watcher pulls the policy repo, and, through the
        broadcaster, every other server's leader's.
        """
        await self.pubsub.endpoint.publish(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC)

    @asynccontextmanager
    async def _lifespan(self, _app: FastAPI) -> AsyncGenerator[None]:
        """The app's lifespan: the server's long running tasks run while it serves.

        On app startup we launch our long running processes (async tasks)
        on the event loop. On app shutdown, whether the app stops cleanly or
        on an error, we stop these long running tasks. The worker takes no
        request before it looked for the scopes' token cutoffs.
        """
        logger.info("*** OPAL Server Startup ***")

        try:
            self._loop_watchdog.start()
            self._task = asyncio.create_task(self.start_server_background_tasks())

        except Exception as error:
            logger.critical("Exception while starting OPAL")
            traceback.print_exc()

            raise SystemExit(1) from error

        try:
            await self._start_token_cutoffs()
            yield
        finally:
            logger.info("triggered shutdown event")
            try:
                await self.stop_server_background_tasks()
            finally:
                await self._loop_watchdog.stop()

    async def _start_token_cutoffs(self) -> None:
        """Read the scopes' token cutoffs, and start the task that keeps them as they are stored.

        In scopes mode, on every worker. With authentication off there is no token to refuse.
        """
        if self._token_cutoffs is None or not self.signer.enabled:
            return
        await self._token_cutoffs.first_look()
        self._token_cutoffs_task = asyncio.create_task(self._token_cutoffs.run())

    async def start_server_background_tasks(self) -> None:
        """Starts the background processes (as asyncio tasks) if such are configured.

        all workers will start these tasks:
        - publisher: a client that is used to publish updates to the client.

        only the leader worker (first to obtain leadership lock) will start these tasks:
        - (repo) watcher: monitors the policy git repository for changes.
        """
        if self.publisher is not None:
            async with self.publisher:
                if self.broadcast_listening_context is not None:
                    await self._start_listening(self.broadcast_listening_context)
                if self.opal_statistics is not None:
                    if self.pubsub.broadcaster is not None:
                        self.pubsub.broadcaster.on_reconnect(self.opal_statistics.sync_after_gap)
                    self._statistics_task = asyncio.create_task(self.opal_statistics.run())
                    self._statistics_task.add_done_callback(_log_statistics_failure)
                    self.pubsub.endpoint.notifier.register_unsubscribe_event(
                        self.opal_statistics.remove_client
                    )

                if opal_server_config.SCOPES:
                    # Every worker (leader or not) must drop its in-memory
                    # GitPolicyFetcher caches when a scope is deleted/repointed
                    # anywhere in the fleet. Subscribed before the leadership
                    # lock on purpose: non-leaders block on that lock forever.
                    await subscribe_worker_purge_handler(self.pubsub.endpoint)

                # Started: what follows waits for the leadership lock.
                self.health.started_at = time.time()

                # We want only one worker to run repo watchers
                # (otherwise for each new commit, we will publish multiple updates via pub/sub).
                # leadership is determined by the first worker to obtain a lock
                self.leadership_lock = NamedLock(opal_server_config.LEADER_LOCK_FILE_PATH)
                # The heartbeat starts with the lock, before load_scopes reads
                # Redis: liveness never waits on Redis or git.
                async with (
                    self.leadership_lock,
                    running_leader_heartbeat(enabled=self.health.expects_scopes_leader),
                ):
                    # only one worker gets here, the others block. in case the leader worker
                    # is terminated, another one will obtain the lock and become leader.
                    logger.info(
                        "leadership lock acquired, leader pid: {pid}",
                        pid=os.getpid(),
                    )

                    if opal_server_config.SCOPES:
                        await load_scopes(self._scopes)

                    if self.broadcast_keepalive is not None:
                        self.broadcast_keepalive.start()

                    await self._run_policy_watcher(self.publisher)

                if self.broadcast_listening_context is not None:
                    # __aexit__(exc_type, exc, tb): the real
                    # EventBroadcasterContextManager has no defaults, and a
                    # TypeError here (in an un-awaited background task) leaves
                    # _listen_count at 1 and the reader never cancelled.
                    await self.broadcast_listening_context.__aexit__(None, None, None)
                    logger.info("stopped listening on the broadcast channel on this worker")
        else:
            # Nothing else starts on a worker with no publisher.
            self.health.started_at = time.time()

    async def _run_policy_watcher(self, publisher: TopicPublisher) -> None:
        """Run the leader's policy watcher until it stops, or wait if there is none to run.

        Args:
            publisher: What the watcher tells the clients of an update with.
        """
        if self._init_policy_watcher:
            self.watcher = setup_watcher_task(publisher, self.pubsub.endpoint)
        if self.watcher is not None:
            # running the watcher, and waiting until it stops (until
            # self.watcher.signal_stop() is called)
            async with self.watcher:
                await self.watcher.wait_until_should_stop()

                # Worker should restart when watcher stops
                self._graceful_shutdown()
        elif self.broadcast_keepalive is not None:
            # Wait on keepalive instead to keep leadership lock acquired
            await self.broadcast_keepalive.wait_until_done()

    async def stop_server_background_tasks(self) -> None:
        """Stop this worker's background tasks, and wait for them to end."""
        logger.info("stopping background tasks...")

        tasks: list[asyncio.Task[None]] = []

        if self._scopes_service is not None:
            # Bounded: a floor task's first act is to take lock_source, which a
            # sync can hold across a whole clone/fetch. Unbounded here would
            # hang shutdown; abandoning is the same outcome as not draining at
            # all, so the timeout is the safe direction.
            tasks.append(asyncio.create_task(self._drain_scopes_service(self._scopes_service)))

        if self.watcher is not None:
            tasks.append(asyncio.create_task(self.watcher.stop()))
        if self.publisher is not None:
            tasks.append(asyncio.create_task(self.publisher.stop()))
        if self.broadcast_keepalive is not None:
            tasks.append(asyncio.create_task(self.broadcast_keepalive.stop()))
        if self.opal_statistics is not None:
            tasks.append(asyncio.create_task(self.opal_statistics.stop()))
        if self._token_cutoffs_task is not None:
            tasks.append(asyncio.create_task(_cancelled(self._token_cutoffs_task)))

        try:
            await asyncio.gather(*tasks)
        except Exception:
            logger.exception("exception while shutting down background tasks")

    @staticmethod
    async def _drain_scopes_service(service: ScopesService) -> None:
        """Await the DELETE floor's backgrounded clone-dir purges, bounded.

        Without this, a DELETE that returns 204 followed by SIGTERM loses its
        floor: the task is detached, nothing else references it, and the clone
        dir it was about to remove survives until the orphan sweep reclaims it.
        Master removed the dir inline, before returning 204, so an undrained
        floor is a regression against the merge base rather than merely a
        missing improvement. The wait is bounded by _SCOPES_DRAIN_TIMEOUT.

        Args:
            service: The ScopesService that DELETE runs on.
        """
        timeout = _SCOPES_DRAIN_TIMEOUT
        try:
            await asyncio.wait_for(service.stop(), timeout=timeout)
        except TimeoutError:
            logger.warning(
                "Abandoned in-flight scope clone purges at shutdown after "
                "{timeout}s; their clone dirs stay on disk until the orphan "
                "sweep reclaims them (OPAL_SCOPES_ORPHAN_SWEEP_INTERVAL)",
                timeout=timeout,
            )
        except Exception:
            logger.exception("Failed to drain scope clone purges at shutdown")

    async def _start_listening(self, context: EventBroadcasterContextManager) -> None:
        """Enter this worker's broadcast listening context.

        Args:
            context: The context, ``self.broadcast_listening_context``.
        """
        # Entered ONCE per worker, whatever the reason(s) it exists for
        # (statistics and/or scopes — see _arm_listening_context). Entering it twice
        # would double the listener count and leak a reader on exit.
        logger.info(
            "listening on the broadcast channel on this worker "
            "(statistics={stats}, scopes={scopes})",
            stats=self.opal_statistics is not None,
            scopes=bool(opal_server_config.SCOPES),
        )
        self._backbone_reading_since = time.monotonic()
        await context.__aenter__()
        self.health.backbone_subscribed = True

    def _wire_broadcaster_give_up(self) -> None:
        """Graceful-restart the worker when the broadcaster gives up reconnecting.

        It gives up after ``BROADCAST_RECONNECT_MAX_RETRIES`` failed attempts in a row (0, the
        default, never gives up). Its reader then ends, which closes every client with 1013,
        and nothing reads the backbone on this worker any more: a new worker starts over.

        The new worker counts its attempts from 0 and makes the first at once, so with few
        retries and the backbone down, restarting at once restarted each worker several times
        a second. A worker that began reading the backbone less than
        ``_GIVE_UP_RESTART_INTERVAL_SECONDS`` ago, or less than
        ``BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS`` when that is longer, waits out the rest
        first: at most one restart per worker in that time. One that read it longer restarts
        at once.

        The wait is in the hook, so the reader still runs meanwhile and the worker stays
        alive on ``/healthz/live``. The restart itself comes once the hook returned and the
        clients were closed (``_restart_once_clients_closed``).
        """
        broadcaster = self.pubsub.broadcaster
        if broadcaster is None:
            return
        self._backbone_reading_since = time.monotonic()
        restarting = False
        # Held so the event loop, which keeps only weak references to tasks, does not drop it.
        restart: asyncio.Task[None] | None = None

        async def _on_broadcaster_give_up() -> None:
            nonlocal restarting, restart
            if restarting:
                return
            restarting = True
            logger.error("Broadcaster gave up reconnecting to the backbone; restarting this worker")
            interval = max(
                opal_server_config.BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS,
                _GIVE_UP_RESTART_INTERVAL_SECONDS,
            )
            wait = interval - (time.monotonic() - self._backbone_reading_since)
            if wait > 0:
                logger.info(
                    "Restarting the worker in {wait:.1f}s: while the backbone is down, "
                    "a worker restarts at most once every {interval:g}s (the longer of "
                    "{shortest:g}s and OPAL_BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS)",
                    wait=wait,
                    interval=interval,
                    shortest=_GIVE_UP_RESTART_INTERVAL_SECONDS,
                )
                await asyncio.sleep(wait)
            reader = broadcaster.get_reader_task()
            restart = asyncio.create_task(self._restart_once_clients_closed(reader))

        broadcaster.on_give_up(_on_broadcaster_give_up)

    async def _restart_once_clients_closed(self, reader: asyncio.Task[None] | None) -> None:
        """Restart the worker once the reader that gave up ended and its clients are closed.

        The reader ends once the give-up hooks returned, and the libraries then close each
        client with 1013, as the documentation says. A SIGTERM sent before that has uvicorn
        close them with 1012 instead whenever its next look at the signal comes first. A
        client that does not take its close holds the restart up to
        ``_GIVE_UP_CLOSE_WAIT_SECONDS``.

        Args:
            reader: The broadcaster's reader task that gave up, None without one.
        """
        if reader is not None:
            await asyncio.wait({reader})
        deadline = time.monotonic() + _GIVE_UP_CLOSE_WAIT_SECONDS
        clients = self.pubsub.connection_manager.active_connections
        # The libraries' ConnectionManager signals nothing when a connection leaves.
        while clients and time.monotonic() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(_GIVE_UP_CLOSE_POLL_SECONDS)
        self._graceful_shutdown()

    def _graceful_shutdown(self) -> None:
        logger.info("Trigger worker graceful shutdown")
        os.kill(os.getpid(), signal.SIGTERM)
