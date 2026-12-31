from enum import Enum
from typing import TYPE_CHECKING, override

from opal_client.engine.options import CedarServerOptions, OpaServerOptions
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.schemas import PolicyStoreAuth, PolicyStoreTypes
from opal_common.confi import Confi, confi

# Not used here: downstream integrators import it from this module.
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.schemas.data import DEFAULT_DATA_TOPIC, UpdateCallback

if TYPE_CHECKING:
    from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient

__all__ = [
    "ConnRetryOptions",
    "EngineLogFormat",
    "OpalClientConfig",
    "PolicyStoreAuth",
    "PolicyStoreTypes",
    "opal_client_config",
    "opal_common_config",
]


def _websocket_url(server_url: str) -> str:
    """The websocket URL of the OPAL server at ``server_url``.

    A leading ``http://`` becomes ``ws://`` and ``https://`` becomes
    ``wss://``, in any case. The rest of the URL, and a URL with any other
    scheme, is kept as given.
    """
    for http_prefix, websocket_prefix in (("http://", "ws://"), ("https://", "wss://")):
        if server_url[: len(http_prefix)].lower() == http_prefix:
            return websocket_prefix + server_url[len(http_prefix) :]
    return server_url


class BuiltInUpdateCallback(UpdateCallback):
    """The value of DEFAULT_UPDATE_CALLBACKS while nobody sets it.

    A type of its own, so that it never equals a value that is set, even one with the same url:
    only the built-in callback is sent with the client's token.
    """


def built_in_update_callback(server_url: str) -> BuiltInUpdateCallback:
    """The built-in default callback: the callback route of the OPAL server at ``server_url``."""
    return BuiltInUpdateCallback(callbacks=[f"{server_url}/data/callback_report"])


BUILT_IN_CALLBACK_HEADERS = {"content-type": "application/json"}


# Opal Client general configuration -------------------------------------------
class EngineLogFormat(str, Enum):  # noqa: UP042  # print-config shows members with str()
    """What the client logs of the inline engine's (OPA's or Cedar's) output."""

    NONE = "none"  # nothing, but for the errors shown with the engine's exit
    MINIMAL = "minimal"  # only the event name is logged
    HTTP = "http"  # tries to extract http method, path and response status code
    FULL = "full"  # logs the entire data dict returned


