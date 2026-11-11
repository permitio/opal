import asyncio
import logging
import os
import signal
import sys
import traceback
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.openapi.docs import get_redoc_html
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi_websocket_pubsub.event_broadcaster import EventBroadcasterContextManager
from opal_common.authentication.deps import JWTAuthenticator, StaticBearerAuthenticator
from opal_common.authentication.revoked_token_ids import read_revoked_token_ids
from opal_common.authentication.signer import JWTSigner
from opal_common.confi.confi import load_conf_if_none
from opal_common.config import opal_common_config
from opal_common.git_utils.env import validate_git_ssh_settings
from opal_common.logger import configure_logs, logger
from opal_common.middleware import configure_middleware
from opal_common.monitoring import apm, metrics
from opal_common.schemas.data import ServerDataSourceConfig
from opal_common.synchronization.named_lock import NamedLock
from opal_common.topics.publisher import (
    PeriodicPublisher,
    ServerSideTopicPublisher,
    TopicPublisher,
)
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.data.api import init_data_updates_router
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.debug_stats import register_internal_stats_route
from opal_server.git_cli import remove_dead_key_dirs, validate_git_cli_settings
from opal_server.loadlimiting import init_loadlimit_router
from opal_server.metrics_setup import configure_server_metrics
from opal_server.middleware import configure_request_body_limit
from opal_server.policy.bundles.api import refuse_scoped_and_listener_tokens
from opal_server.policy.bundles.api import router as bundles_router
from opal_server.policy.watcher.factory import setup_watcher_task
from opal_server.policy.watcher.task import PolicyWatcherTask
from opal_server.policy.webhook.api import init_git_webhook_router
from opal_server.publisher import setup_broadcaster_keepalive_task
from opal_server.pubsub import PubSub
from opal_server.pubsub_resilience import ReconnectingBroadcaster
from opal_server.redis_utils import RedisDB
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.loader import load_scopes
from opal_server.scopes.missing_scope import validate_missing_scope_settings
from opal_server.scopes.purge import subscribe_worker_purge_handler
from opal_server.scopes.readiness import required_clones, validate_required_repos
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_url import validate_source_url_settings
from opal_server.security.api import init_security_router
from opal_server.security.jwks import JwksStaticEndpoint
from opal_server.statistics import OpalStatistics, init_statistics_router

# Upper bound on the shutdown drain of the DELETE floor's clone purges. Same
# rationale and same order of magnitude as the watcher's _PURGE_DRAIN_TIMEOUT:
# stop() runs while k8s's terminationGracePeriodSeconds (30s default) is
# counting down, so blocking longer just converts a clean exit into a SIGKILL.
_SCOPES_DRAIN_TIMEOUT = 5.0

# The API docs page's script, at an exact version, so that what the page loads
# changes only with OPAL.
REDOC_JS_URL = "https://cdn.jsdelivr.net/npm/redoc@2.5.4/bundles/redoc.standalone.js"


# The shortest OPAL_POLICY_REPO_WEBHOOK_SECRET the server takes without a warning.
WEBHOOK_SECRET_MIN_CHARS = 16


