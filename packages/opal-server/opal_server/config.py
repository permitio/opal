import pathlib
from enum import Enum
from typing import override

from opal_common.authentication.types import EncryptionKeyFormat
from opal_common.confi import Confi
from opal_common.schemas.data import DEFAULT_DATA_TOPIC, ServerDataSourceConfig
from opal_common.schemas.webhook import GitWebhookRequestParams

confi = Confi(prefix="OPAL_")


class PolicySourceTypes(str, Enum):  # noqa: UP042  # StrEnum would change str() of a member
    """Where the server gets its policy: a git repository or an API bundle server."""

    Git = "GIT"
    Api = "API"


class PolicyBundleServerType(str, Enum):  # noqa: UP042  # StrEnum would change str() of a member
    """How the server authenticates with an API bundle server."""

    HTTP = "HTTP"
    AWS_S3 = "AWS-S3"


class OpalServerConfig(Confi):
    """The OPAL_* settings of opal-server."""

    CLIENT_LOAD_LIMIT_NOTATION: str | None = confi.str(
        "CLIENT_LOAD_LIMIT_NOTATION",
        None,
        description="If supplied, GET /loadlimit is rate limited, across all callers of "
        "a server worker; opal-client with WAIT_ON_SERVER_LOAD asks it until it answers "
        "200 before it connects, so this spreads out the connections of the clients "
        "that wait on it. /ws itself is not limited. With authentication on, the route "
        "needs a valid token (opal-client sends its own) and answers 401 without one, "
        "before the request counts against the limit; with authentication off, anyone "
        "who reaches the server can use up the limit. The limit is one budget for all "
        "token holders; CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION caps what each token may "
        "use of it. Format is `limits`-style notation (e.g '10 per second'), see link: "
        "https://limits.readthedocs.io/en/stable/quickstart.html#rate-limit-string-notation"
        "; a value the server cannot read stops the start.",
    )
    CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION: str | None = confi.str(
        "CLIENT_LOAD_LIMIT_PER_TOKEN_NOTATION",
        None,
        description="If supplied, GET /loadlimit is also rate limited for each token, "
        "keyed by a hash of the caller's bearer token, and answers 429 past this limit. "
        "It is checked before CLIENT_LOAD_LIMIT_NOTATION, and a request it refuses is not "
        "counted by that shared limit, so one token holder cannot use up the shared limit "
        "and hold back the start of the other clients that wait on the route. Empty by "
        "default: a fleet often shares one token, so any default share would cut the "
        "limit set in CLIENT_LOAD_LIMIT_NOTATION. With CLIENT_LOAD_LIMIT_NOTATION set, "
        "authentication on and this empty, the server logs a WARNING at start. With "
        "authentication off it has no effect. Same notation as "
        "CLIENT_LOAD_LIMIT_NOTATION; a value the server cannot read stops the start.",
    )
    # The URL for the backbone pub/sub server (e.g. Postgres, Kfaka, Redis) @see
    BROADCAST_URI: str | None = confi.str(
        "BROADCAST_URI",
        None,
        description="The URL for the backbone pub/sub server. Unset or empty, the server has "
        "no broadcaster, which suits one server with one worker.",
    )
    # The name to be used for segmentation in the backbone pub/sub (e.g. the Kafka topic)
    BROADCAST_CHANNEL_NAME = confi.str(
        "BROADCAST_CHANNEL_NAME",
        "EventNotifier",
        description="The name to be used for segmentation in the backbone pub/sub",
    )
    BROADCAST_RECONNECT_ENABLED = confi.bool(
        "BROADCAST_RECONNECT_ENABLED",
        True,
        description="No effect since 0.10.1: the broadcaster always reconnects to the "
        "backbone, and keeps the clients connected meanwhile. The server still accepts the "
        "setting, and logs a warning at start when it is False.",
    )
    BROADCAST_RECONNECT_MAX_RETRIES = confi.int(
        "BROADCAST_RECONNECT_MAX_RETRIES",
        0,
        description="Failed attempts in a row to reach the backbone before the broadcaster "
        "gives up: the worker then closes its clients with code 1013 and restarts (0 = "
        "retry forever). A worker restarts no sooner than 30 seconds after it began reading "
        "the backbone, or BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS when that is longer, so "
        "while the backbone is down it restarts at most once in that time.",
    )
    BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS = confi.float(
        "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS",
        0.5,
        description="Longest wait in seconds after the broadcaster's first failed attempt to "
        "reach the backbone. It doubles with each further failure, up to "
        "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS, and half of each wait is random.",
    )
    BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS = confi.float(
        "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS",
        5.0,
        description="Longest wait in seconds between two of the broadcaster's attempts to "
        "reach the backbone. It is also the longest a worker that is subscribed again waits, "
        "after an outage, before it sends the broadcasts it held, unless "
        "BROADCAST_RESYNC_SETTLE_SECONDS is longer. A lower value sends updates to the other "
        "workers' clients sooner after an outage, and makes more attempts and log lines "
        "during one.",
    )
    BROADCAST_REPLAY_BUFFER_SIZE = confi.int(
        "BROADCAST_REPLAY_BUFFER_SIZE",
        10000,
        description="Max number of outbound broadcasts held while the backbone is down, or "
        "slower than 10 seconds, and sent in order once it is back (0 disables holding). On "
        "overflow the oldest held broadcasts are dropped, with one warning; the resync on "
        "reconnect still reconciles clients.",
    )
    BROADCAST_REPLAY_BUFFER_MAX_BYTES = confi.int(
        "BROADCAST_REPLAY_BUFFER_MAX_BYTES",
        64 * 1024 * 1024,
        description="Max total size, in bytes, of the outbound broadcasts held for "
        "replay, each counted as the message it sends to the backbone. On overflow the "
        "oldest held broadcasts are dropped. 0 bounds the buffer by "
        "BROADCAST_REPLAY_BUFFER_SIZE only.",
    )
    BROADCAST_RESYNC_ON_RECONNECT = confi.bool(
        "BROADCAST_RESYNC_ON_RECONNECT",
        True,
        description="After a backbone gap that may have lost updates, force this "
        "worker's connected clients to reconnect so they re-fetch full policy + data "
        "state (guarantees cross-instance consistency). With scopes on, the "
        "leader also runs one sync pass of every scope, so a refresh published "
        "during the gap is not lost (a source in backoff waits for its delay). "
        "Without scopes, the leader pulls the policy repository once after each gap "
        "whatever this setting is.",
    )
    BROADCAST_RESYNC_SETTLE_SECONDS = confi.float(
        "BROADCAST_RESYNC_SETTLE_SECONDS",
        2.0,
        description="How long a worker waits, at least, after the broadcaster subscribed "
        "again, before it sends the broadcasts it held: time for peer servers to subscribe "
        "again. After an outage with longer waits between the attempts it waits up to "
        "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS. The worker then waits a random time up to "
        "this before it resyncs its clients, so that the workers do not resync theirs at "
        "once. 0 or less removes this setting's part of both waits: the wait before the held "
        "broadcasts are sent is then still as long as the longest wait between the attempts in "
        "that outage, BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS at least. inf, -inf or nan stops "
        "the server at start.",
        finite=True,
    )
    BROADCAST_HEALTHCHECK_ENABLED = confi.bool(
        "BROADCAST_HEALTHCHECK_ENABLED",
        True,
        description="Make /healthcheck (readiness) and /healthz/live (liveness) "
        "reflect the broadcaster reader's health, so a k8s probe can route away "
        "from or restart a worker whose reader gave up while clients "
        "depend on it; in scopes mode /healthcheck also waits for the worker's own "
        "backbone subscription. Set to False to drop these broadcaster checks "
        "from both routes.",
    )
    BROADCAST_FREEZE_ON_DISCONNECT = confi.bool(
        "BROADCAST_FREEZE_ON_DISCONNECT",
        True,
        description="While the broadcaster's backbone is disconnected, freeze "
        "client-facing publishes on every worker instead of applying them on the worker "
        "that received them, so that an update that cannot reach the whole fleet is never "
        "served by just one worker. The reconnect resync (BROADCAST_RESYNC_ON_RECONNECT) "
        "is the recovery: clients re-fetch their configured data sources and policy, so "
        "the updates those cover are reconciled, while one-off updates outside them "
        "(inline data payloads, ad-hoc fetch URLs) published during the gap are dropped, "
        "not deferred. A scope's policy change is not lost either way: the scopes leader "
        "tells the scope's clients again once the gap is over. POST /data/config and "
        "POST /scopes/{scope_id}/data/update still answer a data update frozen this way with "
        "200, and add delivered: false to the "
        "answer; the data entries of a PUT /scopes are sent once the gap is over, and until "
        "then one with a revision answers 503 after it stored the scope, and one without a "
        "revision answers 201 and logs a warning; "
        "each frozen publish counts opal_server.broadcast.frozen_publishes. Since "
        "0.10.1 a worker that has not been able to reach the backbone since it started, as "
        "when it starts while the backbone is down, freezes too, and resyncs its clients "
        "once the backbone is back. A worker that lost the backbone alone freezes too: "
        "what it froze reaches no client of any worker, and only its own clients resync, "
        "so send a data update answered with delivered: false again. Internal "
        "coordination topics (statistics, keepalive, the git webhook trigger, the scopes' "
        "cache purge) are not frozen, and keep being delivered locally and buffered for "
        "replay. It takes effect only with "
        "BROADCAST_RESYNC_ON_RECONNECT on: with the resync off, the server does not freeze "
        "and logs a warning. Set to False for the earlier behavior, where the receiving "
        "worker's own clients get an update at once and the other workers' only after the "
        "reconnect.",
    )

    # server security
    AUTH_PRIVATE_KEY_FORMAT = confi.enum(
        "AUTH_PRIVATE_KEY_FORMAT",
        EncryptionKeyFormat,
        EncryptionKeyFormat.pem,
        description="The format of the private key for authentication",
    )
    AUTH_PRIVATE_KEY_PASSPHRASE: str | None = confi.str(
        "AUTH_PRIVATE_KEY_PASSPHRASE",
        None,
        description="The passphrase for the private key",
        sensitive=True,
    )

    AUTH_PRIVATE_KEY = confi.delay(
        lambda AUTH_PRIVATE_KEY_FORMAT=None,  # noqa: N803  # confi.delay reads it by name
        AUTH_PRIVATE_KEY_PASSPHRASE="": (  # noqa: N803  # confi.delay reads it by name
            confi.private_key(
                "AUTH_PRIVATE_KEY",
                default=None,
                key_format=AUTH_PRIVATE_KEY_FORMAT,
                passphrase=AUTH_PRIVATE_KEY_PASSPHRASE,
                description="The private key for authentication",
                sensitive=True,
            )
        )
    )

    AUTH_JWKS_URL = confi.str(
        "AUTH_JWKS_URL",
        "/.well-known/jwks.json",
        description="The URL for the JSON Web Key Set (JWKS)",
    )
    AUTH_JWKS_STATIC_DIR = confi.str(
        "AUTH_JWKS_STATIC_DIR",
        str(pathlib.Path.cwd() / "jwks_dir"),
        description="The directory for static JWKS files",
    )

    AUTH_MASTER_TOKEN: str | None = confi.str(
        "AUTH_MASTER_TOKEN",
        None,
        description="The master token for authentication",
        sensitive=True,
    )
    AUTH_REQUIRE_EXP = confi.bool(
        "AUTH_REQUIRE_EXP",
        True,
        description="Refuse a token without an exp claim (one that never expires) on "
        "every route (401) and on /ws (403). On by default; tokens from POST /token "
        "always carry exp. Set to false to accept such a token: the server then logs "
        "a warning at startup when it verifies tokens.",
    )
    # A string, not a confi.list: a list's parser drops the quotes of a JSON
    # list and keeps its brackets in the ids, which then revoke nothing. The
    # server reads it with opal_common.authentication.revoked_token_ids.
    AUTH_REVOKED_TOKEN_IDS = confi.str(
        "AUTH_REVOKED_TOKEN_IDS",
        "[]",
        description="Tokens to refuse on every route and on /ws, by their jti or sub "
        "claim: the jti POST /token reports in a token's details, or the id it was "
        "issued for. An id that is a UUID matches in any form (hyphenated or 32 hex "
        "digits, either case). Comma-separated ids or a JSON list of strings; the "
        "server does not start with a value in another form. Read at startup. Empty "
        "(the default) refuses none.",
    )
    AUTH_MAX_TOKEN_TTL_SECONDS = confi.int(
        "AUTH_MAX_TOKEN_TTL_SECONDS",
        3653 * 24 * 60 * 60,
        description="The longest lifetime (ttl), in seconds, of a token POST /token "
        "issues; a request for a longer one is refused with 400. 0 for no limit.",
    )

    # policy source watcher
    POLICY_SOURCE_TYPE = confi.enum(
        "POLICY_SOURCE_TYPE",
        PolicySourceTypes,
        PolicySourceTypes.Git,
        description="Set your policy source can be GIT / API",
    )
    POLICY_REPO_URL: str | None = confi.str(
        "POLICY_REPO_URL",
        None,
        description="Set your remote repo URL "
        "e.g:https://github.com/permitio/opal-example-policy-repo.git"
        "        , relevant only on GIT source type",
    )
    POLICY_BUNDLE_URL: str | None = confi.str(
        "POLICY_BUNDLE_URL",
        None,
        description="Set your API bundle URL, relevant only on API source type. The bundle is "
        "requested from this URL followed by /bundle.tar.gz; a URL with a query string whose "
        "path ends in /bundle.tar.gz already (a signed URL) is requested as written",
    )
    POLICY_REPO_CLONE_PATH = confi.str(
        "POLICY_REPO_CLONE_PATH",
        str(pathlib.Path.cwd() / "regoclone"),
        description="Base path to create local git folder inside it that manage policy change",
    )
    POLICY_REPO_CLONE_FOLDER_PREFIX = confi.str(
        "POLICY_REPO_CLONE_FOLDER_PREFIX",
        "opal_repo_clone",
        description="Prefix for the local git folder",
    )
    POLICY_REPO_REUSE_CLONE_PATH = confi.bool(
        "POLICY_REPO_REUSE_CLONE_PATH",
        False,
        description="Set if OPAL server should use a fixed clone path (and reuse if it already "
        "exists) instead of randomizing its suffix on each run",
    )
    POLICY_REPO_MAIN_BRANCH = confi.str(
        "POLICY_REPO_MAIN_BRANCH",
        "master",
        description="The main branch of the policy repository",
    )
    POLICY_REPO_SSH_KEY: str | None = confi.str(
        "POLICY_REPO_SSH_KEY",
        None,
        description="The SSH key for the policy repository",
        sensitive=True,
    )
    POLICY_REPO_MANIFEST_PATH = confi.str(
        "POLICY_REPO_MANIFEST_PATH",
        "",
        description="Path of the directory holding the '.manifest' file (new fashion), or of the "
        "manifest file itself (old fashion). Repo's root is used by default",
    )
    POLICY_REPO_FETCH_TIMEOUT = confi.float(
        "POLICY_REPO_FETCH_TIMEOUT",
        120.0,
        description="Seconds a git fetch of the policy repository gets, outside scopes mode "
        "(0 = no limit). git is stopped once they are over, with every process it started; "
        "the server logs an ERROR and fetches again after a random wait that grows up to 2 "
        "minutes. A scope's fetch has SCOPES_GIT_FETCH_TIMEOUT.",
    )
    POLICY_REPO_CLONE_TIMEOUT: float | None = confi.float(
        "POLICY_REPO_CLONE_TIMEOUT",
        None,
        description="Seconds the first clone of the policy repository gets, its retries "
        "included, outside scopes mode: git is stopped once they are over, and the server "
        "shuts down. When unset (the default), each try gets 5 times "
        "POLICY_REPO_FETCH_TIMEOUT, and the clone is tried again until it succeeds; 0 means "
        "no limit at all. A scope's clone has SCOPES_GIT_CLONE_TIMEOUT.",
    )
    SCOPES_GIT_FETCH_TIMEOUT = confi.float(
        "SCOPES_GIT_FETCH_TIMEOUT",
        120.0,
        description="Hard timeout in seconds for a single scope git fetch (a clone has "
        "SCOPES_GIT_CLONE_TIMEOUT): git is stopped at the timeout (see "
        "SCOPES_GIT_CLI_KILL_GRACE), and the op is logged and skipped, retried next "
        "cycle, so one unreachable repo never blocks boot or other scopes (0 = no "
        "timeout). A fetch that is not done early in it starts over once, on a new "
        "connection, and the timeout counts from there (see SCOPES_GIT_FIRST_TRY_SHARE). "
        "It covers the check of the source's URL before the op too, the "
        "lookup of its host name included (see SCOPES_GIT_ALLOW_LOCAL_ADDRESSES): a "
        "check that runs past it fails the op as a timeout, with an error that names "
        "the lookup, before git starts, and the op gets what the check left of it (a "
        "clone, what the check left of SCOPES_GIT_CLONE_TIMEOUT). A sync that is not "
        "part of a sync pass (a refresh, a PUT /scopes, the sync a policy bundle "
        "request asks for) and finds a git op of this process still running on its "
        "clone (until git has been stopped) waits for it to end as long as that op may "
        "live: its own timeout (this one for a fetch, SCOPES_GIT_CLONE_TIMEOUT for a "
        "clone) plus SCOPES_GIT_CLI_KILL_GRACE plus 40 seconds, by when git has been "
        "stopped, and before that as long for its first try, when it has one (its share "
        "of the timeout, plus the same grace and 40 seconds). It then syncs once more "
        "(with 0, it does not wait); a pass's sync "
        "skips that clone, and the next pass syncs it. No git op, and no sync waiting "
        "for one, delays the scopes leader's heartbeat (/healthz/live), which runs on "
        "a task of its own: a git op holds it only while it is still awaited past that "
        "time, and an op with no timeout never holds it.",
    )
    SCOPES_GIT_CLONE_TIMEOUT: float | None = confi.float(
        "SCOPES_GIT_CLONE_TIMEOUT",
        None,
        description="The hard timeout in seconds of a scope clone, which downloads the whole "
        "repository and takes longer than a fetch. git is stopped at it as a fetch is "
        "at SCOPES_GIT_FETCH_TIMEOUT (see SCOPES_GIT_CLI_KILL_GRACE), and a clone "
        "stopped there never lands: the next sync starts it over. When unset (the "
        "default), 5 times SCOPES_GIT_FETCH_TIMEOUT; 0 or less means no limit. Size it "
        "from a measured clone of the largest repository, with room to spare. The "
        "pre-fork scope preload runs a sync pass, which waits for each clone, so a "
        "start can take this long, and a clone's first try before it (see "
        "SCOPES_GIT_FIRST_TRY_SHARE; 1.25 times this by default), plus "
        "SCOPES_GIT_CLI_KILL_GRACE for each of the two, for each round "
        "of clones that remotes stall, a round being as many as the pass has slots "
        "for (see SCOPES_GIT_MAX_WORKERS): size a startup probe for it. The server "
        "does not start when it is below "
        "SCOPES_GIT_FETCH_TIMEOUT (no limit counting as the highest). "
        "A clone that runs up to this timeout never fails /healthz/live: see "
        "SCOPES_GIT_FETCH_TIMEOUT.",
    )
    SCOPES_GIT_FIRST_TRY_SHARE = confi.float(
        "SCOPES_GIT_FIRST_TRY_SHARE",
        0.25,
        description="The share of its timeout that the first try of a scope fetch or clone "
        "gets: a quarter by default, so 30 seconds of a fetch and 150 of a clone with the "
        "default timeouts. A connection to a git host that crawls stays slow until it ends, "
        "and a new one is almost always fast. So a git that is not done by then is stopped as "
        "at its timeout (see SCOPES_GIT_CLI_KILL_GRACE), and starts over on a new connection, "
        "with the whole timeout (SCOPES_GIT_FETCH_TIMEOUT, SCOPES_GIT_CLONE_TIMEOUT). It is "
        "one op all the same: only its last try counts as a timeout and backs the source off. "
        "Each time git starts over is logged at INFO, as is the end of a second try that "
        "succeeds, and counts in opal_server.scopes.git_ops_started_over. An op can therefore "
        "take that much longer than its timeout, plus one more stop. 0 gives git one try: set "
        "it where a repository always takes longer than the first try, over a link that is "
        "always slow. In scopes mode the server does not start when this is negative, 1 or "
        "more, or nan.",
    )
    SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES = confi.int(
        "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES",
        1000,
        description="The most branches a scope fetch names; a fetch that needs more fetches every "
        "branch, the clone's whole refspec, instead. A fetch asks the remote only for "
        "the branches its syncs need, each as one protocol v2 ref prefix, so the "
        "server lists and sends only those: a refresh, a PUT /scopes that changes a "
        "scope's source or branch, or a sync for a branch the clone lacks asks for its "
        "scope's branch; the syncs of a clone that wait for its lock while its fetch "
        "runs share the next fetch, which asks for the branches of those still "
        "waiting; a sync pass (at start, after a backbone gap, POST /scopes/refresh, "
        "the periodic one) asks for every branch the stored scopes track on the clone, "
        "or for every branch when they are more than this. A branch is asked for as a "
        "pattern, `+refs/heads/BRANCH*:refs/remotes/<remote>/BRANCH*`: one the remote "
        "does not have fails nothing, and the branches whose names start with it come "
        "too (`release` brings `release-2`). A name that cannot be a git ref, or whose "
        "`refs/remotes/<remote>/BRANCH` is 1,024 bytes or more, is never asked for. A "
        "fetch stands in for another sync's fetch of a branch only if it asked for "
        "that branch, started after that sync was asked for, and reached the remote: "
        "one that failed there makes each sync it stood for, outside a pass, fetch "
        "once more when the source's backoff allows (if that is within 300 seconds), "
        "and one that never reached it (the clone busy, a failure on this server's "
        "side) stands in for none. A clone that missed a refresh of one scope catches "
        "up when another server announces the commit, at the next fetch of that "
        "scope's branch, for any scope on it, or at the "
        "next sync pass, not at a fetch of another branch. The clients of every scope "
        "on a branch that a fetch moved are told. FETCH_HEAD's age is that of the "
        "clone's last fetch or clone "
        "that succeeded, whatever branches it asked for; when each branch was last "
        "fetched is the mtime of a file in the clone's .git/opal-fetched, set to the "
        "start of the fetch, one for a fetch of it that succeeded and one for one that "
        "reached the remote and failed (ALL for a clone or a fetch of every branch, "
        "which also removes the older files, FAILED for a fetch of every branch that "
        "failed, or a sync outside a sync pass that did not fetch the clone: its "
        "source in its failure backoff, a git operation still running on the clone, "
        "or its operation refused at SCOPES_GIT_MAX_ZOMBIES or "
        "SCOPES_GIT_HOST_SHARE). git matches each name against every branch the "
        "server lists (and, pruning, every branch the clone holds): on a repository "
        "with 63,000 branches, "
        "a fetch of 1,000 names took no longer than one of every branch without "
        "SCOPES_GIT_FETCH_PRUNE, and a longer list took longer. It also bounds git's "
        "command line, where the names go. 0: every fetch fetches every branch, as "
        "releases before 0.10.0 did. The server does not start when it is negative.",
    )
    SCOPES_GIT_SSH_KNOWN_HOSTS: str | None = confi.str(
        "SCOPES_GIT_SSH_KNOWN_HOSTS",
        None,
        description="The path of a known_hosts file to verify the git host's SSH key "
        "against. When set, a scope fetch or clone over SSH goes ahead only if the "
        "host's key is in this file (ssh's StrictHostKeyChecking=yes), and the file is "
        "never written to. Its lines are OpenSSH known_hosts lines; a host on a port "
        "other than 22 is written `[host]:port`. A relative path is resolved against "
        "the server's working directory on each op. When unset (the default), host "
        "keys are trusted on first use: the first SSH fetch or clone records the "
        "host's key, and a later one refuses a different key. A host the server user's "
        "~/.ssh/known_hosts names (the server's image lists GitHub's keys there) must "
        "instead have a key that file lists, and is not recorded; the file is read "
        "when it can be, as it is before each op, and never written. Its hashed names, "
        "patterns and @revoked keys count as ssh reads them. git records, in one file "
        "per host and port for every clone of a source there "
        "(git_sources/.host-HASH.known_hosts in BASE_DIR, HASH a hash of the host's "
        "name), the key of the type ssh negotiated. A clone made again keeps its "
        "record, and so does a new clone of a source on the host (a changed token or "
        "key makes one). A refused key fails the op with reason `host_key`, backs the "
        "source off, and logs an ERROR that names the file: when a host did change its "
        "key, update the server user's known_hosts if it names the host, and otherwise "
        "delete the record on each server, or replace the pod when BASE_DIR is on an "
        "emptyDir, then refresh the scope (POST /scopes/:scope_id/refresh, or a PUT of "
        "it), whose fetch records the new key: until then the source stays backed off. "
        "In scopes mode the server does not start when this names no readable file or "
        "its path holds whitespace, % or $, a quote or a backslash (ssh would read the "
        "path as a list, expand it, or take it as quoting); nor, with this unset, when "
        "BASE_DIR's git_sources path holds those. A file that becomes unreadable later "
        "fails "
        "each SSH fetch at once (counted with reason `local`).",
    )
    SCOPES_GIT_ALLOW_LOCAL_SOURCES = confi.bool(
        "SCOPES_GIT_ALLOW_LOCAL_SOURCES",
        False,
        description="Whether a scope's policy source may be a repository on the "
        "server's own disk: a file:// URL, or a path (git reads a URL with no "
        "colon, or a slash before its first colon, such as /srv/policy.git or "
        "./policy, as a path). Off by default: PUT /scopes refuses such a source "
        "with 422, and a stored scope with one (stored by an earlier release, or "
        "while this was on) is neither cloned nor fetched. Each sync of it then logs "
        "an ERROR that names this setting, counts reason `source_refused` in "
        "opal_server.scopes.git_op_failures and backs the source off; its clone, when "
        "there is one, is left as it is, and `GET /scopes/{scope_id}/policy` answers "
        "the scope 503 instead of serving it, with an ERROR that names this setting. "
        "git is then not allowed its file transport either. "
        "A clone or fetch of POLICY_REPO_URL (in scopes mode, the default "
        "scope's source) is not checked. Turn it on only where whoever can write "
        "scopes may read every repository the server can read, such as a "
        "development setup.",
    )
    SCOPES_GIT_ALLOW_LOCAL_ADDRESSES = confi.bool(
        "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES",
        False,
        description="Whether a scope's policy source may be on the server itself or "
        "its link: a loopback address (127.0.0.0/8, ::1), a link-local one "
        "(169.254.0.0/16, the cloud metadata address 169.254.169.254 among "
        "them, fe80::/10), an unspecified one (0.0.0.0/8, ::), a cloud "
        "metadata address outside those (100.100.100.200, fd00:ec2::254, "
        "fd20:ce::254, fd00:c1::a9fe:a9fe), Azure's platform address "
        "(168.63.129.16), or "
        "the name localhost, its subdomains, ip6-localhost or ip6-loopback. An "
        "IPv4 "
        "address is recognised in every form a resolver takes (127.1, "
        "2130706433, 0x7f000001), and an IPv6 address that carries one "
        "(IPv4-mapped, NAT64's 64:ff9b::/96, 6to4) as that IPv4 address. Off by "
        "default: PUT /scopes refuses such a source "
        "with 422, and a stored scope with one (stored by an earlier "
        "release, or while this was on) is neither cloned nor fetched; each sync of it "
        "logs an ERROR that names this setting, counts reason `source_refused` in "
        "opal_server.scopes.git_op_failures and backs the source off. Its clone, when "
        "there is one, is left as it is, and `GET /scopes/{scope_id}/policy` answers "
        "the scope 503 instead of serving it, with an ERROR that names this setting. "
        "Private addresses, such as 10.0.0.0/8, are refused as well, unless "
        "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES is on. "
        "PUT /scopes resolves no name; before each clone and fetch "
        "the source's host name is resolved once, on threads of its own (as many as "
        "SCOPES_GIT_MAX_WORKERS, none of those that build policy bundles) and within "
        "SCOPES_GIT_FETCH_TIMEOUT, and one that resolves to such an address then is "
        "refused the same way, but the clone it has, if any, is still served, without "
        "updates; one that resolves to none is refused too, with a "
        "WARNING and reason `source_refused`. git then connects to the addresses checked: "
        "an http(s) source's through git's http.curloptResolve (git 2.37 or later; an "
        "older git, which ignores it, is given none, and a WARNING says so at start "
        "and on the first fetch), an ssh source's first through ssh's HostName, its "
        "host key still checked under its name and port (HostKeyAlias), and a git:// "
        "source's first in the URL git is given, which a git daemon also gets as the "
        "host it is asked for (the clone keeps the source's URL). With "
        "SCOPES_GIT_ALLOWED_HOSTS empty, OPAL follows the HTTP redirects of an http(s) "
        "source itself before git runs: it asks for the source's refs as git does "
        "first, connected to the address checked, the source's credentials sent only "
        "to its own host and port, and follows at most 5 redirects, each refused as a "
        "stored source's URL is (another scheme than http(s), a host on the server "
        "itself, its link or a private network, by a fresh lookup), or when it does not "
        "keep the path git "
        "asked for; git then fetches from where they led, connected to the address "
        "checked there, following none. A refused redirect fails the op with a WARNING "
        "that names its host (reason `source_refused`). An answer OPAL cannot have (no "
        "connection, TLS that does "
        "not verify with Python's CA certificates: SSL_CERT_FILE, SSL_CERT_DIR or the "
        "system's) leaves git the source's own URL. With SCOPES_GIT_ALLOWED_HOSTS set "
        "no redirect is followed. An egress "
        "policy that keeps the server's pod from these addresses covers "
        "what this cannot. A clone or fetch of POLICY_REPO_URL (in scopes "
        "mode, the default scope's source) is not checked. Turn it on for "
        "a git server on the same host, such as a development setup.",
    )
    SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES = confi.bool(
        "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES",
        False,
        description="Whether a scope's policy source may be on a private network "
        "address (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, the shared "
        "100.64.0.0/10), on another address that the internet does not route "
        "(192.0.0.0/24, 192.0.2.0/24, 192.88.99.0/24, 198.18.0.0/15, "
        "198.51.100.0/24, 203.0.113.0/24, the multicast 224.0.0.0/4, the reserved "
        "240.0.0.0/4, and of IPv6 2001::/23, 2001:db8::/32, 3fff::/20 and every "
        "address outside 2000::/3, such as those in fc00::/7, fec0::/10 and "
        "64:ff9b:1::/48), or on another of the server's own addresses, such as its "
        "pod's. "
        "Docker and Kubernetes networks mostly give containers and services such "
        "addresses. Off by default: whoever can write a scope "
        "could otherwise have the server connect to a host inside its network, "
        "and serve a repository there as policy. The source is checked where, and "
        "its address read as, SCOPES_GIT_ALLOW_LOCAL_ADDRESSES says: PUT /scopes "
        "refuses a URL that names such an address with 422, and a stored scope "
        "whose source names one, has a host name that resolves to one (alone or "
        "among other addresses), or redirects to one is neither cloned nor "
        "fetched (reason `source_refused` in opal_server.scopes.git_op_failures), "
        "each time with a log line that names this setting. `GET "
        "/scopes/{scope_id}/policy` answers 503 for a scope whose URL names such "
        "an address; a scope refused for what its host name resolves to, or for a "
        "redirect, is still served from the clone it has, without updates. The "
        "first sync pass of a start logs one ERROR with how many of the stored "
        "scopes are refused for this, those still served included. Nothing is "
        "refused for it while SCOPES_GIT_ALLOWED_HOSTS is set: the hosts in that "
        "list may be on private addresses. POLICY_REPO_URL itself is not checked, "
        "for any scope that names it, the default scope or another: the server "
        "clones and fetches it, and follows its redirects, wherever they lead. Only "
        "a PUT /scopes that names it is checked as for any other URL. Turn it on when "
        "your scopes' git servers are on a private network and you trust whoever "
        "can write scopes with the hosts the server can reach there; otherwise "
        "list the git servers in SCOPES_GIT_ALLOWED_HOSTS.",
    )
    SCOPES_GIT_ALLOWED_HOSTS = confi.list(
        "SCOPES_GIT_ALLOWED_HOSTS",
        [],
        description="The hosts a scope's policy source may be on: a "
        "comma-separated list of host names and IP addresses. Empty (the "
        "default), any host the server can reach but those "
        "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES and SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES "
        "refuse. With the latter on and this empty, whoever can write a scope can "
        "have the server connect to any host of its private networks, and each "
        "worker of a scopes server logs a WARNING at start that says so. Set it "
        "when scope writers are not fully trusted, or to allow git servers on "
        "private addresses by name: a listed host may be on one. When set, "
        "PUT /scopes refuses with 422 a source on "
        "another host, and a stored scope on another host is neither cloned nor "
        "fetched nor served, as with SCOPES_GIT_ALLOW_LOCAL_SOURCES (reason "
        "`source_refused`). A host matches an entry that is the same name, case "
        "aside, or the same IP address; the port and the user are not looked "
        "at, and no name is resolved, so the list says which names a source may "
        "use, not which addresses those names reach. The host is the one git "
        "connects to: for git's scp-like user@host:path, the host before the "
        "colon. While this is set, the part of a URL before its path must be "
        "[user[:password]@]host[:port], with no percent sign, backslash or "
        "second @, and a host that is a name of letters, digits, dots, dashes "
        "and underscores, or an IP address (IPv6 in brackets): git and curl could read "
        "the host of any other URL differently, and it is refused. git then follows no "
        "HTTP redirect, so a URL that the server redirects (the old URL of a renamed "
        "repository) fails: use the URL it redirects to. "
        "Local sources have no host: SCOPES_GIT_ALLOW_LOCAL_SOURCES alone "
        "decides them. A clone or fetch of POLICY_REPO_URL is not checked, and "
        "follows redirects as before. In scopes mode the server does not start "
        "when an entry is not a host name or an IP address (a URL, a port).",
    )
    SCOPES_GIT_CLI_KILL_GRACE = confi.float(
        "SCOPES_GIT_CLI_KILL_GRACE",
        5.0,
        description="Seconds a git fetch or clone that ran past its timeout "
        "(SCOPES_GIT_FETCH_TIMEOUT, or SCOPES_GIT_CLONE_TIMEOUT for a clone), or past "
        "its first try (see SCOPES_GIT_FIRST_TRY_SHARE), gets to "
        "exit on SIGTERM, which lets git remove its own lock files and temporary pack, "
        "before its process group gets SIGKILL. OPAL then waits up to 10 seconds more "
        "for the group to exit, and once it has, removes what git left in the clone "
        "(for a clone, its partial directory) before the op ends, or git starts over. "
        "The timeout counts "
        "from git's start, after the op has taken the clone's lock and removed what an "
        "earlier op left, so an op ends at most this plus 10 seconds, plus that "
        "removal, past its timeout. A git stuck in uninterruptible I/O even after "
        "SIGKILL keeps its clone from being synced until it exits. 0 sends SIGKILL at "
        "once. In scopes mode the "
        "server does not start when this is negative, nan or inf.",
    )
    SCOPES_GIT_MAX_CLONE_BYTES = confi.int(
        "SCOPES_GIT_MAX_CLONE_BYTES",
        5368709120,
        description="The most a scope clone may take on disk, in bytes; 5 GiB by "
        "default. 0 or less sets no limit, and a scope's repository may then take "
        "all the disk OPAL_BASE_DIR is on. A clone or fetch is stopped once the "
        "clone, with what git has downloaded into it so far, is past it (the op "
        "reads its objects directory every half second, so the clone can go up to "
        "that much download past it): a stopped clone leaves none, a stopped fetch "
        "leaves the clone as it was. A clone whose git directory is past it once a "
        "clone or fetch ended, or was stopped (one already past it when the op "
        "started), is removed. The op counts as failed in "
        "opal_server.scopes.git_op_failures with reason `too_large`, the source is "
        "backed off, and an ERROR names this setting. A clone that was removed, or "
        "never completed, gives its scopes no policy until the repository is smaller "
        "or the limit higher. Size it with room for growth and for one fetch's pack "
        "above the largest clone. It limits each clone alone: on a volume of "
        "limited size, set SCOPES_GIT_MAX_TOTAL_CLONE_BYTES too.",
    )
    SCOPES_GIT_MIN_FREE_BYTES: int | None = confi.int(
        "SCOPES_GIT_MIN_FREE_BYTES",
        None,
        description="The free space, in bytes, that the filesystem holding the "
        "scope clones (BASE_DIR's git_sources) keeps: a new scope clone or a "
        "fetch is refused before it starts while less is free, and one that "
        "runs is stopped once less is free (read every half second while git runs, so "
        "the disk can go up to that much download below it). "
        "A stopped fetch leaves the clone as it was and a stopped clone leaves "
        "none. A refused or stopped op logs an ERROR that names the free space, "
        "this floor and this setting, and counts reason `local` in "
        "opal_server.scopes.git_op_failures; the source is not backed off. "
        "The clones already on disk keep being served, with the policy they "
        "hold, until there is room again. Unset, the default, it is the smaller "
        "of 512 MiB and a tenth of that filesystem's size (about 2.4 MiB of a "
        "24 MiB volume, 102 MiB of a 1 GiB one, 512 MiB of 5 GiB or more), so "
        "that a small volume of the clones' own keeps cloning while most of it "
        "is free, and a large disk shared with other data does not refuse "
        "clones with gigabytes free; 512 MiB is below the free space at which "
        "a Kubernetes node evicts pods by default. Set, it is that many bytes, "
        "whatever the filesystem's size. It is the filesystem's free space: on an emptyDir "
        "with a sizeLimit it is the node disk's, and the sizeLimit is not "
        "seen; set SCOPES_GIT_MAX_TOTAL_CLONE_BYTES for that. 0 or less turns "
        "this off. SCOPES_GIT_MAX_CLONE_BYTES limits the size of each clone.",
    )
    SCOPES_GIT_MAX_TOTAL_CLONE_BYTES = confi.int(
        "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES",
        0,
        description="The most the scope clones in BASE_DIR's git_sources may "
        "take on disk together, in bytes; 0 (the default) or less sets no "
        "limit. With it set, a new scope clone or a fetch is refused before it "
        "starts while the clones take it or more, and one that runs is stopped "
        "once what it downloaded takes them there (the op reads its objects "
        "directory every half second): a stopped fetch leaves the clone as "
        "it was, a stopped clone leaves none. A refused or stopped op logs an "
        "ERROR that names the total, this limit and this setting, and counts "
        "reason `local` in opal_server.scopes.git_op_failures; the source is "
        "not backed off, and the clones on disk keep being served, with the "
        "policy they hold. Each server process reads the clones' sizes once "
        "(an op's first check), measures a clone again after each op on it "
        "(the clone alone, not all of them), and reads them all again, at most "
        "once a minute, before it refuses or stops an op, which counts clones "
        "removed meanwhile and other processes' ops. Set it when the clones "
        "live on a volume of limited size that the filesystem's free space "
        "does not show (a Kubernetes emptyDir with a sizeLimit, which "
        "SCOPES_GIT_MIN_FREE_BYTES cannot see, since its free space is the "
        "node disk's): about 80% of that limit, with SCOPES_GIT_MAX_CLONE_BYTES "
        "lower still, so that no single clone takes the rest.",
    )
    SCOPES_GIT_FETCH_PRUNE = confi.bool(
        "SCOPES_GIT_FETCH_PRUNE",
        False,
        description="Whether a scope fetch prunes: a branch deleted on the remote "
        "then leaves the clone, so a scope naming it misses instead of being "
        "served the deleted branch's last head. Off by default: a pruned fetch "
        "compares every local and remote ref, which on a clone with tens of "
        "thousands of branches adds seconds per fetch under the lock every scope "
        "on that clone shares. Only `refs/remotes/<remote>/*` are pruned; the scopes' "
        "own `refs/heads/*` stay. A fetch that asks for some branches (see "
        "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES) prunes only the refs "
        "of those branches, and of the branches whose names start with one of "
        "them: a branch deleted on the remote leaves the clone at the next fetch "
        "that asks for it (its scope's refresh, or a sync pass), and one that no "
        "scope tracks only at a fetch of every branch. Whatever this says, a "
        "deleted branch leaves the clone when git cannot hold it beside a branch "
        "the remote has now (release beside release/1.0, either way round): the "
        "fetch that brings the new one fails on the old one, and is made once "
        "more without it, within the same SCOPES_GIT_FETCH_TIMEOUT.",
    )
    SCOPES_GIT_MAX_WORKERS = confi.int(
        "SCOPES_GIT_MAX_WORKERS",
        10,
        description="Maximum number of concurrent scope git operations. It bounds "
        "phase 1 (the network clone/fetch of each distinct repo) AND phase 2 (the "
        "local change-check of scopes that reuse an already-cloned repo), so it "
        "sets how many clones a sync pass syncs at once in either phase. In "
        "phase 1 that is one scope per clone. In phase 2 a clone's slot syncs "
        "up to 64 of its scopes at once, in lanes of their own: they read their "
        "records from the store, 8 of them side by side, and take the clone's sync "
        "lock one at a time for the change-check, so up to 64 times this many scopes "
        "are in flight, while each clone's git work still runs one scope at a time. "
        "Those reads each take a connection from the leader worker's Redis "
        "connection pool, which therefore grows to about 8 times this many "
        "connections at a pass's peak, and does not shrink. A timed-out fetch holds "
        "its slot until git is stopped: up to SCOPES_GIT_CLI_KILL_GRACE plus 10 "
        "seconds, plus the removal of what git left, past the timeout, which counts "
        "from git's second start when it started over (see SCOPES_GIT_FIRST_TRY_SHARE). "
        "A clone gives "
        "its slot back once it has run SCOPES_GIT_FETCH_TIMEOUT and runs on outside "
        "this limit, up to SCOPES_GIT_CLONE_TIMEOUT, still counted against "
        "SCOPES_GIT_MAX_ZOMBIES (a GLOBAL ceiling: read its description, because at "
        "that ceiling new git ops are refused for every scope, healthy ones included) "
        "and, as an op past SCOPES_GIT_FETCH_TIMEOUT, "
        "against its host's SCOPES_GIT_HOST_SHARE: clones of remotes that never "
        "answer hold the git ops' slots no longer than fetches do. Some slots "
        "are kept for "
        "other source hosts: once a worker process has seen git ops of more than "
        "one source host, the ops of one host hold at most all the slots but a "
        "tenth of them (rounded down, and at least 1), so 9 of 10 and 18 of 20, "
        "and with 1 slot none is kept. Its further ops wait, and start in the "
        "order they asked, while the other hosts' ops take the slots left. A host "
        "is counted as SCOPES_GIT_HOST_SHARE counts it (one name at many addresses "
        "is one host, and many names of one address share its slots), and the ops "
        "of POLICY_REPO_URL count for none. A worker that has seen one host only "
        "lets it take every slot. A sync pass does the same with the slots it "
        "takes for the scopes it clones and fetches, when they are on more than "
        "one host. It holds such a slot until the scope's sync returns: a clone "
        "that a remote stalls gives the op's slot back at SCOPES_GIT_FETCH_TIMEOUT "
        "but holds the pass's up to SCOPES_GIT_CLONE_TIMEOUT, plus the time git "
        "takes to stop, and a first try before it, so with more such clones than "
        "slots a pass, the pre-fork "
        "scope preload's included, moves on in rounds of that timeout.",
    )
    SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT = confi.float(
        "SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT",
        10.0,
        description="Max seconds the pre-fork scope preload waits for in-flight git "
        "ops to finish before tearing down and forking workers (0 = don't wait). The "
        "preload's event loop also waits up to this long for git ops still being "
        "stopped; those not done by then get SIGKILL as the loop ends, their clones "
        "stay recorded as unfinished, and the next op on each clone removes what git "
        "left. Ops still lingering past this bound (a repack still running on its "
        "thread) are left running, and their cached handles are left unfreed by the "
        "pre-fork cache reset, avoiding a use-after-free.",
    )
    SCOPES_GIT_RECLONE_HUNG_ON_START = confi.bool(
        "SCOPES_GIT_RECLONE_HUNG_ON_START",
        False,
        description="Whether a server start clones again the scope clones on which a git "
        "op was still hung when its server process ended. A git fetch or clone is "
        "stopped at its timeout (SCOPES_GIT_FETCH_TIMEOUT, SCOPES_GIT_CLONE_TIMEOUT "
        "for a clone), which it can outlive only stuck in uninterruptible I/O, and the "
        "clone is not fetched again while it lasts. With this on (and "
        "SCOPES_GIT_FETCH_TIMEOUT positive), such an op writes a "
        "marker file of its own, with a unique name, in a directory beside "
        "the clone (git_sources/SOURCE_ID.hung/, SOURCE_ID being the clone's "
        "directory name) and removes it when it returns. A marker whose "
        "process ended first (a container restart, or a worker killed mid-op) "
        "stays until a fetch or clone of that source succeeds within its "
        "timeout, which removes them all; a fetch that fails quickly (revoked "
        "credentials, a deleted repository) or succeeds only after its "
        "timeout does not remove it. With this off a start removes them all. "
        "A container restarted while an op was still hung (by an "
        "orchestrator's health check, say) keeps its clones on its volume and "
        "would otherwise go back to that clone, while a new pod (empty "
        "volume) clones fresh. The pre-fork scope preload, which "
        "scripts/gunicorn_conf.py runs in the gunicorn master before any "
        "worker exists (as the Docker image does; opal-server run has no "
        "preload), deletes every clone with a marker before its sync, so the "
        "sync clones it fresh, as on a new pod: if that clone fails or hangs "
        "too (the remote is still unreachable), the source has no clone, and "
        "its scopes no policy, until a clone succeeds, again as on a new pod. "
        "When the marked clones of the current scopes' sources span at least "
        "two of the repositories those scopes have a clone of on disk, and at "
        "least half of them, the hang is most likely the git provider's and "
        "nothing is deleted, so every scope keeps its last fetched policy; "
        "nothing is deleted either when no clone on disk is one the current "
        "scopes use. Do not share BASE_DIR between running servers (see "
        "BASE_DIR); with this on, any marker counts, whoever wrote it. Each "
        "clone deleted "
        "increments opal_server.scopes.hung_clone_recloned. A marked clone "
        "of a repository in SCOPES_READY_REQUIRED_REPOS that had landed is "
        "kept, with a WARNING, and increments "
        "opal_server.scopes.hung_clone_kept: deleting it would keep the "
        "server from Ready until the clone lands again. With "
        "SCOPES_KEEP_LAST_POLICY at disk, a start that finds a clone it can "
        "serve deletes none, and logs a WARNING that says so.",
    )
    SCOPES_GIT_MAX_ZOMBIES = confi.int(
        "SCOPES_GIT_MAX_ZOMBIES",
        # 4x the default SCOPES_GIT_MAX_WORKERS. Once this many git ops (live +
        # timed-out ones not yet gone) are in flight, new ops are refused until
        # some are gone.
        40,
        description="Maximum number of in-flight scope git operations (live plus "
        "timed-out ones not yet gone: git still being stopped, a clone running on to "
        "SCOPES_GIT_CLONE_TIMEOUT) allowed at once, counted GLOBALLY across all "
        "sources. It is a last-resort ceiling when remotes hang, not a per-source "
        "guard — that is handled separately, by skipping a source that already has an "
        "operation in flight. Once the ceiling is reached, new git ops are refused "
        "(logged, and left to the scope's next sync) for EVERY scope, healthy ones "
        "included, until enough of them are gone. Set it well above "
        "SCOPES_GIT_MAX_WORKERS and "
        "alert on the refusal log (0 = no cap; a negative value is clamped to 0 and "
        "also means no cap). One host's ops that time out take at most a share of it: "
        "see SCOPES_GIT_HOST_SHARE. A scope has at most one clone or fetch alive, past "
        "its timeout or not, whatever its source: while it has one, a new op of the "
        "scope is skipped and counted in opal_server.scopes.git_ops_refused with "
        "reason scope_busy. A sync pass leaves the scope to the next pass; a sync that "
        "is not part of a pass (a PUT /scopes, a refresh, the sync a policy bundle "
        "request asks for) waits for that op to end as long as it may live (see "
        "SCOPES_GIT_FETCH_TIMEOUT), then syncs once more (with no timeout, it does not "
        "wait). So a scope whose op hangs on a "
        "source it no longer has (a PUT changed its URL) syncs its new one only once "
        "that op is gone, once git has been stopped.",
    )
    SCOPES_GIT_HOST_SHARE = confi.float(
        "SCOPES_GIT_HOST_SHARE",
        0.5,
        description="The share of SCOPES_GIT_MAX_ZOMBIES (rounded up) that the "
        "scope git ops of one source host may take once they time out, so "
        "that a host that stops answering cannot keep every git slot from the other "
        "hosts' scopes. A host is the host name in a source's URL, without case, port "
        "or a trailing dot, and each address that name was checked at (see "
        "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES): an op counts for all of them, so that many "
        "names of one address take one share between them; local sources and "
        "POLICY_REPO_URL count for none. Once that many of a host's clones and fetches "
        "are past SCOPES_GIT_FETCH_TIMEOUT and still running (git being stopped, a "
        "clone running on to SCOPES_GIT_CLONE_TIMEOUT), or that many of them timed out "
        "with none of the host's ops finishing within its timeout since, the host gets "
        "one op at a time: a new op of its sources is refused while another is in "
        "flight, logged at ERROR once, counted as opal_server.scopes.git_ops_refused "
        "with reason host_share, and left to the scope's next sync, as at the "
        "SCOPES_GIT_MAX_ZOMBIES ceiling. The first op of the host to finish within its "
        "timeout ends that, whatever git got from the host (a "
        "failure on the server's own side does not count). A host whose ops "
        "answer is never refused, so "
        "sources that all live on one host (one policy repository shared by "
        "every scope, or every repository on one git provider) sync as before, "
        "as long as this share of SCOPES_GIT_MAX_ZOMBIES stays above the number "
        "of them that hang at once. Only timeouts tell a host that stopped "
        "answering apart: until it is limited, its ops take the live git slots as "
        "any other host's do, up to the slots SCOPES_GIT_MAX_WORKERS keeps for "
        "other hosts once a worker has seen more than one. With the default 0.5 "
        "and SCOPES_GIT_MAX_ZOMBIES at "
        "least 4 times SCOPES_GIT_MAX_WORKERS (as by default), the other hosts "
        "keep room for every SCOPES_GIT_MAX_WORKERS slot under the ceiling "
        "while one host is limited. 1 or more, 0 or less, nan and inf set no "
        "limit per host, and so does a SCOPES_GIT_MAX_ZOMBIES of 0 or less. "
        "The same share bounds the threads that build scopes' change "
        "notifications, one per CPU a server process may run on (as "
        "os.process_cpu_count counts them: a container's CPU quota does not "
        "lower it; PYTHON_CPU_COUNT sets it, and every other CPU count Python "
        "makes), from 2 to 8: once a worker process has asked for builds of "
        "more than one source host, the builds of one host hold at most this "
        "share of the threads, rounded down and at least 1. Its further builds "
        "wait, holding no thread, and start in the "
        "order they asked, while the other hosts' builds take the threads left. "
        "A build counts for its source's host name only, and those of "
        "POLICY_REPO_URL and local sources for none. There too 1 or more, 0 or "
        "less, nan and inf set no limit per host, whatever "
        "SCOPES_GIT_MAX_ZOMBIES is.",
    )
    SCOPES_GIT_BACKOFF_BASE_SECONDS = confi.float(
        "SCOPES_GIT_BACKOFF_BASE_SECONDS",
        10.0,
        description="First delay before the periodic sync pass re-attempts a "
        "SOURCE whose git clone or fetch just failed (unreachable host, revoked "
        "credentials, deleted repo); every further consecutive failure doubles "
        "it — 10s, 20s, 40s, ... minutes, hours, days — with no upper bound "
        "unless SCOPES_GIT_BACKOFF_MAX_SECONDS is set. A delay shorter than the "
        "gap to the next pass simply does not skip that pass, so the first few "
        "doublings cost one attempt per pass exactly as before and the schedule "
        "bites from roughly the fourth consecutive failure. It exists because "
        "nothing else records a failure: without it every pass re-attempts every "
        "dead repo, and so does every duplicate scope sharing that repo — a "
        "handful of dead repositories can account for thousands of clone attempts "
        "per hour. The periodic pass, the pass after a backbone gap and the boot "
        "preload honour it (in "
        "both phases, and re-checked under the source lock, so duplicates of a "
        "source that fails in a pass cost one attempt, not one per scope), and so "
        "does the sync GET /scopes/:scope_id/policy requests for a scope whose "
        "branch is missing from its clone (SCOPES_POLICY_BRANCH_REFRESH_INTERVAL); "
        "an explicit POST /scopes/:scope_id/refresh, POST /scopes/refresh or "
        "PUT /scopes attempts the source whatever its backoff (a POST "
        "/scopes/refresh made while a sync pass of every scope runs is served by the pass that "
        "starts when that one ends), so an operator who has "
        "just repaired credentials recovers at once, and any successful clone or "
        "fetch clears both the delay and the consecutive-failure count. A refresh "
        "that fails for a reason that may pass by itself (the host does not answer, a "
        "timeout, a host name that cannot be looked up) is tried again whatever the "
        "backoff, after 5, 10, 20 and 40 seconds and then every minute, and those "
        "tries do not count as failures here; after 24 hours they do, and the backoff "
        "says when the next one is. The state "
        "is in-memory and per process — it resets on restart. When a periodic "
        "pass runs (POLICY_REFRESH_INTERVAL > 0) a forked worker inherits "
        "whatever the pre-fork preload recorded, so the leader does not re-hammer "
        "repos that already failed at boot; without one, the boot sync is the "
        "only pass-originated sync, so it drops the inherited entries and "
        "attempts every source once. Watch "
        "opal_server.scopes.sources_in_backoff (gauge of sources currently being "
        "skipped, tagged by pid) and opal_server.scopes.git_op_skipped with "
        "reason:backoff (counter); the WARNING logged when a source enters "
        "backoff, and again when its delay first exceeds a day, names the "
        "repository. 0 or negative disables the backoff entirely — nothing is "
        "recorded and nothing is skipped; nan and inf are treated as disabled "
        "too, because they parse cleanly rather than failing the process at "
        "startup and neither is a duration.",
    )
    SCOPES_GIT_BACKOFF_MAX_SECONDS = confi.float(
        "SCOPES_GIT_BACKOFF_MAX_SECONDS",
        0.0,
        description="Optional cap on the per-source doubling backoff of "
        "SCOPES_GIT_BACKOFF_BASE_SECONDS. 0 (the default), negative, nan or inf "
        "means NO cap: a repository that has been unreachable for a day is "
        "checked again in two, then four, and before long only at the next "
        "restart or explicit refresh — a repository that keeps failing is, in "
        "all likelihood, dead. Set a positive value to bound instead how stale "
        "a repository that comes back on its own (without anyone touching its "
        "scope) can get: the periodic pass then re-attempts it at most that "
        "long after the previous attempt. A value below the base is floored at "
        "the base (one pass at a time), never inert. Lowering the cap at "
        "runtime is not retroactive for delays already armed.",
    )
    SCOPES_GIT_REPACK_PACK_LIMIT = confi.int(
        "SCOPES_GIT_REPACK_PACK_LIMIT",
        50,
        description="Pack-file count at which a scope clone is repacked: once a "
        "successful fetch leaves the clone holding at least this many pack files, "
        "git repack -a -d -k runs on it at the end of the sync pass, after the "
        "pass has sent its notifications, merging them into a single pack and "
        "dropping the duplicate objects (SCOPES_GIT_REPACK_MODE=geometric merges the "
        "small packs only). A clone that gathers loose objects instead, "
        "as a fetch over git's dumb HTTP transport writes them, is repacked the same "
        "way, whatever its pack count, once git's own estimate of them (gc.auto's: "
        "the loose objects in objects/17, times 256) reaches 6,700, gc.auto's default. "
        "Before it, git pack-refs --all moves the "
        "clone's refs that are in a file each (as a clone an earlier release made with "
        "libgit2 keeps them) into one packed-refs file, and the clone's reflogs, which "
        "OPAL never reads, are turned off (core.logAllRefUpdates=false in the clone's "
        "config, which new scope clones are made with) and removed (moved aside within "
        "the repack's timeout, and deleted once the repack has let go of the clone): "
        "with a file of at least one filesystem block per ref, the reflogs of a clone "
        "with tens of thousands of branches can take many times the disk of its "
        "objects. A clone whose refs are not packed (one made by an earlier version) "
        "gets these ref steps alone at the end of the next sync pass after its clone "
        "or fetch, without waiting for the limit. They are counted as "
        "opal_server.scopes.git_pack_refs by outcome, with a git_pack_refs_seconds "
        "distribution, and a git pack-refs that fails there holds off the clone's "
        "repacks for an hour, as a failed repack does. Before a repack, a ref step "
        "that fails is a warning and the repack still runs; every ref step that fails, "
        "runs past its share of SCOPES_GIT_REPACK_TIMEOUT or leaves the refs in files "
        "of their own is counted as opal_server.scopes.git_ref_step_failures, tagged "
        "by step (config, reflogs or pack_refs). A refresh of a single scope (POST "
        "/scopes/:scope_id/refresh, or a PUT /scopes) repacks its clone right after "
        "its own sync, once its notification is out, so it repacks even when no "
        "periodic pass runs (POLICY_REFRESH_INTERVAL=0). A pass never waits for a "
        "clone another sync or refresh is using: it leaves that clone to the next pass "
        "or refresh. No repack starts while a sync pass runs in the same process: a "
        "repack that a refresh of one scope leaves due while a pass runs is run at the "
        "end of that pass. Objects no branch reaches any more, those of branches "
        "deleted upstream included, are kept in the merged pack rather than deleted, "
        "so that a repack never removes an object a fetch in another process is about "
        "to point a branch at; the cost is that they stay until the clone is cloned "
        "again. It exists because each scope fetch writes one new pack file (git "
        "fetches with fetch.unpackLimit=1 and its automatic maintenance off) and "
        "nothing "
        "consolidates them, and a fetch of a repository with many branches can "
        "re-download history the clone already has, so without it the clone's "
        "disk grows without bound until the volume holding the clones fills. It "
        "only affects scopes mode (SCOPES=true): the classic policy-repo path "
        "fetches with the git command line, which cleans up its own packs. The "
        "git binary must be on PATH, and /bin/sh must exist, since each git of a "
        "repack runs under it (the official images ship both); without /bin/sh "
        "every repack fails, and is retried once an hour. The repack "
        "runs inside the opal-server container, one clone at a time per pod, "
        "enforced with an flock on the directory holding the clones: that "
        "directory must be on a local filesystem, or on NFS mounted with "
        "local_lock=flock, since where flock fails every repack fails and is "
        "retried once an hour. Its memory counts against the container's limit: "
        "allow about 0.5 KB per object of the repository. On "
        "Linux git runs with oom_score_adj 1000, so when the container runs out "
        "of memory the kernel picks the repack before an opal-server worker. "
        "Where the whole container is the unit of an OOM kill (Kubernetes on "
        "cgroup v2, unless the kubelet sets singleProcessOOMKill) the container "
        "restarts instead. The repack's attempt marker in the clone then keeps "
        "the restarted server from repacking that clone for an hour (plus the "
        "repack timeout), so the restarts come at most hourly rather than in a "
        "loop, and an INFO line names the clone; they stop only once the memory "
        "limit leaves room for the repack. Size it with that room. It needs "
        "disk too: git "
        "writes the merged pack before it deletes the old ones, so the volume "
        "holding the clones needs free space for about one more copy of the "
        "clone's packs. On a volume that fills up for real, a repack that runs "
        "out of space fails, is logged and is not retried for an hour, and while "
        "it writes, fetches of other clones on that volume can fail as well. On "
        "a Kubernetes emptyDir with a sizeLimit nothing fails: the kubelet "
        "EVICTS the pod (skipping its preStop hook) once the volume passes the "
        "limit, so size the limit with room for one more copy of the largest "
        "clone's packs above its usual peak. A repack that fails, or never "
        "finishes because its process died, is not retried for an hour by any "
        "process of the pod, a new leader included. Each repack put off for a "
        "pass is counted as opal_server.scopes.git_op_skipped with reason "
        "pass_in_flight. Raise the "
        "limit to repack less often; 0 or negative disables repacking, and 1 "
        "counts as 2, since a clone always holds a pack after a fetch.",
    )
    SCOPES_GIT_REPACK_MODE = confi.choice(
        "SCOPES_GIT_REPACK_MODE",
        ("full", "geometric"),
        "full",
        description="How a scope clone is repacked once it reaches "
        "SCOPES_GIT_REPACK_PACK_LIMIT: full (the default) or geometric. full merges "
        "every pack into one (git repack -a -d -k), so each repack reads and writes "
        "the whole clone, however little the fetches since the last one brought. "
        "geometric (git repack --geometric=2 -d) merges only the small packs and the "
        "loose objects, and keeps each larger pack that holds at least twice the "
        "objects of the next smaller one: on a clone with a long history and small "
        "fetches a repack takes a fraction of the time, disk writes and memory of a "
        "full one, and holds the clone's sync lock that much shorter. The clone keeps "
        "a few packs instead of one, and an object that two of them hold stays there "
        "twice until they are merged, so it can take somewhat more disk. A merge of "
        "everything still comes by itself, rarely: once the merged small packs would "
        "hold more than half as many objects as the largest pack, git merges that one "
        "too, which takes as long, and as much memory and disk, as a full repack. So "
        "keep SCOPES_GIT_REPACK_TIMEOUT, the container's memory limit and "
        "the volume sized for a full repack. geometric needs git 2.42 or later (the "
        "official images ship a later one) and SCOPES_GIT_REPACK_PACK_LIMIT at 32 or "
        "more; without either every repack is a full one, and a WARNING at start says "
        "why. After a geometric repack that failed, or never finished because its "
        "process died, the clone's next repack, once its hour is over, is a full one. "
        "opal_server.scopes.git_repack and git_repack_seconds are tagged by mode with "
        "the mode that ran, and the log line of a geometric repack names it. Another "
        "value stops the server at start.",
    )
    SCOPES_GIT_REPACK_TIMEOUT = confi.float(
        "SCOPES_GIT_REPACK_TIMEOUT",
        120.0,
        description="Hard timeout in seconds for one scope clone repack (see "
        "SCOPES_GIT_REPACK_PACK_LIMIT), its git pack-refs included, and for a "
        "run of its ref steps alone. Before a repack the ref steps get half of "
        "it: past that the one running is stopped, and git repack gets the "
        "rest. Unlike "
        "SCOPES_GIT_FETCH_TIMEOUT it is "
        "HARD: when it expires git gets SIGTERM, then SIGKILL 10 seconds later, "
        "the files and locks it left in the clone are removed, and the clone keeps "
        "the packs it already had. Stopping git can take up to 20 seconds past "
        "the timeout, and OPAL waits for it up to 30 seconds past the timeout, so "
        "once git starts the repack holds the clone's sync lock for at most the "
        "timeout plus 30 seconds (150 seconds with the default), and then for "
        "a walk of the clone's refs/ and logs/ that sizes its log line (as "
        "before git starts), which the timeout does not bound: a walk of the "
        "126,000 files of a clone of a repository with 63,000 branches took "
        "about 0.7 seconds on a local disk with a warm cache. One case "
        "outlives that bound: a git stuck in uninterruptible I/O survives "
        "SIGKILL, and keeps the pod-wide repack lock, so no other repack starts "
        "in the pod until it exits. A git whose opal-server worker exits "
        "mid-repack does not outlive it: git runs under a watchdog that kills "
        "its whole process group once that worker is gone. It must stay bounded "
        "because "
        "the repack holds the clone's sync lock while it runs. Repacks run one at "
        "a time at the end of a sync pass, after its notifications, so within one "
        "pass a repack delays none of them, and a refresh of a single scope runs "
        "its repack right after its own notification. The leader runs at most two "
        "sync passes at once, a periodic one and one of every scope; a repack that "
        "a refresh of one scope, or the first of two passes to end, leaves due "
        "while a pass runs is run at the end of that pass, since the pass's "
        "syncs would otherwise queue on the clone's lock while holding their "
        "SCOPES_GIT_MAX_WORKERS slots and stall the whole pass, every other "
        "clone's scopes included. A pass that starts while a refresh's repack is "
        "already running still waits for it in the same way, as it does for a "
        "slow fetch. The next pass of the same kind starts only once the repacks of "
        "the one before are done. The default leaves "
        "several times the time a repack of a clone with tens of thousands of "
        "branches takes, most of it CPU; too low a value is worse than "
        "too high, since a repack that always times out never reclaims any disk. "
        "Watch opal_server.scopes.git_repack with outcome:timeout and the "
        "git_repack_seconds distribution. 0, negative, nan or inf fall back to the default of "
        "120 seconds, and a value over 86400 (a day) is capped at 86400 with a "
        "warning, because a wait of more than about 24 days overflows and fails "
        "every repack; there is no way to set no limit.",
    )
    SCOPES_MISSING_SCOPE_DATA_NOT_FOUND = confi.bool(
        "SCOPES_MISSING_SCOPE_DATA_NOT_FOUND",
        False,
        description="Whether GET /scopes/:scope_id/data answers 404 for a scope that "
        "is not stored. Off by default: a request for such a scope is redirected "
        "to the external_source_url of OPAL_DATA_CONFIG_SOURCES with the caller's "
        "token in its query string (or, with DATA_CONFIG_EXTERNAL_SOURCE_FETCH on, "
        "served the config the server fetched there with the token in a "
        "header), or, with no external_source_url, "
        "served an empty data-source config; a client of a scope "
        "created after it connected then gets its data from that external "
        "source. With this on, a client of a scope that is not stored gets "
        "404 (opal-client logs it and loads no data from this route), and "
        "its token is never sent to the external source by this route; "
        "once the scope is stored, PUT /scopes publishes its data entries "
        "to the scope's connected clients. SCOPES_MISSING_SCOPE=not_found "
        "answers this route 404 as well, whatever this says.",
    )
    SCOPES_POLICY_CLONE_WAIT_SECONDS = confi.float(
        "SCOPES_POLICY_CLONE_WAIT_SECONDS",
        20.0,
        description="How long GET /scopes/:scope_id/policy holds a request while "
        "that scope's clone is still being populated, before falling through to "
        "the 503 + Retry-After it answers today. The route re-checks once a "
        "second and returns the bundle the moment the clone is usable. It exists "
        "because the opal-client PDP ignores Retry-After: it makes five attempts "
        "with random-exponential backoff (at most 15s of waits in all) and then "
        "tries again only after a wait that grows from about 15s to 2 minutes "
        "(before 0.10.0 it stayed quiet until the next pub/sub policy message or a "
        "reconnect), so a clone that outlives those attempts leaves that PDP with "
        "no policy for longer than the clone takes, unless it is connected when "
        "the clone completes: the clients of every scope on the clone are told to "
        "fetch their policy then. Holding the request converts that gap into latency the client "
        "already tolerates: five client attempts against a 20s hold cover about "
        "two minutes of clone time, so short and medium re-clones — meaning the "
        "download phase; the rmtree-and-init window before it answers 503 + "
        "Retry-After 5 and is not waited on — produce no client-visible gap. "
        "What this bounds is the WAIT plus at most one more bundle attempt: "
        "time queued behind other bundle builds on the shared executor is "
        "outside the deadline, which is what SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT "
        "bounds instead. The budget matters in both directions — 20s is well "
        "under the 60s ALB idle timeout (a longer hold surfaces as a 504, which "
        "the client cannot tell apart from a dead server) and far under the "
        "client's 300s aiohttp total timeout. Readiness is derived from DISK (the "
        "clone still has no remote-tracking refs, or has not finished its first "
        "clone or fetch), never from an in-process marker, so every worker answers "
        "alike: the clone runs in the leader while this route is served by any worker. "
        "The wait covers a clone in progress too: git "
        "clones into a directory beside the clone's path and renames it into "
        "place once complete, so a clone path that does not exist yet, with "
        "that directory beside it and the clone's lock held, counts as a clone "
        "still being populated (a directory left by a clone whose process died "
        "does not count). "
        "The hold is an awaited sleep "
        "loop, so it occupies no thread between polls and leaves the event loop "
        "and the gunicorn worker heartbeat unaffected; it is abandoned early if "
        "the client disconnects. 0 or negative disables the wait (answer 503 "
        "immediately), and with it the branch wait of "
        "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL. nan, inf and -inf are treated as disabled too: "
        "unlike a "
        "non-numeric value, which fails this process at startup when the "
        "environment is parsed, they parse cleanly — inf would otherwise mean "
        "the clamped maximum hold on every clone-in-progress request, and nan "
        "is not a budget at all. Values above 55s are clamped to 55s so the "
        "hold can never outlive the load balancer's idle timeout.",
    )
    SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT = confi.int(
        "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT",
        64,
        description="Maximum number of requests one worker process may hold at "
        "once inside the SCOPES_POLICY_CLONE_WAIT_SECONDS wait, and the "
        "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS one. Requests beyond "
        "the cap get the immediate answer they would have got before the wait "
        "existed (503 + Retry-After 30 for a clone in progress, 409 for a missing "
        "branch; a request shed from the SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS wait asks for "
        "the fetch all the same, and gets that 409 only when a fetch showed that the remote "
        "lacks the branch, as that wait says, else a 503 with Retry-After 5), so the cap can "
        "never make things worse "
        "than not waiting. A request whose base_hash this server's clone has not "
        "reached, shed from that wait, gets a 503 with Retry-After 5, so that its "
        "client keeps the newer policy it holds (the full bundle when a fetch "
        "showed that the branch does not hold that commit, as that wait says). It "
        "exists because polling is cheap but RELEASING is not: "
        "when the clone lands, every held request builds a full bundle on the "
        "loop's DEFAULT executor: about min(32, cpu+4) threads shared by every "
        "off-loop call this process makes, in front of an unbounded queue. "
        "Measured throughput there falls from ~52 bundles/s at 32 concurrent "
        "builds to ~18/s at 1000. Scope git clone/fetch does NOT hold that pool — each "
        "op runs git as a child process (its short local steps aside), "
        "bounded by SCOPES_GIT_MAX_WORKERS through a semaphore — so this key is "
        "the only bound on how many bundle builds can pile up at once. "
        "Size it so the cap divided by the "
        "bundles-per-second that pod can really build fits inside the 60s ALB "
        "idle timeout MINUS the hold: above that, released requests queue past "
        "the timeout and 504 — the very failure the hold exists to prevent — and "
        "a rolling restart drains worse, because uvicorn waits for in-flight "
        "requests while gunicorn SIGKILLs the worker at 30s, dropping every "
        "websocket that worker still holds. The count is per process, not per "
        "pod: a pod running N workers holds up to N times this number. One "
        "token (told by its sub claim, or, without one, by the scopes its "
        "allowed_scopes claim lists) may hold at most a quarter of the cap "
        "(rounded up) at once, whichever of its scopes it asks for, so that the "
        "requests of one client cannot take every slot: its requests beyond "
        "that share get the immediate answer too, while other tokens' requests "
        "are still held. With authentication off, the share is a scope's. 0 or "
        "negative means no cap, for a token either.",
    )
    SCOPES_POLICY_BRANCH_REFRESH_INTERVAL = confi.float(
        "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL",
        0.0,
        description="Off by default (0): set it, for example to 60, to enable it. "
        "When GET /scopes/:scope_id/policy finds the scope's clone populated but "
        "without the scope's branch, or finds no clone of the scope's repository "
        "at all, this worker asks every server to sync that "
        "scope and holds the request in the SCOPES_POLICY_CLONE_WAIT_SECONDS wait, "
        "under the same in-flight cap, polling that one branch ref and serving the "
        "bundle as soon as the branch is there. The sync is not forced: a server "
        "fetches only when its own clone "
        "lacks the branch. A branch pushed after a server's last fetch is not a "
        "misconfiguration: right after a PUT /scopes that moves a scope to another "
        "repository, every pod answers this way until its own fetch of that "
        "repository lands, which takes longer on a pod that missed the PUT's "
        "broadcast or whose fetch failed. An opal-client that starts in that window "
        "makes five attempts, and then has no policy until the server tells it that "
        "it can serve one (see SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS). Each worker process "
        "requests that sync at most once per this many seconds per scope and "
        "branch (a scope that a PUT moves to another repository or branch asks "
        "again), and, for a clone it finds missing, once per clone, whichever of "
        "the clone's scopes ask: one sync clones it for all of them. Further "
        "misses on that worker while its request is younger than the "
        "clone wait are held too, without asking again, until the first hold's "
        "deadline; after that, for the rest of the interval, a miss is answered as with this "
        "setting off (503 with no clone). A clone that has the "
        "scope's branch ref but not the commit it names (an object store gutted "
        "under it) gets the retryable 503 at once, and the worker asks for one "
        "sync of the scope per this many seconds, which puts a new clone in its "
        "place; a request that comes while that clone is made is held like one "
        "for a missing clone. A request shed at the "
        "in-flight cap requests nothing; a request that requests the sync holds "
        "its slot while it does. So a branch that really does not "
        "exist costs, per interval, at most one clone-wait budget of held requests "
        "on each worker that sees a miss (bounded by the in-flight cap), and one "
        "sync request from each of those workers to every server. Every server's "
        "clone lacks a branch that does not exist, so each server fetches once per "
        "sync request, except that requests reaching a server before its next "
        "fetch of that repository starts share that fetch: requests that arrive "
        "together cost one or two fetches, while requests spread over the interval "
        "(one client's retries usually reach different workers seconds apart) cost "
        "one each, under the lock every scope on that clone shares; a server whose "
        "clone has the branch does not fetch. Weigh that before turning this on for a clone with "
        "tens of "
        "thousands of branches. These syncs honour the source's failure backoff, so they do not "
        "retry a repository whose fetches keep failing; a server whose fetch has "
        "just failed fetches the branch only for a request that arrives after that "
        "backoff (SCOPES_GIT_BACKOFF_BASE_SECONDS) has passed. A branch pushed "
        "after the fetch a request asked for is not fetched for that scope until "
        "a miss after the interval asks again, or something else syncs it: a "
        "writer that pushes a scope's branch after its PUT /scopes should refresh "
        "the scope (POST /scopes/:scope_id/refresh) after the push. An interval no "
        "longer than SCOPES_POLICY_CLONE_WAIT_SECONDS asks again at the first miss "
        "after each hold. When "
        "the wait runs out with the branch still missing, the answer is the 503 or 409 that "
        "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS describes (a 503 + Retry-After 5 when there is "
        "still no clone). 0 or negative disables it (a branch the clone lacks is then fetched "
        "as that setting says); nan, inf and "
        "-inf are treated as disabled too. Requires "
        "SCOPES_POLICY_CLONE_WAIT_SECONDS > 0: with that wait disabled, no sync is "
        "requested either. A request that waited for this "
        "server's fetch of the branch (SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS) is "
        "not held again for it, nor is one that wait shed at the in-flight cap.",
    )
    SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS = confi.float(
        "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS",
        0.0,
        description="How long GET /scopes/:scope_id/policy without base_hash (a client that holds "
        "no policy yet), or of a scope whose branch this server's clone lacks, waits for this "
        "server's fetch of the scope's branch before it builds the bundle. 0, the default: it "
        "does not wait. It still asks for the fetch, at most once per 10 seconds, and is "
        "served what the clone holds; a newer commit reaches its client with the notice that "
        "follows the fetch. A value above 0, such as 10, is for clients that must not start on "
        "an older policy, not even until that notice comes: a new client's first policy then "
        "takes as long as the fetch does. With a base_hash "
        "this server's clone has not reached it waits 10 seconds, or as long as this setting "
        "says when that is longer. A fetch asks only for the branches its syncs need, so a "
        "server that missed a refresh of the scope is not caught up by the fetches of "
        "other branches, and would serve such a client its old head. The request asks "
        "every server to fetch the scope's branch, honouring the source's failure "
        "backoff, and only a fetch that started after that ask counts: a clone or a "
        "fetch that started before, however recent, may predate a branch or a commit "
        "pushed since. A worker asks at most once per clone and branch per this many seconds, "
        "whichever of the scopes on the branch it is for (a scope that a PUT /scopes has moved "
        "there since asks again): a request within that time of the worker's last ask takes "
        "that ask's fetch, waiting for it while it runs and answered "
        "at once when it has ended, without asking again. So a commit pushed after "
        "that fetch started is "
        "not in what such a request is served; the scope's next sync brings it. A "
        "server answers an ask from a fetch of the branch that started after the ask "
        "reached it, without fetching again: while asks keep coming, each server "
        "fetches the branch one fetch after another. A fetch of the branch on this "
        "server that failed, or a sync on this server that did not fetch the clone, "
        "within this many seconds before the request answers it at once, without "
        "asking (after a failed fetch the source is in its failure backoff, which the "
        "fetch asked for would honour). The bundle is built as soon as such a fetch of "
        "the branch on this server has succeeded or failed, or a sync on this server "
        "has since not fetched the clone (the source in its failure backoff, a git "
        "operation still running on the clone, or the sync's operation refused at "
        "SCOPES_GIT_MAX_ZOMBIES or SCOPES_GIT_HOST_SHARE), as the clone's fetch marks "
        "say (see SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES), or when the wait is over, "
        "from what the clone holds then. A branch the clone does not have then is a 503 with "
        "Retry-After 5, and the 409 only after a fetch that succeeded without it (the remote "
        "has no such branch) and started after a request on the same server worker, within the "
        "last 10 minutes, first missed it. The hold of SCOPES_POLICY_BRANCH_REFRESH_INTERVAL "
        "does not follow. A client may stop asking after such an answer: this server tells the "
        "scope's clients to fetch the policy as soon as it can serve it. Only for a "
        "clone that has landed (SCOPES_POLICY_CLONE_WAIT_SECONDS covers one that has not) and a "
        "branch that can be a git ref. A waiting request holds a slot of "
        "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT; with none free, or with its token at "
        "its share of that cap, it asks for the fetch and is answered without waiting, nor held "
        "by the branch wait. Any client allowed to read the scope's policy can "
        "make every server fetch its branch this way, up to once per this many seconds "
        "for each server worker its requests reach (before 0.10.0 only POST "
        "/scopes/:scope_id/refresh, a datasource token's, forced a fetch). A request "
        "usually waits about one fetch (two when one is already running) and a "
        "broadcast round trip. A negative value, nan and inf count as 0. Above 55 it is "
        "clamped to 55, as the clone wait is, and the clone wait a request holds "
        "after this one gets what is left of 55 seconds. A base_hash the clone has "
        "not reached is the full hash of a commit the clone does not have, or of one "
        "whose history holds the clone's head of the scope's branch: the client "
        "holds a newer commit, from a server whose clone was fetched later. After "
        "the wait, such a request gets the diff from base_hash when the clone's head "
        "has reached it; the full bundle when the head still has not reached it "
        "after a fetch of the branch that succeeded and started after this request, "
        "or after an earlier request with the same base_hash on the same server "
        "worker within the last 10 minutes (a force push took that commit off the "
        "branch, or it was never the repository's, as for every client of a scope "
        "that a PUT /scopes has moved to another repository); else (the fetch failed "
        "or did not end in time, the request was shed, or the fetch it took started "
        "before any such request) a 503 with Retry-After 5, and the client keeps the "
        "policy it has instead of going back to an older commit. A request that takes "
        "the fetch of an ask that started before its commit was pushed gets that 503 "
        "until the ask is this many seconds old, when the next request asks again. "
        "A scope that a PUT /scopes has just created, or moved to another repository or "
        "branch, has its requests wait too, whatever their base_hash and with the wait "
        "off as well: while no fetch of the branch that started since the move, or in the "
        "minute before it (not for a branch the clone lacks), has succeeded on this server, a "
        "request waits for one, for 10 seconds or for this "
        "setting when that is longer. When none succeeds in time, or one fails, it is "
        "served what the clone holds, and a WARNING names the scope; a branch the clone lacks "
        "is the 503. A failure counts "
        "only when its fetch started since the move, and for as many seconds as such a "
        "request waits: the next one asks again. With "
        "this setting at 10 or more, a request without base_hash still takes only a "
        "fetch that started after its ask. "
        "Other requests with base_hash never wait.",
    )
    SCOPES_MISSING_SCOPE = confi.choice(
        "SCOPES_MISSING_SCOPE",
        ("default", "not_found"),
        "default",
        description="What GET /scopes/:scope_id/policy and GET "
        "/scopes/:scope_id/data answer for a scope that is not stored. default: "
        "the policy of the scope named default (a 404 when that one is not stored "
        "either), and an empty data configuration, or, when "
        "OPAL_DATA_CONFIG_SOURCES has an external_source_url, what GET "
        "/data/config answers from it (a 404 for the data with "
        "SCOPES_MISSING_SCOPE_DATA_NOT_FOUND on). "
        "not_found: a 404 for both, so a client whose scope is gone keeps the "
        "policy and data it has and never loads the default scope's policy. With "
        "authentication on, either answer is only for a scope the token's "
        "allowed_scopes claim lists; any other scope gets the 403 first. With "
        "either, each such request logs a WARNING and counts "
        "opal_server.scopes.missing_scope, tagged with the route (policy or data; "
        "the WARNING names the scope), and is posted to "
        "SCOPES_MISSING_SCOPE_WEBHOOK_URL when that is set. Either is taken in any "
        "case: NOT_FOUND is not_found. An empty value gives the default. Any other "
        "value stops the server at startup, in scopes mode or not, with an error "
        "that names the setting, the value and the two modes.",
    )
    SCOPES_MISSING_SCOPE_WEBHOOK_URL: str | None = confi.str(
        "SCOPES_MISSING_SCOPE_WEBHOOK_URL",
        None,
        description="An http:// or https:// URL that a worker POSTs to when a "
        "policy or data request finds a scope that is not stored (see "
        "SCOPES_MISSING_SCOPE), so that whatever writes the scopes can put it "
        "back. The body is a JSON object with scope_id, route (policy or data) and "
        "seen_at (when the request came, ISO 8601, UTC), sent with "
        "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN as a Bearer token when that is set. "
        "Each worker posts a scope at most once per 5 minutes (it remembers the "
        "last 10,000 scopes it posted, so with more a scope can be posted again "
        "sooner), or, after a POST that did not get a 2xx answer, at the first "
        "request for the scope that comes 10 seconds or more after that POST "
        "began. It does so in the background (the request does not wait for it), "
        "with a 5-second timeout, one POST of a scope at a time and at most 100 in "
        "all: a scope seen while 100 are under way is posted at a later request "
        "for it. It does not retry by itself. A POST that failed is logged at "
        "WARNING at most once a minute, with the number that failed since the last "
        "such line, else at DEBUG. Each POST is counted in "
        "opal_server.scopes.missing_scope_webhook by outcome. A redirect is not "
        "followed: the POST counts as rejected. Of the URL, only its "
        "scheme, host and port are logged. An http:// URL to a host other than "
        "localhost or a loopback address, with SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN "
        "set or a user name or a password in the URL, makes the server log a "
        "WARNING at start, because each POST sends them unencrypted. The server "
        "does not start in scopes mode when this is not an http:// or https:// "
        "URL with a host, or carries a user name or a password while "
        "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN is set. Unset, nothing is posted.",
        sensitive=True,
    )
    SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN: str | None = confi.str(
        "SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN",
        None,
        description="The Bearer token of the SCOPES_MISSING_SCOPE_WEBHOOK_URL "
        "POSTs, sent as their Authorization header and never logged. Unset, the "
        "POSTs carry no Authorization header. The server does not start in scopes "
        "mode when this is set without SCOPES_MISSING_SCOPE_WEBHOOK_URL, or with a "
        "URL that carries a user name or a password: a POST carries only one of "
        "the two.",
        sensitive=True,
    )
    LEADER_LOCK_FILE_PATH = confi.str(
        "LEADER_LOCK_FILE_PATH",
        "/tmp/opal_server_leader.lock",  # noqa: S108  # the setting's default, kept
        description="The path to the leader lock file",
    )
    POLICY_BUNDLE_SERVER_TYPE = confi.enum(
        "POLICY_BUNDLE_SERVER_TYPE",
        PolicyBundleServerType,
        PolicyBundleServerType.HTTP,
        description="The type of bundle server e.g. basic HTTP , AWS S3. (affects how we "
        "authenticate with it)",
    )
    POLICY_BUNDLE_SERVER_TOKEN: str | None = confi.str(
        "POLICY_BUNDLE_SERVER_TOKEN",
        None,
        description="Secret token to be sent to API bundle server",
        sensitive=True,
    )
    POLICY_BUNDLE_SERVER_TOKEN_ID: str | None = confi.str(
        "POLICY_BUNDLE_SERVER_TOKEN_ID",
        None,
        description="The id of the secret token to be sent to API bundle server",
        sensitive=True,
    )
    POLICY_BUNDLE_MAX_BYTES = confi.int(
        "POLICY_BUNDLE_MAX_BYTES",
        1024**3,
        description="The largest API policy bundle the server downloads, in bytes (default 1 "
        "GiB). A bigger bundle is not read past the limit and is refused: the last policy "
        "stays served, and the next check fetches the bundle again. 0 sets no limit.",
    )
    POLICY_BUNDLE_MAX_UNPACKED_BYTES = confi.int(
        "POLICY_BUNDLE_MAX_UNPACKED_BYTES",
        4 * 1024**3,
        description="The most an API policy bundle may unpack to, in bytes (default 4 GiB): "
        "the limit holds for the tar archive in the bundle, and for its files together, where "
        "a hard link counts as the file it links to. A bundle that unpacks to more, or whose "
        "tar headers are far larger than its files need, is refused before anything of it is "
        "written: the last policy stays served, and the next check fetches the bundle again. "
        "0 sets no limit.",
    )
    POLICY_BUNDLE_MAX_FILES = confi.int(
        "POLICY_BUNDLE_MAX_FILES",
        100_000,
        description="The most files, folders and links an API policy bundle may hold "
        "(default 100,000); each folder on a file's path counts, listed in the bundle or not. "
        "A bundle that holds more is refused before anything of it is written: the last policy "
        "stays served, and the next check fetches the bundle again. 0 sets no limit.",
    )
    POLICY_BUNDLE_SERVER_AWS_REGION = confi.str(
        "POLICY_BUNDLE_SERVER_AWS_REGION",
        "us-east-1",
        description="The AWS region of the S3 bucket",
    )
    POLICY_BUNDLE_TMP_PATH = confi.str(
        "POLICY_BUNDLE_TMP_PATH",
        "/tmp/bundle.tar.gz",  # noqa: S108  # the setting's default, kept
        description="Path for temp policy file, need to be writable",
    )
    POLICY_BUNDLE_GIT_ADD_PATTERN = confi.str(
        "POLICY_BUNDLE_GIT_ADD_PATTERN",
        "*",
        description="With an API policy source, a glob pattern, relative to the "
        "bundle's root, that selects the bundle's files the server commits to its "
        "local git repository, from which the policy is served. A folder the pattern "
        "matches is committed with everything in it. As in Python's glob module "
        "without recursion, ** matches as * does; a wildcard also matches a name that "
        "starts with a dot, and a .git folder is never committed. The default, *, "
        "selects the whole bundle, with the names at its root that start with a dot, "
        "such as .manifest. Each bundle's commit holds exactly the bundle's files that "
        "the pattern selects: a file that is no longer in the bundle, or no longer "
        "selected, is removed from the policy. A bundle in which the pattern matches "
        "nothing is refused, and the last policy stays served.",
    )

    REPO_WATCHER_ENABLED = confi.bool(
        "REPO_WATCHER_ENABLED",
        True,
        description="Enable the repository watcher. In scopes mode (SCOPES=true) this "
        "same flag enables the scopes sync task on the leader worker: the periodic "
        "sync_scopes pass, the post-leadership sync of all scopes and the fleet "
        "purger. It does NOT gate the pre-fork preload, which still clones/fetches "
        "every registered scope at boot. With the flag off, scopes are registered, "
        "preloaded at boot and served, but never re-synced or purged afterwards.",
    )

    # publisher
    PUBLISHER_ENABLED = confi.bool("PUBLISHER_ENABLED", True, description="Enable the publisher")

    # broadcaster keepalive
    BROADCAST_KEEPALIVE_INTERVAL = confi.int(
        "BROADCAST_KEEPALIVE_INTERVAL",
        3600,
        description="the time to wait between sending two consecutive broadcaster keepalive "
        "messages",
    )
    PUBSUB_CLIENT_REPLY_TIMEOUT = confi.float(
        "PUBSUB_CLIENT_REPLY_TIMEOUT",
        60.0,
        description="Seconds a /ws peer with messages to acknowledge may go without "
        "acknowledging any; since 0.10.1 each acknowledgement starts the time again. A peer "
        "that does not acknowledge in time is closed with code 1013 (a client connects again "
        "and fetches its policy and data). 0 waits without a limit.",
    )
    PUBSUB_CLIENT_MAX_PENDING = confi.int(
        "PUBSUB_CLIENT_MAX_PENDING",
        0,
        description="How many delivered messages a /ws peer may leave unacknowledged before "
        "its connection is closed with code 1013. 0, the default, for no limit: a client "
        "that acknowledges slower than a burst of updates arrives (opal-client before 0.10 "
        "acknowledges one message at a time) is not closed for it. PUBSUB_CLIENT_REPLY_TIMEOUT and "
        "PUBSUB_CLIENT_MAX_PENDING_BYTES still close a peer that stops acknowledging or "
        "holds too much data.",
    )
    PUBSUB_CLIENT_MAX_PENDING_BYTES = confi.int(
        "PUBSUB_CLIENT_MAX_PENDING_BYTES",
        64 * 1024 * 1024,
        description="How many bytes of delivered messages a /ws peer may leave "
        "unacknowledged. Since OPAL 0.10.1 a message counts its data as JSON, its topic and "
        "1 KiB of overhead. A peer with messages unacknowledged whose next message would "
        "take it past this gets a warning and its connection closed with code 1013. A peer "
        "with nothing unacknowledged always gets one message. 0 for no limit.",
    )
    PUBSUB_CLIENT_MAX_PUBLISH_BYTES = confi.int(
        "PUBSUB_CLIENT_MAX_PUBLISH_BYTES",
        1024 * 1024 - 64 * 1024,
        description="With authentication on, the most bytes of data (as JSON) a /ws peer "
        "may publish, unless its token is a datasource token without an allowed_scopes "
        "claim. A bigger publish is refused and the peer's connection closed. The "
        "default, 1 MiB less 64 KiB, leaves room for the message around the data in "
        "opal-client's 1 MiB websocket limit. 0 for no limit.",
    )
    DATA_UPDATE_MAX_BYTES = confi.int(
        "DATA_UPDATE_MAX_BYTES",
        1024 * 1024 - 64 * 1024,
        description="The most bytes (as JSON) of a data update a data source may "
        "publish: on POST /data/config, POST /scopes/{scope_id}/data/update, and /ws "
        "publishes of a datasource token without an allowed_scopes claim; PUT /scopes "
        "holds a scope's data entries to the same limit. A bigger one is refused (413 "
        "on the routes, PUT /scopes before it stores the scope; on /ws the peer's "
        "connection is closed). The "
        "default, 1 MiB less 64 KiB, is the largest update a client with opal-client's "
        "default 1 MiB websocket limit takes; if you raise the clients' limit, raise "
        "this with it. 0 sets no limit, and the server then warns of an update bigger "
        "than 983040 bytes.",
    )
    EVENT_LOOP_STALL_DUMP_SECONDS = confi.float(
        "EVENT_LOOP_STALL_DUMP_SECONDS",
        10.0,
        description="Seconds a worker's event loop may go without running its "
        "watchdog's beat before every thread's stack is written to stderr, once per "
        "stall, under a 'Timeout' line: the stack of the thread that runs the loop "
        "names what blocked it. The stacks are written from a thread of the "
        "interpreter's own, which needs neither the loop nor the GIL. The beat runs "
        "every quarter of this, or every half second if that is shorter. Keep it "
        "under gunicorn's worker timeout (30 seconds by default; GUNICORN_TIMEOUT in "
        "the image), past which gunicorn kills the worker without a word on where it "
        "was. 0 or less, or not a finite number, writes no stacks; the loop's lag "
        "(opal_server.event_loop.lag_seconds) and the WARNING for a stall of 1 second "
        "or more are reported either way.",
    )
    API_DOCS_ENABLED = confi.bool(
        "API_DOCS_ENABLED",
        True,
        description="Serve the API docs: /docs, /redoc and /openapi.json, which need "
        "no token and map every route. Set to false to serve none of them.",
    )
    WS_ALLOWED_ORIGINS = confi.list(
        "WS_ALLOWED_ORIGINS",
        [],
        description="The web origins that may open /ws: a handshake whose Origin header "
        "names another is refused (403). A handshake without Origin (opal-client and "
        "other programs send none) is not affected. Empty (the default) checks "
        "nothing.",
    )
    WS_CLIENT_PUBLISH_IN_OWN_SCOPE = confi.bool(
        "WS_CLIENT_PUBLISH_IN_OWN_SCOPE",
        True,
        description="With authentication on, whether a /ws peer whose token is not a "
        "datasource token may publish policy and data updates on the topics of the "
        "scopes its token's allowed_scopes claim lists. On by default, for clients that "
        "publish updates through their own connection, such as a policy decision point "
        "that forwards local data updates: each client of a scope is trusted with the "
        "data of the scope's other clients, and of no other scope's. Turn it off where "
        "clients only listen: such a peer may then publish only an opal-client's "
        "statistics; any other publish is refused and the peer's connection closed. A "
        "token without an allowed_scopes claim, or a publish on another scope's topics, "
        "is refused either way. Datasource tokens, and servers with authentication off, "
        "are not affected.",
    )
    PUBSUB_CLIENT_MAX_TOPIC_LENGTH = confi.int(
        "PUBSUB_CLIENT_MAX_TOPIC_LENGTH",
        1024,
        description="The most characters one topic of a /ws subscribe, unsubscribe or "
        "publish may have. A call that names a longer topic is refused and the peer's connection "
        "closed. 0 for no limit.",
    )
    PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE = confi.int(
        "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE",
        1000,
        description="The most topics one /ws subscribe, unsubscribe or publish call "
        "may name, duplicates counted once. A call that names more is refused and the "
        "peer's connection closed. 0 for no limit.",
    )
    PUBSUB_CLIENT_MAX_TOPICS = confi.int(
        "PUBSUB_CLIENT_MAX_TOPICS",
        10000,
        description="The most topics one /ws peer may be subscribed to at once. A "
        "subscribe that would take it past this is refused and the peer's connection "
        "closed. 0 for no limit.",
    )
    BROADCAST_KEEPALIVE_TOPIC = confi.str(
        "BROADCAST_KEEPALIVE_TOPIC",
        "__broadcast_session_keepalive__",
        description="the topic on which we should send broadcaster keepalive messages",
    )

    # statistics
    MAX_CHANNELS_PER_CLIENT = confi.int(
        "MAX_CHANNELS_PER_CLIENT",
        15,
        description="With STATISTICS_ENABLED, the most records the statistics keep "
        "for one client id from the connections of one token: one for each "
        "connection that reports that id. The record of a connection past this is "
        "not kept, and a warning is logged. Tokens are told apart by their sub "
        "claim, so the connections of one token cannot use up the records of a "
        "client id that another token reports. With authentication off, all "
        "connections count as one token. The statistics are for observing the "
        "clients, not for accounting.",
    )
    STATISTICS_MAX_BYTES = confi.int(
        "STATISTICS_MAX_BYTES",
        64 * 1024 * 1024,
        description="With STATISTICS_ENABLED, the most bytes of memory the client "
        "records of a worker's statistics table hold, as the server estimates it (a "
        "record's strings and topic list as Python holds them, and about 640 bytes "
        "more). A record that would take it past this is dropped, with a warning "
        "while the table is full. 0 for no limit.",
    )
    STATISTICS_WAKEUP_CHANNEL = confi.str(
        "STATISTICS_WAKEUP_CHANNEL",
        "__opal_stats_wakeup",
        description="The topic on which a server asks the other servers for the records of "
        "their clients: when it starts, and after a gap in its subscription to the backbone",
    )
    STATISTICS_STATE_SYNC_CHANNEL = confi.str(
        "STATISTICS_STATE_SYNC_CHANNEL",
        "__opal_stats_state_sync",
        description="The topic on which a server of 0.10.0 or earlier answers a waking-up "
        "server, with its whole list of clients. Since 0.10.1 a server only listens on it, "
        "and answers with the records of its own clients on STATISTICS_ADD_CLIENT_CHANNEL",
    )
    STATISTICS_SERVER_KEEPALIVE_CHANNEL = confi.str(
        "STATISTICS_SERVER_KEEPALIVE_CHANNEL",
        "__opal_stats_server_keepalive",
        description="The topic workers use to signal they exist and are alive",
    )
    STATISTICS_SERVER_KEEPALIVE_TIMEOUT = confi.float(
        "STATISTICS_SERVER_KEEPALIVE_TIMEOUT",
        20.0,
        description="With STATISTICS_ENABLED, after how many seconds without a "
        "keepalive the statistics drop a server worker and its clients. Each worker "
        "sends a keepalive and checks the others every half of this, and after a "
        "keepalive that fails it waits as long before the next. A worker that was "
        "killed goes, with its clients, between 1.25 and 1.75 times this long after "
        "its last keepalive. With statistics on or off, a value that is not a number, "
        "0 or less, inf or nan stops the server, and every opal-server command, at "
        "start with a one-line error.",
        finite=True,
        above=0,
    )
    SCOPES_PURGE_CHANNEL = confi.str(
        "SCOPES_PURGE_CHANNEL",
        "__opal_scope_purge__",
        description="Pub/sub channel (worker-to-worker, over the broadcaster) used to "
        "purge GitPolicyFetcher caches fleet-wide when a scope is deleted or "
        "repointed to a new source. Every worker subscribes and drops its own "
        "cache entries; the leader is the only actor that may authorize that, "
        "because only it can check whether a surviving scope still shares the "
        "source. It does not remove the clone dir.",
    )

    # Data updates
    ALL_DATA_TOPIC = confi.str(
        "ALL_DATA_TOPIC",
        DEFAULT_DATA_TOPIC,
        description="Top level topic for data",
    )
    ALL_DATA_ROUTE = confi.str(
        "ALL_DATA_ROUTE", "/policy-data", description="The route for all policy data"
    )
    ALL_DATA_URL = confi.str(
        "ALL_DATA_URL",
        confi.delay("http://localhost:7002{ALL_DATA_ROUTE}"),
        description="URL for all data config [If you choose to have it all at one place]",
    )
    DATA_CONFIG_ROUTE = confi.str(
        "DATA_CONFIG_ROUTE",
        "/data/config",
        description="URL to fetch the full basic configuration of data. A POST to it "
        "triggers a data update event",
    )
    DATA_CALLBACK_DEFAULT_ROUTE = confi.str(
        "DATA_CALLBACK_DEFAULT_ROUTE",
        "/data/callback_report",
        description="Exists as a sane default in case the user did not set "
        "OPAL_DEFAULT_UPDATE_CALLBACKS",
    )

    DATA_CONFIG_EXTERNAL_SOURCE_FETCH = confi.bool(
        "DATA_CONFIG_EXTERNAL_SOURCE_FETCH",
        False,
        description="When the data config is at an external source "
        "(DATA_CONFIG_SOURCES.external_source_url), fetch it in the server, with the "
        "caller's token in an Authorization: Bearer header, and serve it, instead of "
        "redirecting the caller there with the token in the URL's token query "
        "parameter, where proxy and access logs record it. Off by default, as in 0.9: "
        "the caller is redirected, and the external source reads the token query "
        "parameter. Turn it on for an external source that reads the Authorization "
        "header and that the server can reach: the request then comes from the "
        "server, not the client, and an answer the server cannot use is a 502. Also "
        "for GET /scopes/:scope_id/data of a scope that is not stored.",
    )
    DATA_CONFIG_SOURCES = confi.model(
        "DATA_CONFIG_SOURCES",
        ServerDataSourceConfig,
        confi.delay(
            lambda ALL_DATA_URL="",  # noqa: N803  # confi.delay reads it by name
            ALL_DATA_TOPIC="": {  # noqa: N803  # confi.delay reads it by name
                "config": {"entries": [{"url": ALL_DATA_URL, "topics": [ALL_DATA_TOPIC]}]}
            }
        ),
        description="Configuration of data sources by topics",
    )

    # Git service webhook (Default is Github)
    POLICY_REPO_WEBHOOK_SECRET: str | None = confi.str(
        "POLICY_REPO_WEBHOOK_SECRET",
        None,
        description="The secret for the policy repository webhook",
        sensitive=True,
    )
    POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET = confi.bool(
        "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET",
        True,
        description="With a git policy source and a policy repository "
        "(POLICY_REPO_URL set), refuse to start unless POLICY_REPO_WEBHOOK_SECRET is "
        "set to a secret of at least 16 characters, also when the server only polls "
        "the repository, since POST /webhook takes requests either way. A server "
        "without POLICY_REPO_URL (a data-only server, or a scopes server with no "
        "default scope) is not checked and logs no warning: its POST /webhook starts "
        "no policy check. Not checked with AUTH_DISABLED, when every route is "
        "open: a missing or short secret then only logs a warning at startup, as it "
        "does with this off.",
    )
    POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS = confi.int(
        "POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS",
        10,
        description="With a webhook secret, how many failed webhook authentications "
        "from one address in the last minute make a server worker answer that "
        "address's next ones 429, not 401, until the oldest is a minute old. A "
        "webhook with the right secret is taken all the same. 0 for no limit.",
    )
    POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL = confi.int(
        "POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL",
        100,
        description="With a webhook secret, how many failed webhook authentications "
        "from all addresses in the last minute make a server worker answer the next "
        "ones 429, not 401, until the oldest is a minute old. A webhook with the "
        "right secret is taken all the same. 0 for no limit.",
    )
    # The topic the event of the webhook will publish
    POLICY_REPO_WEBHOOK_TOPIC = "webhook"
    # The topic on which a worker names the scopes it refused a policy, or gave one before a
    # fetch of it was over (scopes/refused.py)
    SCOPES_REFUSED_TOPIC = "__opal_scopes_refused__"
    # Should we check the incoming webhook mentions the branch by name- and not just in the URL
    POLICY_REPO_WEBHOOK_ENFORCE_BRANCH: bool = confi.bool(
        "POLICY_REPO_WEBHOOK_ENFORCE_BRANCH",
        False,
        description="Enforce branch name in incoming webhook",
    )
    # Parameters controlling how the incoming webhook should be read and processed
    POLICY_REPO_WEBHOOK_PARAMS: GitWebhookRequestParams = confi.model(
        "POLICY_REPO_WEBHOOK_PARAMS",
        GitWebhookRequestParams,
        {
            "secret_header_name": "x-hub-signature-256",
            "secret_type": "signature",
            "secret_parsing_regex": "sha256=(.*)",
            "event_header_name": "X-GitHub-Event",
            "event_request_key": None,
            "push_event_value": "push",
        },
        description="Parameters for processing the incoming webhook",
    )

    POLICY_REPO_POLLING_INTERVAL = confi.int(
        "POLICY_REPO_POLLING_INTERVAL",
        0,
        description="The polling interval for the policy repository",
    )

    FILTER_FILE_EXTENSIONS = confi.list(
        "FILTER_FILE_EXTENSIONS",
        [".rego", ".json"],
        description="List of file extensions to filter. Example: .rego,.json",
    )
    BUNDLE_IGNORE = confi.list(
        "BUNDLE_IGNORE", [], description="List of patterns to ignore in the bundle"
    )

    NO_RPC_LOGS = confi.bool(
        "NO_RPC_LOGS",
        True,
        description=(
            "Suppress DEBUG logs of the websocket RPC/pub-sub libraries, which "
            "include message payloads (INFO and above are kept)"
        ),
    )

    # client-api server
    SERVER_WORKER_COUNT: int | None = confi.int(
        "SERVER_WORKER_COUNT",
        None,
        description="Worker count for the server when it is started with opal-server "
        "run. When it is not set, opal-server run --engine-type gunicorn starts (CPU "
        "cores \u00d7 2) + 1 workers, and the default engine, uvicorn, starts one, or "
        "WEB_CONCURRENCY if that is set. The Docker image starts its workers with "
        "UVICORN_NUM_WORKERS instead.",
    )

    SERVER_HOST = confi.str(
        "SERVER_HOST",
        "127.0.0.1",
        description="(if run via CLI)  Address for the server to bind",
    )

    SERVER_PORT: str | None = confi.str(
        "SERVER_PORT",
        None,
        # Users have experienced errors when kubernetes sets the env-var
        # OPAL_SERVER_PORT="tcp://..." (which fails to parse as a port integer).
        description="Deprecated, use SERVER_BIND_PORT instead",
    )

    SERVER_BIND_PORT = confi.int(
        "SERVER_BIND_PORT",
        7002,
        description="(if run via CLI)  Port for the server to bind",
    )

    MAX_REQUEST_BODY_BYTES = confi.int(
        "MAX_REQUEST_BODY_BYTES",
        10 * 1024 * 1024,
        description="The largest HTTP request body the server accepts, in bytes. A "
        "request with a larger body gets 413 before any route reads it, so before its "
        "authentication. 0 sets no limit.",
    )

    # optional APM tracing with datadog
    ENABLE_DATADOG_APM = confi.bool(
        "ENABLE_DATADOG_APM",
        False,
        description="Set if OPAL server should enable tracing with datadog APM",
    )

    DEBUG_INTERNAL_STATS = confi.bool(
        "DEBUG_INTERNAL_STATS",
        False,
        description=(
            "Expose GET /internal/git-fetcher-cache-stats with in-memory cache "
            "sizes and process RSS (with authentication on, only datasource tokens "
            "without an allowed_scopes claim). "
            "For diagnostics/tests only; keep off in production."
        ),
    )

    SCOPES = confi.bool("SCOPES", default=False, description="Enable scopes")

    SCOPES_GIT_CLONE_PER_CREDENTIALS = confi.bool(
        "SCOPES_GIT_CLONE_PER_CREDENTIALS",
        True,
        description="Whether scopes whose sources have the same URL share a clone only "
        "when they have the same credentials (the same auth type, user and "
        "token, password or private key, a private key compared as the key it "
        "parses to however it is written), or none. On by default: a scope "
        "stored with another scope's URL and other credentials, or none, "
        "gets a clone of its own, which only its own credentials can "
        "fetch, and is never served the other scope's. A clone's directory "
        "in BASE_DIR's git_sources is then named by a hash of the URL and, "
        "for a source with credentials, of a hash of them (a password's "
        "stretched with PBKDF2); a source without credentials keeps the "
        "directory named by the hash of its URL alone (sha256(url)-0). "
        "Each clone holds .git/opal-clone-id.json, which says how its name was "
        "derived: on, a clone without it (an earlier release's) or with one "
        "written while this was off is neither served (503) nor fetched into, "
        "and the next sync of its source removes it and clones the source "
        "again. Off, every source is named by its URL alone, as in earlier "
        "releases, and the server logs a WARNING at start in scopes mode. "
        "Set it the same on every server: clones are purged across the "
        "fleet by name. A probe or script that finds a clone by the hash "
        "of its URL must find a source with credentials by the URL in its "
        ".git/config instead (the remote's url), or have this off.",
    )

    SCOPES_SECRETS_KEY: str | None = confi.str(
        "SCOPES_SECRETS_KEY",
        None,
        description="The key the server encrypts each scope record it stores in "
        "Redis with, written `<key id>:<base64 of 32 random bytes>` (make the "
        "bytes with `openssl rand -base64 32`). The key id is 1 to 64 letters, "
        "digits, dots, underscores and dashes, starting with a letter or digit, "
        "and is stored beside each record, so a record names the key that opens "
        "it. With a key, a scope's record (its git credentials, a password in its "
        "URL, its data entries' fetch headers) is stored as one AES-256-GCM "
        "envelope bound to its scope id: a record copied under another scope's "
        "key does not open. A record stored without a key is still read. Each "
        "start rewrites the stored records that are not in the form the settings "
        "ask for: encrypted with this key or, unset, as their JSON (which needs "
        "the earlier key among SCOPES_SECRETS_OLD_KEYS). A key not written that "
        "way, or a key id given twice, stops the start. So does a stored record "
        "encrypted with a key that neither setting gives, under the scope preload "
        "of gunicorn's master (the images'); a server without the preload logs "
        "an ERROR and leaves that record's scope out. Unset (the default), "
        "records are stored as their JSON, as in earlier releases, and a scopes "
        "server logs a WARNING at start. Neither an earlier release nor a server "
        "without the key reads an encrypted record: with more than one server, "
        "set it once every server runs this release and has the key among "
        "SCOPES_SECRETS_OLD_KEYS.",
        sensitive=True,
    )
    SCOPES_SECRETS_OLD_KEYS = confi.list(
        "SCOPES_SECRETS_OLD_KEYS",
        [],
        description="Keys the server decrypts scope records with but never "
        "encrypts with, in the form of SCOPES_SECRETS_KEY, comma-separated: a new "
        "key until every server has it, before it becomes SCOPES_SECRETS_KEY, and "
        "the earlier keys while records encrypted with them are still stored. "
        "Each start rewrites the records encrypted with these keys into the form "
        "SCOPES_SECRETS_KEY asks for. A key id may appear once across both "
        "settings. Empty (the default), none.",
        sensitive=True,
    )

    SCOPES_ORPHAN_SWEEP_INTERVAL = confi.float(
        "SCOPES_ORPHAN_SWEEP_INTERVAL",
        600.0,
        description="In scopes mode, with REPO_WATCHER_ENABLED on: seconds between two "
        "looks of the orphan sweep, which the scopes leader runs, the first "
        "one this long after it starts: it removes the scope clones in "
        "BASE_DIR's git_sources that no stored scope uses, such as the clone "
        "a rotated token or key, a repointed scope or a deleted one left "
        "behind, one whose delete never reached this server, the clones beyond each "
        "repository's first that an earlier release made with "
        "SCOPES_REPO_CLONES_SHARDS above 1 (directories ending in -1, -2 and so on), "
        "or a clone left by a crash. 0 or less, or not finite: off, "
        "and such clones stay on disk until removed by hand. A clone goes "
        "only once two looks at least this far apart found no stored scope "
        "using it, with none in between finding one; a look decides nothing "
        "when the scope store fails, or when a scope its keys list (as GET "
        "/scopes/ids lists them) reads back although the listing of the "
        "records missed it. Nothing goes while the store lists no scope at "
        "all, or while more than SCOPES_ORPHAN_SWEEP_MAX_SHARE of the clones "
        "are unused, and after such a refusal a clone goes only once two "
        "looks in a row found the store no bigger, so a store being refilled "
        "keeps the clones of the scopes still to come. Only a real directory "
        "named like a clone counts, never a symlink. The clones readiness "
        "waits for are kept: of each SCOPES_READY_REQUIRED_REPOS URL, those "
        "its stored scopes use and, while no stored scope uses it, the one a "
        "source without credentials uses. Right before a clone goes, holding "
        "its lock_source, the sweep reads the store's records again, and "
        "reads back each scope its branches name, bounded by "
        "SCOPES_STORE_READ_TIMEOUT: a scope stored since the look that uses "
        "the clone keeps it. It goes under its clone's lock and the repack "
        "lock, taken without waiting and never without them: a clone a git "
        "op, a repack or a delete holds is kept for the next look. With it go "
        "its hung-op markers, the directories a clone of it was being made "
        "in, and its lock file; the SSH host key recorded for its host, which "
        "every clone of that host shares, stays. At most 16 go per look; one "
        "that cannot be removed is tried again one interval later, then two, "
        "four and so on, up to 64. Each look also removes, in the clones it "
        "keeps, the fetch marks of branches no stored scope of the clone "
        "tracks. A scope whose record Redis evicted, or a restore lost, "
        "counts as deleted: its clone goes, and is cloned again once the "
        "record is back. What a look saw lives in the leader's memory, so a "
        "restart or a new leader starts over, which delays a removal and "
        "never hastens one.",
    )
    SCOPES_ORPHAN_SWEEP_MAX_SHARE = confi.float(
        "SCOPES_ORPHAN_SWEEP_MAX_SHARE",
        0.5,
        description="The most of the scope clones in BASE_DIR's git_sources directory "
        "(real directories named like a clone, those kept for "
        "SCOPES_READY_REQUIRED_REPOS not counted) that the orphan sweep "
        "(SCOPES_ORPHAN_SWEEP_INTERVAL) may find unused and still remove any: "
        "above it, a look removes nothing, forgets what it saw, and counts "
        "opal_server.scopes.orphan_sweep with outcome refused. A scope store "
        "that lost its scopes, or a server pointed at another store, looks "
        "like one whose scopes were all deleted, so after a wipe the clones "
        "stay until the store is right again or this is raised; a store that "
        "lists no scope at all is refused whatever the share, unless this is "
        "1. Equal to it is allowed; raise it to 1, which turns the guard off, "
        "for one restart when the scopes really were deleted. Read as 0 to 1; "
        "not a number reads as 0, which refuses while any clone is unused.",
    )
    SCOPES_REMOTE_CHECK_INTERVAL = confi.float(
        "SCOPES_REMOTE_CHECK_INTERVAL",
        0.0,
        description="In scopes mode, with REPO_WATCHER_ENABLED on: seconds between two "
        "checks of each repository, which each server's scopes leader runs. A check "
        "asks the repository for the list of its branches (git ls-remote), which "
        "downloads no history, and compares it with the branches that stored scopes "
        "name and the commits the clone has. A branch whose commit is another one is "
        "fetched, and the clients of its scopes are told: with this on, the server "
        "takes new commits by itself within the interval, without a refresh or a "
        "webhook. A branch the repository no longer has is logged as a WARNING, one "
        "per repository, and its scopes are served from the clone as before (unless "
        "SCOPES_GIT_FETCH_PRUNE is on, with which a fetch removes the branch from the "
        "clone). 0 or less, or not finite: off (the default), and no check runs: a "
        "refresh whose fetch failed is still tried again, but nothing finds a branch "
        "that the repository lost, or a commit that no refresh asked for. The checks "
        "are spread over the interval, at most 4 at once, never more than half of "
        "SCOPES_GIT_MAX_WORKERS (but at least one), and one at a time for each git "
        "host. Each takes one of those slots while it runs, for 60 seconds at most, or "
        "SCOPES_GIT_FETCH_TIMEOUT if that is shorter. A repository whose fetch or clone failed is "
        "checked at once. One whose check failed is checked again after 30 seconds. "
        "While a git host does not answer, only one of its repositories is checked, "
        "and no failed fetch from that host is tried again meanwhile. One that refuses "
        "the server (a revoked key, a repository that is gone) is checked again after "
        "30 seconds, then after twice as long each time, up to an hour. When a "
        "repository answers again, what could not be fetched meanwhile is fetched at "
        "once, whatever its failure backoff (SCOPES_GIT_BACKOFF_BASE_SECONDS), which "
        "ends. A check that fails says "
        "nothing about a branch. A list that is empty, or lacks more than half of the "
        "branches the scopes name, is asked for again after 60 seconds before it is "
        "believed. Every server checks every repository, so weigh the number of both "
        "against the limits of the git host.",
    )
    SCOPES_READY_REQUIRED_REPOS = confi.list(
        "SCOPES_READY_REQUIRED_REPOS",
        [],
        description="In scopes mode, the repositories of which one clone each must "
        "have landed before /healthcheck answers 200: a comma-separated list of "
        "repository URLs, each written exactly as the scopes' policy sources write "
        "it. Sources on one URL with different credentials have clones of their own "
        "(see SCOPES_GIT_CLONE_PER_CREDENTIALS); any one of a repository's clones "
        "that has finished its first clone counts for it. Until each repository has "
        "one, /healthcheck answers 503 with the number of clones it waits for, never "
        "their names nor a URL (it answers anyone, and the name of a clone of a "
        "source with credentials is a hash of them), and "
        "opal_server.scopes.ready_clones_missing reports how many; each worker logs "
        "a WARNING naming each such clone's directory in BASE_DIR's git_sources "
        "directory once. /healthz/started waits for the same clones. A directory a "
        "clone is still writing does not count. A worker stops waiting once one "
        "clone of each required repository has landed, and never waits again: once "
        "it has seen a clone of a repository landed it does not look at that "
        "repository again, so a later failed fetch, a remote that is down, the clone "
        "deleted and cloned again, or another clone of the repository that has not "
        "landed (a scope stored with other credentials, a rotated token) does not "
        "fail readiness. While a clone of a listed repository that stored scopes use "
        "cannot be brought up to date, /healthcheck stays 200 and its body also says "
        "policy_updates: degraded, and opal_server.scopes.policy_updates_degraded is "
        "1: from the second failure in a row, or, with SCOPES_REMOTE_CHECK_INTERVAL "
        "on, as soon as its git host does not answer. "
        "A worker forked from the gunicorn master starts with what the "
        "pre-fork scope preload saw. The clones a worker waits for are those the "
        "stored scopes on the URL use, as the last sync pass of the process (or the "
        "preload's) read them; for a URL that no scope that pass read uses (a scope "
        "stored since: a worker that is not the leader runs no pass), the URL's own "
        "clone while it is on disk, else the clones in git_sources whose remote is "
        "the URL, whichever worker made them. A landed clone in git_sources whose "
        "remote is the URL counts too. A URL no stored scope "
        "uses never clones, so /healthcheck stays 503 until a stored scope uses that "
        "URL: "
        "the sync passes (the pre-fork preload's and the leader's) log a "
        "WARNING for it, once per process, with the URL masked and the number "
        "of stored scopes. There is no grace period: a new server is not Ready "
        "until its first clones land, so size a deployment's rollout deadline "
        "for them. Empty (the default), readiness does not look at the clones. "
        "Written comma-separated, the list is read like a shell word list (a # "
        "starts a comment, and quotes and backslashes are removed), so the "
        "server does not start in scopes mode when an entry holds a #, a quote "
        "or a backslash (percent-encode them in a URL, or write the list as a "
        "JSON array of strings, which is read as written). Either way it does "
        "not start when an entry is blank, or starts with [ or ends with ]. A "
        "URL can carry a credential, so the value is never logged.",
        sensitive=True,
    )
    SCOPES_KEEP_LAST_POLICY = confi.choice(
        "SCOPES_KEEP_LAST_POLICY",
        ("off", "disk", "redis"),
        "off",
        description="In scopes mode, what a server that restarts serves while its git "
        "hosts cannot be reached. off: a restart fetches every scope clone before the "
        "workers start, and waits up to the timeout for each one whose host does not "
        "answer. disk: a server that restarts with at least one usable clone of a "
        "stored scope in BASE_DIR does not fetch before its workers start. It serves "
        "what the clones hold, which can be older than the repository, and logs how "
        "long ago the oldest was fetched. Only what is missing or damaged is cloned "
        "first: every such clone, or, with SCOPES_READY_REQUIRED_REPOS set, only "
        "those of the repositories it lists. The scopes leader then fetches and "
        "clones the rest in its first sync pass, and tells the clients what changed. "
        "What fails because a host does not answer it tries again until it works. "
        "A scope that this disk has no record of telling a commit is told none "
        "until its branch was fetched after the start. Such a start deletes no clone "
        "for SCOPES_GIT_RECLONE_HUNG_ON_START, and logs a WARNING when that is on. "
        "This needs a BASE_DIR that outlives the restart. A server with no usable "
        "clone (a new one, or one replaced with an empty disk) clones everything "
        "before its workers start, as with off, so it has no policy to serve while "
        "the git host is down. The workers of opal-server run, which has no pre-fork "
        "scope preload, never wait for a fetch or clone, whatever this says. redis: "
        "disk, and copies in Redis of the policies of branches that their repository "
        "no longer has, for the servers whose clone lacks such a branch. When the "
        "remote check (SCOPES_REMOTE_CHECK_INTERVAL) finds a branch gone, the scopes "
        "leader of a server whose clone has it stores the copy, encrypted with "
        "SCOPES_SECRETS_KEY. A policy request that finds the branch missing from the "
        "clone is answered with the copy, unless its client holds another commit, which "
        "gets a 503. A copy is removed when the repository has the branch again, "
        "and otherwise ends 7 days after the last check that found it gone. A git host "
        "that does not answer or refuses the server never makes or removes one. A "
        "server in scopes mode starts with redis only with SCOPES_SECRETS_KEY set, "
        "SCOPES_GIT_CLONE_PER_CREDENTIALS on, SCOPES_GIT_FETCH_PRUNE off and "
        "SCOPES_REMOTE_CHECK_INTERVAL above 0. SCOPES_KEEP_LAST_POLICY_MAX_MB limits "
        "what the copies take. Each value is taken in any case, and an empty one gives "
        "the default. Any other value stops the server at startup, in scopes mode or "
        "not, with an error that names the setting, the value and the three choices.",
    )
    SCOPES_KEEP_LAST_POLICY_MAX_MB = confi.int(
        "SCOPES_KEEP_LAST_POLICY_MAX_MB",
        200,
        description="With SCOPES_KEEP_LAST_POLICY at redis: the most that the copies of "
        "lost branches' policies may take in Redis, all servers together, in MB "
        "(1,048,576 bytes). The policies that most scopes have are copied first. When "
        "there is no room for a copy, it is not stored, and a WARNING says so. The "
        "copies that are there stay, and the scopes' records are never touched for "
        "room. A copy takes about a third more than its policy's files do gzipped. The "
        "gauge opal_server.scopes.policy_copies_bytes says how much all of them take. 0 "
        "or less: no copy is stored.",
    )

    REDIS_URL = confi.str(
        "REDIS_URL",
        default="redis://localhost",
        description="The URL for the Redis server",
    )

    BASE_DIR = confi.str(
        "BASE_DIR",
        default=pathlib.Path.home() / ".local/state/opal",
        description="The base directory for OPAL. In scopes mode the scope "
        "clones are in its git_sources directory. Two running servers must not "
        "share it: at each start the "
        "pre-fork scope preload removes the lock files and partial packs it "
        "finds in every clone there, and the clones half made beside them, "
        "whichever server's git op they belong to. In scopes mode the leader "
        "worker writes its heartbeat there too (scopes-leader.heartbeat), which "
        "/healthz/live and /healthz/started read.",
    )

    POLICY_REFRESH_INTERVAL = confi.int(
        "POLICY_REFRESH_INTERVAL",
        default=0,
        description="Policy polling refresh interval",
    )

    SCOPES_STORE_READ_TIMEOUT = confi.float(
        "SCOPES_STORE_READ_TIMEOUT",
        10.0,
        description="Timeout for a scope-store read taken while holding a source's "
        "lock — the sibling check a delete/repoint purge runs before authorizing "
        "the fleet-wide cache purge, and a sync's check that its scope is still "
        "stored on the source, made before a clone, and at the start of a "
        "source's first sync in a process and of its first sync after a purge "
        "(on expiry that check fails open: the sync goes on). The Redis client's "
        "own timeouts bound only each connect and each reply, of which a read of "
        "every scope makes many, so without this a slow store would hold that "
        "lock, and every later sync, purge and delete for the source, for as long "
        "as the read goes on. On expiry, "
        "as on any other failure of the read, the sibling check has no answer, "
        "and nothing is purged, after a DELETE as after a repoint: each worker "
        "keeps its few cache entries for the source, and the worker that served "
        "the DELETE keeps its clone, as another scope may use them. A clone dir "
        "left that way is removed by SCOPES_ORPHAN_SWEEP_INTERVAL's sweep. It is "
        "also how long a policy request, and the scopes leader, wait for Redis to "
        "give them a copy of a lost branch's policy (SCOPES_KEEP_LAST_POLICY at "
        "redis); on expiry they go on as without one. A "
        "timeout of 0 or less means no timeout.",
    )

    _deprecated_names = (("SERVER_BIND_PORT", "SERVER_PORT"),)

    @override
    def on_load(self) -> None:
        """Use a deprecated SERVER_PORT that holds a port number as SERVER_BIND_PORT."""
        if self.SERVER_PORT is not None and self.SERVER_PORT.isdigit():
            # Backward compatibility - if SERVER_PORT is set with a valid value, use it as
            # SERVER_BIND_PORT
            self.SERVER_BIND_PORT = int(self.SERVER_PORT)


opal_server_config = OpalServerConfig(prefix="OPAL_")