class OpalClientConfig(Confi):
    """The OPAL client's settings, each read from the OPAL_ environment variable of its name."""

    # opa client (policy store) configuration
    POLICY_STORE_TYPE = confi.enum(
        "POLICY_STORE_TYPE",
        PolicyStoreTypes,
        PolicyStoreTypes.OPA,
        description="The type of policy store to use (e.g., OPA, Cedar, etc.)",
    )
    POLICY_STORE_URL = confi.str(
        "POLICY_STORE_URL",
        "http://localhost:8181",
        description="The URL of the policy store (e.g., OPA agent).",
    )

    POLICY_STORE_AUTH_TYPE = confi.enum(
        "POLICY_STORE_AUTH_TYPE",
        PolicyStoreAuth,
        PolicyStoreAuth.NONE,
        description="The authentication type to use for the policy store (e.g., NONE, TOKEN, etc.)",
    )
    POLICY_STORE_AUTH_TOKEN = confi.str(
        "POLICY_STORE_AUTH_TOKEN",
        None,
        description="The token OPAL client will use to authenticate against the policy store: "
        "sent to OPA as a bearer token, and to the Cedar agent as it is.",
        sensitive=True,
    )
    POLICY_STORE_AUTH_OAUTH_SERVER = confi.str(
        "POLICY_STORE_AUTH_OAUTH_SERVER",
        None,
        description="The authentication server OPAL client will use to authenticate against for "
        "retrieving the access_token.",
    )
    POLICY_STORE_AUTH_OAUTH_CLIENT_ID = confi.str(
        "POLICY_STORE_AUTH_OAUTH_CLIENT_ID",
        None,
        description="The client_id OPAL will use to authenticate against the OAuth server.",
    )
    POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET = confi.str(
        "POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET",
        None,
        description="The client secret OPAL will use to authenticate against the OAuth server.",
        sensitive=True,
    )

    POLICY_STORE_CONN_RETRY: ConnRetryOptions = confi.model(
        "POLICY_STORE_CONN_RETRY",
        ConnRetryOptions,
        # defaults are being set according to ConnRetryOptions pydantic definitions (see class)
        {},
        description="Retry options when connecting to the policy store (i.e. the agent that "
        "handles the policy, e.g. OPA)",
    )

    # Background liveness probe of the policy store (e.g. OPA).
    # Without this, /healthy only reflects the success of the last server -> policy-store
    # transaction, which can stay True even if OPA hangs / drops its listener.
    POLICY_STORE_LIVENESS_PROBE_ENABLED = confi.bool(
        "POLICY_STORE_LIVENESS_PROBE_ENABLED",
        True,
        description="If True, OPAL client periodically probes the policy store's "
        "health endpoint and factors the result into /healthy. This makes /healthy "
        "reflect live policy-store responsiveness, not just the success of the last "
        "server -> policy-store transaction.",
    )
    POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS = confi.int(
        "POLICY_STORE_LIVENESS_PROBE_INTERVAL_SECONDS",
        10,
        description="Interval (seconds) between background liveness probes against the policy "
        "store.",
    )
    POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS = confi.int(
        "POLICY_STORE_LIVENESS_PROBE_TIMEOUT_SECONDS",
        2,
        description="Per-request HTTP timeout (seconds) for liveness probes against the policy "
        "store.",
    )
    POLICY_STORE_REHYDRATION_ENABLED = confi.bool(
        "POLICY_STORE_REHYDRATION_ENABLED",
        False,
        description="For an OPA that the client does not run (INLINE_OPA_ENABLED=false): read "
        "OPA's instance id (labels.id of GET /v1/config) every "
        "POLICY_STORE_REHYDRATION_INTERVAL_SECONDS, and when it changes, as it does each time "
        "OPA starts, load the whole policy and all data into OPA again. Off by default. Ignored, "
        "with a warning, for an inline engine (refilled after each restart already) and for a "
        "policy store that is not OPA.",
    )
    POLICY_STORE_REHYDRATION_INTERVAL_SECONDS = confi.int(
        "POLICY_STORE_REHYDRATION_INTERVAL_SECONDS",
        10,
        description="Seconds between two reads of OPA's instance id, with "
        "POLICY_STORE_REHYDRATION_ENABLED. At least 1.",
    )
    POLICY_UPDATER_CONN_RETRY: ConnRetryOptions = confi.model(
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions,
        {
            "wait_strategy": "random_exponential",
            "max_wait": 10,
            "attempts": 5,
            "wait_time": 1,
        },
        description="Retry options when connecting to the policy source (e.g. the policy bundle "
        "server)",
    )

    DATA_STORE_CONN_RETRY: ConnRetryOptions | None = confi.model(
        "DATA_STORE_CONN_RETRY",
        ConnRetryOptions,
        None,
        description="DEPRECATED - The old confusing name for DATA_UPDATER_CONN_RETRY, kept for "
        "backwards compatibility (for now)",
    )

    DATA_UPDATER_CONN_RETRY: ConnRetryOptions = confi.model(
        "DATA_UPDATER_CONN_RETRY",
        ConnRetryOptions,
        {
            "wait_strategy": "random_exponential",
            "max_wait": 10,
            "attempts": 5,
            "wait_time": 1,
        },
        description="Retry options when connecting to the base data source (e.g. an external API "
        "server which returns data snapshot)",
    )

    DATA_UPDATER_MAX_CONCURRENT_UPDATES = confi.int(
        "DATA_UPDATER_MAX_CONCURRENT_UPDATES",
        10,
        description="Maximum number of data update entries that may fetch and write to the "
        "policy store concurrently. Bounds the peak in-flight working set so that a burst of "
        "updates (e.g. a reconnect storm or frequent periodic updates to a slow data source) "
        "cannot stack an unbounded number of fetched datasets in memory. Higher values allow "
        "more update concurrency at the cost of a higher memory high-water mark. 0 or less "
        "turns the limit off.",
    )

    DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS: float | None = confi.float(
        "DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS",
        None,
        description="For data source entries with conditional_requests on: seconds after "
        "which the client stops trusting a 'not modified' answer and fetches the entry in "
        "full again. Unset (the default): no such limit.",
        finite=True,
        above=0,
    )
    DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES = confi.int(
        "DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES",
        10 * 1024 * 1024,
        description="The size of a data entry's data, in bytes, over which the client logs a "
        "WARNING before it saves the data, with the entry's URL (credentials masked), its "
        "dst_path and the size: a policy store can run out of memory storing that much data. "
        "The size is counted as JSON in UTF-8, with non-ASCII characters escaped. It covers "
        "every fetch provider, custom ones included, and data sent inline in an update. The "
        "data is still saved. 0 or less turns the warning off.",
    )

    POLICY_STORE_POLICY_PATHS_TO_IGNORE = confi.list(
        "POLICY_STORE_POLICY_PATHS_TO_IGNORE",
        [],
        description="When loading policies manually or otherwise externally into the policy store, "
        "use this list of glob patterns to have OPAL ignore and not delete or override them, end "
        "paths (without any wildcards in the middle) with '/**' to indicate you want all nested "
        "under the path to be ignored",
    )

    POLICY_UPDATER_ENABLED = confi.bool(
        "POLICY_UPDATER_ENABLED",
        True,
        description="If set to False, opal client will not listen to dynamic policy updates."
        "Policy update fetching will be completely disabled.",
    )
    POLICY_STORE_TLS_CLIENT_CERT = confi.str(
        "POLICY_STORE_TLS_CLIENT_CERT",
        None,
        description="Path to the client certificate used for TLS authentication with the policy "
        "store",
    )
    POLICY_STORE_TLS_CLIENT_KEY = confi.str(
        "POLICY_STORE_TLS_CLIENT_KEY",
        None,
        description="Path to the client key used for TLS authentication with the policy store",
    )
    POLICY_STORE_TLS_CA = confi.str(
        "POLICY_STORE_TLS_CA",
        None,
        description="Path to the file containing the CA certificate(s) used for TLS authentication "
        "with the policy store",
    )

    AUTH_REQUIRE_EXP = confi.bool(
        "AUTH_REQUIRE_EXP",
        True,
        description="Refuse (401) a token without an exp claim (one that never "
        "expires) on the client API, as the server does with the same variable. On "
        "by default; set to false to accept such a token.",
    )
    # A string, not a confi.list, read as the server reads it: a list's parser
    # drops the quotes of a JSON list and keeps its brackets in the ids, which
    # then revoke nothing. The client reads it with
    # opal_common.authentication.revoked_token_ids.
    AUTH_REVOKED_TOKEN_IDS = confi.str(
        "AUTH_REVOKED_TOKEN_IDS",
        "[]",
        description="Tokens the client API refuses (401), by their jti or sub claim, "
        "as the server does with the same variable: an id that is a UUID matches in "
        "any form. Comma-separated ids or a JSON list of strings; the client does not "
        "start with a value in another form. Read at startup. Empty (the default) "
        "refuses none.",
    )
    CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY = confi.bool(
        "CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY",
        False,
        description="With no OPAL_AUTH_PUBLIC_KEY (the client API takes no token), "
        "allow POST /callbacks to register a callback without a config of its own, "
        "which then gets the headers of DEFAULT_UPDATE_CALLBACK_CONFIG. Off by default: "
        "such a registration is refused (403) when those headers include any but "
        "Content-Type.",
    )
    POLICY_STORE_KEEP_NULLS = confi.bool(
        "POLICY_STORE_KEEP_NULLS",
        False,
        description="Write data to the OPA policy store exactly as the source sent it, "
        "null values included. Off by default: every null is dropped, nested ones "
        "too, as OPAL always did. In Rego an absent field and a null field evaluate "
        "differently, so turning this on can change policy decisions.",
    )
    EXCLUDE_POLICY_STORE_SECRETS = confi.bool(
        "EXCLUDE_POLICY_STORE_SECRETS",
        True,
        description="If set (the default), the client API masks credentials in its "
        "responses: GET /policy-store/config omits the policy store token and OAuth "
        "client secret and masks those in the store URL; the /callbacks routes mask "
        "each callback's URL credentials, header values and body.",
    )

    # create an instance of a policy store upon load
    def load_policy_store() -> BasePolicyStoreClient:
        """Returns a policy store client for these settings (PolicyStoreClientFactory.create)."""
        # imported here: the factory's modules import this one
        from opal_client.policy_store.policy_store_client_factory import (  # noqa: PLC0415
            PolicyStoreClientFactory,
        )

        return PolicyStoreClientFactory.create()

    # opa runner configuration (OPA can optionally be run by OPAL) ----------------

    # whether or not OPAL should run OPA by itself in the same container
    INLINE_OPA_ENABLED = confi.bool(
        "INLINE_OPA_ENABLED",
        True,
        description="Whether or not OPAL should run OPA by itself in the same container",
    )

    INLINE_OPA_EXEC_PATH = confi.str(
        "INLINE_OPA_EXEC_PATH",
        None,
        description="Path to the OPA executable. Defaults to searching for 'opa' binary in PATH if "
        "not specified.",
    )

    # if inline OPA is indeed enabled, user can pass cli options
    # (configuration) that affects how OPA will run
    INLINE_OPA_CONFIG = confi.model(
        "INLINE_OPA_CONFIG",
        OpaServerOptions,
        {},  # defaults are being set according to OpaServerOptions pydantic definitions (see class)
        description="CLI options used when running `opa run --server` inline",
    )

    INLINE_ENGINE_ENV_PASSTHROUGH = confi.list(
        "INLINE_ENGINE_ENV_PASSTHROUGH",
        [],
        description="Names of environment variables the inline policy engine (OPA or "
        "the Cedar agent) gets although they are withheld by default. Withheld are "
        "OPAL_* variables and, case aside, variables that look like credentials: a "
        "name that is, or ends in _ and, KEY, APIKEY, TOKEN, SECRET, SECRETS, "
        "CREDENTIAL, CREDENTIALS, JWT, DSN or CONNECTION_STRING (PDP_API_KEY, "
        "SENTRY_DSN); a name that ends in PASSWORD, PASSWORDS, PASSWD, PASSPHRASE or "
        "WEBHOOK_URL whatever comes before (PGPASSWORD, SLACK_WEBHOOK_URL); a name "
        "that ends in _PW, _PAT, _AUTH, _PASS, _PWD, _KEYS, _TOKENS, _KEY_PEM or "
        "_SECRET_VALUE; a name that starts with SECRET_; AUTHORIZATION, "
        "DATABASE_URL, REDIS_URI and REDIS_URL; and a value holding a URL with a "
        "credential, as user info (user:password@ or token@) or in a parameter "
        "(?token=, &sig=), the proxy variables aside. Comma-separated.",
    )
    OPA_V0_COMPAT = confi.bool(
        "OPA_V0_COMPAT",
        True,
        description="Set to true to enable OPA v0 compatibility mode (--v0-compatible flag). This "
        "merges with INLINE_OPA_CONFIG.v0_compatible - if either is enabled, the flag will be "
        "added to OPA",
    )

    INLINE_OPA_LOG_FORMAT: EngineLogFormat = confi.enum(
        "INLINE_OPA_LOG_FORMAT",
        EngineLogFormat,
        EngineLogFormat.NONE,
        description="The log format to use for inline OPA logs. With none, OPA runs with "
        "--log-level=error, and its errors are logged only when it exits with an error code",
    )

    # Cedar runner configuration (Cedar-engine can optionally be run by OPAL) ----------------

    # whether or not OPAL should run the Cedar agent by itself in the same container
    INLINE_CEDAR_ENABLED = confi.bool(
        "INLINE_CEDAR_ENABLED",
        True,
        description="Whether or not OPAL should run the Cedar agent by itself in the same "
        "container",
    )

    INLINE_CEDAR_EXEC_PATH = confi.str(
        "INLINE_CEDAR_EXEC_PATH",
        None,
        description="Path to the Cedar Agent executable. Defaults to searching for 'cedar-agent' "
        "binary in PATH if not specified.",
    )

    # if inline Cedar is indeed enabled, user can pass cli options
    # (configuration) that affects how the agent will run
    INLINE_CEDAR_CONFIG = confi.model(
        "INLINE_CEDAR_CONFIG",
        CedarServerOptions,
        # defaults are being set according to CedarServerOptions pydantic definitions (see class)
        {},
        description="CLI options used when running the Cedar agent inline",
    )

    INLINE_CEDAR_LOG_FORMAT: EngineLogFormat = confi.enum(
        "INLINE_CEDAR_LOG_FORMAT",
        EngineLogFormat,
        EngineLogFormat.NONE,
        description="The log format to use for inline Cedar logs. With none, the agent's errors "
        "are logged only when it exits with an error code",
    )

    # general configuration for pub/sub clients
    KEEP_ALIVE_INTERVAL = confi.int(
        "KEEP_ALIVE_INTERVAL",
        0,
        description="The interval (in seconds) for sending keep-alive messages",
    )
    API_DOCS_ENABLED = confi.bool(
        "API_DOCS_ENABLED",
        True,
        description="Serve the API docs: /docs, /redoc and /openapi.json, which need "
        "no token and map every route. Set to false to serve none of them.",
    )
    NO_RPC_LOGS = confi.bool(
        "NO_RPC_LOGS",
        True,
        description="Suppress DEBUG logs of the websocket RPC/pub-sub libraries, which "
        "include whole messages, such as data updates with their fetch headers (INFO "
        "and above are kept)",
    )
    RECONNECT_RELOAD_JITTER_SECONDS = confi.float(
        "RECONNECT_RELOAD_JITTER_SECONDS",
        0,
        description="When a connection to the server comes back, the client reloads its "
        "policy and data in full: at once with 0, the default. Above 0, it first waits a "
        "random time of up to this many seconds, so that many clients that reconnect "
        "together (after a server restart) do not all reload at once. They then decide "
        "with the policy and data they had for that much longer. The first connection "
        "after start always reloads at once.",
    )
    PUBSUB_MAX_MESSAGE_BYTES = confi.int(
        "PUBSUB_MAX_MESSAGE_BYTES",
        1024 * 1024,
        description="The largest message, in bytes, the client takes on its pub/sub "
        "connections to the server. A bigger message closes the connection: the "
        "client logs a warning and reconnects. Keep it above the server's "
        "OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES and OPAL_DATA_UPDATE_MAX_BYTES and raise "
        "them together. 0 sets no limit.",
    )

    # Opal Server general configuration -------------------------------------------

    # opal server url
    SERVER_URL = confi.str(
        "SERVER_URL",
        "http://localhost:7002",
        flags=["-s"],
        description="The URL of the OPAL server",
    )
    # opal server pubsub url
    OPAL_WS_ROUTE = "/ws"
    SERVER_WS_URL = confi.str(
        "SERVER_WS_URL",
        # confi.delay passes the lambda the setting its parameter names
        confi.delay(lambda SERVER_URL="": _websocket_url(SERVER_URL)),  # noqa: N803
        description="The WebSocket URL of the OPAL server",
    )
    SERVER_PUBSUB_URL = confi.str(
        "SERVER_PUBSUB_URL",
        confi.delay("{SERVER_WS_URL}" + f"{OPAL_WS_ROUTE}"),
        description="The Pub/Sub URL of the OPAL server",
    )

    # opal server auth token
    CLIENT_TOKEN = confi.str(
        "CLIENT_TOKEN",
        "THIS_IS_A_DEV_SECRET",
        description="The authentication token for the OPAL server",
        flags=["-t"],
        sensitive=True,
    )

    # client-api server
    CLIENT_API_SERVER_WORKER_COUNT = confi.int(
        "CLIENT_API_SERVER_WORKER_COUNT",
        1,
        description="(if run via CLI) Worker count for the opal-client's internal server",
    )

    CLIENT_API_SERVER_HOST = confi.str(
        "CLIENT_API_SERVER_HOST",
        "127.0.0.1",
        description="(if run via CLI)  Address for the opal-client's internal server to bind",
    )

    CLIENT_API_SERVER_PORT = confi.int(
        "CLIENT_API_SERVER_PORT",
        7000,
        description="(if run via CLI)  Port for the opal-client's internal server to bind",
    )

    WAIT_ON_SERVER_LOAD = confi.bool(
        "WAIT_ON_SERVER_LOAD",
        False,
        description="If set, client would wait for 200 from server's loadlimit endpoint before "
        "starting background tasks",
    )

    # Policy updater configuration ------------------------------------------------

    # directories in policy repo we should subscribe to for policy code (rego) modules
    POLICY_SUBSCRIPTION_DIRS = confi.list(
        "POLICY_SUBSCRIPTION_DIRS",
        ["."],
        delimiter=":",
        description="Directories in the policy repo to subscribe to for policy code (rego) modules",
    )

    # Data updater configuration --------------------------------------------------
    DATA_UPDATER_ENABLED = confi.bool(
        "DATA_UPDATER_ENABLED",
        True,
        description="If set to False, opal client will not listen to dynamic data updates. "
        "Dynamic data fetching will be completely disabled.",
    )

    DATA_TOPICS = confi.list(
        "DATA_TOPICS",
        [DEFAULT_DATA_TOPIC],
        description="Data topics to subscribe to",
    )

    DEFAULT_DATA_SOURCES_CONFIG_URL = confi.str(
        "DEFAULT_DATA_SOURCES_CONFIG_URL",
        confi.delay("{SERVER_URL}/data/config"),
        description="Default URL to fetch data configuration from",
    )

    READY_WAITS_FOR_ALL_DATA_SOURCES = confi.bool(
        "READY_WAITS_FOR_ALL_DATA_SOURCES",
        False,
        description="If set, /ready answers 200 only once every entry of the data "
        "sources configuration the client loaded, a periodic entry's first run "
        "included, has been fetched and saved, and a policy update has been saved. "
        "Once ready, the client stays ready through later reloads. Off (the "
        "default), /ready answers 200 once a policy update and one data update "
        "have been saved. A restart of the inline engine starts the wait anew.",
    )

    SHOULD_REPORT_ON_DATA_UPDATES = confi.bool(
        "SHOULD_REPORT_ON_DATA_UPDATES",
        False,
        description="Should the client report on updates to callbacks defined in "
        "DEFAULT_UPDATE_CALLBACKS or within the given updates",
    )
    DEFAULT_UPDATE_CALLBACK_CONFIG = confi.model(
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig,
        {
            "method": "post",
            "headers": BUILT_IN_CALLBACK_HEADERS,
            "process_data": False,
        },
        description="Configuration for the default update callback. With headers of its "
        "own, the built-in DEFAULT_UPDATE_CALLBACKS is sent those and not CLIENT_TOKEN.",
        # headers may carry the callback's auth
        sensitive=True,
    )

    DEFAULT_UPDATE_CALLBACKS = confi.model(
        "DEFAULT_UPDATE_CALLBACKS",
        UpdateCallback,
        # confi.delay passes the lambda the setting its parameter names
        confi.delay(lambda SERVER_URL="": built_in_update_callback(SERVER_URL)),  # noqa: N803
        description="Where/How the client should report on the completion of data updates. "
        "When not set, to the OPAL server's own callback route, with CLIENT_TOKEN. No "
        "callback that is set here is sent that token.",
        # callback urls can embed auth, and their configs auth headers
        sensitive=True,
    )

    # OPA transaction log / healthcheck policy ------------------------------------
    HEALTH_REFLECTS_LAST_UPDATE = confi.bool(
        "HEALTH_REFLECTS_LAST_UPDATE",
        False,
        description="If set, the OPA client reports unhealthy (/healthy, and the "
        "healthcheck policy's healthy rule) while its latest policy update or its "
        "latest data update failed, until one of that kind succeeds. Off (the "
        "default), it stays healthy once each kind has succeeded once.",
    )
    OPA_HEALTH_CHECK_POLICY_ENABLED = confi.bool(
        "OPA_HEALTH_CHECK_POLICY_ENABLED",
        False,
        description="Should we load a special healthcheck policy into OPA that checks "
        "that opa was synced correctly and is ready to answer to authorization queries",
    )

    OPAL_CLIENT_STAT_ID = confi.str(
        "OPAL_CLIENT_STAT_ID",
        None,
        description="Unique client statistics identifier. When it is not set, or "
        "empty, OPAL client makes one up each time it starts: CLIENT_ followed by 32 "
        "random hex digits.",
    )

    OPA_HEALTH_CHECK_POLICY_PATH = "engine/healthcheck/opal.rego"

    SCOPE_ID = confi.str("SCOPE_ID", "default", description="OPAL Scope ID")

    STORE_BACKUP_PATH = confi.str(
        "STORE_BACKUP_PATH",
        "/opal/backup/opa.json",
        description="Path to backup policy store's data to",
    )
    STORE_BACKUP_INTERVAL = confi.int(
        "STORE_BACKUP_INTERVAL",
        60,
        description="Interval in seconds to backup policy store's data",
    )
    OFFLINE_MODE_ENABLED = confi.bool(
        "OFFLINE_MODE_ENABLED",
        False,
        description="If set, opal client will try to load policy store from backup file and "
        "operate even if server is unreachable. Ignored if INLINE_OPA_ENABLED=False",
    )
    DEFAULT_OPAL_SERVER_CONNECTIVITY_DISABLED = confi.bool(
        "DEFAULT_OPAL_SERVER_CONNECTIVITY_DISABLED",
        False,
        description="If set together with OFFLINE_MODE_ENABLED, the client will not connect to the "
        "OPAL server when a valid backup is loaded. Can be toggled at runtime via the "
        "/opal-server/connectivity endpoints.",
    )
    DATA_UPDATE_FETCH_PROVIDERS = confi.list(
        "DATA_UPDATE_FETCH_PROVIDERS",
        [],
        description="The fetch providers a data source entry, or a callback a data "
        "update names, may choose (config.fetcher; none means HttpFetchProvider, which "
        "must then be listed too). An entry choosing another is refused with a "
        "warning, and such a callback dropped. Empty (the default): any registered "
        "provider.",
    )

    SPLIT_ROOT_DATA = confi.bool(
        "SPLIT_ROOT_DATA", False, description="Split writing data updates to root path"
    )

    _deprecated_names = (("DATA_UPDATER_CONN_RETRY", "DATA_STORE_CONN_RETRY"),)

    @override
    def on_load(self) -> None:
        """Uses the deprecated DATA_STORE_CONN_RETRY, when set, as DATA_UPDATER_CONN_RETRY."""
        if self.DATA_STORE_CONN_RETRY is not None:
            # You should use `DATA_UPDATER_CONN_RETRY`, but that's for backwards compatibility
            self.DATA_UPDATER_CONN_RETRY = self.DATA_STORE_CONN_RETRY


opal_client_config = OpalClientConfig(prefix="OPAL_")