def warn_on_weak_webhook_secret() -> None:
    """Log a WARNING when ``POST /webhook`` checks git webhooks against no
    secret, or against one shorter than ``WEBHOOK_SECRET_MIN_CHARS``; with
    ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` on, stop instead.

    Without a secret the route takes any request; a short one can be
    guessed. By default nothing is refused, so a deployment that relies on
    either keeps working. The secret and its length are never logged. With
    an API policy source the route takes a datasource token instead.

    Raises:
        ValueError: the secret is missing or short and the setting requires
            a strong one; an ERROR names both settings first.
    """
    if opal_server_config.POLICY_SOURCE_TYPE != PolicySourceTypes.Git:
        return
    secret = opal_server_config.POLICY_REPO_WEBHOOK_SECRET
    if secret and len(secret) >= WEBHOOK_SECRET_MIN_CHARS:
        return
    if opal_server_config.POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET:
        problem = (
            f"shorter than {WEBHOOK_SECRET_MIN_CHARS} characters"
            if secret
            else "not set"
        )
        message = (
            "Cannot start: OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET is on, and "
            f"OPAL_POLICY_REPO_WEBHOOK_SECRET is {problem}. Set a random secret of at "
            f"least {WEBHOOK_SECRET_MIN_CHARS} characters, here and in the git "
            "service's webhook."
        )
        logger.error(message)
        raise ValueError(message)
    if not secret:
        logger.warning(
            "POST /webhook takes any request: OPAL_POLICY_REPO_WEBHOOK_SECRET is not "
            "set, so anyone who can reach the server can trigger a policy fetch. Set "
            "it to a random secret of at least {min_chars} characters, and the same "
            "secret in the git service's webhook.",
            min_chars=WEBHOOK_SECRET_MIN_CHARS,
        )
    else:
        logger.warning(
            "POST /webhook checks git webhooks against an "
            "OPAL_POLICY_REPO_WEBHOOK_SECRET shorter than {min_chars} characters, "
            "which can be guessed. Set a random secret of at least {min_chars} "
            "characters, here and in the git service's webhook.",
            min_chars=WEBHOOK_SECRET_MIN_CHARS,
        )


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


