from pathlib import Path

from opal_common.authentication.types import EncryptionKeyFormat, JWTAlgorithm
from opal_common.confi import Confi, confi

_LOG_FORMAT_WITHOUT_PID = (
    "<green>{time}</green> | <blue>{name: <40}</blue>|<level>{level:^6} | {message}</level>"
    "\n{exception}"
)
_LOG_FORMAT_WITH_PID = (
    "<green>{time}</green> | {process} | <blue>{name: <40}</blue>|<level>{level:^6} | "
    "{message}</level>\n{exception}"
)

# loguru's levels, which it knows in capitals only.
LOG_LEVELS = ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL")


class OpalCommonConfig(Confi):
    """The settings opal-server and opal-client share."""

    ALLOWED_ORIGINS = confi.list(
        "ALLOWED_ORIGINS", ["*"], description="List of allowed origins for CORS"
    )
    # Logging
    # - Log formatting
    LOG_FORMAT_INCLUDE_PID = confi.bool(
        "LOG_FORMAT_INCLUDE_PID",
        False,
        description="Whether the default LOG_FORMAT includes the process ID. A format "
        "set in LOG_FORMAT is used as it is.",
    )
    LOG_FORMAT = confi.str(
        "LOG_FORMAT",
        confi.delay(
            lambda LOG_FORMAT_INCLUDE_PID=False: (  # noqa: N803  # names the setting it reads
                _LOG_FORMAT_WITH_PID if LOG_FORMAT_INCLUDE_PID else _LOG_FORMAT_WITHOUT_PID
            )
        ),
        description="The format of the log messages",
    )
    LOG_TRACEBACK = confi.bool(
        "LOG_TRACEBACK", True, description="Include traceback in log messages"
    )
    LOG_DIAGNOSE = confi.bool(
        "LOG_DIAGNOSE",
        False,
        description="Include diagnosis (local variable values) in tracebacks. "
        "Off by default because loguru renders raw variable values, which can "
        "leak credentials (e.g. auth headers/tokens) into logs - only enable for "
        "local debugging. Also gates verbose git SSH protocol tracing "
        "(GIT_TRACE/GIT_CURL_VERBOSE on SSH clones), which adds noisy protocol/"
        "host disclosure to logs.",
    )
    LOG_COLORIZE = confi.bool("LOG_COLORIZE", True, description="Colorize log messages")
    LOG_SERIALIZE = confi.bool("LOG_SERIALIZE", False, description="Serialize log messages")
    LOG_PIPE_TO_STDERR = confi.bool(
        "LOG_PIPE_TO_STDERR",
        True,
        description="Should we send logs to stderr? otherwise to stdout",
    )
    #  - log level
    LOG_LEVEL = confi.choice(
        "LOG_LEVEL",
        LOG_LEVELS,
        "INFO",
        description="The log level to show, in any case",
    )
    #  - Which modules should be logged
    LOG_MODULE_EXCLUDE_LIST = confi.list(
        "LOG_MODULE_EXCLUDE_LIST",
        ["uvicorn"],
        description="Module names to leave out of the console output (stderr, or stdout "
        "with LOG_PIPE_TO_STDERR off): a name leaves out every module whose name "
        "starts with it. The log file (LOG_TO_FILE) is not filtered: it gets every "
        "module's records.",
    )
    LOG_MODULE_INCLUDE_LIST = confi.list(
        "LOG_MODULE_INCLUDE_LIST",
        ["uvicorn.protocols.http", "uvicorn.lifespan", "uvicorn.server"],
        description="Module names to log even when LOG_MODULE_EXCLUDE_LIST excludes "
        "them: by default uvicorn.protocols.http, uvicorn.lifespan and "
        "uvicorn.server are logged, although uvicorn is excluded. uvicorn.lifespan "
        "logs the application's startup and shutdown, and the traceback of a startup "
        "or shutdown that fails; uvicorn.server logs the worker's start and stop, "
        "and an address it cannot bind. Like LOG_MODULE_EXCLUDE_LIST, it applies to "
        "the console output only.",
    )
    LOG_PATCH_UVICORN_LOGS = confi.bool(
        "LOG_PATCH_UVICORN_LOGS",
        True,
        description="Should we takeover UVICORN's logs so they appear in the main logger",
    )
    # - Log to file as well ( @see https://github.com/Delgan/loguru#easier-file-logging-with-rotation--retention--compression)
    LOG_TO_FILE = confi.bool("LOG_TO_FILE", False, description="Should we log to a file")

    LOG_FILE_PATH = confi.str(
        "LOG_FILE_PATH",
        "opal_{time}.log",
        description="path to save log file",
    )
    LOG_FILE_ROTATION = confi.str(
        "LOG_FILE_ROTATION", "250 MB", description="Log file rotation size"
    )
    LOG_FILE_RETENTION = confi.str(
        "LOG_FILE_RETENTION", "10 days", description="Log file retention time"
    )
    LOG_FILE_COMPRESSION = confi.str(
        "LOG_FILE_COMPRESSION", None, description="Log file compression format"
    )
    LOG_FILE_SERIALIZE = confi.bool(
        "LOG_FILE_SERIALIZE", True, description="Serialize log messages in file"
    )
    LOG_FILE_LEVEL = confi.choice(
        "LOG_FILE_LEVEL",
        LOG_LEVELS,
        "INFO",
        description="The log level to show in file, in any case",
    )

    STATISTICS_ENABLED = confi.bool(
        "STATISTICS_ENABLED",
        False,
        description="Set if OPAL server will collect statistics about OPAL clients may cause a "
        "small performance hit",
    )
    STATISTICS_ADD_CLIENT_CHANNEL = confi.str(
        "STATISTICS_ADD_CLIENT_CHANNEL",
        "__opal_stats_add",
        description="The topic to update about new OPAL clients connection",
    )
    STATISTICS_REMOVE_CLIENT_CHANNEL = confi.str(
        "STATISTICS_REMOVE_CLIENT_CHANNEL",
        "__opal_stats_rm",
        description="The topic to update about OPAL clients disconnection",
    )

    # Fetching Providers
    # - where to load providers from
    FETCH_PROVIDER_MODULES = confi.list(
        "FETCH_PROVIDER_MODULES",
        ["opal_common.fetcher.providers"],
        description="List of modules to load fetch providers from",
    )

    # Fetching engine
    # Max number of worker tasks handling fetch events concurrently
    FETCHING_WORKER_COUNT = confi.int(
        "FETCHING_WORKER_COUNT",
        6,
        description="Max number of worker tasks handling fetch events concurrently",
    )
    # Time in seconds to wait on the queued fetch task.
    FETCHING_CALLBACK_TIMEOUT = confi.int(
        "FETCHING_CALLBACK_TIMEOUT",
        10,
        description="Time in seconds to wait on the queued fetch task",
    )
    # Time in seconds to wait for queuing a new task (if the queue is full)
    FETCHING_ENQUEUE_TIMEOUT = confi.int(
        "FETCHING_ENQUEUE_TIMEOUT",
        10,
        description="Time in seconds to wait for queuing a new task (if the queue is full)",
    )

    GIT_SSH_KEY_FILE = confi.str(
        "GIT_SSH_KEY_FILE",
        str(Path.home() / ".ssh/opal_repo_ssh_key"),
        description="Path to the SSH key file for Git",
    )
    GIT_SSH_KNOWN_HOSTS = confi.str(
        "GIT_SSH_KNOWN_HOSTS",
        None,
        description="Outside scopes mode: the path of a known_hosts file to verify "
        "the policy repository's SSH host key against. When set, a clone or fetch "
        "over SSH goes ahead only if the host's key is in this file, which is never "
        "written to, whether POLICY_REPO_SSH_KEY is set or not. When unset (the "
        "default) and POLICY_REPO_SSH_KEY is set, host keys are trusted on first "
        "use: the host's key is checked against the server user's "
        "~/.ssh/known_hosts and /etc/ssh/ssh_known_hosts (read, never written) and "
        "against the server's record, opal_known_hosts beside GIT_SSH_KEY_FILE; a "
        "host none of them names is recorded there, and a host whose key is not the "
        "one they have is refused. When both are unset, ssh's own configuration "
        "checks the host: by default it must be in ~/.ssh/known_hosts or "
        "/etc/ssh/ssh_known_hosts.",
    )

    # Trust self signed certificates (Advanced Usage - only affects OPAL client) ---------------
    # DO NOT change these defaults unless you absolutely know what you are doing!
    # By default, OPAL client only trusts SSL certificates that are signed by a public recognized
    # CA (certificate authority).
    # However, sometimes (mostly in on-prem setups or in dev environments) users setup their own
    # self-signed certificates.
    # We allow OPAL client to trust these certificates, by changing the following config vars.
    CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED = confi.bool(
        "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED",
        False,
        description="Whether or not OPAL Client will trust HTTPs connections protected by self "
        "signed certificates. DO NOT USE THIS IN PRODUCTION!",
    )
    CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE = confi.str(
        "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE",
        None,
        description="A path to your own CA public certificate file (usually a .crt or a .pem "
        "file). Certificates signed by this issuer will be trusted by OPAL Client. DO NOT USE "
        "THIS IN PRODUCTION!",
    )

    # security
    AUTH_PUBLIC_KEY_FORMAT = confi.enum(
        "AUTH_PUBLIC_KEY_FORMAT",
        EncryptionKeyFormat,
        EncryptionKeyFormat.ssh,
        description="Format of the public key for authentication",
    )
    AUTH_PUBLIC_KEY = confi.delay(
        lambda AUTH_PUBLIC_KEY_FORMAT=None: confi.public_key(  # noqa: N803  # names the setting it reads
            "AUTH_PUBLIC_KEY",
            default=None,
            key_format=AUTH_PUBLIC_KEY_FORMAT,
            description="Public key for authentication",
        )
    )
    AUTH_DISABLED = confi.bool(
        "AUTH_DISABLED",
        False,
        description="Run opal-server or opal-client with authentication off, for "
        "local use only: without AUTH_PUBLIC_KEY every route (and the server's /ws) "
        "takes requests without a token. Off (the default), the server and the "
        "client refuse to start without AUTH_PUBLIC_KEY; on, they refuse to start "
        "with it, since the two contradict.",
    )
    AUTH_JWT_ALGORITHM = confi.enum(
        "AUTH_JWT_ALGORITHM",
        JWTAlgorithm,
        JWTAlgorithm.RS256,
        description="jwt algorithm, possible values: see: https://pyjwt.readthedocs.io/en/stable/algorithms.html",
    )
    AUTH_JWT_AUDIENCE = confi.str(
        "AUTH_JWT_AUDIENCE",
        "https://api.opal.ac/v1/",
        description="Audience for JWT authentication",
    )
    AUTH_JWT_ISSUER = confi.str(
        "AUTH_JWT_ISSUER",
        "https://opal.ac/",
        description="Issuer for JWT authentication",
    )
    AUTH_SIGNING_KID = confi.str(
        "AUTH_SIGNING_KID",
        None,
        description="The key id (kid) of the key pair in AUTH_PUBLIC_KEY and "
        "AUTH_PRIVATE_KEY. Set, the server writes it in the header of each token it "
        "signs and lists the key with this kid and its alg in its JWKS, and a token "
        "whose header names it is checked with AUTH_PUBLIC_KEY. Unset by default: "
        "tokens and the JWKS carry no kid.",
    )
    AUTH_VERIFICATION_KEYS = confi.str(
        "AUTH_VERIFICATION_KEYS",
        None,
        description="A JWKS document (JSON) of further public keys that tokens may be "
        "signed with, each with its kid and its one asymmetric alg. With this or "
        "AUTH_SIGNING_KID set, a token with a kid is checked with that kid's key and "
        "algorithm only, an unknown kid is refused, and a token without a kid is "
        "checked with AUTH_PUBLIC_KEY. The server's JWKS lists these keys after its "
        "own. Empty by default.",
    )
    POLICY_REPO_POLICY_EXTENSIONS = confi.list(
        "POLICY_REPO_POLICY_EXTENSIONS",
        [".rego"],
        description="List of extensions to serve as policy modules",
    )

    ENABLE_METRICS = confi.bool("ENABLE_METRICS", False, description="Enable metrics collection")

    HTTP_FETCHER_PROVIDER_CLIENT = confi.choice(
        "HTTP_FETCHER_PROVIDER_CLIENT",
        ("aiohttp", "httpx"),
        "aiohttp",
        description="The client the HTTP fetch provider fetches data with: aiohttp "
        "or httpx, in any case. Another value stops OPAL at startup.",
    )
    HTTP_FETCHER_TIMEOUT = confi.float(
        "HTTP_FETCHER_TIMEOUT",
        5,
        description="Timeout in seconds for the requests of the HTTP fetch "
        "provider, which fetches data sources over http and https. With aiohttp "
        "(see HTTP_FETCHER_PROVIDER_CLIENT) it bounds the whole request; with httpx "
        "it bounds each of connecting, writing the request, reading the response "
        "and waiting for a pooled connection. 0 or less, inf or nan stops OPAL at "
        "start.",
        finite=True,
        above=0,
    )
    HTTP_FETCHER_SECOND_REQUEST_AFTER = confi.float(
        "HTTP_FETCHER_SECOND_REQUEST_AFTER",
        0,
        description="Seconds without a byte from the source after which the HTTP fetch provider "
        "sends the same request again, beside the first. The first answer that arrives whole is "
        "used, and the other request is ended. While both are silent, a new one takes the place "
        "of the second after twice as long, four times as long and so on, until "
        "HTTP_FETCHER_TIMEOUT ends the first. An error to a later request ends only that one. "
        "Only for a GET without data. 0 (the default), or HTTP_FETCHER_TIMEOUT or more, turns it "
        "off. A number below 0, inf or nan stops OPAL at start.",
        finite=True,
        at_least=0,
    )
    DATA_UPDATE_ALLOWED_HOSTS = confi.list(
        "DATA_UPDATE_ALLOWED_HOSTS",
        [],
        description="The hosts (names or IP addresses, comma-separated; ports not "
        "looked at) data source entries and the callbacks of data update messages may "
        "reach, on top of OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES; the HTTP fetch "
        "provider follows redirects only to them, for the client's own update "
        "callbacks too. Empty (the default): any host.",
    )
    DATA_UPDATE_ALLOWED_METHODS = confi.list(
        "DATA_UPDATE_ALLOWED_METHODS",
        [],
        description="The HTTP methods data source entries may fetch with "
        "(comma-separated, such as GET). Empty (the default): any method.",
    )
    DATA_UPDATE_ALLOW_LOCAL_ADDRESSES = confi.bool(
        "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES",
        False,
        description="Whether data source entries, and the callbacks of data update "
        "messages, may make OPAL client send requests to its own host or link: a host "
        "that is, or resolves to, a loopback, link-local, 0.0.0.0/8 or cloud metadata "
        "address, or the name localhost. Off by default: such an entry or callback, "
        "or a redirect its request follows there, is refused with a WARNING. Private "
        "addresses are allowed either way. Either way, an entry or a message's "
        "callback is refused on the policy store's port (OPAL_POLICY_STORE_URL) when "
        "its URL names the store's host, or when its request would connect to an "
        "address the store's host resolves to or, for a policy store on this "
        "machine, to one of the machine's own addresses. An address that forwards "
        "to the store from elsewhere, such as a Kubernetes Service or a load "
        "balancer, is not recognised. The client's own update callbacks "
        "(OPAL_DEFAULT_UPDATE_CALLBACKS, the callbacks API) are not checked.",
    )
    HTTP_FETCHER_MAX_RESPONSE_BYTES = confi.int(
        "HTTP_FETCHER_MAX_RESPONSE_BYTES",
        1024**3,
        description="The largest response body OPAL client reads, in bytes, counted "
        "after decompression: from a data source (HTTP fetch provider), and the "
        "data-sources config and policy bundle from the OPAL server. OPAL server reads "
        "the data config from an external_source_url under it too "
        "(OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH). A bigger response is refused with a "
        "warning, and that fetch fails; the server answers its client 502. The limit "
        "applies to each response on its own. 0 sets no limit. An error reply to a "
        "policy bundle request is read and logged up to 64 KiB, or up to this limit "
        "when it is smaller.",
    )
    HTTP_FETCHER_WARN_RESPONSE_BYTES = confi.int(
        "HTTP_FETCHER_WARN_RESPONSE_BYTES",
        10 * 1024**2,
        description="The response body size, in bytes, counted after decompression, "
        "over which the HTTP fetch provider logs a WARNING with the data source's "
        "URL (credentials masked) and the size: a policy store can run out of memory "
        "storing that much data. The response is still used. opal-client's "
        "OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES warns of an entry's data from any "
        "fetch provider, with its dst_path. 0 turns the warning off.",
    )


opal_common_config = OpalCommonConfig(prefix="OPAL_")