class OpalServer:
    def __init__(
        self,
        init_policy_watcher: bool = None,
        policy_remote_url: str = None,
        init_publisher: bool = None,
        data_sources_config: Optional[ServerDataSourceConfig] = None,
        broadcaster_uri: str = None,
        signer: Optional[JWTSigner] = None,
        enable_jwks_endpoint=True,
        jwks_url: str = None,
        jwks_static_dir: str = None,
        master_token: str = None,
        loadlimit_notation: str = None,
    ) -> None:
        """
        Args:
            policy_remote_url (str, optional): the url of the repo watched by policy watcher.
            init_publisher (bool, optional): whether or not to launch a publisher pub/sub client.
                this publisher is used by the server processes to publish data to the client.
            data_sources_config (ServerDataSourceConfig, optional): base data configuration, that opal
                clients should get the data from.
            broadcaster_uri (str, optional): Which server/medium should the PubSub use for broadcasting.
                Defaults to BROADCAST_URI.
            loadlimit_notation (str, optional): Rate limit configuration for opal client connections.
                Defaults to None, in that case no rate limit is enforced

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
        # load defaults
        init_publisher: bool = load_conf_if_none(
            init_publisher, opal_server_config.PUBLISHER_ENABLED
        )
        broadcaster_uri: str = load_conf_if_none(
            broadcaster_uri, opal_server_config.BROADCAST_URI
        )
        jwks_url: str = load_conf_if_none(jwks_url, opal_server_config.AUTH_JWKS_URL)
        jwks_static_dir: str = load_conf_if_none(
            jwks_static_dir, opal_server_config.AUTH_JWKS_STATIC_DIR
        )
        master_token: str = load_conf_if_none(
            master_token, opal_server_config.AUTH_MASTER_TOKEN
        )
        self._init_policy_watcher: bool = load_conf_if_none(
            init_policy_watcher, opal_server_config.REPO_WATCHER_ENABLED
        )
        self.loadlimit_notation: str = load_conf_if_none(
            loadlimit_notation, opal_server_config.CLIENT_LOAD_LIMIT_NOTATION
        )
        self._policy_remote_url = policy_remote_url

        self._configure_monitoring()
        # Once logging is configured, so that what they log never goes out
        # through loguru's default handler (no gunicorn master configured it
        # when uvicorn runs the server on its own).
        validate_git_cli_settings()
        validate_source_url_settings()
        self._validate_policy_repo_ssh_settings()
        validate_required_repos()
        validate_missing_scope_settings()
        if opal_server_config.SCOPES and opal_server_config.SCOPES_GIT_FETCH_WITH_CLI:
            # SSH key files of a worker that died (SIGKILL, an OOM kill) before
            # it could remove them; the pre-fork preload sweeps them too.
            remove_dead_key_dirs()
        metrics.increment("startup")

        self.data_sources_config: ServerDataSourceConfig = (
            data_sources_config
            if data_sources_config is not None
            else opal_server_config.DATA_CONFIG_SOURCES
        )

        self.broadcaster_uri = broadcaster_uri
        self.master_token = master_token

        if signer is not None:
            self.signer = signer
        else:
            revoked_token_ids = read_revoked_token_ids(
                opal_server_config.AUTH_REVOKED_TOKEN_IDS
            )
            self.signer = JWTSigner(
                private_key=opal_server_config.AUTH_PRIVATE_KEY,
                public_key=opal_common_config.AUTH_PUBLIC_KEY,
                algorithm=opal_common_config.AUTH_JWT_ALGORITHM,
                audience=opal_common_config.AUTH_JWT_AUDIENCE,
                issuer=opal_common_config.AUTH_JWT_ISSUER,
                require_exp=opal_server_config.AUTH_REQUIRE_EXP,
                revoked_token_ids=revoked_token_ids,
            )
        if self.signer.enabled:
            logger.info(
                "OPAL is running in secure mode - will verify API requests with JWT tokens."
            )
            if not self.signer.requires_exp:
                logger.warning(
                    "Tokens without an exp claim are accepted: such a token never "
                    "expires. Tokens from POST /token always carry one; to refuse "
                    "tokens without it, set OPAL_AUTH_REQUIRE_EXP=true."
                )
            if not self.master_token:
                logger.warning(
                    "OPAL_AUTH_MASTER_TOKEN is not set: POST /token will refuse every "
                    "request. Set OPAL_AUTH_MASTER_TOKEN to a random secret to issue "
                    "tokens through the server."
                )
        else:
            logger.warning(
                "Authentication is off: OPAL_AUTH_PUBLIC_KEY is not set, so every "
                "route and /ws take requests without a token. Set "
                "OPAL_AUTH_PUBLIC_KEY and OPAL_AUTH_PRIVATE_KEY to require tokens, "
                "and give each opal-client the public key too, which protects its "
                "own API."
            )
            if not opal_server_config.WS_ALLOWED_ORIGINS:
                logger.warning(
                    "Authentication is off and OPAL_WS_ALLOWED_ORIGINS is empty: a "
                    "browser lets any web page it opens connect to /ws and publish "
                    "updates to every client. Set OPAL_WS_ALLOWED_ORIGINS to the web "
                    "origins that may open /ws; opal-client sends no Origin and is "
                    "not affected."
                )

        if enable_jwks_endpoint:
            self.jwks_endpoint = JwksStaticEndpoint(
                signer=self.signer, jwks_url=jwks_url, jwks_static_dir=jwks_static_dir
            )
        else:
            self.jwks_endpoint = None

        warn_on_weak_webhook_secret()
        if opal_server_config.DATA_UPDATE_MAX_BYTES <= 0:
            logger.warning(
                "OPAL_DATA_UPDATE_MAX_BYTES is off: a data update of any size is "
                "published, and a client whose websocket limit it exceeds drops its "
                "connection and reloads all its data. Set it to 983040 when clients "
                "keep opal-client's default 1 MiB limit (OPAL_PUBSUB_MAX_MESSAGE_BYTES)."
            )

        self.pubsub = PubSub(signer=self.signer, broadcaster_uri=broadcaster_uri)
        self._wire_broadcaster_give_up()

        self.publisher: Optional[TopicPublisher] = None
        self.broadcast_keepalive: Optional[PeriodicPublisher] = None
        if init_publisher:
            self.publisher = ServerSideTopicPublisher(self.pubsub.endpoint)

            if (
                opal_server_config.BROADCAST_KEEPALIVE_INTERVAL > 0
                and self.broadcaster_uri is not None
            ):
                self.broadcast_keepalive = setup_broadcaster_keepalive_task(
                    self.publisher,
                    time_interval=opal_server_config.BROADCAST_KEEPALIVE_INTERVAL,
                    topic=opal_server_config.BROADCAST_KEEPALIVE_TOPIC,
                )

        if opal_common_config.STATISTICS_ENABLED:
            self.opal_statistics = OpalStatistics(self.pubsub.endpoint)
        else:
            self.opal_statistics = None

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
        self.broadcast_listening_context: Optional[
            EventBroadcasterContextManager
        ] = None
        if self.broadcaster_uri is not None:
            # Legacy EventBroadcaster (BROADCAST_RECONNECT_ENABLED=false): its
            # reader connects EAGERLY in __aenter__ and re-raises, so a backbone
            # that is down at boot would abort the background task before the
            # purge subscription and the leadership lock. The reconnecting
            # broadcaster connects lazily and never raises here, so the scopes
            # reason is honoured only for it.
            # Rollout cost (Postgres backbone): entering the context makes THIS
            # worker open the broadcaster pool - asyncpg's default min_size is
            # 10 eager connections at boot, decaying to ~1 after ~300 s
            # (BROADCASTER_PG_MAX_POOL_SIZE can only raise the ceiling, not
            # lower the floor). Budget the broadcast DB's max_connections for
            # 10 x workers x pods at a rolling restart, not the steady state.
            wants_reader_for_scopes = bool(opal_server_config.SCOPES) and isinstance(
                self.pubsub.broadcaster, ReconnectingBroadcaster
            )
            if opal_common_config.STATISTICS_ENABLED or wants_reader_for_scopes:
                self.broadcast_listening_context = (
                    self.pubsub.endpoint.broadcaster.get_listening_context()
                )
            if opal_server_config.SCOPES and self.broadcast_listening_context is None:
                # Accurate in all four combinations: statistics on the legacy
                # broadcaster DOES arm the context (for its own reason), and
                # then purges are delivered too.
                logger.info(
                    "OPAL_SCOPES is on but BROADCAST_RECONNECT_ENABLED is off: "
                    "workers without a WebSocket client keep no backbone reader, "
                    "so fleet purge delivery to them is not guaranteed"
                )

        self.watcher: PolicyWatcherTask = None
        self.leadership_lock: Optional[NamedLock] = None

        if opal_server_config.SCOPES:
            self._redis_db = RedisDB(opal_server_config.REDIS_URL)
            self._scopes = ScopeRepository(self._redis_db)
            logger.info("OPAL Scopes: server is connected to scopes repository")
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
                    "purge). NOTE the gunicorn master's PRE-FORK PRELOAD still "
                    "clones/fetches every registered scope on every boot - this "
                    "flag does not gate it, so git traffic and clone-tree growth "
                    "at boot are expected regardless. If ongoing sync is "
                    "intended, set OPAL_REPO_WATCHER_ENABLED=true."
                )

        # Set BEFORE _init_fast_api_app(): _configure_api_routes assigns it,
        # and it must exist even when SCOPES is off (shutdown reads it).
        self._scopes_service: Optional[ScopesService] = None

        # init fastapi app
        self.app: FastAPI = self._init_fast_api_app()

    def _init_fast_api_app(self):
        """Inits the fastapi app object.

        With ``API_DOCS_ENABLED`` off, the app serves no ``/docs``,
        ``/redoc`` or ``/openapi.json``.
        """
        docs_enabled = opal_server_config.API_DOCS_ENABLED
        app = FastAPI(
            title="Opal Server",
            description="OPAL is an administration layer for Open Policy Agent (OPA), detecting changes"
            + " to both policy and data and pushing live updates to your agents. The opal server creates"
            + " a pub/sub channel clients can subscribe to (i.e: acts as coordinator). The server also"
            + " tracks a git repository (via webhook) for updates to policy (or static data) and accepts"
            + " continuous data update notifications via REST api, which are then pushed to clients.",
            version="0.1.0",
            # disabled because of an issue with redoc_js_url in fastapi versions prior to 0.115.13
            redoc_url=None,
            docs_url="/docs" if docs_enabled else None,
            openapi_url="/openapi.json" if docs_enabled else None,
        )

        configure_request_body_limit(app, opal_server_config.MAX_REQUEST_BODY_BYTES)
        # configure_middleware adds CORS after the body limit, so CORS wraps it
        # and a refused request's answer carries the CORS headers too.
        configure_middleware(app)
        self._configure_api_routes(app)
        self._configure_lifecycle_callbacks(app)

        return app

    def _validate_policy_repo_ssh_settings(self) -> None:
        """Outside scopes mode, with the policy watcher on and an SSH policy
        repository: refuse to start, with an ERROR, when ssh cannot use
        GIT_SSH_KNOWN_HOSTS (or the record beside GIT_SSH_KEY_FILE, with a
        key), or when GIT_SSH_KNOWN_HOSTS without a key would replace the
        environment's GIT_SSH_COMMAND, rather than start a watcher that cannot
        clone.

        Raises:
            ValueError: it cannot, naming the setting.
        """
        if (
            opal_server_config.SCOPES
            or not self._init_policy_watcher
            or opal_server_config.POLICY_SOURCE_TYPE != PolicySourceTypes.Git
        ):
            return
        try:
            validate_git_ssh_settings(
                opal_server_config.POLICY_REPO_URL,
                opal_server_config.POLICY_REPO_SSH_KEY,
            )
        except ValueError as e:
            logger.error(
                "Cannot start with this policy repository: {error}", error=str(e)
            )
            raise

    def _configure_monitoring(self):
        configure_logs()
        configure_rpc_library_logs()

        apm.configure_apm(opal_server_config.ENABLE_DATADOG_APM, "opal-server")

        configure_server_metrics()

    def _configure_api_routes(self, app: FastAPI):
        """Mounts the api routes on the app object."""
        authenticator = JWTAuthenticator(self.signer)

        data_update_publisher: Optional[DataUpdatePublisher] = None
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
        loadlimit_router = init_loadlimit_router(self.loadlimit_notation)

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
            dependencies=[Depends(authenticator)],
        )

        if opal_server_config.SCOPES:
            scopes_service = ScopesService(
                base_dir=Path(opal_server_config.BASE_DIR),
                scopes=self._scopes,
                pubsub_endpoint=self.pubsub.endpoint,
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
                    self._scopes, authenticator, self.pubsub.endpoint, scopes_service
                ),
                tags=["Scopes"],
                prefix="/scopes",
            )

        if self.jwks_endpoint is not None:
            # mount jwts (static) route
            self.jwks_endpoint.configure_app(app)

        if app.openapi_url is not None:

            @app.get("/redoc", include_in_schema=False)
            async def redoc_html(req: Request) -> HTMLResponse:
                root_path = req.scope.get("root_path", "").rstrip("/")
                openapi_url = root_path + app.openapi_url
                return get_redoc_html(
                    openapi_url=openapi_url,
                    title=app.title + " - ReDoc",
                    redoc_js_url=REDOC_JS_URL,
                )

        # top level routes (i.e: healthchecks)
        @app.get("/", include_in_schema=False)
        def root():
            # Liveness / process-up: trivially ok as long as the process serves.
            return {"status": "ok"}

        @app.get("/healthcheck", include_in_schema=False)
        def healthcheck():
            # Readiness: also reflect broadcaster-reader health so a wedged reader
            # (reader task absent/dead while clients depend on it) fails the probe
            # and k8s can route away from / restart this worker. Stays ok through a
            # normal transient reconnect (see ReconnectingBroadcaster.is_reader_healthy).
            broadcaster = self.pubsub.broadcaster
            if opal_server_config.BROADCAST_HEALTHCHECK_ENABLED and isinstance(
                broadcaster, ReconnectingBroadcaster
            ):
                healthy = broadcaster.is_reader_healthy()
                # Publish what the probe already decided. A wedged reader is
                # otherwise invisible outside this handler: where no liveness
                # probe runs, nothing acts on the 503 below.
                metrics.gauge(
                    "opal_server.broadcaster_reader_healthy",
                    1 if healthy else 0,
                    tags={"pid": str(os.getpid())},
                )
                if not healthy:
                    return JSONResponse(
                        status_code=503,
                        content={"status": "error", "broadcaster": "unhealthy"},
                    )
            if (
                opal_server_config.SCOPES
                and opal_server_config.SCOPES_READY_REQUIRED_REPOS
            ):
                missing = required_clones.missing(Path(opal_server_config.BASE_DIR))
                metrics.gauge(
                    "opal_server.scopes.ready_clones_missing",
                    len(missing),
                    tags={"pid": str(os.getpid())},
                )
                if missing:
                    # How many, never which: this route answers anyone, and the
                    # source id of a source with credentials is a hash of them
                    # (a password's stretched), an offline guessing aid for a
                    # caller who knows the URL. A URL can carry a credential
                    # too. The log names them, once per clone per process.
                    required_clones.log_missing(missing)
                    return JSONResponse(
                        status_code=503,
                        content={
                            "status": "error",
                            "scopes": "clones missing",
                            "missing": len(missing),
                        },
                    )
            return {"status": "ok"}

        register_internal_stats_route(
            app,
            enabled=opal_server_config.DEBUG_INTERNAL_STATS,
            authenticator=authenticator,
        )

        return app

    def _configure_lifecycle_callbacks(self, app: FastAPI):
        """Registers callbacks on app startup and shutdown.

        on app startup we launch our long running processes (async
        tasks) on the event loop. on app shutdown we stop these long
        running tasks.
        """

        @app.on_event("startup")
        async def startup_event():
            logger.info("*** OPAL Server Startup ***")

            try:
                self._task = asyncio.create_task(self.start_server_background_tasks())

            except Exception:
                logger.critical("Exception while starting OPAL")
                traceback.print_exc()

                sys.exit(1)

        @app.on_event("shutdown")
        async def shutdown_event():
            logger.info("triggered shutdown event")
            await self.stop_server_background_tasks()

        return app

    async def start_server_background_tasks(self):
        """Starts the background processes (as asyncio tasks) if such are
        configured.

        all workers will start these tasks:
        - publisher: a client that is used to publish updates to the client.

        only the leader worker (first to obtain leadership lock) will start these tasks:
        - (repo) watcher: monitors the policy git repository for changes.
        """
        if self.publisher is not None:
            async with self.publisher:
                if self.broadcast_listening_context is not None:
                    # Entered ONCE per worker, whatever the reason(s) it exists for
                    # (statistics and/or scopes — see __init__). Entering it twice
                    # would double the listener count and leak a reader on exit.
                    logger.info(
                        "listening on the broadcast channel on this worker "
                        "(statistics={stats}, scopes={scopes})",
                        stats=self.opal_statistics is not None,
                        scopes=bool(opal_server_config.SCOPES),
                    )
                    try:
                        await self.broadcast_listening_context.__aenter__()
                    except (
                        Exception
                    ) as exc:  # noqa: BLE001 — everything below must still run
                        # Belt and braces for the eager-connect case the isinstance
                        # gate above should already exclude: an unreadable backbone
                        # must not cost this worker its purge subscription, the
                        # leadership lock and the watcher. Leave the context None
                        # so the exit path does not touch a half-entered manager.
                        logger.warning(
                            "Could not start listening on the broadcast channel on "
                            "this worker ({etype}: {err}); continuing without a "
                            "global reader — fleet purges reach this worker only "
                            "while it has a WebSocket client",
                            etype=type(exc).__name__,
                            err=exc,
                        )
                        # UNWIND before dropping the reference: the library's
                        # __aenter__ increments _listen_count BEFORE it starts the
                        # reader, so a raise leaves the count at 1. Left there,
                        # every later client context takes it to 2, 3, ... and
                        # start_reader_task() never fires again — that worker
                        # would serve clients that never receive a broadcast,
                        # forever, with /healthcheck 200. __aexit__ decrements to
                        # 0, skips the cancel (no task) and swallows its own errors.
                        try:
                            await self.broadcast_listening_context.__aexit__(
                                None, None, None
                            )
                        except Exception:  # noqa: BLE001 — best effort, already failing
                            logger.exception(
                                "Could not unwind the broadcast listening context "
                                "after a failed enter"
                            )
                        self.broadcast_listening_context = None
                    if (
                        self.broadcast_listening_context is not None
                        and self.opal_statistics is not None
                    ):
                        # If the broadcast channel DIES, statistics on this worker
                        # can't be trusted anymore - restart. Guarded against the
                        # exit path's own clean cancellation (__aexit__ cancels the
                        # reader): on master the zero-arg __aexit__ raised TypeError
                        # before the reader was ever cancelled, so this callback
                        # never saw a cancelled task - firing on one now would be a
                        # NEW self-SIGTERM at the end of every fall-through boot
                        # (statistics on + keepalive off + watcher off = a restart
                        # loop of the leader slot). Give-up (the task RETURNING) is
                        # also covered fleet-wide by _wire_broadcaster_give_up; the
                        # duplicate SIGTERM in that overlap is a harmless no-op.
                        def _restart_if_reader_died(task):
                            if not task.cancelled():
                                self._graceful_shutdown()

                        self.broadcast_listening_context._event_broadcaster.get_reader_task().add_done_callback(
                            _restart_if_reader_died
                        )
                    # No done-callback for the scopes reason: the context exists
                    # for scopes only on a ReconnectingBroadcaster (see __init__),
                    # whose reader never completes on its own except by GIVING UP
                    # after BROADCAST_RECONNECT_MAX_RETRIES — and that case already
                    # restarts every worker through _wire_broadcaster_give_up
                    # (fires on give-up, never on clean cancellation). The legacy
                    # broadcaster is skipped for scopes altogether.
                if self.opal_statistics is not None:
                    asyncio.create_task(self.opal_statistics.run())
                    self.pubsub.endpoint.notifier.register_unsubscribe_event(
                        self.opal_statistics.remove_client
                    )

                if opal_server_config.SCOPES:
                    # Every worker (leader or not) must drop its in-memory
                    # GitPolicyFetcher caches when a scope is deleted/repointed
                    # anywhere in the fleet. Subscribed before the leadership
                    # lock on purpose: non-leaders block on that lock forever.
                    await subscribe_worker_purge_handler(self.pubsub.endpoint)

                # We want only one worker to run repo watchers
                # (otherwise for each new commit, we will publish multiple updates via pub/sub).
                # leadership is determined by the first worker to obtain a lock
                self.leadership_lock = NamedLock(
                    opal_server_config.LEADER_LOCK_FILE_PATH
                )
                async with self.leadership_lock:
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
                        if not self._init_policy_watcher:
                            # Wait on keepalive instead to keep leadership lock acquired
                            await self.broadcast_keepalive.wait_until_done()

                    if self._init_policy_watcher:
                        self.watcher = setup_watcher_task(
                            self.publisher, self.pubsub.endpoint
                        )
                        # running the watcher, and waiting until it stops (until self.watcher.signal_stop() is called)
                        async with self.watcher:
                            await self.watcher.wait_until_should_stop()

                            # Worker should restart when watcher stops
                            self._graceful_shutdown()

                if self.broadcast_listening_context is not None:
                    # __aexit__(exc_type, exc, tb): the real
                    # EventBroadcasterContextManager has no defaults, and a
                    # TypeError here (in an un-awaited background task) leaves
                    # _listen_count at 1 and the reader never cancelled.
                    await self.broadcast_listening_context.__aexit__(None, None, None)
                    logger.info(
                        "stopped listening on the broadcast channel on this worker"
                    )

    async def stop_server_background_tasks(self):
        logger.info("stopping background tasks...")

        tasks: List[asyncio.Task] = []

        if self._scopes_service is not None:
            # Bounded: a floor task's first act is to take lock_source, which a
            # sync can hold across a whole clone/fetch. Unbounded here would
            # hang shutdown; abandoning is the same outcome as not draining at
            # all, so the timeout is the safe direction.
            tasks.append(
                asyncio.create_task(self._drain_scopes_service(_SCOPES_DRAIN_TIMEOUT))
            )

        if self.watcher is not None:
            tasks.append(asyncio.create_task(self.watcher.stop()))
        if self.publisher is not None:
            tasks.append(asyncio.create_task(self.publisher.stop()))
        if self.broadcast_keepalive is not None:
            tasks.append(asyncio.create_task(self.broadcast_keepalive.stop()))
        if self.opal_statistics is not None:
            tasks.append(asyncio.create_task(self.opal_statistics.stop()))

        try:
            await asyncio.gather(*tasks)
        except Exception:
            logger.exception("exception while shutting down background tasks")

    async def _drain_scopes_service(self, timeout: float) -> None:
        """Await the DELETE floor's backgrounded clone-dir purges, bounded.

        Without this, a DELETE that returns 204 followed by SIGTERM loses its
        floor: the task is detached, nothing else references it, and the clone
        dir it was about to remove survives with nothing left to reclaim it (no
        reconciliation in this PR — PER-15612). Master removed the dir inline,
        before returning 204, so an undrained floor is a regression against the
        merge base rather than merely a missing improvement.
        """
        try:
            await asyncio.wait_for(self._scopes_service.stop(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Abandoned in-flight scope clone purges at shutdown after "
                "{timeout}s; their clone dirs stay on disk (PER-15612)",
                timeout=timeout,
            )
        except Exception:
            logger.exception("Failed to drain scope clone purges at shutdown")

    def _wire_broadcaster_give_up(self):
        """Graceful-restart the worker if the reconnecting broadcaster gives
        up.

        When ``BROADCAST_RECONNECT_MAX_RETRIES`` is exhausted the reader task
        completes by *returning*. With ``ignore_broadcaster_disconnected=False`` a
        done reader cancels every client websocket, re-creating the drop storm. The
        statistics path already restarts the worker on reader completion, but only
        when ``STATISTICS_ENABLED`` — so with statistics off nothing restarts the
        worker until the liveness probe acts. This broadcaster-level give-up hook
        triggers the same graceful shutdown regardless of the statistics flag. It
        fires only on give-up (return), never on cancellation (clean shutdown), so
        normal shutdown does not re-trigger it. (When statistics are enabled both
        this hook and the stats done-callback may fire; a second SIGTERM to an
        already-terminating worker is a harmless no-op.)
        """
        broadcaster = self.pubsub.broadcaster
        if not isinstance(broadcaster, ReconnectingBroadcaster):
            return

        async def _on_broadcaster_give_up():
            logger.error(
                "Broadcaster gave up reconnecting to the backbone; "
                "restarting this worker"
            )
            self._graceful_shutdown()

        broadcaster.set_give_up_callback(_on_broadcaster_give_up)

    def _graceful_shutdown(self):
        logger.info("Trigger worker graceful shutdown")
        os.kill(os.getpid(), signal.SIGTERM)
