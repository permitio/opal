import asyncio
import math
import os
import pathlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    NamedTuple,
    NoReturn,
    cast,
)

import pygit2
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse
from git import GitError, InvalidGitRepositoryError, NoSuchPathError
from opal_common.async_utils import run_sync
from opal_common.authentication.authz import (
    require_peer_type,
    require_unscoped_datasource,
    restrict_optional_topics_to_publish,
)
from opal_common.authentication.casting import load_private_key_from_text
from opal_common.authentication.deps import JWTAuthenticator, get_token_from_header
from opal_common.authentication.types import EncryptionKeyFormat, JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.git_utils.bundle_maker import PolicyFileNotUtf8Error
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_common.schemas.data import (
    DataSourceConfig,
    DataUpdate,
    ServerDataSourceConfig,
)
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_common.schemas.scopes import Scope, ScopeSummaryPage
from opal_common.schemas.security import PeerType
from opal_common.schemas.store import JSONPatchAction
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.backbone import FreezingPubSubEndpoint
from opal_server.config import opal_server_config
from opal_server.data.data_update_publisher import (
    DataUpdatePublisher,
    DataUpdateTooLarge,
    broadcast_too_big,
    refuse_oversized_data_update,
)
from opal_server.data.external_source import external_source_answer
from opal_server.git_cli import (
    clone_under_way,
    drop_clone_lock,
    source_auth_problem,
    source_refusal,
    ssh_key_unused,
    take_clone_lock,
)
from opal_server.git_fetcher import (
    HELD_COMMIT_SECONDS,
    BranchHeadNotFoundError,
    BranchHeadObjectMissingError,
    CloneNotPopulatedError,
    GitPolicyFetcher,
    _can_be_a_branch,
    clone_landed,
    fetch_mark_after,
)
from opal_server.policy_refusals import (
    REFUSAL_LOG_INTERVAL_SECONDS,
    RefusalLog,
    file_not_utf8_refusal,
)
from opal_server.pubsub import foreign_topics_for_log
from opal_server.scopes.missing_scope import (
    MissingScopeMode,
    MissingScopeReporter,
    missing_scope_mode,
)
from opal_server.scopes.purge import ScopePurgeCommand
from opal_server.scopes.refused import RefusalNotes, can_be_served
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.source_changes import (
    LastChanges,
    SourceChanges,
    filters_fingerprint,
    is_from_before,
    move_field,
)
from opal_server.scopes.source_url import is_policy_repo_url, source_url_refusal
from opal_server.scopes.summary import SUMMARY_PAGE_SIZE, summarize
from opal_server.scopes.token_cutoffs import TokenCutoff, TokenCutoffs, token_cutoff_refusal
from opal_server.shared_builds import SharedBuilds
from redis.exceptions import RedisError

if TYPE_CHECKING:
    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_server.scopes.policy_copies import PolicyCopies
    from opal_server.scopes.service import ScopesService

# Retry-After hints, in seconds. Constants rather than one escalating
# value: escalation would need per-client retry state on a stateless endpoint,
# and the expected wait genuinely differs between "a sync will re-create this
# on its next tick", "a clone is running right now", "an operator has to
# change a setting or the scope's source", "other PUTs of this scope are
# being stored right now" and "this worker has lost the broadcaster's backbone".
_RETRY_AFTER_CLONE_UNAVAILABLE = "5"
_RETRY_AFTER_CLONE_IN_PROGRESS = "30"
_RETRY_AFTER_SOURCE_REFUSED = "60"
_RETRY_AFTER_SCOPE_BUSY = "1"
_RETRY_AFTER_BACKBONE_GAP = "5"

# The most scopes whose data entries a worker sends at the end of a backbone gap that
# froze them. Each has its scope's clients fetch their data, all at about the same time.
_MAX_FROZEN_DATA_SCOPES = 1_000

# How often a PUT reads the stored record and tries to store over it, when it
# has a revision, replaces a scope that has one, or finds no scope stored. A
# try fails only when another write of the same scope was stored in between, or
# when Redis's reply to this one was lost, so this many in a row is a burst of
# writes, which the caller's own retry spreads out.
_PUT_TRIES = 5

# How often the clone wait re-checks the clone. A module constant rather than a
# second config key: the operator-visible quantity is the total hold
# (SCOPES_POLICY_CLONE_WAIT_SECONDS), while every SCOPES_* key is permanent
# public surface — config_docs_drift_test pins each one verbatim into the
# published reference. One poll is a cheap disk read (open the repo, look up
# a ref, read one ref directory), so a second between polls costs at most one
# such read per waiting request per second and still returns within a second
# of the clone landing.
# The published description says "once a second"; a test couples the two.
_CLONE_WAIT_POLL_SECONDS = 1.0

# Ceiling on the configured hold. Above the load balancer's 60s idle timeout a
# hold stops being a hold and becomes a 504 — the exact failure the wait exists
# to prevent — so an over-large value is clamped rather than honoured.
_CLONE_WAIT_MAX_SECONDS = 55.0

# Requests this process is currently holding in the wait. A plain int, no lock:
# it is read and written only from the event loop thread, between awaits, so
# the increment and the cap check cannot interleave with another request's.
_clone_wait_inflight = 0
# Who holds requests in the wait (_wait_holder): what it is told by, and
# its value.
_WaitHolder = tuple[str, Hashable]
# The same count per holder (_wait_holder: a token, or a scope while
# authentication is off -> requests held), so that one token's requests cannot
# take every slot of the cap (_share_of_wait_cap). A holder is in it only
# while it holds a request.
_clone_wait_inflight_by_holder: dict[_WaitHolder, int] = {}

# The clamp warning latches: on a misconfigured fleet it would otherwise be one
# identical line per request.
_clone_wait_clamp_logged = False

# When this worker last asked every server for a sync of what a bundle request
# found missing (its _claim_key -> loop time): a scope's branch, or a clone. At
# most once per SCOPES_POLICY_BRANCH_REFRESH_INTERVAL, whose description states
# what a branch that really does not exist costs. Event-loop only, like the
# in-flight count, and bounded: the oldest entries go first. One that goes
# early allows an extra request, and releases the requests held for it with
# their 409 at their next poll, as a failed publish does; that takes this many
# scopes missing their branch within one hold.
_branch_refresh_requested: OrderedDict[tuple[str, ...], float] = OrderedDict()
_BRANCH_REFRESH_TRACKED_MAX = 10_000

# Sync requests being published, some after the request that made them stopped
# waiting (its hold ran out, or it was cancelled). Referenced here until they
# end: the event loop keeps only weak references to tasks.
_branch_refresh_publishes: set[asyncio.Future[None]] = set()
# Publishes can outlive their requests; a stuck broadcast backend must not pile
# one up per scope per interval for the life of the worker.
_BRANCH_REFRESH_PUBLISHES_MAX = 1_000
# Claims whose publish failed after a newer claim replaced them (key, claim):
# when that newer publish fails too, they are not put back.
_branch_refresh_failed_claims: OrderedDict[tuple[tuple[str, ...], float], None] = OrderedDict()

_PUT_IGNORED_METRIC = "opal_server.scopes.put_ignored"
_CLONE_WAIT_METRIC = "opal_server.scopes.policy_clone_wait"
_BRANCH_REFRESH_METRIC = "opal_server.scopes.policy_branch_refresh"
_CLONE_WAIT_INFLIGHT_METRIC = "opal_server.scopes.policy_clone_wait_inflight"
_CLONE_WAIT_SECONDS_METRIC = "opal_server.scopes.policy_clone_wait_seconds"
_FRESH_FETCH_METRIC = "opal_server.scopes.policy_fresh_fetch"
_FRESH_FETCH_SECONDS_METRIC = "opal_server.scopes.policy_fresh_fetch_seconds"
_FROM_COPY_METRIC = "opal_server.scopes.policy_from_copy"

# How often a request reads its clone's fetch marks while it waits for this
# server's fetch of the scope's branch (_fresh_fetch_wait): a stat of up to
# three files.
_FRESH_FETCH_POLL_SECONDS = 0.2
# The clients a fresh-fetch wait is for, as its log line names them.
_NO_POLICY = "with no policy"
_AHEAD = "ahead of this server's clone"
_MOVED = "of a scope that was just moved"
_NO_BRANCH = "whose branch this server's clone lacks"
# How long a policy request of a scope that was just stored or moved waits for
# this server's fetch of the branch, unless the setting says longer: with the
# wait off as well, for without it the scope would get a policy it may have left
# long ago, or an error while its branch is on its way (_unfetched_since_move).
_MOVED_SCOPE_WAIT_SECONDS = 10.0
# The same for a client ahead of this server's clone, which is never served the
# older policy.
_AHEAD_WAIT_SECONDS = 10.0
# With the wait at 0, how long a worker leaves it at one ask for a branch.
_ASK_AGAIN_SECONDS = 10.0
# How long before the move a fetch may have started to count as one since: the
# clocks of two servers differ, and a branch the scope moves onto that another
# scope is on was most often fetched a moment ago.
_MOVE_SLACK_SECONDS = 60.0
# How a fresh-fetch wait can end that the bundle follows without the branch
# wait: one that held its request (the wait stood in for it), and a request
# shed at the in-flight cap, which is served without waiting even when a slot
# is free again by the time its bundle is built.
_FRESH_FETCH_NO_BRANCH_WAIT = frozenset({"fetched", "failed", "timeout", "shed"})
# How one can end with the fetch still to come that the client is to have the
# branch's newest commit from (RefusalNotes.answered_early): the one it asked
# for or took, or after a failed one the leader's next try.
_FRESH_FETCH_TO_COME = frozenset({"asked", "failed", "timeout", "shed"})
_fresh_fetch_clamp_logged = False
# What a fresh-fetch claim is for: a clone and one of its branches, whichever of
# the scopes on it asks. One fetch serves them all, and a branch can have very
# many.
_FreshClaimKey = tuple[str, str]
# When this worker last asked every server to fetch a branch for a client with
# no policy, one ahead of this server's clone, one whose branch the clone lacks,
# or one of a scope that was just moved (its _FreshClaimKey -> loop time), for
# _fresh_fetch_wait: a request while it is younger than the wait rides it.
# Bounded as the branch claims are, apart from them so that neither pushes the
# other's out.
_fresh_fetch_claims: OrderedDict[_FreshClaimKey, float] = OrderedDict()
# When a request on this worker first sent a base_hash the clone had not
# reached, within HELD_COMMIT_SECONDS before (its _FreshClaimKey and the base_hash ->
# epoch seconds), for _first_held: a fetch of the branch that started after it
# and did not bring the commit shows the branch does not hold it, for every
# request with that base_hash. Bounded as the claims are, apart from them.
_ahead_first_held: OrderedDict[tuple[_FreshClaimKey, str], float] = OrderedDict()
# The same of a branch the clone lacked, for _first_missed: a fetch of it that
# started after that, and did not bring it, shows that the remote lacks it too.
_branch_first_missed: OrderedDict[_FreshClaimKey, float] = OrderedDict()

# How many bundles of scopes a worker builds at once (_build_bundle), as many
# as GET /policy reads its clone for: a build reads every policy file through
# git processes of its own, in a thread of the default pool, which has at least
# 5. A module constant rather than a config key, for the reason
# _CLONE_WAIT_POLL_SECONDS gives. Event-loop only.
_MAX_BUNDLE_BUILDS = 4
_bundle_build_slots = asyncio.Semaphore(_MAX_BUNDLE_BUILDS)
# The builds of scope bundles under way on this worker, by what each is made of
# (GitPolicyFetcher.bundle_key): requests for the same bundle at the same time
# share one.
_bundle_builds: SharedBuilds[Hashable, PolicyBundle] = SharedBuilds("scope policy bundle")

# When GET /scopes/:scope_id/data answers from the external source of
# OPAL_DATA_CONFIG_SOURCES, for its OpenAPI responses.
_MISSING_SCOPE_EXTERNAL_SOURCE = (
    "Only for a scope that is not stored, with OPAL_SCOPES_MISSING_SCOPE=default, "
    "OPAL_SCOPES_MISSING_SCOPE_DATA_NOT_FOUND off and an external_source_url in "
    "OPAL_DATA_CONFIG_SOURCES"
)


def _bounded_clone_wait() -> float:
    """The configured hold, validated and clamped. 0.0 means "do not wait".

    The non-finite trio is what this exists for: `nan`, `inf` and `-inf` all
    parse cleanly, so a process configured with one of them starts normally
    and reaches here. `inf` would silently become the clamped maximum on every
    clone-in-progress request — a 55s hold nobody asked for — and `nan` makes
    every comparison against the deadline False, which the loop is written to
    survive but which is not a budget anyone meant to set.
    """
    global _clone_wait_clamp_logged  # noqa: PLW0603  # module state that tests set by name

    try:
        wait = float(opal_server_config.SCOPES_POLICY_CLONE_WAIT_SECONDS)
    except TypeError, ValueError:
        # Belt and braces, and NOT the load-bearing half: Confi parses the
        # environment once, when this module is imported, so
        # OPAL_SCOPES_POLICY_CLONE_WAIT_SECONDS=abc already fails the process
        # at startup and never reaches this line. What this covers is a value
        # assigned to the config object at runtime.
        return 0.0
    if not math.isfinite(wait) or wait <= 0:
        return 0.0
    if wait > _CLONE_WAIT_MAX_SECONDS:
        if not _clone_wait_clamp_logged:
            _clone_wait_clamp_logged = True
            logger.warning(
                "SCOPES_POLICY_CLONE_WAIT_SECONDS={configured}s exceeds the "
                "{ceiling}s ceiling and is clamped: a hold longer than the load "
                "balancer's idle timeout is served as a 504, not as a bundle",
                configured=wait,
                ceiling=_CLONE_WAIT_MAX_SECONDS,
            )
        return _CLONE_WAIT_MAX_SECONDS
    return wait


def _share_of_wait_cap(cap: int) -> int:
    """How many requests one holder may hold at once.

    How many requests one holder (_wait_holder) may hold at once under a
    SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT of ``cap`` (positive): a quarter of
    it, rounded up.

    A client can send requests that each hold a slot for the whole wait;
    with one count for every client they would take all of the worker's
    slots, and every other client's requests would get the immediate
    answer while they are held.
    """
    return max(1, math.ceil(cap / 4))


def _wait_holder(claims: JWTClaims, scope_id: str) -> _WaitHolder:
    """Whose share of the wait's cap a request for ``scope_id`` counts against: its token's.

    A token is told by its ``sub`` claim, which every token POST /token
    makes has, or, without one, by the scopes its ``allowed_scopes``
    claim lists: a token listing many scopes holds one share, not one per
    scope. With authentication off there is no token, and the request
    counts against its scope's share.
    """
    subject = claims.get("sub")
    if isinstance(subject, str) and subject:
        return ("sub", subject)
    allowed_scopes = claims.get("allowed_scopes")
    if isinstance(allowed_scopes, list):
        return ("allowed_scopes", tuple(sorted({str(s) for s in allowed_scopes})))
    return ("scope", scope_id)


def _bounded_fresh_fetch_wait() -> float:
    """SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS, validated and clamped.

    SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS, validated and clamped as the
    clone wait is (_bounded_clone_wait).

    0.0 means "do not wait".
    """
    global _fresh_fetch_clamp_logged  # noqa: PLW0603  # module state that tests set by name

    try:
        wait = float(opal_server_config.SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS)
    except TypeError, ValueError:
        return 0.0
    if not math.isfinite(wait) or wait <= 0:
        return 0.0
    if wait > _CLONE_WAIT_MAX_SECONDS:
        if not _fresh_fetch_clamp_logged:
            _fresh_fetch_clamp_logged = True
            logger.warning(
                "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS={configured}s exceeds the "
                "{ceiling}s ceiling and is clamped: a hold longer than the load "
                "balancer's idle timeout is served as a 504, not as a bundle",
                configured=wait,
                ceiling=_CLONE_WAIT_MAX_SECONDS,
            )
        return _CLONE_WAIT_MAX_SECONDS
    return wait


def _publish_clone_wait_inflight() -> None:
    """Publish the held-request count for this process.

    Tagged by pid only. A pod's workers each hold their own count, so an
    untagged series would be last-write-wins across them and a saturated
    worker would be invisible. Deliberately NOT tagged by scope_id or
    source_id: the cap is a per-process resource, and those tags are unbounded
    cardinality.
    """
    metrics.gauge(
        _CLONE_WAIT_INFLIGHT_METRIC,
        _clone_wait_inflight,
        tags={"pid": str(os.getpid())},
    )


def _bounded_branch_refresh_interval() -> float:
    """SCOPES_POLICY_BRANCH_REFRESH_INTERVAL, validated. 0.0 means "off".

    nan, inf and -inf are off too: for an interval, inf would read as
    "ask once, then never again", and nan as nothing at all.
    """
    try:
        interval = float(opal_server_config.SCOPES_POLICY_BRANCH_REFRESH_INTERVAL)
    except TypeError, ValueError:
        return 0.0
    if not math.isfinite(interval) or interval <= 0:
        return 0.0
    return interval


def _claim_key(scope_id: str, fetcher: GitPolicyFetcher, miss: Exception) -> tuple[str, ...]:
    """What a miss's sync request is claimed for, so what the interval limits.

    A clone without the scope's branch: the scope, the clone and the
    branch, so a scope that a PUT has moved since its last request asks
    again. No clone, or one just starting: the clone alone, which one
    sync clones for every scope on it. The first element names which.
    """
    if isinstance(miss, BranchHeadNotFoundError):
        return ("branch", scope_id, fetcher.clone_source_id, fetcher.branch)
    return ("clone", fetcher.clone_source_id)


# What a claim's log lines say is missing, by its key's first element.
_MISSING = {
    "branch": "branch in its clone",
    "clone": "clone",
    "commit": "commit its branch names in its clone",
}


def _branch_hold(key: tuple[str, ...], now: float, wait: float) -> tuple[float, bool] | None:
    """The claim a miss at ``now`` would hold for, and whether it must request the sync.

    The claim a miss at ``now`` would hold for (the time the sync ``key``
    names was requested; the hold ends ``wait`` after it), and whether it must
    request the sync itself, without the side effects: None for the immediate
    409 (503 with no clone).

    - No sync requested by this worker within the interval: claim ``now``
      (the caller requests the sync).
    - One requested less than ``wait`` ago: ride that claim, without asking
      again, so concurrent misses ride the same sync.
    - One requested longer ago than that, within the interval: the sync had
      its chance and the branch is still missing, so answer 409 at once.
    """
    interval = _bounded_branch_refresh_interval()
    if interval <= 0:
        return None
    requested = _branch_refresh_requested.get(key)
    if requested is None or now - requested >= interval:
        return now, True
    if now - requested < wait:
        return requested, False
    return None


def _record_branch_refresh(key: tuple[str, ...], now: float) -> float | None:
    """Claim ``key``'s sync at ``now``; returns the claim it replaced."""
    previous = _branch_refresh_requested.get(key)
    _branch_refresh_requested[key] = now
    _branch_refresh_requested.move_to_end(key)
    while len(_branch_refresh_requested) > _BRANCH_REFRESH_TRACKED_MAX:
        _branch_refresh_requested.popitem(last=False)
    return previous


def _branch_refresh_failed(
    key: tuple[str, ...],
    claim: float,
    previous: float | None,
    exc: BaseException,
    *,
    scope_id: str,
) -> None:
    """A sync request's publish raised: give its claim back, count and log it.

    Only this request's own claim, and the one it replaced is restored,
    unless that one's publish failed too: a newer claim is another
    request's sync, and the requests riding an older one are not this
    publish's to release.
    """
    if _branch_refresh_requested.get(key) == claim:
        if previous is None or (key, previous) in _branch_refresh_failed_claims:
            del _branch_refresh_requested[key]
        else:
            _branch_refresh_requested[key] = previous
    else:
        _branch_refresh_failed_claims[(key, claim)] = None
        while len(_branch_refresh_failed_claims) > _BRANCH_REFRESH_TRACKED_MAX:
            _branch_refresh_failed_claims.popitem(last=False)
    metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "publish_failed"})
    logger.warning(
        "Scope {scope_id} has no {missing}, and its sync could not be requested: {exc}",
        scope_id=scope_id,
        missing=_MISSING[key[0]],
        exc=describe_error(exc),
    )


def _publish_error(publish: asyncio.Future[None]) -> BaseException | None:
    """Why an ended publish did not go out, if it did not.

    A publish can end cancelled without its request being cancelled.
    """
    return asyncio.CancelledError() if publish.cancelled() else publish.exception()


def _abandoned_publish_done(
    key: tuple[str, ...],
    claim: float,
    previous: float | None,
    publish: asyncio.Future[None],
    *,
    scope_id: str,
) -> None:
    """A publish nobody is waiting for any more ended."""
    error = _publish_error(publish)
    if error is not None:
        _branch_refresh_failed(key, claim, previous, error, scope_id=scope_id)


async def _branch_wait_claim(
    key: tuple[str, ...],
    request_refresh: Callable[[], Awaitable[None]],
    now: float,
    wait: float,
    deadline: float,
    *,
    scope_id: str,
) -> float | None:
    """Request a sync of a scope whose ref or clone is missing; return the claim it holds for.

    The scope's ref, or its clone, is missing from this server's disk:
    request a sync of the scope when this worker has not requested one for
    ``key`` (see _claim_key) within the interval, and return the claim the
    request holds for, ending ``wait`` after it (None: answer at once, without
    a wait).

    The publish is bounded by the request's ``deadline``: a slow broadcast
    backend must not hold the request past its hold. On a timeout the claim
    is kept, since the publish may still go out; if it then raises, the claim
    is given back and the failure reported then. "Timeout" means the publish
    was still running when the hold ended, which includes a clone that landed
    on the hold's last poll.

    A sync that cannot be requested is the same no, and gives this request's
    claim back: holding would wait for a fetch nobody asked for, and keeping
    the claim would answer every miss of the interval at once with no sync
    requested. "Cannot be requested" means a local failure to publish: a
    broadcast backend outage is held for the backbone, not raised, so it counts
    as requested.

    ``policy_branch_refresh`` counts what requests saw, so it does not sum to
    the publishes: ``publish_timeout`` can be followed by ``publish_failed``
    for the same publish, and a request cancelled during a publish that then
    succeeds counts nothing.
    """
    hold = _branch_hold(key, now, wait)
    if hold is None:
        return None
    claim, must_request = hold
    if not must_request:
        return claim  # rides the sync another request asked for
    missing = _MISSING[key[0]]
    if len(_branch_refresh_publishes) >= _BRANCH_REFRESH_PUBLISHES_MAX:
        metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "publish_backlog"})
        logger.warning(
            "Scope {scope_id} has no {missing}, and its sync was not "
            "requested: {count} earlier requests are still being published",
            scope_id=scope_id,
            missing=missing,
            count=len(_branch_refresh_publishes),
        )
        return None
    previous = _record_branch_refresh(key, now)
    loop = asyncio.get_running_loop()
    publish = asyncio.ensure_future(request_refresh())
    _branch_refresh_publishes.add(publish)
    publish.add_done_callback(_branch_refresh_publishes.discard)
    abandoned = partial(_abandoned_publish_done, key, now, previous, scope_id=scope_id)
    try:
        # asyncio.wait neither cancels the publish nor raises its exception,
        # so a TimeoutError of the publish's own is a failed publish.
        done, _ = await asyncio.wait({publish}, timeout=max(0.0, deadline - loop.time()))
    except asyncio.CancelledError:
        publish.add_done_callback(abandoned)
        raise
    if not done:
        publish.add_done_callback(abandoned)
        metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "publish_timeout"})
        logger.warning(
            "Scope {scope_id} has no {missing}, and its sync request was still "
            "being published when the hold ran out",
            scope_id=scope_id,
            missing=missing,
        )
        return claim
    error = _publish_error(publish)
    if error is not None:
        _branch_refresh_failed(key, now, previous, error, scope_id=scope_id)
        return None
    metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "requested"})
    logger.info(
        "Scope {scope_id} has no {missing} yet; requested a sync and holding the request for it",
        scope_id=scope_id,
        missing=missing,
    )
    return claim


async def _request_clone_repair(
    key: tuple[str, ...],
    request_refresh: Callable[[], Awaitable[None]],
    now: float,
    wait: float,
    *,
    scope_id: str,
) -> None:
    """Ask for a sync that clones again a clone without the commit its branch names.

    The clone has the scope's branch ref but not the commit it names: ask
    for a sync of the scope, which finds the commit gone and puts a new clone
    in its place. The request itself is answered at once (a 503).

    Asked as the branch wait asks (_branch_wait_claim): once per ``key`` and
    SCOPES_POLICY_BRANCH_REFRESH_INTERVAL on this worker, never with the
    interval or the wait off, and the publish bounded by ``wait``. A publish
    that fails gives its claim back.
    """
    if wait <= 0:
        return
    hold = _branch_hold(key, now, wait)
    if hold is None or not hold[1]:
        return
    if len(_branch_refresh_publishes) >= _BRANCH_REFRESH_PUBLISHES_MAX:
        metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "publish_backlog"})
        return
    previous = _record_branch_refresh(key, now)
    publish = asyncio.ensure_future(request_refresh())
    _branch_refresh_publishes.add(publish)
    publish.add_done_callback(_branch_refresh_publishes.discard)
    abandoned = partial(_abandoned_publish_done, key, now, previous, scope_id=scope_id)
    try:
        done, _ = await asyncio.wait({publish}, timeout=wait)
    except asyncio.CancelledError:
        publish.add_done_callback(abandoned)
        raise
    if not done:
        publish.add_done_callback(abandoned)
        metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "publish_timeout"})
        return
    error = _publish_error(publish)
    if error is not None:
        _branch_refresh_failed(key, now, previous, error, scope_id=scope_id)
        return
    metrics.increment(_BRANCH_REFRESH_METRIC, tags={"outcome": "requested"})
    logger.info(
        "Scope {scope_id}'s clone lacks the commit its branch names; requested "
        "a sync, which clones it again",
        scope_id=scope_id,
    )


def _record_fresh_claim(key: _FreshClaimKey, now: float) -> None:
    _fresh_fetch_claims[key] = now
    _fresh_fetch_claims.move_to_end(key)
    while len(_fresh_fetch_claims) > _BRANCH_REFRESH_TRACKED_MAX:
        _fresh_fetch_claims.popitem(last=False)


def _fresh_publish_done(
    key: _FreshClaimKey, claim: float, publish: asyncio.Future[None], *, scope_id: str
) -> None:
    """A fresh-fetch sync request's publish ended: when it did not go out, drop its claim, and log.

    Not the claim of a newer request that replaced it. The next request then asks again, and those
    riding the claim stop waiting.
    """
    error = _publish_error(publish)
    if error is None:
        return
    if _fresh_fetch_claims.get(key) == claim:
        del _fresh_fetch_claims[key]
    logger.warning(
        "Could not ask the servers to fetch the branch of scope {scope_id} for a "
        "policy request: {exc}",
        scope_id=scope_id,
        exc=describe_error(error),
    )


def _claim_wall_time(claim: float) -> float:
    """A fresh-fetch claim's loop time as epoch seconds, which fetch marks are dated in."""
    return time.time() - (asyncio.get_running_loop().time() - claim)


class _Ask(NamedTuple):
    """The sync request that a policy request has its branch fetched by."""

    # The loop time of the claim it holds.
    claim: float
    # Its publish; None when an earlier request asked.
    publish: asyncio.Future[None] | None


def _ask_for_a_fetch(
    key: _FreshClaimKey,
    request_fetch: Callable[[], Awaitable[None]],
    lasts: float,
    *,
    scope_id: str,
    moved_at: float | None = None,
) -> _Ask | None:
    """Ask every server to fetch a branch for a policy request, unless this worker just did.

    It waits for nothing: the publish is a task of its own, which goes on when the request that
    asked is gone.

    An ask stands for ``lasts`` seconds, whatever the fetch it asked for has done since. A request
    that comes meanwhile takes that fetch: one still to come or running, though it may have
    started before this request, or one that has ended. So this worker asks for at most one sync
    per clone and branch in that time, however many scopes are on the branch and however often
    their clients ask, and the leaders tell the other scopes of what the fetch brings. A request
    for a scope that moved to the branch since (``moved_at``, epoch seconds) asks again: that
    fetch may have failed before the move, which ends no wait of a request after it.

    A commit pushed after the ask's fetch started is not in what such a request is served. The
    scope's next sync brings it, and tells its clients.

    Args:
        key: The clone and the branch.
        request_fetch: Publishes the sync request, which names the request's own scope.
        lasts: For how long the ask stands.
        scope_id: That scope, for the log.
        moved_at: When the scope moved to the branch, if this server has not fetched it since.

    Returns:
        The ask; None when it was not made, for too many are still being published.
    """
    now = asyncio.get_running_loop().time()
    claim = _fresh_fetch_claims.get(key)
    if (
        claim is not None
        and now - claim < lasts
        and (moved_at is None or _claim_wall_time(claim) >= moved_at)
    ):
        return _Ask(claim, None)
    if len(_branch_refresh_publishes) >= _BRANCH_REFRESH_PUBLISHES_MAX:
        return None
    _record_fresh_claim(key, now)
    publish = asyncio.ensure_future(request_fetch())
    _branch_refresh_publishes.add(publish)
    publish.add_done_callback(_branch_refresh_publishes.discard)
    publish.add_done_callback(partial(_fresh_publish_done, key, now, scope_id=scope_id))
    return _Ask(now, publish)


def _count_fresh_fetch(outcome: str, waited: float, scope_id: str, *, client: str) -> None:
    metrics.increment(_FRESH_FETCH_METRIC, tags={"outcome": outcome})
    metrics.gauge(_FRESH_FETCH_SECONDS_METRIC, waited, tags={"outcome": outcome})
    logger.log(
        "DEBUG" if outcome == "asked" else "INFO",
        "Scope {scope_id}: a client {client} waited {waited:.1f}s for "
        "this server's fetch of the scope's branch ({outcome})",
        scope_id=scope_id,
        client=client,
        waited=waited,
        outcome=outcome,
    )


async def _fresh_fetch_wait(
    fetcher: GitPolicyFetcher,
    repo_path: pathlib.Path,
    scope_id: str,
    request: Request | None,
    request_fetch: Callable[[], Awaitable[None]],
    *,
    holder: _WaitHolder | None = None,
    client: str = _NO_POLICY,
    wait: float | None = None,
    moved_at: float | None = None,
) -> str | None:
    """Ask for a fetch of the scope's branch for a bundle request, and wait for this server's.

    For a request that needs the branch as it is now, or at all (``client``):
    one with no base_hash (a client that holds no policy yet: ``_NO_POLICY``),
    one with a base_hash this server's clone has not reached
    (GitPolicyFetcher.branch_behind: a client that holds a newer commit, from
    a server whose clone was fetched later: ``_AHEAD``), one of a scope stored
    or moved since this server last fetched its branch
    (_unfetched_since_move: ``_MOVED``), and one whose branch the clone lacks
    (``_NO_BRANCH``). Every server is asked to fetch the scope's branch, and
    the request waits up to ``wait`` seconds, by default
    SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS, for this server's fetch. With a
    wait of 0 it only asks.

    With the git command line a fetch asks only for the branches its syncs
    need, so a server that missed a refresh of the scope is not caught up by
    the fetches of other scopes. Only with a clone that has landed (the clone
    wait covers one that has not; ``repo_path``) and a branch that can be a
    ref.

    This server's fetches are read from the clone's fetch marks
    (fetch_mark_after). Only a fetch (a clone, a fetch of every branch) that
    started after the sync request the wait holds for counts: one that
    started before may predate a branch or a commit pushed since. For a
    ``_MOVED`` client one that started since the scope moved (``moved_at``,
    epoch seconds) counts too, such as the one its PUT asked for
    (_fresh_fetch_outcome). One sync request per clone and branch on this
    worker per wait (_ask_for_a_fetch: the requests while it is younger than
    the wait ride it, and one that comes after the fetch it asked for has
    ended is answered at once), and the marks are polled every
    _FRESH_FETCH_POLL_SECONDS for a fetch that started after it (the leader
    fetches unless such a fetch stands in). A fetch of the branch that failed
    within the wait before the request answers it at once, with nothing
    published: the source is in its failure backoff, which the sync asked for
    would honour. Not one that started before ``moved_at``, whoever the
    client is: it says nothing of git since the move. A request whose claim
    was given back (its publish failed) stops waiting. The request holds a
    slot of SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT for the whole wait, the
    publish included; with none free, or with its ``holder`` (_wait_holder;
    the scope's when not given) at its share of the cap, it asks and does not
    wait.

    One ``policy_fresh_fetch`` count per request this applies to, tagged
    with how it ended, and its duration as ``policy_fresh_fetch_seconds``;
    its log line says which kind of ``client`` waited.

    Returns:
        How the wait ended: ``fetched`` (such a fetch of the branch
        succeeded), ``failed`` (one failed at the remote, or this server's
        sync gave up on fetching), ``timeout``, ``disconnected`` (the
        client hung up), ``cancelled`` (the request was), ``asked`` (the wait
        is 0), ``shed`` (no slot free, the holder at its share of them, or
        too many publishes pending) or ``published_failed`` (the sync could
        not be requested); None when it does not apply.
    """
    global _clone_wait_inflight  # noqa: PLW0603  # module state that tests read and set by name

    wait = _bounded_fresh_fetch_wait() if wait is None else wait
    if not fetcher.branch_can_be_a_ref() or not await run_sync(clone_landed, repo_path / ".git"):
        return None
    loop = asyncio.get_running_loop()
    started = loop.time()
    lasts = wait if wait > 0 else _ASK_AGAIN_SECONDS
    # From when on a failed fetch answers the request.
    failed_since = max(time.time() - lasts, 0.0 if moved_at is None else moved_at)
    if await run_sync(fetch_mark_after, repo_path, fetcher.branch, failed_since) is False:
        _count_fresh_fetch("failed", loop.time() - started, scope_id, client=client)
        return "failed"
    ask = partial(
        _ask_for_a_fetch,
        (fetcher.clone_source_id, fetcher.branch),
        request_fetch,
        lasts,
        scope_id=scope_id,
        moved_at=moved_at,
    )
    if wait <= 0:
        asked = "shed" if ask() is None else "asked"
        _count_fresh_fetch(asked, 0.0, scope_id, client=client)
        return asked
    fetched_since = (
        await _move_counts_from(fetcher, moved_at)
        if client == _MOVED and moved_at is not None
        else None
    )
    cap = opal_server_config.SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT
    if holder is None:
        holder = ("scope", scope_id)
    held_for_holder = _clone_wait_inflight_by_holder.get(holder, 0)
    share = _share_of_wait_cap(cap) if cap > 0 else 0
    if cap > 0 and (cap <= _clone_wait_inflight or share <= held_for_holder):
        # Only the waiting takes a slot.
        ask()
        _count_fresh_fetch("shed", 0.0, scope_id, client=client)
        return "shed"

    # None until the wait has ended one of the ways it counts.
    outcome: str | None = None
    # With no await since the cap check, as in _make_bundle_waiting_for_clone.
    _clone_wait_inflight += 1
    _clone_wait_inflight_by_holder[holder] = held_for_holder + 1
    try:
        _publish_clone_wait_inflight()
        outcome = await _fresh_fetch_outcome(
            fetcher,
            repo_path,
            request,
            ask,
            wait=wait,
            fetched_since=fetched_since,
            failed_since=None if fetched_since is None else failed_since,
        )
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    else:
        return outcome
    finally:
        _clone_wait_inflight -= 1
        held_for_holder = _clone_wait_inflight_by_holder.pop(holder, 1) - 1
        if held_for_holder > 0:
            _clone_wait_inflight_by_holder[holder] = held_for_holder
        _publish_clone_wait_inflight()
        if outcome is not None:  # ty: ignore[redundant-condition-strict]  # None when the wait raised
            _count_fresh_fetch(outcome, loop.time() - started, scope_id, client=client)


async def _claim_a_fetch(ask: Callable[[], _Ask | None], wait: float) -> tuple[float, str | None]:
    """Make a fresh-fetch wait's ``ask``, and wait up to ``wait`` seconds until it went out.

    Returns:
        The loop time of the claim the wait holds for, and the outcome that ends it at once:
        ``shed`` (too many publishes pending), ``published_failed`` or ``timeout`` (the publish
        was still running, and may yet go out); None while the wait goes on.
    """
    asked = ask()
    if asked is None:
        return 0.0, "shed"
    if asked.publish is None:
        return asked.claim, None
    # Neither a cancel nor the timeout ends the publish.
    done, _ = await asyncio.wait({asked.publish}, timeout=wait)
    if not done:
        return asked.claim, "timeout"
    failed = _publish_error(asked.publish) is not None
    return asked.claim, "published_failed" if failed else None


async def _fresh_fetch_outcome(
    fetcher: GitPolicyFetcher,
    repo_path: pathlib.Path,
    request: Request | None,
    ask: Callable[[], _Ask | None],
    *,
    wait: float,
    fetched_since: float | None,
    failed_since: float | None,
) -> str:
    """How a fresh-fetch wait that holds its slot ends (_fresh_fetch_wait).

    A fetch that started after the ``ask`` ends it. For a scope that was just
    moved so does one that started before: one that succeeded and started
    after ``fetched_since``, the move or the minute before it
    (_MOVE_SLACK_SECONDS), and one that failed and started after
    ``failed_since``, which is the fetch the PUT asked for. An older failure
    says nothing of git now: only a new one, or a sync that gives up because
    the source is in its backoff, ends the wait then.

    Returns:
        ``fetched``, ``failed``, ``timeout``, ``disconnected``, ``shed`` or
        ``published_failed``, as _fresh_fetch_wait returns them.
    """
    loop = asyncio.get_running_loop()
    claim, ended = await _claim_a_fetch(ask, wait)
    if ended is not None:
        return ended
    fetched_after = failed_after = _claim_wall_time(claim)
    if fetched_since is not None and failed_since is not None:
        # Never later than the ask: the server that dated the move may have a
        # clock that is ahead of this one's.
        fetched_after = min(fetched_after, fetched_since)
        failed_after = min(failed_after, failed_since)
    key = (fetcher.clone_source_id, fetcher.branch)
    deadline = claim + wait
    while True:
        seen = await run_sync(fetch_mark_after, repo_path, fetcher.branch, fetched_after)
        if seen is False and fetched_after < failed_after:
            # Whether that failure is one that counts.
            seen = await run_sync(fetch_mark_after, repo_path, fetcher.branch, failed_after)
        if seen is not None:
            return "fetched" if seen else "failed"
        current = _fresh_fetch_claims.get(key)
        if current is None or current < claim:
            return "published_failed"
        remaining = deadline - loop.time()
        if not (remaining > 0):
            return "timeout"
        await asyncio.sleep(min(_FRESH_FETCH_POLL_SECONDS, remaining))
        if request is not None and await request.is_disconnected():
            return "disconnected"


def _first_held(key: _FreshClaimKey, base_hash: str, asked_at: float) -> float:
    """When a request on this worker first sent ``base_hash`` for ``key``.

    When a request on this worker first sent ``base_hash`` for ``key``,
    within HELD_COMMIT_SECONDS before ``asked_at`` (this request's time,
    epoch seconds): a client held that commit then. Longer than a request
    waits for a fetch, so that a fetch which outlasts that wait counts for
    the client's retry.

    So a fetch of the branch that started after it, and did not bring the
    commit, shows that the branch does not hold it (a force push took it
    off, or it was never the repository's) to every request with that
    base_hash, not only to those that came before the fetch started. After
    a PUT /scopes moves a scope to another repository, every client of it
    holds such a commit, and the requests that ride the first one's claim
    (_ask_for_a_fetch) mostly come after its fetch started.
    """
    return _first_seen(_ahead_first_held, (key, base_hash), asked_at)


def _first_missed(key: _FreshClaimKey, asked_at: float) -> float:
    """When a request on this worker first found the branch of ``key`` missing from its clone.

    Within HELD_COMMIT_SECONDS before ``asked_at`` (this request's time, epoch seconds), as
    _first_held. A fetch of the branch that started after it, worked and did not bring the branch
    shows that the remote lacks it.
    """
    return _first_seen(_branch_first_missed, key, asked_at)


def _first_seen[Key](times: OrderedDict[Key, float], key: Key, asked_at: float) -> float:
    """The earliest time noted for ``key``; ``asked_at`` for none in HELD_COMMIT_SECONDS before."""
    first = times.get(key)
    if first is None or not (abs(asked_at - first) < HELD_COMMIT_SECONDS):
        first = asked_at
    # The requests of one wait end in any order.
    times[key] = first = min(first, asked_at)
    times.move_to_end(key)
    while len(times) > _BRANCH_REFRESH_TRACKED_MAX:
        times.popitem(last=False)
    return first


async def _refuse_a_bundle_behind_the_client(
    fetcher: GitPolicyFetcher,
    repo_path: pathlib.Path,
    base_hash: str | None,
    *,
    scope_id: str,
    fresh: str,
    held_since: float,
    notes: RefusalNotes,
) -> None:
    """Answer 503 when this server's clone is behind the commit the client holds.

    After the wait (_fresh_fetch_wait, which ended ``fresh``) of a request
    whose base_hash this server's clone had not reached
    (GitPolicyFetcher.branch_behind), or after the full bundle was built for
    a base_hash that could not be checked before (``fresh`` is then
    ``not_waited``: a clone being made, say): the 503 with Retry-After 5 when
    the clone has not reached it and no fetch of the branch that started
    after ``held_since`` (_first_held, epoch seconds) has succeeded. The
    client holds a newer policy than the clone: it keeps that policy.

    That is when the fetch failed, did not end within the wait, was shed or
    could not be asked for, or when the fetch the wait took started before
    any request with that base_hash, as a fetch a request rides may
    (_ask_for_a_fetch): a commit pushed since is not in it. After a fetch
    that started later and succeeded, the clone's head was the branch's
    then: a base_hash it still has not reached was taken off the branch by
    a force push, or was never the repository's, and the request gets the
    full bundle, as before.

    The leader has the scope's clients told once such a fetch worked
    (``notes``): this one may not ask again.
    """
    if await can_be_served(repo_path, fetcher.branch, fetched_since=held_since):
        return
    if not await run_sync(fetcher.branch_behind, base_hash):
        return
    notes.refused(fetcher.clone_source_id, fetcher.branch, scope_id, since=held_since, ahead=True)
    logger.info(
        "Scope {scope_id}: the client holds a commit this server's clone has "
        "not reached, and no fetch of the branch that started since a request "
        "held it succeeded ({outcome}): returning 503",
        scope_id=scope_id,
        outcome=fresh,
    )
    metrics.event(
        "ScopePolicyUnavailable",
        message=f"Scope {scope_id} policy 503 (clone behind the client)",
        tags={"scope_id": scope_id, "status": "503", "retryable": "true"},
    )
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            f"This server's clone of scope {scope_id} has not reached base_hash yet, retry shortly"
        ),
        headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
    )


async def _policy_from_a_copy(
    copies: PolicyCopies,
    fetcher: GitPolicyFetcher,
    base_hash: str | None,
    *,
    scope_id: str,
    ask_git: Callable[[], Awaitable[None]],
    refuse: Callable[[str], None],
    moved_at: int | None,
    refused_for: Exception | None,
) -> PolicyBundle | None:
    """The policy of a branch that this server's clone lacks, from the copy in Redis.

    A server whose clone has the branch stored it when the repository lost it
    (policy_copies). A branch that the clone has always comes before its copy.

    Only a client that holds no policy, or the commit of the copy, gets it,
    and always the whole policy. A client that holds another commit may hold a
    newer one, and some clients load an older policy without a check: it gets
    the 503, and keeps the policy it has.

    A scope that moved onto the branch gets the copy before any wait only when the
    branch was found gone since. No check looks at a branch that no scope is on:
    it may have been pushed again, without rules that the copy has.

    One ``policy_from_copy`` count for each request that this answers, or that
    is refused with no copy to answer it.

    Args:
        copies: The copies.
        fetcher: Of the scope as it is stored now.
        base_hash: The commit the client holds.
        scope_id: The scope.
        ask_git: Asks for a fetch of the branch, which may be back.
        refuse: Notes that the scope was refused its policy, for the leader, given the
            outcome that is counted.
        moved_at: When the scope moved to the branch, if this server has not fetched it
            since (_unfetched_since_move).
        refused_for: What the request is about to be refused for, after a wait
            for the clone or the branch. None before any wait.

    Returns:
        The policy; None when the request is to go on as without copies.

    Raises:
        HTTPException: 503 for a client that holds another commit.
    """
    if await run_sync(fetcher.has_branch_ref):
        return None
    wanted = (fetcher.clone_source_id, fetcher.branch, filters_fingerprint(fetcher.source))
    if (
        moved_at is not None
        and refused_for is None
        and not await copies.found_gone_since(*wanted, moved_at)
    ):
        return None
    copy = await copies.read(*wanted)
    if copy.bundle is None:
        if refused_for is not None:
            metrics.increment(_FROM_COPY_METRIC, tags={"outcome": copy.outcome})
            if copy.outcome == "failed" or not isinstance(refused_for, BranchHeadNotFoundError):
                # The route notes a missing branch itself. After a clone that
                # lands without the branch nobody would tell the scope of a copy.
                refuse(copy.outcome)
        return None
    # Read again: a fetch may have brought the branch since, and told of it.
    if await run_sync(fetcher.has_branch_ref):
        return None
    await ask_git()
    if base_hash in (None, "", copy.bundle.hash):
        metrics.increment(_FROM_COPY_METRIC, tags={"outcome": "served"})
        logger.debug(
            "Scope {scope_id}: this server's clone lacks the branch; serving the copy of its "
            "policy at commit {commit}",
            scope_id=scope_id,
            commit=copy.bundle.hash,
        )
        return copy.bundle
    metrics.increment(_FROM_COPY_METRIC, tags={"outcome": "other_commit"})
    refuse("other_commit")
    logger.info(
        "Scope {scope_id}: this server's clone lacks the branch, and the client holds another "
        "commit than the copy of its policy: returning 503",
        scope_id=scope_id,
    )
    metrics.event(
        "ScopePolicyUnavailable",
        message=f"Scope {scope_id} policy 503 (copy of another commit)",
        tags={"scope_id": scope_id, "status": "503", "retryable": "true"},
    )
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            f"Policy branch for scope {scope_id} is not in this server's clone, and "
            "base_hash is not the commit it has a copy of, retry shortly"
        ),
        headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
    )


async def _unfetched_since_move(
    fetcher: GitPolicyFetcher, repo_path: pathlib.Path, moved_at: int | None
) -> int | None:
    """When the scope was stored or moved, while this server has not fetched its branch since.

    A clone keeps a branch as it was fetched last. A scope that moves to a
    branch it was on before, or that another scope was on, would be served
    that commit, whose rules may have been replaced long ago, until this
    server's next fetch of the branch. One whose branch the clone lacks would
    be refused its policy while that fetch is on its way.

    Args:
        fetcher: Of the scope as it is stored now.
        repo_path: Its clone.
        moved_at: When the scope moved to its repository and branch, or was
            stored there first (``LastChanges``).

    Returns:
        ``moved_at``; None when there is nothing to wait for: no move is
        known, or a fetch of the branch that started since, or in the minute
        before (_MOVE_SLACK_SECONDS), succeeded. For a branch the clone lacks
        only one that started since: it may have been pushed in that minute.
    """
    if moved_at is None or not fetcher.branch_can_be_a_ref():
        return None
    if await run_sync(fetch_mark_after, repo_path, fetcher.branch, moved_at) is True:
        return None
    since = await _move_counts_from(fetcher, moved_at)
    fetched = await run_sync(fetch_mark_after, repo_path, fetcher.branch, since)
    return None if fetched is True else moved_at


async def _move_counts_from(fetcher: GitPolicyFetcher, moved_at: float) -> float:
    """From when on a fetch of its branch counts as one since a scope moved at ``moved_at``.

    The minute before the move counts too (_MOVE_SLACK_SECONDS), but for a branch the clone lacks:
    a fetch that did not bring it shows nothing, for it may have been pushed since.
    """
    has_branch = await run_sync(fetcher.has_branch_ref)
    return moved_at - _MOVE_SLACK_SECONDS if has_branch else moved_at


def _who_waits(
    base_hash: str | None, *, ahead: bool, moved: bool, setting: float
) -> tuple[str | None, float]:
    """Which client a policy request's fresh-fetch wait is for, if any, and how long it is.

    Args:
        base_hash: The commit the client holds.
        ahead: This server's clone has not reached it.
        moved: The scope was stored or moved, and its branch not fetched since.
        setting: SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS.
    """
    if ahead:
        return _AHEAD, max(setting, _AHEAD_WAIT_SECONDS)
    no_policy = base_hash is None or base_hash == ""
    if moved and not (no_policy and setting >= _MOVED_SCOPE_WAIT_SECONDS):
        # Also a client with no policy while the setting is shorter than the
        # wait of a move: any fetch since the move is enough for it, as with
        # the setting at 0, or the shorter setting would hold it longer, for a
        # second fetch.
        return _MOVED, max(setting, _MOVED_SCOPE_WAIT_SECONDS)
    return (_NO_POLICY if no_policy else None), setting


async def _warn_of_an_unfetched_move(
    fetcher: GitPolicyFetcher,
    repo_path: pathlib.Path,
    moved_at: int,
    *,
    scope_id: str,
    fresh: str | None,
    refusals: RefusalLog,
) -> None:
    """Log that a scope is served its new branch as this server had it before the move.

    When no fetch since the move at ``moved_at`` (_unfetched_since_move)
    succeeded by the end of the wait, which ended ``fresh``: at most one line
    per scope, branch and interval of ``refusals``. Not when the clone lacks
    the branch: nothing is served then.
    """
    since = moved_at - _MOVE_SLACK_SECONDS
    if await run_sync(fetch_mark_after, repo_path, fetcher.branch, since) is True:
        return
    if not await run_sync(fetcher.has_branch_ref):
        return
    requests = refusals.due(("moved", scope_id, fetcher.clone_source_id, fetcher.branch))
    if requests is None:
        return
    logger.warning(
        "Scope {scope_id} was moved to another repository or branch, and no fetch of its branch "
        "has succeeded on this server since ({outcome}): its clients get the branch as this "
        "server fetched it before, which may be an old policy, until one does (policy requests "
        "since the last such line: {requests}; logged at most every {interval:.0f}s)",
        scope_id=scope_id,
        outcome=fresh or "not_waited",
        requests=requests,
        interval=REFUSAL_LOG_INTERVAL_SECONDS,
    )


async def _diff_base(
    fetcher: GitPolicyFetcher,
    base_hash: str | None,
    scope_id: str,
    filters_changed_at: int | None,
) -> str | None:
    """The commit a policy request's bundle is to be diffed from: its ``base_hash``, or None.

    None, for the whole policy, when the filters of the scope's source (its directories,
    extensions, manifest and bundle_ignore) changed since the client may have got the policy of
    that commit (``filters_changed_at``, of ``LastChanges``): the difference between two commits
    has neither the files the change let in nor those it left out.

    A commit the clone does not have gets None too: the clone may be one that is being made, and
    have the commit by the time the bundle is built.
    """
    if base_hash is None or base_hash == "" or filters_changed_at is None:
        return base_hash
    if not is_from_before(await run_sync(fetcher.commit_time, base_hash), filters_changed_at):
        return base_hash
    logger.info(
        "Scope {scope_id}: the filters of its source may have changed since the client got the "
        "policy of base_hash; serving the full policy bundle",
        scope_id=scope_id,
    )
    return None


def _make_bundle(
    fetcher: GitPolicyFetcher, base_hash: str | None, head: str | None = None
) -> PolicyBundle:
    """``fetcher.make_bundle``, taking a clone under way for a clone not populated yet.

    ``fetcher.make_bundle``, with no clone while a clone of it is under way
    taken for a clone not populated yet.

    That clone is made in a directory beside the clone's path and
    renamed into place once complete. Until then the path is not there, or
    a damaged clone is, which serves what can be read from it: for the
    rest the new one is waited for too.

    A build that runs while the new clone takes the damaged one's place finds
    its directory gone, which each reader says in its own way: GitPython with
    a plain ValueError ("SHA is empty") or a failed git command. It is made
    again from the new clone.
    """
    was_read = _clone_at(fetcher.clone_path)
    try:
        return fetcher.make_bundle(base_hash, head=head)
    except NoSuchPathError as exc:
        # GitPython's NoSuchPathError holds the path it did not find.
        path = pathlib.Path(str(exc))
        if _cli_clone_running(path):
            msg = f"A clone into {exc} is under way"
            raise CloneNotPopulatedError(msg) from exc
        # The rename can land after make_bundle looked and before the check
        # above. It is atomic and made under the clone's lock, so by now the
        # clone is either in place or not coming.
        if not path.exists():
            raise
    except CloneNotPopulatedError, BranchHeadNotFoundError, PolicyFileNotUtf8Error:
        # ValueErrors that say what is missing or wrong: the route answers each on its own.
        raise
    except (pygit2.GitError, GitError, ValueError, OSError) as exc:
        if _cli_clone_running(fetcher.clone_path):
            msg = f"The clone at {fetcher.clone_path} is damaged, and a new one is under way"
            raise CloneNotPopulatedError(msg) from exc
        # As above: the new clone can have taken its place since it was read.
        if _clone_at(fetcher.clone_path) == was_read:
            raise
    return fetcher.make_bundle(base_hash, head=head)


async def _shared_bundle(
    fetcher: GitPolicyFetcher, base_hash: str | None, scope_id: str
) -> PolicyBundle:
    """``_make_bundle`` off the event loop, one build for the requests for the same bundle.

    Requests whose bundle is made of the same things at the same time
    (GitPolicyFetcher.bundle_key: the clone, the head of the branch in it,
    the commit the bundle is diffed from, none for the full bundle, and the
    source's settings) share one build, which takes one of the worker's
    _MAX_BUNDLE_BUILDS turns (_build_bundle). Each gets the build's error as
    its own copy, for its handler to shape.

    The build makes the bundle of the head in its key, the head the request
    that started it read, even when a fetch moves the branch while it waits
    for its turn: a request after the fetch has another key, and builds the
    new head on its own.

    A request without a key, for a clone or a branch head that cannot be
    read, builds on its own and at once: make_bundle answers it with what is
    missing.

    Each request whose base_hash got the full bundle logs so, naming its own
    scope (``scope_id``): a build serves the scopes that share it, not only
    the one that started it.
    """
    key = await run_sync(fetcher.bundle_key, base_hash)
    if key is None:
        bundle = await run_sync(_make_bundle, fetcher, base_hash)
    else:
        _clone, _remote, head, diff_base, _settings = key
        bundle = await _bundle_builds.run(key, partial(_build_bundle, fetcher, diff_base, head))
    if base_hash is not None and base_hash != "" and bundle.old_hash is None:
        logger.info(
            "Scope {scope_id}: base_hash is not the full hash of a commit in the history "
            "of the scope's branch; serving the full policy bundle",
            scope_id=scope_id,
        )
    return bundle


async def _build_bundle(
    fetcher: GitPolicyFetcher, base_hash: str | None, head: str
) -> PolicyBundle:
    """``_make_bundle`` of ``head`` on a thread, in one of the worker's _MAX_BUNDLE_BUILDS turns."""
    async with _bundle_build_slots:
        return await run_sync(_make_bundle, fetcher, base_hash, head)


def _clone_at(path: pathlib.Path) -> tuple[int, int] | None:
    """What tells the clone at ``path`` from the one that takes its place; None for none.

    Its inode is not enough: a clone made once the old one is removed can get the same number.
    """
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_ino, found.st_ctime_ns


def _cli_clone_running(repo_path: pathlib.Path) -> bool:
    """Whether a git command-line clone of ``repo_path`` is under way.

    Whether a git command-line clone of ``repo_path`` is under way: a
    directory a clone is made in sits beside it (clone_under_way), and the
    clone's lock is held, as cli_clone holds it from before it makes that
    directory until after it renames it into place.

    A directory whose lock is free was left by a clone whose process
    died, and nothing will put it in place. Taken for a clone under way
    when the lock cannot be tried (a filesystem that refuses flock).
    """
    if not clone_under_way(repo_path):
        return False
    try:
        fd = take_clone_lock(repo_path)
    except OSError:
        return True
    if fd is None:
        return True
    # Held for no longer than this: a git op that starts meanwhile finds the
    # clone busy and skips it, as for any other holder.
    drop_clone_lock(fd)
    return False


async def _make_bundle_waiting_for_clone(  # noqa: C901, PLR0912, PLR0915  # split, the hold's state would pass through every part
    fetcher: GitPolicyFetcher,
    base_hash: str | None,
    scope_id: str,
    request: Request | None = None,
    request_refresh: Callable[[], Awaitable[None]] | None = None,
    *,
    holder: _WaitHolder | None = None,
    max_wait: float = _CLONE_WAIT_MAX_SECONDS,
) -> PolicyBundle:
    """Build the bundle, holding the request while the clone is populated.

    The immediate 503 this replaces is honest and useless: opal-client
    ignores Retry-After, makes five attempts with random-exponential backoff
    capped at 10s, then stays quiet until the next pub/sub policy message or
    a reconnect. A clone that outlives those attempts leaves that PDP with no
    policy until the notice that follows the clone, which the clients of every
    scope on it get, or for longer when it is not connected then.

    Readiness comes from CloneNotPopulatedError, which is derived from disk,
    so this works on the workers that are not running the clone — which is all
    of them but one.

    What is bounded is the WAIT plus at most one more bundle attempt. The
    attempt itself (_shared_bundle) waits for one of the worker's build turns
    and runs on the loop's shared default executor, so time spent queued
    behind other builds is outside the deadline; that queue is what
    SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT bounds, by capping how many requests
    can be released into it at once. Excess requests are shed with the answer
    they would have got before the wait existed, and so are a ``holder``'s
    (_wait_holder; the scope's when not given) beyond its share of the cap.

    The hold takes no lock, touches no cache and occupies no thread between
    polls, so it is cancellation-safe: a client that hangs up mid-wait unwinds
    at the next await with nothing to undo. It is also abandoned as soon as the
    client is seen to have disconnected — nobody is waiting for that bundle,
    and the slot is worth more to a caller that is still listening.

    Returns the bundle, or re-raises CloneNotPopulatedError once the budget is
    spent, so EACH caller's own handler shapes that answer (the primary path
    answers Retry-After 30, the default-scope path 5). Every OTHER exception
    propagates untouched from whichever attempt raised it: a clone can finish
    and still fail to build a bundle (an absent branch is a 409, a gutted
    object store a retryable 503), and the wait must not re-label those.

    One exception to that: a populated clone WITHOUT the scope's branch
    (BranchHeadNotFoundError), or no clone at all (NoSuchPathError, or
    InvalidGitRepositoryError while a clone is just starting), is waited for
    too, when ``request_refresh`` is given (``_branch_wait_claim``). A
    branch pushed after this server's last fetch is the usual cause: every pod
    answers that way right after a scope moves to another repository, until
    its own fetch lands; a pod that has never cloned that repository has no
    clone of it. Such a hold polls one ref (``has_branch_ref``) and builds the
    bundle only once the ref is there. The first miss of a scope's branch (of
    a clone, when there is none: see ``_claim_key``) on this worker within
    SCOPES_POLICY_BRANCH_REFRESH_INTERVAL requests a sync of the scope and is
    held for it; misses while that sync is younger than the wait are held
    too, until the same deadline, without asking again; after that, for the
    rest of the interval, a miss is raised at once, as it is when a hold runs
    out: the route answers it a 503, or the 409 once a fetch showed that the
    remote lacks the branch. The in-flight cap is checked before any of it, so
    a request shed there neither requests a sync nor uses up the interval, and
    a request holds its slot while it publishes. A hold
    that runs out without a clone answers the 503 it would have got at once.

    Exactly one `policy_clone_wait` count is emitted per request that reaches
    the wait, tagged with how it ended: served, timeout, shed, disconnected,
    cancelled, error or unrequested (a branch wait whose sync was never
    requested, because its publish failed locally; see
    ``_branch_wait_claim``), and with what it waited for (``for``: clone or
    branch, a missing or just-starting clone included). A first miss whose own
    sync could not be requested (its publish failed, or too many are pending)
    is not a wait: it holds a slot while it publishes, but is counted only in
    ``policy_branch_refresh``.
    The 503 or 409 the caller shapes carries ``waited_seconds`` and
    ``client_disconnected``. ``max_wait`` caps the hold below
    SCOPES_POLICY_CLONE_WAIT_SECONDS: what is left of the ceiling after an
    earlier hold of the same request (_fresh_fetch_wait).
    """
    global _clone_wait_inflight  # noqa: PLW0603  # module state that tests read and set by name

    waiting_for = "clone"
    # What a branch wait's sync is claimed for (_claim_key): set with its first miss.
    key: tuple[str, ...] = ()
    try:
        return await _shared_bundle(fetcher, base_hash, scope_id)
    except BranchHeadObjectMissingError:
        if request_refresh is not None:
            await _request_clone_repair(
                ("commit", scope_id, fetcher.clone_source_id, fetcher.branch),
                request_refresh,
                asyncio.get_running_loop().time(),
                min(_bounded_clone_wait(), max(0.0, max_wait)),
                scope_id=scope_id,
            )
        raise
    except CloneNotPopulatedError as first_exc:
        wait = min(_bounded_clone_wait(), max(0.0, max_wait))
        if wait <= 0:
            first_exc.waited_seconds = 0.0
            raise
        pending: Exception = first_exc
    except (
        BranchHeadNotFoundError,
        NoSuchPathError,
        InvalidGitRepositoryError,  # a clone just starting; a poll holds for it too
    ) as first_exc:
        wait = min(_bounded_clone_wait(), max(0.0, max_wait))
        if wait <= 0 or request_refresh is None:
            raise
        key = _claim_key(scope_id, fetcher, first_exc)
        # Decided before the cap: a miss that would not wait is not shed from
        # a wait (with the interval off, or after the sync had its chance).
        if _branch_hold(key, asyncio.get_running_loop().time(), wait) is None:
            raise
        pending = first_exc
        waiting_for = "branch"

    # What a shed request is answered.
    status_now = "503 or 409" if isinstance(pending, BranchHeadNotFoundError) else "503"
    cap = opal_server_config.SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT
    if holder is None:
        holder = ("scope", scope_id)
    held_for_holder = _clone_wait_inflight_by_holder.get(holder, 0)
    share = _share_of_wait_cap(cap) if cap > 0 else 0
    if cap > 0 and (cap <= _clone_wait_inflight or share <= held_for_holder):
        logger.info(
            "Scope {scope_id} {waiting_for} wait is at {limit}; answering {status} without waiting",
            scope_id=scope_id,
            waiting_for=waiting_for,
            limit=(
                f"its {cap}-request cap"
                if cap <= _clone_wait_inflight
                else f"the {share}-request share of its {cap}-request cap that "
                f"one {'scope' if holder[0] == 'scope' else 'token'} may hold"
            ),
            status=status_now,
        )
        metrics.increment(_CLONE_WAIT_METRIC, tags={"outcome": "shed", "for": waiting_for})
        _raise_held(pending, 0.0)

    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + wait
    # The time of the sync request a branch wait holds for.
    claim = started
    # None: not a wait after all, so not counted as one.
    outcome: str | None = "error"

    # Taken before the publish below, with no await since the cap check: a slow
    # publish holds its request as long as any poll does, so it must count.
    _clone_wait_inflight += 1
    _clone_wait_inflight_by_holder[holder] = held_for_holder + 1
    try:
        # Inside the try, not before it: this call ends in a metrics sink, and
        # a sink that raises between the increment and the try would leak the
        # slot for the life of the process — permanently lowering the cap.
        _publish_clone_wait_inflight()
        if waiting_for == "branch":
            held_for = await _branch_wait_claim(
                key,
                _checked_with_the_first_attempt(request_refresh),
                started,
                wait,
                deadline,
                scope_id=scope_id,
            )
            if held_for is None:
                # The immediate 409 or 503, though its publish can have taken time.
                outcome = None
                _raise_held(pending, loop.time() - started)
            claim = held_for
            deadline = min(deadline, claim + wait)
        while True:
            remaining = deadline - loop.time()
            # `not (remaining > 0)` rather than `remaining <= 0`: NaN compares
            # False against BOTH, so the `<=` form does not break on a NaN
            # deadline — it polls forever, holding a capped slot for the life
            # of the process. _bounded_clone_wait already refuses a NaN budget,
            # so this is defence in depth: it makes the loop itself unable to
            # spin if that guard is ever weakened or bypassed.
            if not (remaining > 0):
                outcome = "timeout"
                break
            # Clamped to what is left of the budget, so the last poll cannot
            # overshoot the hold an operator configured.
            await asyncio.sleep(min(_CLONE_WAIT_POLL_SECONDS, remaining))

            if request is not None and await request.is_disconnected():
                outcome = "disconnected"
                logger.info(
                    "Scope {scope_id} {waiting_for} wait abandoned after "
                    "{waited:.1f}s: the client disconnected",
                    scope_id=scope_id,
                    waiting_for=waiting_for,
                    waited=loop.time() - started,
                )
                _raise_held(pending, loop.time() - started, client_disconnected=True)

            bundle: PolicyBundle | None = None
            if waiting_for == "branch":
                # One ref lookup per poll once the clone is known to lack the
                # branch; the bundle is built once the ref is there. A miss of
                # make_bundle costs far more on a clone of a repository with
                # tens of thousands of branches. Until then a poll tries the
                # bundle, which fails at once without a clone and says which
                # answer this hold has come to.
                if not isinstance(pending, BranchHeadNotFoundError) or await run_sync(
                    fetcher.has_branch_ref
                ):
                    try:
                        bundle = await _shared_bundle(fetcher, base_hash, scope_id)
                    except (
                        CloneNotPopulatedError,
                        BranchHeadNotFoundError,
                        NoSuchPathError,
                        InvalidGitRepositoryError,
                    ) as exc:
                        pending = exc
                if bundle is None:
                    # After the attempt, so a branch that has just landed is
                    # served. The claim this request holds for was given back
                    # (its publish failed) or evicted: holding on would wait
                    # for a fetch nobody asked for. A newer claim is a sync
                    # requested since, which keeps it held.
                    current = _branch_refresh_requested.get(key)
                    if current is None or current < claim:
                        outcome = "unrequested"
                        _raise_held(pending, loop.time() - started)
                    continue
            else:
                try:
                    bundle = await _shared_bundle(fetcher, base_hash, scope_id)
                except CloneNotPopulatedError as exc:
                    pending = exc
                    continue
                except BranchHeadNotFoundError as exc:
                    pending = exc
                    # The clone landed without the branch: settled once, at
                    # the first miss, like a miss on the first attempt. A miss
                    # that will not be waited for ends the clone wait it was:
                    # counted with `for: clone`, its hold carried to the 409.
                    key = _claim_key(scope_id, fetcher, exc)
                    held_for = (
                        None
                        if request_refresh is None
                        else await _branch_wait_claim(
                            key,
                            request_refresh,
                            loop.time(),
                            wait,
                            deadline,
                            scope_id=scope_id,
                        )
                    )
                    if held_for is None:
                        _note_wait(exc, loop.time() - started)
                        raise
                    waiting_for = "branch"
                    claim = held_for
                    deadline = min(deadline, claim + wait)
                    continue
            outcome = "served"
            logger.info(
                "Scope {scope_id} {waiting_for} became available after {waited:.1f}s wait",
                scope_id=scope_id,
                waiting_for=waiting_for,
                waited=loop.time() - started,
            )
            return bundle

        # Carried on the exception so each caller can report the hold without
        # this function having to know how the 503 or 409 it falls through to
        # is shaped.
        _raise_held(pending, loop.time() - started)
    except asyncio.CancelledError:
        # A BaseException since 3.8, so no `except Exception` arm would see it.
        # Left uncounted, a fleet whose waits are all being torn down would
        # look exactly like one where nothing is waiting.
        outcome = "cancelled"
        logger.info(
            "Scope {scope_id} {waiting_for} wait cancelled after {waited:.1f}s",
            scope_id=scope_id,
            waiting_for=waiting_for,
            waited=loop.time() - started,
        )
        raise
    except Exception as exc:
        # Only the UNCLASSIFIED failure: `outcome` is already timeout or
        # disconnected when the exception being unwound is `pending`, and
        # those two are logged by whoever shapes the response. This arm is
        # what makes the `error` count readable — a bundle build that failed
        # for its own reasons AFTER the clone appeared.
        if outcome == "error":
            # git errors can embed the remote URL with its auth; bound kwargs
            # reach serialize=True sinks verbatim, so redact before binding.
            logger.info(
                "Scope {scope_id} held {waited:.1f}s waiting for its "
                "{waiting_for} before failing: {exc}",
                scope_id=scope_id,
                waiting_for=waiting_for,
                waited=loop.time() - started,
                exc=describe_error(exc),
            )
            _note_wait(exc, loop.time() - started)
        raise
    finally:
        _clone_wait_inflight -= 1
        held_for_holder = _clone_wait_inflight_by_holder.pop(holder, 1) - 1
        if held_for_holder > 0:
            _clone_wait_inflight_by_holder[holder] = held_for_holder
        _publish_clone_wait_inflight()
        if outcome is not None:
            metrics.increment(_CLONE_WAIT_METRIC, tags={"outcome": outcome, "for": waiting_for})
        if outcome in ("served", "timeout"):
            metrics.gauge(
                _CLONE_WAIT_SECONDS_METRIC,
                loop.time() - started,
                tags={"outcome": outcome, "for": waiting_for},
            )


def _note_wait(exc: Exception, waited_seconds: float, *, client_disconnected: bool = False) -> None:
    """Carry the hold on the exception the caller shapes into its 503 or 409.

    Only the two wait exceptions declare the attributes; the route reads
    them off any other with a default.
    """
    vars(exc).update(waited_seconds=waited_seconds, client_disconnected=client_disconnected)


def _raise_held(
    pending: Exception, waited_seconds: float, *, client_disconnected: bool = False
) -> NoReturn:
    """Raise ``pending`` with the hold on it (_note_wait)."""
    _note_wait(pending, waited_seconds, client_disconnected=client_disconnected)
    raise pending


def _checked_with_the_first_attempt(
    request_refresh: Callable[[], Awaitable[None]] | None,
) -> Callable[[], Awaitable[None]]:
    """A branch wait's ``request_refresh``, which its first attempt found given."""
    if request_refresh is None:
        raise AssertionError
    return request_refresh


def _scoped_data_topics(scope_id: str, topics: list[str]) -> list[str]:
    """Each topic as a client of the scope subscribes to it.

    That is ``{scope_id}:data:{topic}``; a topic already in that form is
    kept as it is.
    """
    prefix = f"{scope_id}:data:"
    return [topic if topic.startswith(prefix) else f"{prefix}{topic}" for topic in topics]


def _scoped_data_config(scope_id: str, config: DataSourceConfig) -> DataSourceConfig:
    """A copy of a scope's data config with the topics its clients subscribe to.

    A copy of a scope's data config whose entries' topics are the ones its
    clients subscribe to (``_scoped_data_topics``).

    A client of the scope drops an entry none of whose topics is one of
    its own. The stored scope keeps the topics as they were written.
    """
    scoped = config.model_copy(deep=True)
    for entry in scoped.entries:
        entry.topics = _scoped_data_topics(scope_id, entry.topics)
    return scoped


_MASK = "***"


def _masked_strings(value: object) -> object:
    """``value`` with every string in it, at any depth, replaced by the mask.

    Dict keys, list order and non-string values are kept. Of a JSON patch action only its
    ``value`` is masked: the operation and its paths are kept.
    """
    if isinstance(value, str):
        return _MASK
    if isinstance(value, dict):
        return {key: _masked_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked_strings(item) for item in value]
    if isinstance(value, JSONPatchAction):
        return value.model_copy(update={"value": _masked_strings(value.value)})
    return value


def _masked_entry_config(config: dict[str, object] | None) -> dict[str, object] | None:
    """A data entry's fetcher ``config`` with every string value masked.

    Any of them can be a credential (a header, a connection string, a nested
    token). The top-level ``fetcher``, the fetch provider's name, is kept.
    """
    if config is None:
        return None
    masked = {key: _masked_strings(item) for key, item in config.items()}
    if "fetcher" in config:
        masked["fetcher"] = config["fetcher"]
    return masked


def _scope_for_response(scope: Scope) -> Scope:
    """A copy of ``scope`` for GET /scopes and GET /scopes/{scope_id}.

    The policy URL and each data entry's URL go through ``redact_url``, and
    the string values of each entry's fetcher config and inline ``data`` are masked.
    ``policy.auth`` is left to the routes' ``response_model_exclude``. The
    stored scope, and the data config scoped clients fetch from
    GET /scopes/{scope_id}/data, keep the real values.
    """
    entries = [
        entry.model_copy(
            update={
                "url": redact_url(entry.url),
                "config": _masked_entry_config(entry.config),
                "data": _masked_strings(entry.data),
            }
        )
        for entry in scope.data.entries
    ]
    return scope.model_copy(
        update={
            "policy": scope.policy.model_copy(update={"url": redact_url(scope.policy.url)}),
            "data": scope.data.model_copy(update={"entries": entries}),
        }
    )


def verify_private_key(private_key: str, key_format: EncryptionKeyFormat) -> bool:
    """Whether ``private_key`` loads as a private key in ``key_format``.

    Args:
        private_key: The key's text.
        key_format: The format to load it in.

    Returns:
        True when it loads, False when it does not.
    """
    try:
        # Key text only: a scope's key never names a file on this server.
        key = load_private_key_from_text(private_key, key_format)
    except Exception:  # noqa: BLE001  # any key the library cannot load is invalid
        return False
    return key is not None


def verify_private_key_or_throw(scope_in: Scope) -> None:
    """Refuse an SSH private key of the scope's source that is not a PEM or OpenSSH key.

    Args:
        scope_in: The scope a PUT stores.

    Raises:
        HTTPException: 422 for a key without newlines, or one that does not load.
    """
    if isinstance(scope_in.policy.auth, SSHAuthData):
        auth = scope_in.policy.auth
        if "\n" not in auth.private_key:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"error": "private key is expected to contain newlines!"},
            )

        is_pem_key = verify_private_key(auth.private_key, key_format=EncryptionKeyFormat.pem)
        is_ssh_key = verify_private_key(auth.private_key, key_format=EncryptionKeyFormat.ssh)
        if not (is_pem_key or is_ssh_key):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"error": "private key is invalid"},
            )


def verify_source_auth_or_throw(scope_in: Scope) -> None:
    """Refuse auth the source cannot use for its URL.

    Refuse auth the source cannot use for its URL (git_cli.
    source_auth_problem): a user and password (userpass) for a URL that is not
    http(s), a token (github_token) for an SSH URL, or, for an SSH URL that
    names no user, an SSH username ssh would read as something else. Such a
    scope could never fetch.

    A PUT of such a scope, new or an update, gets the 422. A scope
    stored with one before this check fails its syncs, saying the same.

    Args:
        scope_in: The scope a PUT stores.

    Raises:
        HTTPException: 422 when the source cannot use its auth for its URL.
    """
    problem = source_auth_problem(scope_in.policy.url, scope_in.policy.auth)
    if problem is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": problem},
        )


def warn_of_an_unused_ssh_key(scope_in: Scope) -> None:
    """Log a WARNING when the scope's source has an SSH key it does not use.

    Log a WARNING when the scope's source has an SSH key and a URL that is
    not an SSH one (git_cli.ssh_key_unused): git reaches that URL without
    ssh, so the key is not used.

    Not refused: such a scope syncs a repository that needs no key, a public
    http(s) one say, and a caller that gives every scope the same key would
    get a 422 for each of those.

    Args:
        scope_in: The scope a PUT stores.
    """
    if ssh_key_unused(scope_in.policy.url, scope_in.policy.auth):
        logger.warning(
            "The SSH key of scope {scope_id} is not used: its URL is not an SSH "
            "URL (ssh://, git+ssh://, ssh+git:// or scp-like host:path), so git "
            "does not reach it through ssh",
            scope_id=scope_in.scope_id,
        )


def _git_takes_as_a_branch_name(branch: str) -> bool:
    """Whether ``git check-ref-format --branch`` takes ``branch``.

    Whether ``git check-ref-format --branch`` takes ``branch``: it names a
    valid ref under refs/heads/, does not start with ``-`` and is not ``HEAD``.

    A revision expression (``x~1``, ``x^``, ``x@{1}``, ``a..b``, ``x:y``)
    is not a branch name, nor is a name with a control character, a
    space, ``*``, ``?``, ``[``, a backslash, ``//``, a ``.lock`` or a
    leading or trailing ``/`` or ``.`` in it.
    """
    if branch.startswith("-") or branch == "HEAD":
        return False
    return pygit2.reference_is_valid_name(f"refs/heads/{branch}")


def verify_branch_or_throw(scope_in: Scope) -> None:
    """Refuse a git branch name git would not take for a branch.

    Refuse a git branch name git would not take for a branch: an empty
    name, a revision expression such as ``x~1``, a name starting with ``-``,
    or ``HEAD`` (see _git_takes_as_a_branch_name); and one git takes whose
    remote-tracking ref pygit2 cannot look up, 1,024 bytes or more
    (_can_be_a_branch, as GitPolicyFetcher.branch_can_be_a_ref checks it).
    From the name alone: the source's clone id, which can stretch a
    password, is not computed.

    Such a name is not a branch git can fetch, so the scope could not follow
    a branch. A PUT of such a scope, new or an update, gets the 422 and
    nothing is stored. A scope stored with such a name before this check
    is still read and synced, its branch looked up by the exact ref name
    like any other, never as a revision expression (``x~1`` would be the
    parent of ``origin/x``); one whose name cannot be a ref at all (an
    empty name, ``x~1``, one too long) is taken for a scope whose branch is
    missing: it reports a missing branch on every pass, and
    GET /scopes/{scope_id}/policy answers it 409 until a PUT with a real
    branch changes it.

    Args:
        scope_in: The scope a PUT stores.

    Raises:
        HTTPException: 422 for a name git would not take for a branch.
    """
    if not isinstance(scope_in.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
        return
    branch = scope_in.policy.branch
    # "origin": the remote every scope fetcher fetches the source as.
    if not _git_takes_as_a_branch_name(branch) or not _can_be_a_branch(branch, "origin"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": f"policy.branch {branch!r} cannot be a git branch name"},
        )


def _refuse_a_refused_source(scope_id: str, scope: Scope, refusals: RefusalLog) -> None:
    """Refuse to serve ``scope``'s policy when this server's settings refuse its source.

    Refuse to serve ``scope``'s policy, asked for as scope ``scope_id``,
    when this server's settings refuse its source now (source_url_refusal), as
    every sync of it is refused (check_stored_source): its clone, which an
    earlier release can have made, is not served either. POLICY_REPO_URL is not
    checked, as a sync does not check it.

    From the URL alone, as a request may: no host name is resolved (a name
    whose DNS points at the server now is the sync's to refuse), and nothing
    on disk is read.

    Raises:
        HTTPException: 503, the reason logged at ERROR, naming the setting (as
            ``refusals`` lets: at most once per interval per scope).
    """
    url = scope.policy.url
    if is_policy_repo_url(url):
        return
    reason = source_url_refusal(url)
    if reason is None:
        return
    refused = refusals.due(("source", scope.scope_id))
    if refused is not None:
        logger.error(
            "The policy of scope {scope_id} is not served: the source's URL of "
            "scope {source_scope_id} {reason} ({counted})",
            scope_id=scope_id,
            source_scope_id=scope.scope_id,
            reason=reason,
            counted=refusals.counted(refused),
        )
    metrics.event(
        "ScopePolicyUnavailable",
        message=f"Scope {scope_id} policy 503 (source refused)",
        tags={"scope_id": scope_id, "status": "503", "retryable": "false"},
    )
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            f"The policy source of scope {scope_id} is refused by this server's "
            "settings; the server's log says why"
        ),
        headers={"Retry-After": _RETRY_AFTER_SOURCE_REFUSED},
    )


def verify_source_url_or_throw(scope_in: Scope) -> None:
    """Refuse a policy source URL this server's settings refuse.

    Refuse a policy source URL this server's settings refuse (see
    scopes.source_url): a local source without SCOPES_GIT_ALLOW_LOCAL_SOURCES,
    an address on this server or its link without
    SCOPES_GIT_ALLOW_LOCAL_ADDRESSES, a host not in SCOPES_GIT_ALLOWED_HOSTS
    when that is set, a private address when it is not, without
    SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES, or a URL git would not fetch as a
    remote.

    The 422 names the setting, never the URL, which can carry a
    credential.

    Args:
        scope_in: The scope a PUT stores.

    Raises:
        HTTPException: 422 when this server's settings refuse the URL.
    """
    if not isinstance(scope_in.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
        return
    reason = source_url_refusal(scope_in.policy.url)
    if reason is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": f"policy.url {reason}"},
        )


def verify_source_can_sync_or_throw(scope_in: Scope) -> None:
    """Refuse a policy source that every clone and fetch would refuse.

    Refuse a source that every clone and fetch refuses before git runs,
    whatever the server's settings (git_cli.source_refusal): an scp-like
    URL with a password, a URL with a credential in its query string,
    fragment or a path parameter, a URL that is not http(s) whose user holds
    its password, a user, password or token with a newline or a NUL, or an
    SSH URL whose host cannot be told. Such a scope would be stored and never
    get its policy.

    A PUT of such a scope, new or an update, gets the 422, with the reason
    the sync would log, and nothing is stored. The reason names no part of
    the URL, which can carry a credential. A scope stored with such a source
    before this check is still read, and each of its syncs is refused as
    before (a WARNING, counted as source_refused).

    Args:
        scope_in: The scope a PUT stores.

    Raises:
        HTTPException: 422 when no clone or fetch could use the source.
    """
    if not isinstance(scope_in.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
        return
    reason = source_refusal(scope_in.policy)
    if reason is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": reason},
        )


@dataclass(frozen=True)
class _PreviousRecord:
    """What a PUT replaces, as far as the stored record could be read."""

    #: The stored scope's source id, clone path and branch: None without a
    #: record that can be read.
    source_id: str | None = None
    clone_path: str | None = None
    branch: str | None = None
    #: The filters_fingerprint of the stored scope's source: None without a
    #: record that can be read.
    filters: str | None = None
    #: Whether the PUT changes the scope's data config: a record that cannot
    #: be read counts as changed.
    data_changed: bool = True
    #: The stored scope's data config: with no entries without a record that
    #: can be read.
    data: DataSourceConfig = field(default_factory=DataSourceConfig)
    #: The stored scope's revision, when it has one.
    revision: int | None = None
    #: Whether no scope was stored: the PUT then stores one only while there
    #: is still none.
    is_missing: bool = False
    #: The record itself (ScopeRepository.read_record) when a revision is
    #: involved: the PUT then stores over this one and no other. None, and a
    #: scope was stored: it replaces whatever is stored.
    record: bytes | None = None


class _PutChanges:
    """What a PUT changes, against every record it was compared with and not the last alone.

    A PUT is compared again when its write was refused, and a refused write
    may have been stored all the same: the Redis client sends it again when
    the connection is lost before the reply, and the second one finds the key
    changed. The PUT then reads its own record, or one that replaced it, which
    may differ from it in nothing.
    """

    def __init__(self, scope_in: Scope) -> None:
        self._scope_in = scope_in
        self._source_id: str | None = None
        self._filters: str | None = None
        #: The move_field of the scope and the clone and branch the PUT gives it.
        self.moved_to: str | None = None
        if isinstance(scope_in.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
            self._source_id = GitPolicyFetcher.source_id(scope_in.policy)
            self._filters = filters_fingerprint(scope_in.policy)
            self.moved_to = move_field(scope_in.scope_id, self._source_id, scope_in.policy.branch)
        #: The clone path of each other source the scope had, by source id: to purge.
        self.old_sources: dict[str, str] = {}
        #: Whether the scope's clients are told of its policy whatever commit
        #: they were last told of.
        self.repointed = False
        #: Whether the filters of the scope's source change (its directories,
        #: extensions, manifest and bundle_ignore), so that the policy of a
        #: commit is not the one a client may have of it.
        self.filters_changed = False
        #: Whether the scope gets another clone (another repository, or other
        #: credentials) or another branch, or was not stored: a server may
        #: still have that branch as it was long ago.
        self.moved = False
        #: Whether the scope's connected clients are sent its data entries.
        self.data_changed = False

    def add(self, previous: _PreviousRecord) -> None:
        """Add what the PUT changes in ``previous``.

        A stored scope with the PUT's own revision counts as changed in
        everything: the PUT is a repeat, maybe of one that was stored and
        broke off before it told anyone.
        """
        is_repeat = (
            self._scope_in.revision is not None and self._scope_in.revision == previous.revision
        )
        self.data_changed |= is_repeat or previous.data_changed
        # Not for a scope that was not stored, whose clients have no policy of
        # it yet (a delete notes the change itself), nor for a mere repeat:
        # the PUT it repeats noted it before it stored anything. A record that
        # cannot be read may have had other filters.
        self.filters_changed |= not previous.is_missing and previous.filters != self._filters
        # The source id names a clone, and with the default single shard every
        # branch of a repository shares one, so it does not see a branch change.
        self.moved |= (
            previous.source_id != self._source_id or previous.branch != self._scope_in.policy.branch
        )
        self.repointed |= is_repeat or self.filters_changed or self.moved
        if (
            previous.source_id is not None
            and previous.clone_path is not None
            and previous.source_id != self._source_id
        ):
            self.old_sources[previous.source_id] = previous.clone_path


async def _previous_record(scopes: ScopeRepository, scope_in: Scope) -> _PreviousRecord:
    """What a PUT of ``scope_in`` replaces, read from the stored record.

    A PUT without a revision is not blocked by a store that cannot be read,
    twice in a row. One with a revision is (the read raises): a PUT that
    could not compare its revision must not be stored.
    """
    scope_id = scope_in.scope_id
    if scope_in.revision is None:
        previous = await _replaced_by(scope_in, _read_scope(scopes, scope_id))
        if previous.revision is None:
            return previous
    record = await scopes.read_record(scope_id)
    previous = await _replaced_by(scope_in, scopes.open_record(scope_id, record))
    return replace(previous, record=record)


async def _read_scope(scopes: ScopeRepository, scope_id: str) -> Scope:
    """The stored scope ``scope_id``, read once more when Redis failed the first read.

    A PUT without a revision that cannot read the scope drops the stored
    revision, purges no old source and has the scope's clients load their data
    again: one lost reply must not do that. A record that was read and cannot be
    opened stays so, and is not read again.
    """
    try:
        return await scopes.get(scope_id)
    except (RedisError, OSError) as e:
        logger.info(
            "Could not read scope {scope_id}, reading it once more: {err}",
            scope_id=scope_id,
            err=describe_error(e),
        )
    return await scopes.get(scope_id)


async def _replaced_by(scope_in: Scope, stored: Awaitable[Scope]) -> _PreviousRecord:
    """What a PUT of ``scope_in`` replaces, given the read of the ``stored`` scope."""
    old_source_id: str | None = None
    old_clone_path: str | None = None
    old_branch: str | None = None
    old_filters: str | None = None
    old_revision: int | None = None
    old_data = DataSourceConfig()
    is_missing = False
    # Unknown until the stored record is read: an unreadable one counts as
    # changed.
    data_changed = True
    try:
        old_scope = await stored
        old_revision = old_scope.revision
        old_data = old_scope.data
        data_changed = old_data != scope_in.data
        if isinstance(old_scope.policy, GitPolicyScopeSource):  # ty: ignore[redundant-condition-strict]  # guards other source types
            old_branch = old_scope.policy.branch
            old_filters = filters_fingerprint(old_scope.policy)
            old_source_id = GitPolicyFetcher.source_id(old_scope.policy)
            old_clone_path = str(
                GitPolicyFetcher.repo_clone_path(
                    pathlib.Path(opal_server_config.BASE_DIR),
                    old_scope.policy,
                )
            )
    except ScopeNotFoundError:
        is_missing = True  # brand-new scope — nothing to repoint away from
    except Exception as e:  # noqa: BLE001  # an unreadable old record must not block the PUT (logged)
        # An unreadable old record must not block the overwrite that
        # fixes it. Its source_id is unknowable anyway, so no purge can be
        # published for it and nothing later will name it — the old clone
        # dir stays on disk until the orphan sweep reclaims it.
        logger.warning(
            "Could not read previous record for scope {}, skipping repoint purge: {}",
            scope_in.scope_id,
            describe_error(e),
        )
    return _PreviousRecord(
        source_id=old_source_id,
        clone_path=old_clone_path,
        branch=old_branch,
        filters=old_filters,
        data_changed=data_changed,
        data=old_data,
        revision=old_revision,
        is_missing=is_missing,
    )


async def _note_source_changes(
    scope_id: str, changes: _PutChanges, source_changes: SourceChanges | None
) -> None:
    """Store what a PUT changes in the scope's source, before the scope is stored.

    A policy request that reads the new record then finds the change too. One that fails here
    fails the PUT, with nothing stored.
    """
    if source_changes is None:
        return
    if changes.filters_changed:
        await source_changes.note_filter_change(scope_id)
    if changes.moved and changes.moved_to is not None:
        await source_changes.note_move(changes.moved_to)


async def _store_over(scopes: ScopeRepository, scope_in: Scope, previous: _PreviousRecord) -> bool:
    """Store ``scope_in`` in place of ``previous``.

    A PUT without a revision keeps the stored one, so that an older PUT
    that comes late is still told from a newer one.

    Returns:
        False when the stored record was no longer ``previous``, for a PUT
        that involves a revision or found no scope: read it again.
    """
    if previous.record is not None:
        if scope_in.revision is None:
            scope_in = scope_in.model_copy(update={"revision": previous.revision})
        stored = await scopes.put_over(scope_in, previous.record)
    elif previous.is_missing:
        stored = await scopes.put_new(scope_in)
    else:
        await scopes.put(scope_in)
        stored = True
    if stored:
        warn_of_an_unused_ssh_key(scope_in)
    return stored


def _data_update_of(scope_id: str, scoped_data: DataSourceConfig) -> DataUpdate:
    """The data update that sends ``scope_id``'s clients the entries of ``scoped_data``."""
    return DataUpdate(
        entries=scoped_data.entries,
        reason=f"Scope '{scope_id}' data source configuration updated",
    )


def _can_publish(scope_id: str, data_update: DataUpdate) -> bool:
    """Whether the data update of a PUT of ``scope_id`` has entries and can be broadcast.

    Asked before anything is stored: a refused update must leave no state
    behind, or a retry would find the data stored and publish nothing.

    Raises:
        HTTPException: the update is over the server's size limit.
    """
    if not data_update.entries:
        return False
    refuse_oversized_data_update(data_update)
    # The scope is stored and synced without it: its clients get its data
    # entries when they connect.
    broadcast_bytes = broadcast_too_big(data_update)
    if not broadcast_bytes:
        return True
    logger.error(
        "The data update of scope {scope_id} is {size} bytes as a "
        "broadcast, too big for Postgres's NOTIFY, the broadcaster "
        "backbone: not published. The scope is stored and synced; its "
        "clients get its data entries when they next connect",
        scope_id=scope_id,
        size=broadcast_bytes,
    )
    return False


def _warn_of_what_a_retry_loses(scope_id: str, *, repointed: bool, unpublished: bool) -> None:
    """Log what no retry of a failed PUT without a revision makes up for.

    If the record was stored, the retry finds nothing changed. A retry with a
    revision finds its own, and asks for everything again.
    """
    # For a create too: an earlier scope with this id can have left its ref
    # in a clone that outlived its delete, and then the retry's sync finds
    # that ref equal to the branch head and notifies nobody.
    if repointed:
        logger.warning(
            "Repoint of scope {scope_id} failed before its sync was "
            "requested. If the record was stored, a retry will not force "
            "the notify: clients whose head did not move are not told",
            scope_id=scope_id,
        )
    if unpublished:
        logger.warning(
            "The data update of scope {scope_id} was not published: the "
            "request failed before or while publishing it, or a gap of the "
            "broadcaster's backbone froze it. Once a gap is over, this server "
            "sends the scope's data entries. If the request failed and the "
            "record was stored, a retry will not publish it either: the "
            "scope's connected clients get its new data entries when they "
            "next connect",
            scope_id=scope_id,
        )


def _data_reached_no_client(scope_id: str) -> HTTPException:
    """The answer of a PUT with a revision whose data update a backbone gap froze.

    The scope is stored. A PUT without a revision does not get it: its repeat finds
    the data stored and sends nothing, so a failure would ask for it in vain.
    """
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"Scope {scope_id} is stored, but its data update has reached no client: this "
        "server has lost the broadcaster's backbone. Send the same PUT again: it sends the data "
        "entries again. Unless it restarts first, this server also does once the backbone is "
        "back",
        headers={"Retry-After": _RETRY_AFTER_BACKBONE_GAP},
    )


def _redis_unavailable(scope_id: str, request: str, error: Exception) -> HTTPException:
    """The answer of a request that failed because Redis did not answer, or not as it should.

    It may have done what it was asked, so the answer does not say that nothing changed. A
    broadcaster that is away fails no request: what is published is held for it.
    """
    logger.warning(
        "Redis is unavailable for the {request} of scope {scope_id}, returning 503: {err}",
        request=request,
        scope_id=scope_id,
        err=describe_error(error),
    )
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"The {request} of scope {scope_id} could not be completed: Redis is "
        "unavailable. Please send the request again",
        headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
    )


def _require_a_ref_name(fetcher: GitPolicyFetcher, branch: str, scope_id: str) -> None:
    """Refuse a branch name no fetch can bring (``x~1``, stored before PUT refused it).

    Raises:
        BranchHeadNotFoundError: The name cannot be a ref.
    """
    if not fetcher.branch_can_be_a_ref():
        msg = f"branch {branch!r} of scope {scope_id} names no ref"
        raise BranchHeadNotFoundError(msg)


def _add_token_cutoff_routes(
    router: APIRouter, authenticator: JWTAuthenticator, token_cutoffs: TokenCutoffs
) -> None:
    """Add the routes that set and remove a scope's token cutoff.

    Args:
        router: The router of the /scopes routes.
        authenticator: Checks a caller's token and gives its claims.
        token_cutoffs: The store of the cutoffs.
    """

    def require_unscoped_datasource_token(
        claims: Annotated[JWTClaims, Depends(authenticator)],
    ) -> None:
        try:
            require_unscoped_datasource(authenticator, claims)
        except Unauthorized as ex:
            logger.error("Unauthorized to change a token cutoff: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise

    @router.put(
        "/{scope_id}/token-cutoff",
        response_model=TokenCutoff,
        dependencies=[Depends(require_unscoped_datasource_token)],
        responses={
            422: {
                "description": "issued_before is missing, is not a whole number of seconds, is "
                "0 or less, or is more than 60 seconds ahead of the server's clock. Nothing is "
                "stored"
            }
        },
    )
    async def put_token_cutoff(
        scope_id: Annotated[str, Path(description="Scope ID, of a stored scope or not")],
        cutoff: TokenCutoff,
    ) -> TokenCutoff:
        """Refuse the tokens that name the scope and were issued before a time.

        Those are the tokens whose allowed_scopes claim lists the scope and
        whose iat claim is lower than issued_before, or missing. The answer
        gives the cutoff now stored, which is a later one if one was. It stays
        when the scope is deleted or stored again. The other workers and
        servers of the same Redis apply it within about 10 seconds.
        """
        refusal = token_cutoff_refusal(cutoff.issued_before)
        if refusal is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"error": refusal},
            )
        return TokenCutoff(issued_before=await token_cutoffs.put(scope_id, cutoff.issued_before))

    @router.delete(
        "/{scope_id}/token-cutoff",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
        dependencies=[Depends(require_unscoped_datasource_token)],
    )
    async def delete_token_cutoff(
        scope_id: Annotated[str, Path(description="Scope ID, of a stored scope or not")],
    ) -> Response:
        """Remove the scope's token cutoff, if it has one.

        The tokens it refused are accepted again, until they expire. The other
        workers and servers of the same Redis follow within about 10 seconds.
        """
        await token_cutoffs.delete(scope_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)


def init_scope_router(  # noqa: C901, PLR0915  # FastAPI router factory: its routes are closures over its arguments
    scopes: ScopeRepository,
    authenticator: JWTAuthenticator,
    pubsub_endpoint: PubSubEndpoint,
    scopes_service: ScopesService,
    *,
    token_cutoffs: TokenCutoffs | None = None,
    source_changes: SourceChanges | None = None,
    policy_copies: PolicyCopies | None = None,
) -> APIRouter:
    """The router of the /scopes routes.

    Args:
        scopes: The store of the scopes.
        authenticator: Checks a caller's token and gives its claims.
        pubsub_endpoint: Publishes the scopes' syncs, purges and data updates.
        scopes_service: Deletes scopes.
        token_cutoffs: The store of the scopes' token cutoffs. Without it the
            router has no routes that change them.
        source_changes: The store of when the filters of the scopes' sources
            changed. Without it, a client that holds a commit gets only the
            difference from it, whatever changed in the filters since.
        policy_copies: The copies in Redis of lost branches' policies. Without
            them a scope whose branch the clone lacks is refused its policy.

    Returns:
        The router, for the app to include under /scopes.
    """
    router = APIRouter()
    # This router's, so that each app (a worker's, a test's) counts its own.
    refusals = RefusalLog()
    refusal_notes = RefusalNotes(pubsub_endpoint)

    def _token_allowed_scopes(claims: JWTClaims, *, level: str = "WARNING") -> list[Any] | None:
        """The scopes the caller's token is confined to: its ``allowed_scopes`` claim.

        None when the token has no such claim, or when authentication is off
        (the server has no public key, and every caller has empty claims).
        A refusal is logged at ``level``.

        Raises:
            HTTPException: 403 when the claim is not a list.
        """
        if not authenticator.enabled or "allowed_scopes" not in claims:
            return None
        allowed_scopes = claims["allowed_scopes"]
        if not isinstance(allowed_scopes, list):
            logger.log(
                level,
                "Refused a scopes request: the token's allowed_scopes claim is "
                "not a list: {allowed_scopes!r}",
                allowed_scopes=allowed_scopes,
            )
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail="The token's 'allowed_scopes' claim is not a list",
            )
        return allowed_scopes

    def _refuse_scope(
        scope_id: str, action: str, reason: str, *, level: str = "WARNING"
    ) -> NoReturn:
        logger.log(
            level,
            "Refused to {action} scope {scope_id}: {reason}",
            action=action,
            scope_id=scope_id,
            reason=reason,
        )
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=f"Refused to {action} scope {scope_id}: {reason}",
        )

    def _require_allowed_scope(
        claims: JWTClaims, scope_id: str, action: str, *, level: str = "WARNING"
    ) -> None:
        """Answer 403 for a scope that the token's ``allowed_scopes`` claim leaves out.

        A token without the claim may name any scope, as may every caller
        while authentication is off. Routes call this before they read or
        change anything, so a refused scope gets the same answer whether or
        not it is stored.

        Args:
            claims: The caller's token claims.
            scope_id: The scope the request names, compared whole with each
                listed scope.
            action: What the route does to the scope, for the log line.
            level: The level the refusal is logged at.
        """
        allowed_scopes = _token_allowed_scopes(claims, level=level)
        if allowed_scopes is not None and scope_id not in allowed_scopes:
            _refuse_scope(scope_id, action, "it is not in the token's allowed_scopes", level=level)

    def _require_topics_of_allowed_scopes(
        claims: JWTClaims, scope_id: str, topics: list[str], action: str
    ) -> None:
        """Answer 403 when a topic of the scope's data entries is also another scope's.

        Answer 403 when a topic a scope's data entries are published on also
        belongs to a scope that the token's ``allowed_scopes`` claim leaves
        out.

        A topic written with ``:data:`` or ``:policy:`` in it makes
        ``<scope_id>:data:<other>:data:<topic>``, which is also a topic of
        scope ``<scope_id>:data:<other>``. The text before every such marker
        must be one of the token's scopes, as on ``/ws`` and
        ``POST /data/config``. A token without the claim, and every caller
        while authentication is off, are not limited here.

        Args:
            claims: The caller's token claims.
            scope_id: The scope the entries are published to.
            topics: The topics they are published on
                (``<scope_id>:data:<topic>``).
            action: What the route does to the scope, for the log line.
        """
        allowed_scopes = _token_allowed_scopes(claims)
        if allowed_scopes is None:
            return
        foreign_topics = foreign_topics_for_log(topics, allowed_scopes)
        if foreign_topics is not None:
            _refuse_scope(
                scope_id,
                action,
                f"its topics {foreign_topics} also belong to a scope the token's "
                "allowed_scopes does not list",
            )

    missing_scopes = MissingScopeReporter()

    def _allowed_scoped_authenticator(
        claims: Annotated[JWTClaims, Depends(authenticator)],
        scope_id: Annotated[str, Path()],
    ) -> JWTClaims:
        """The claims of a caller GET /scopes/{scope_id}/policy and /data serve.

        GET /scopes/{scope_id}/policy and /data: with authentication on,
        only a token whose allowed_scopes claim lists the scope is served. A
        listener token is for an opal-client's own API and is refused, as
        ``/ws``, GET /policy and GET /data/config refuse it.

        Clients poll these routes, so a refusal is logged at DEBUG: a
        misconfigured client would otherwise log a WARNING on every
        retry. Returns the caller's claims (none with authentication
        off).
        """
        if not authenticator.enabled:
            return {}
        if claims.get("peer_type") == PeerType.listener:
            _refuse_scope(
                scope_id,
                "serve",
                "a listener token is for an opal-client's own API; use a client or "
                "datasource token",
                level="DEBUG",
            )
        if "allowed_scopes" not in claims:
            _refuse_scope(
                scope_id,
                "serve",
                "the token has no allowed_scopes claim",
                level="DEBUG",
            )
        _require_allowed_scope(claims, scope_id, "serve", level="DEBUG")
        return claims

    @router.put(
        "",
        status_code=status.HTTP_201_CREATED,
        response_model=None,
        responses={
            status.HTTP_200_OK: {
                "description": "Ignored: the stored scope has a higher revision, the "
                "one in the answer. Nothing was stored; the stored scope's repository is "
                "fetched, and its clients are told of its policy and data again",
                "content": {"application/json": {"example": {"ignored": True, "revision": 10}}},
            },
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "description": "Send the same PUT again. Either nothing was stored, as "
                "other requests changed the scope at each try to store it, or, for a PUT with "
                "a revision, the scope is stored and its data update has reached no client, "
                "as the server has lost the broadcaster's backbone. The server sends the "
                "data entries once the backbone is back, unless it restarts before that"
            },
        },
    )
    async def put_scope(
        *,
        force_fetch: Annotated[
            bool,
            Query(description="Whether the policy repo must be fetched from remote"),
        ] = False,
        scope_in: Scope,
        claims: Annotated[JWTClaims, Depends(authenticator)],
    ) -> Response:
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to PUT scope: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        _require_allowed_scope(claims, scope_in.scope_id, "store")
        scoped_data = _scoped_data_config(scope_in.scope_id, scope_in.data)
        _require_topics_of_allowed_scopes(
            claims,
            scope_in.scope_id,
            [topic for entry in scoped_data.entries for topic in entry.topics],
            "store",
        )
        verify_private_key_or_throw(scope_in)
        verify_source_auth_or_throw(scope_in)
        verify_branch_or_throw(scope_in)
        verify_source_url_or_throw(scope_in)
        verify_source_can_sync_or_throw(scope_in)

        changes = _PutChanges(scope_in)
        for _ in range(_PUT_TRIES):
            answer = await _put_over_previous(
                scope_in, scoped_data, changes, force_fetch=force_fetch
            )
            if answer is not None:
                return answer
        logger.warning(
            "Scope {scope_id} was not stored: it was changed by another request "
            "at each of the {tries} tries to store it",
            scope_id=scope_in.scope_id,
            tries=_PUT_TRIES,
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Scope {scope_in.scope_id} is being changed by other requests; try again",
            headers={"Retry-After": _RETRY_AFTER_SCOPE_BUSY},
        )

    async def _request_sync(scope_id: str, *, force_fetch: bool, repointed: bool) -> None:
        """Ask every server's leader to sync the stored scope ``scope_id``."""
        force_fetch_str = " (force fetch)" if force_fetch else ""
        logger.info("Sync scope: {}{}", scope_id, force_fetch_str)
        await pubsub_endpoint.publish(
            opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
            {
                "scope_id": scope_id,
                "force_fetch": force_fetch or repointed,
                "repointed": repointed,
            },
        )

    # The scopes whose data entries a gap of the backbone froze on this worker, until it
    # sends them. Only in memory: a worker that restarts in the gap forgets them.
    frozen_data: dict[str, None] = {}

    def _send_after_the_gap(scope_id: str) -> None:
        """Have ``_send_frozen_data`` send the data entries of ``scope_id``."""
        if scope_id in frozen_data or len(frozen_data) >= _MAX_FROZEN_DATA_SCOPES:
            return
        frozen_data[scope_id] = None
        if len(frozen_data) == _MAX_FROZEN_DATA_SCOPES:
            logger.warning(
                "{count} scopes wait for the end of the broadcaster's backbone gap to have "
                "their data entries sent, the most this server keeps. It will not send "
                "those of any other scope: its connected clients get them when its PUT "
                "comes again with its revision, or when they next connect",
                count=len(frozen_data),
            )

    async def _send_data(scope_id: str, data_update: DataUpdate) -> bool:
        """Send the connected clients of ``scope_id`` its data entries.

        Returns:
            False when a gap of the broadcaster's backbone froze the update: no
            client got it, and the entries stored by then are sent once the gap
            is over. It is the one failure that is known without waiting for the
            clients to take the update.
        """
        publisher = DataUpdatePublisher(ServerSideTopicPublisher(pubsub_endpoint))
        frozen = publisher.would_freeze(data_update)
        if frozen:
            # Before anything is awaited: the gap can't be over yet.
            _send_after_the_gap(scope_id)
        await publisher.publish_data_updates(data_update)
        return not frozen

    async def _send_frozen_data() -> None:
        """Send the data entries that a gap of the backbone froze, now that it is over.

        The broadcaster calls it after the resync of this worker's clients. The
        clients of a worker that kept its backbone are not resynced, and get the
        entries from here.

        The broadcaster waits for it, and until then sends nothing that a new gap has
        it hold. So it ends when a new gap freezes the entries again, or when Redis
        does not answer: the scopes left are sent at the end of the next gap.
        """
        for scope_id in list(frozen_data):
            # Before the read: a PUT frozen from here on puts it back.
            del frozen_data[scope_id]
            try:
                scope = await _read_scope(scopes, scope_id)
                data_update = _data_update_of(scope_id, _scoped_data_config(scope_id, scope.data))
                publish_data = _can_publish(scope_id, data_update)
                if publish_data and not await _send_data(scope_id, data_update):
                    return
            except ScopeNotFoundError:
                continue
            except (RedisError, OSError) as e:
                _send_after_the_gap(scope_id)
                logger.warning(
                    "Could not read scope {scope_id} to send its data entries after a gap of "
                    "the broadcaster's backbone: {count} scope(s) wait for the end of the next "
                    "gap. Their connected clients get the entries before that when a PUT "
                    "comes again with its revision, or when they next connect: {err}",
                    scope_id=scope_id,
                    count=len(frozen_data),
                    err=describe_error(e),
                )
                return
            except Exception as e:  # noqa: BLE001  # one scope must not keep the others' data back
                logger.warning(
                    "Could not send the data entries of scope {scope_id} after a gap of the "
                    "broadcaster's backbone: {err}",
                    scope_id=scope_id,
                    err=describe_error(e),
                )

    if (
        isinstance(pubsub_endpoint, FreezingPubSubEndpoint)
        and pubsub_endpoint.broadcaster is not None
    ):
        pubsub_endpoint.broadcaster.on_reconnect(_send_frozen_data)

    async def _ignore_put(scope_in: Scope, stored: _PreviousRecord) -> Response:
        """Answer a PUT whose revision is lower than the ``stored`` scope's, which stays as it is.

        The stored scope's clients are told of its policy and sent its data
        entries again. This PUT may repeat one that was stored and failed before
        it told anyone. The newer PUT then found some or all of that change
        stored already, and told nobody of it: nothing says which part.

        The fetch that comes with it is needed as well: the newer PUT may have
        forced none, and then the commit this one announces would wait until
        something else fetches the repository.

        Raises:
            HTTPException: 503, when no client got the data entries: the caller
                sends this PUT again, and they are sent again.
        """
        logger.info(
            "Ignored a PUT of scope {scope_id}: its revision {revision} is lower "
            "than the stored scope's, {stored_revision}",
            scope_id=scope_in.scope_id,
            revision=scope_in.revision,
            stored_revision=stored.revision,
        )
        metrics.increment(_PUT_IGNORED_METRIC)
        data_update = _data_update_of(
            scope_in.scope_id, _scoped_data_config(scope_in.scope_id, stored.data)
        )
        try:
            publish_data = _can_publish(scope_in.scope_id, data_update)
        except DataUpdateTooLarge:
            # Logged. These are the stored scope's entries: the size of another
            # PUT's is no reason to refuse this one.
            publish_data = False
        data_published = publish_data and await _send_data(scope_in.scope_id, data_update)
        await _request_sync(scope_in.scope_id, force_fetch=True, repointed=True)
        if publish_data and not data_published:
            raise _data_reached_no_client(scope_in.scope_id)
        return JSONResponse({"ignored": True, "revision": stored.revision})

    async def _put_over_previous(
        scope_in: Scope, scoped_data: DataSourceConfig, changes: _PutChanges, *, force_fetch: bool
    ) -> Response | None:
        """Store the scope of a PUT over the record stored now, and publish what changed.

        What it changes in that record is added to ``changes``, which holds
        what the earlier tries of this PUT found.

        Returns:
            The answer; None when another request changed the record after it
            was read here: nothing was published, and the caller reads it
            again.

        Raises:
            HTTPException: 503, when the scope was stored, no client got its
                data entries and the PUT has a revision: its repeat sends them.
        """
        previous = await _previous_record(scopes, scope_in)
        if (
            scope_in.revision is not None
            and previous.revision is not None
            and scope_in.revision < previous.revision
        ):
            return await _ignore_put(scope_in, previous)

        changes.add(previous)
        data_update = _data_update_of(scope_in.scope_id, scoped_data)
        publish_data = changes.data_changed and _can_publish(scope_in.scope_id, data_update)
        await _note_source_changes(scope_in.scope_id, changes, source_changes)
        data_published = False
        # Until the store says it was not: one that fails may have stored it.
        stored = True
        try:
            try:
                stored = await _store_over(scopes, scope_in, previous)
            finally:
                # The repoint purge must stay reachable even when put() raises an
                # ambiguous outcome (committed server-side, error surfaced to the
                # client): a retry would see the new source stored already and
                # never re-trigger the purge, orphaning the old source
                # permanently. Same channel/handlers as delete — over-publishing
                # self-heals, since the leader sibling-checks and a source still
                # shared by another scope survives.
                if stored:
                    for source_id, clone_path in changes.old_sources.items():
                        await pubsub_endpoint.publish(
                            [opal_server_config.SCOPES_PURGE_CHANNEL],
                            ScopePurgeCommand(
                                source_id=source_id,
                                clone_path=clone_path,
                                scope_id=scope_in.scope_id,
                                reason="repoint",
                            ).model_dump(),
                        )
            if not stored:
                return None

            # A client fetches its scope's data entries only when it connects:
            # one connected before the scope was stored, or before its data
            # changed, gets them from this update. Published as soon as the
            # record is stored, because a retry without a revision, of a request
            # that fails after this point, finds the data stored and publishes
            # nothing.
            if publish_data:
                data_published = await _send_data(scope_in.scope_id, data_update)

            # All server replicas (leaders) should sync the scope. A repoint (the
            # source, its branch or its filters changed, or there was no readable
            # previous record) also tells their syncs to notify the scope's
            # clients whatever the clone's scope ref says: a clone of a repository
            # the scope used before still holds the ref it had then (a repoint
            # leaves the old clone on disk), and when the branch head equals it
            # the sync would notify nobody, leaving a client that fetched while
            # the scope pointed elsewhere on that policy. A change of the filters
            # alone moves no head either. A repoint also forces the fetch: that
            # old clone may not have been fetched since, and an update-all for its
            # stale head would move every client back to an older policy.
            #
            # The flag is lost when put() stored the record and then raised, or a
            # publish raised after it: the retry sees old == new. The request that
            # loses it logs so below. A retry with a revision finds its own stored
            # and sets it again (_PutChanges.add). A server without this change
            # never sets it. Either way the sync notifies only when the head
            # differs from the clone's scope ref, as before, so don't repoint
            # scopes while servers are mid-rollout, and a retried repoint without
            # a revision is not guaranteed to tell clients whose head did not move.
            await _request_sync(
                scope_in.scope_id, force_fetch=force_fetch, repointed=changes.repointed
            )
        except Exception:
            if scope_in.revision is None:
                _warn_of_what_a_retry_loses(
                    scope_in.scope_id,
                    repointed=changes.repointed,
                    unpublished=publish_data and not data_published,
                )
            raise

        if publish_data and not data_published:
            if scope_in.revision is not None:
                raise _data_reached_no_client(scope_in.scope_id)
            _warn_of_what_a_retry_loses(scope_in.scope_id, repointed=False, unpublished=True)
        return Response(status_code=status.HTTP_201_CREATED)

    @router.get(
        "",
        response_model=list[Scope],
        # The response is a list, so the exclude must address every item;
        # a bare {"policy": {"auth"}} is silently ignored for a list.
        response_model_exclude={"__all__": {"policy": {"auth"}}},
    )
    async def get_all_scopes(
        *, claims: Annotated[JWTClaims, Depends(authenticator)]
    ) -> list[Scope]:
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to get scopes: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        allowed_scopes = _token_allowed_scopes(claims)

        return [
            _scope_for_response(scope)
            for scope in await scopes.all()
            if allowed_scopes is None or scope.scope_id in allowed_scopes
        ]

    # Ahead of GET /{scope_id}, which would take "ids" for a scope id.
    @router.get("/ids", response_model=list[str])
    async def get_scope_ids(*, claims: Annotated[JWTClaims, Depends(authenticator)]) -> list[str]:
        """The id of every stored scope, sorted.

        Read from the store's keys without reading the records: for a token
        with an allowed_scopes claim, those of its scopes only, as GET
        /scopes lists them.
        """
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to get scope ids: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise

        allowed_scopes = _token_allowed_scopes(claims)
        return [
            scope_id
            for scope_id in await scopes.ids()
            if allowed_scopes is None or scope_id in allowed_scopes
        ]

    # Ahead of GET /{scope_id}, as /ids is.
    @router.get("/summary", response_model=ScopeSummaryPage)
    async def get_scope_summaries(
        *,
        after: Annotated[
            str | None,
            Query(description="List the scopes after this id: the last answer's next"),
        ] = None,
        limit: Annotated[
            int, Query(ge=1, le=SUMMARY_PAGE_SIZE, description="How many scopes to list")
        ] = SUMMARY_PAGE_SIZE,
        claims: Annotated[JWTClaims, Depends(authenticator)],
    ) -> ScopeSummaryPage:
        """The stored scopes in short, a page at a time, sorted by id.

        Each with its source's URL and branch, its revision when it has one,
        and the commit this server's clone has of the branch. For a token
        with an allowed_scopes claim, its scopes only, as GET /scopes lists
        them.
        """
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to get scope summaries: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise

        allowed_scopes = _token_allowed_scopes(claims)
        allowed = (
            None
            if allowed_scopes is None
            else {scope_id for scope_id in allowed_scopes if isinstance(scope_id, str)}
        )
        page = await scopes.page(after, limit, allowed)
        return await run_sync(summarize, page, pathlib.Path(opal_server_config.BASE_DIR))

    @router.get(
        "/{scope_id}",
        response_model=Scope,
        response_model_exclude={"policy": {"auth"}},
    )
    async def get_scope(
        *, scope_id: str, claims: Annotated[JWTClaims, Depends(authenticator)]
    ) -> Scope:
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to get scope: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        _require_allowed_scope(claims, scope_id, "read")

        try:
            scope = await scopes.get(scope_id)
        except ScopeNotFoundError as e:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail=f"No such scope: {scope_id}"
            ) from e
        return _scope_for_response(scope)

    @router.delete(
        "/{scope_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
    )
    async def delete_scope(
        *, scope_id: str, claims: Annotated[JWTClaims, Depends(authenticator)]
    ) -> Response:
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to delete scope: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        _require_allowed_scope(claims, scope_id, "delete")

        try:
            # Deletes the record and broadcasts a ScopePurgeCommand; every worker
            # drops its in-memory caches when the leader's confirmation broadcast
            # arrives. The clone dir is removed by THIS worker's best-effort
            # floor, not by the leader's purge (the leader's orphan sweep, when
            # on, reclaims what the floor leaves).
            await scopes_service.delete_scope(scope_id)
        except ScopeNotFoundError:
            # Deleting a missing scope was always a silent no-op (204); keep it.
            pass
        except (RedisError, OSError) as e:
            raise _redis_unavailable(scope_id, "delete", e) from e

        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/{scope_id}/refresh", status_code=status.HTTP_200_OK, response_model=None)
    async def refresh_scope(
        *,
        scope_id: str,
        hinted_hash: Annotated[
            str | None,
            Query(
                description="Commit hash that should exist in the repo. "
                "If the commit is missing from the local clone, OPAL "
                "understands it as a hint that the repo should be fetched from remote.",
            ),
        ] = None,
        claims: Annotated[JWTClaims, Depends(authenticator)],
    ) -> Response:
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to refresh scope: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        _require_allowed_scope(claims, scope_id, "refresh")

        try:
            _ = await scopes.get(scope_id)

            logger.debug("Refresh scope: {}", scope_id)

            # If the hinted hash is None, we have no way to know whether we should
            # re-fetch the remote, so we force fetch, just in case.
            force_fetch = hinted_hash is None

            # All server replicas (leaders) should sync the scope.
            await pubsub_endpoint.publish(
                opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
                {
                    "scope_id": scope_id,
                    "force_fetch": force_fetch,
                    "hinted_hash": hinted_hash,
                },
            )

            return Response(status_code=status.HTTP_200_OK)

        except ScopeNotFoundError as e:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail=f"No such scope: {scope_id}"
            ) from e
        except (RedisError, OSError) as e:
            raise _redis_unavailable(scope_id, "refresh", e) from e

    @router.post("/refresh", status_code=status.HTTP_200_OK, response_model=None)
    async def sync_all_scopes(claims: Annotated[JWTClaims, Depends(authenticator)]) -> Response:
        """Sync all scopes."""
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
        except Unauthorized as ex:
            logger.error("Unauthorized to refresh all scopes: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        # A pass syncs every scope, so a token confined to some scopes refreshes
        # each of its own with POST /scopes/{scope_id}/refresh instead.
        if _token_allowed_scopes(claims) is not None:
            logger.warning(
                "Refused to refresh all scopes: the token's allowed_scopes claim "
                "confines it to some scopes"
            )
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail=(
                    "A token with an 'allowed_scopes' claim cannot refresh all "
                    "scopes: refresh each with POST /scopes/{scope_id}/refresh"
                ),
            )

        # All server replicas (leaders) should sync all scopes.
        await pubsub_endpoint.publish(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC)

        return Response(status_code=status.HTTP_200_OK)

    @router.get(
        "/{scope_id}/policy",
        response_model=PolicyBundle,
        status_code=status.HTTP_200_OK,
    )
    async def get_scope_policy(  # noqa: C901, PLR0912, PLR0915  # its non-git 501 branch is not covered by a test
        *,
        request: Request,
        scope_id: Annotated[str, Path(title="Scope ID")],
        base_hash: Annotated[
            str | None,
            Query(
                description="hash of previous bundle already downloaded, "
                "server will return a diff bundle.",
            ),
        ] = None,
        claims: Annotated[JWTClaims, Depends(_allowed_scoped_authenticator)],
    ) -> PolicyBundle:
        holder = _wait_holder(claims, scope_id)
        try:
            scope = await scopes.get(scope_id)
        except ScopeNotFoundError as e:
            missing_scopes.report(scope_id, "policy")
            if missing_scope_mode() is MissingScopeMode.not_found:
                logger.warning(
                    "Requested scope {scope_id} not found, returning 404",
                    scope_id=scope_id,
                )
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, detail=f"No such scope: {scope_id}"
                ) from e
            logger.warning(
                "Requested scope {scope_id} not found, returning default scope",
                scope_id=scope_id,
            )
            return await _generate_default_scope_bundle(scope_id, request, holder)
        except (RedisError, OSError) as e:
            logger.warning(
                "Could not read the record of scope {scope_id} for a policy request, returning "
                "503: {err}",
                scope_id=scope_id,
                err=describe_error(e),
            )
            metrics.event(
                "ScopePolicyUnavailable",
                message=f"Scope {scope_id} policy 503 (record not read)",
                tags={"scope_id": scope_id, "status": "503", "retryable": "true"},
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"The record of scope {scope_id} could not be read, retry shortly",
                headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
            ) from e

        if not isinstance(scope.policy, GitPolicyScopeSource):
            raise HTTPException(
                status.HTTP_501_NOT_IMPLEMENTED,
                detail=f"policy source is not yet implemented: {scope_id}",
            )
        _refuse_a_refused_source(scope_id, scope, refusals)

        fetcher = GitPolicyFetcher(
            pathlib.Path(opal_server_config.BASE_DIR),
            scope.scope_id,
            scope.policy,
        )
        repo_path = GitPolicyFetcher.repo_clone_path(
            pathlib.Path(opal_server_config.BASE_DIR), scope.policy
        )
        # After the record, before which a PUT stores them (_note_source_changes).
        changes = LastChanges()
        if source_changes is not None:
            changes = await source_changes.last_changes(
                scope_id, move_field(scope_id, fetcher.clone_source_id, fetcher.branch)
            )
        moved_at = await _unfetched_since_move(fetcher, repo_path, changes.moved_at)
        setting = _bounded_fresh_fetch_wait()

        async def _publish_the_ask(wait: float) -> None:
            # Every leader fetches the scope's branch (batched with its other
            # syncs), honouring the source's backoff, unless a fetch of it
            # that started after this reached it stands in: the requests that
            # reach a server during one fetch share the next. fresh_within
            # (the wait) marks the sync as one a policy request asked for; 0
            # would count as not set.
            await pubsub_endpoint.publish(
                opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
                {
                    "scope_id": scope_id,
                    "force_fetch": True,
                    "honor_backoff": True,
                    "fresh_within": wait if wait > 0 else _ASK_AGAIN_SECONDS,
                },
            )

        # Whether the ask for a fetch names this scope: its sync tells the scope's clients.
        named_in_the_ask = False

        def _request_fresh_fetch(wait: float) -> Awaitable[None]:
            nonlocal named_in_the_ask
            named_in_the_ask = True
            return _publish_the_ask(wait)

        async def _wait_for_a_fetch(client: str, wait: float) -> str | None:
            return await _fresh_fetch_wait(
                fetcher,
                repo_path,
                scope_id,
                request,
                partial(_request_fresh_fetch, wait),
                holder=holder,
                client=client,
                wait=wait,
                moved_at=moved_at,
            )

        async def _request_refresh() -> None:
            # Every leader syncs the scope. Not forced: a sync fetches when the
            # branch is missing from its own clone (_should_fetch), so only the
            # servers that lack it fetch, and the rest do not queue a fetch on
            # the clone's lock in front of every other scope sharing it.
            # It honours the source's failure backoff, as a pass does: a client
            # missing a branch is not someone who has just repaired the source.
            await pubsub_endpoint.publish(
                opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
                {"scope_id": scope_id, "force_fetch": False, "honor_backoff": True},
            )

        fresh_started = asyncio.get_running_loop().time()
        # Dated as the clone's fetch marks date a fetch.
        asked_at = time.time()
        branch_key = (fetcher.clone_source_id, fetcher.branch)

        async def _ask_in_the_background() -> None:
            # As _fresh_fetch_wait does with a wait of 0, and without a clone too.
            failed_since = max(asked_at - _ASK_AGAIN_SECONDS, moved_at or 0)
            if (
                await run_sync(fetch_mark_after, repo_path, fetcher.branch, failed_since)
                is not False
            ):
                _ask_for_a_fetch(
                    branch_key,
                    partial(_request_fresh_fetch, 0.0),
                    _ASK_AGAIN_SECONDS,
                    scope_id=scope_id,
                    moved_at=moved_at,
                )

        async def _from_a_copy(refused_for: Exception | None = None) -> PolicyBundle | None:
            if policy_copies is None or getattr(refused_for, "client_disconnected", False):
                return None
            return await _policy_from_a_copy(
                policy_copies,
                fetcher,
                base_hash,
                scope_id=scope_id,
                ask_git=_ask_in_the_background,
                refuse=lambda outcome: refusal_notes.refused(
                    *branch_key,
                    scope_id,
                    since=_first_missed(branch_key, asked_at),
                    copy_failed=outcome == "failed",
                ),
                moved_at=moved_at,
                refused_for=refused_for,
            )

        # Before any wait for a branch that no fetch may ever bring, and again
        # after it: the copy may have come meanwhile.
        if (kept := await _from_a_copy()) is not None:
            return kept
        # A client that holds a newer commit than this server's clone, from
        # a server whose clone was fetched later: never answered with an
        # older bundle (_refuse_a_bundle_behind_the_client, here and, for a
        # clone this cannot read yet, after the build).
        ahead = bool(base_hash) and await run_sync(fetcher.branch_behind, base_hash)
        held_since = asked_at
        if ahead:
            # Before the wait, so that the requests riding this one's claim
            # see when a client held this commit.
            held_since = _first_held(branch_key, cast("str", base_hash), asked_at)
        client, wait = _who_waits(
            base_hash, ahead=ahead, moved=moved_at is not None, setting=setting
        )
        fresh = None if client is None else await _wait_for_a_fetch(client, wait)
        if fresh == "disconnected":
            # Nobody reads this answer.
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Policy for scope {scope_id} was not built: the client left",
                headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
            )
        if ahead and fresh is not None:
            await _refuse_a_bundle_behind_the_client(
                fetcher,
                repo_path,
                base_hash,
                scope_id=scope_id,
                fresh=fresh,
                held_since=held_since,
                notes=refusal_notes,
            )
        if moved_at is not None and fresh != "fetched":
            await _warn_of_an_unfetched_move(
                fetcher,
                repo_path,
                moved_at,
                scope_id=scope_id,
                fresh=fresh,
                refusals=refusals,
            )

        async def _build(fresh: str | None) -> PolicyBundle:
            return await _make_bundle_waiting_for_clone(
                fetcher,
                await _diff_base(fetcher, base_hash, scope_id, changes.filters_at),
                scope_id,
                request,
                # Not after a wait for this server's fetch of the branch,
                # which asked for the sync already, nor for a request that
                # wait shed.
                request_refresh=(
                    _request_refresh if fresh not in _FRESH_FETCH_NO_BRANCH_WAIT else None
                ),
                holder=holder,
                # All holds together stay within the clone wait's ceiling.
                max_wait=_CLONE_WAIT_MAX_SECONDS
                - (asyncio.get_running_loop().time() - fresh_started),
            )

        try:
            # A name no fetch can bring (``x~1``, stored before PUT refused
            # it): the request gets its answer at once, clone or no clone,
            # and no server is asked to sync it.
            _require_a_ref_name(fetcher, scope.policy.branch, scope_id)
            try:
                bundle = await _build(fresh)
            except BranchHeadNotFoundError as exc:
                # Nobody asked yet: a client that holds a policy, or a clone
                # that landed only now. One that was held for the branch
                # already is not held again.
                if fresh is not None or exc.client_disconnected:
                    raise
                fresh = await _wait_for_a_fetch(
                    _NO_BRANCH, 0.0 if exc.waited_seconds > 0 else setting
                )
                exc.client_disconnected = fresh == "disconnected"
                if fresh not in ("fetched", "timeout") or not await can_be_served(
                    repo_path, fetcher.branch
                ):
                    raise
                bundle = await _build(fresh)
            if (
                base_hash is not None
                and base_hash != ""
                and bundle.old_hash is None
                and not (ahead and fresh is not None)
            ):
                # The full bundle for a base_hash the check above could not
                # tell about: a clone that could not be read then (one being
                # made, say) may have landed behind the client since.
                await _refuse_a_bundle_behind_the_client(
                    fetcher,
                    repo_path,
                    base_hash,
                    scope_id=scope_id,
                    fresh=fresh or "not_waited",
                    held_since=_first_held(branch_key, base_hash, asked_at),
                    notes=refusal_notes,
                )
        except CloneNotPopulatedError as exc:
            # The clone has no refs/remotes/<remote>/* at all, or is not there
            # or damaged while a clone of it is under way (_make_bundle), so it
            # is being populated right now — the new clone is renamed into
            # place once complete, so this window is the whole clone. Telling
            # a client its configuration is permanently wrong during the
            # recovery that fixes it is the opposite of the truth.
            #
            # Derived from disk, NOT from the in-flight marker: that marker is a
            # per-process global written only by the leader's sync, while this
            # route is served by any worker, so keying on it answered 409 on
            # every non-leader — N-1 of N workers.
            #
            # Reached once the wait budget, if any, is spent — or straight
            # away when the wait is disabled, shed at the in-flight cap, or the
            # client has already hung up. When a budget was spent, this clone is
            # slower than a client's whole retry budget, so the 503 is a report
            # that waiting did not help rather than a first reflex.
            if (kept := await _from_a_copy(exc)) is not None:
                return kept

            # Both the line and the event are skipped when the caller has
            # already hung up: this 503 is shaped for a socket nobody is
            # reading, so counting it would inflate the very rate an operator
            # watches to decide whether clients are being served — and the
            # wait has already logged the abandonment once, with the hold.
            if not exc.client_disconnected:
                logger.info(
                    "Scope {scope_id} clone is not populated yet ({exc}), "
                    "returning 503 after waiting {waited:.1f}s",
                    scope_id=scope_id,
                    exc=describe_error(exc),
                    waited=exc.waited_seconds,
                )
                metrics.event(
                    "ScopePolicyUnavailable",
                    message=f"Scope {scope_id} policy 503 (clone in progress)",
                    tags={"scope_id": scope_id, "status": "503", "retryable": "true"},
                )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(f"Policy clone for scope {scope_id} is being created, retry shortly"),
                headers={"Retry-After": _RETRY_AFTER_CLONE_IN_PROGRESS},
            ) from exc
        except BranchHeadNotFoundError as exc:
            if (kept := await _from_a_copy(exc)) is not None:
                return kept
            may_come = False
            if fetcher.branch_can_be_a_ref():
                # The 409 only when the remote lacks the branch too: a fetch
                # that started since a request first missed it, and since the
                # scope came to it, worked and did not bring it. The branch is
                # looked for after that fetch's mark, which is written once
                # its refs are: it may have landed after the build missed it.
                missed_since = max(_first_missed(branch_key, asked_at), changes.moved_at or 0)
                may_come = (
                    fresh in ("failed", "timeout")
                    or await run_sync(fetch_mark_after, repo_path, fetcher.branch, missed_since)
                    is not True
                    or await can_be_served(repo_path, fetcher.branch)
                )
                if not exc.client_disconnected:
                    # After a 409 too: the branch may be pushed later.
                    refusal_notes.refused(*branch_key, scope_id, since=missed_since)
            if may_come:
                if not exc.client_disconnected:
                    logger.info(
                        "Scope {scope_id} branch was not in this server's clone, and no "
                        "fetch since has shown that the remote lacks it (the wait for one: "
                        "{outcome}): returning 503",
                        scope_id=scope_id,
                        outcome=fresh,
                    )
                    metrics.event(
                        "ScopePolicyUnavailable",
                        message=f"Scope {scope_id} policy 503 (branch not fetched yet)",
                        tags={"scope_id": scope_id, "status": "503", "retryable": "true"},
                    )
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        f"Policy branch for scope {scope_id} is not in this "
                        "server's clone yet, retry shortly"
                    ),
                    headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
                ) from exc
            # Skipped for a caller that hung up during the branch wait, as the
            # 503 arm does: the answer goes nowhere.
            if not exc.client_disconnected:
                refused = refusals.due(("branch", scope_id))
                if refused is not None:
                    logger.error(  # noqa: TRY400  # a redacted error; a traceback would print it unredacted
                        "Scope {scope_id} bundle unavailable after waiting "
                        "{waited:.1f}s: {exc} (non-retryable; {counted})",
                        scope_id=scope_id,
                        waited=exc.waited_seconds,
                        exc=describe_error(exc),
                        counted=refusals.counted(refused),
                    )
                metrics.event(
                    "ScopePolicyUnavailable",
                    message=f"Scope {scope_id} policy 409 (branch unresolved)",
                    tags={
                        "scope_id": scope_id,
                        "status": "409",
                        "retryable": "false",
                    },
                )
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    f"Policy branch for scope {scope_id} could not be resolved "
                    "(check the configured branch); not retryable"
                ),
            ) from exc
        except PolicyFileNotUtf8Error as exc:
            # Ahead of the tuple below, as it is a ValueError: no retry helps,
            # only a commit that fixes the file, or a PUT that leaves it out.
            # The clients are told of either.
            metrics.event(
                "ScopePolicyUnavailable",
                message=f"Scope {scope_id} policy 409 (policy file not UTF-8)",
                tags={"scope_id": scope_id, "status": "409", "retryable": "false"},
            )
            raise file_not_utf8_refusal(
                exc, refusals, ("file", scope_id), f"The policy of scope {scope_id}"
            ) from exc
        except (
            # A concurrent delete/recovery can rmtree the clone dir before
            # Repo() opens it (NoSuchPathError, a GitError), under a git
            # command (GitCommandError, another) or mid-tree-walk (raw
            # OSError). The record exists, so this is transient: recovery or
            # the next sync re-creates the clone. Serving the default
            # scope's bundle here would hand a live tenant another tenant's
            # policy — tell the client to retry instead.
            GitError,
            pygit2.GitError,
            ValueError,
            OSError,
        ) as exc:
            if (kept := await _from_a_copy(exc)) is not None:
                return kept
            # Skipped for a caller that hung up during a hold, as the arms
            # above do: the answer goes nowhere.
            if not getattr(exc, "client_disconnected", False):
                logger.warning(
                    "Scope {scope_id} is live but its clone is unavailable ({exc}), "
                    "returning 503 after waiting {waited:.1f}s",
                    scope_id=scope_id,
                    exc=describe_error(exc),
                    waited=getattr(exc, "waited_seconds", 0.0),
                )
                metrics.event(
                    "ScopePolicyUnavailable",
                    message=f"Scope {scope_id} policy 503 (clone unavailable)",
                    tags={"scope_id": scope_id, "status": "503", "retryable": "true"},
                )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"Policy clone for scope {scope_id} is temporarily unavailable, retry shortly"
                ),
                headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
            ) from exc
        else:
            if fresh in _FRESH_FETCH_TO_COME and not named_in_the_ask:
                refusal_notes.answered_early(*branch_key, scope_id)
            return bundle

    async def _generate_default_scope_bundle(
        scope_id: str,
        request: Request | None = None,
        holder: _WaitHolder | None = None,
    ) -> PolicyBundle:
        metrics.event(
            "ScopeNotFound",
            message=f"Scope {scope_id} not found. Serving default scope instead",
            tags={"scope_id": scope_id},
        )

        try:
            scope = await scopes.get("default")
            _refuse_a_refused_source(scope_id, scope, refusals)
            fetcher = GitPolicyFetcher(
                pathlib.Path(opal_server_config.BASE_DIR),
                scope.scope_id,
                scope.policy,
            )
            # run_sync, like the primary path at the top of this route. Without
            # it a full bundle build — open the repo, walk the commit tree, read
            # and encode every matching file — runs ON THE EVENT LOOP, stalling
            # every other request this worker is serving, including other
            # tenants' bundles and the pub/sub websocket traffic. Reached by any
            # GET for an unknown scope, which a PDP with a stale id re-hits on
            # its normal poll cadence.
            #
            # Waits for the default clone on the same terms as the primary
            # path: this is the branch every PDP holding a stale scope id
            # takes, and the default scope's clone is populated by the same
            # recovery as any other. On expiry the re-raised
            # CloneNotPopulatedError lands in the broad tuple below, so this
            # path keeps ITS contract (Retry-After 5), not the primary path's.
            return await _make_bundle_waiting_for_clone(
                fetcher, None, scope.scope_id, request, holder=holder
            )
        except ScopeNotFoundError as e:
            # 404, not a bare ScopeNotFoundError. Nothing registers an exception
            # handler for that, so it escaped the route as an unhandled 500 —
            # for the ordinary case of an unknown scope on a deployment that has
            # no "default" scope at all. get_scope and refresh_scope already
            # answer 404 here; this now matches them.
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail=f"No such scope: {scope_id}"
            ) from e
        except CloneNotPopulatedError as exc:
            # Its own arm, ahead of the broad tuple that would otherwise catch
            # it (CloneNotPopulatedError subclasses ValueError), for one
            # reason: only this exception carries the hold, and a 503 that does
            # not say how long the server waited cannot be told apart from one
            # that never waited. Same 503 + Retry-After 5 as the tuple below —
            # this path's contract is unchanged. Silent when the caller has
            # already hung up, like the primary path.
            if not exc.client_disconnected:
                logger.warning(
                    "Default-scope bundle for {scope_id} is temporarily "
                    "unavailable after waiting {waited:.1f}s ({exc}), "
                    "returning 503",
                    scope_id=scope_id,
                    waited=exc.waited_seconds,
                    exc=describe_error(exc),
                )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"Policy clone for scope {scope_id} is temporarily unavailable, retry shortly"
                ),
                headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
            ) from exc
        except BranchHeadNotFoundError as exc:
            # Ahead of the broad tuple (it subclasses ValueError), for the
            # level: a default scope's wrong branch is not a temporary
            # condition, whatever this path answers. Same 503 as the tuple.
            # One key for every requested id: any caller can send endless ids.
            refused = refusals.due(("default-branch",))
            if refused is not None:
                logger.error(  # noqa: TRY400  # a redacted error; a traceback would print it unredacted
                    "Default-scope bundle for {scope_id} is unavailable: {exc}, "
                    "returning 503 ({counted}, for any requested scope id)",
                    scope_id=scope_id,
                    exc=describe_error(exc),
                    counted=refusals.counted(refused),
                )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"Policy clone for scope {scope_id} is temporarily unavailable, retry shortly"
                ),
                headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
            ) from exc
        except PolicyFileNotUtf8Error as exc:
            # One key for every requested id, as above.
            raise file_not_utf8_refusal(
                exc,
                refusals,
                ("default-file",),
                f"The default scope's policy, asked for as scope {scope_id},",
            ) from exc
        except (
            GitError,
            pygit2.GitError,
            # The default scope's record was not read.
            RedisError,
            OSError,
            ValueError,
        ) as exc:
            # A TRANSIENT fault building the default scope's bundle is not
            # "no such scope". These are the same exceptions the primary path
            # answers with 503 forty lines up, on the same reasoning: the clone
            # is being recovered and will be back. Folding them into the 404
            # told a client to stop asking about a condition that self-heals in
            # seconds — and §6 explicitly tells third-party consumers to act on
            # these codes, so it was wrong in the unsafe direction.
            logger.warning(
                "Default-scope bundle for {scope_id} is temporarily unavailable "
                "({exc}), returning 503",
                scope_id=scope_id,
                exc=describe_error(exc),
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"Policy clone for scope {scope_id} is temporarily unavailable, retry shortly"
                ),
                headers={"Retry-After": _RETRY_AFTER_CLONE_UNAVAILABLE},
            ) from exc

    @router.get(
        "/{scope_id}/data",
        response_model=DataSourceConfig,
        status_code=status.HTTP_200_OK,
        dependencies=[Depends(_allowed_scoped_authenticator)],
        responses={
            307: {
                "description": (
                    f"{_MISSING_SCOPE_EXTERNAL_SOURCE}, and "
                    "OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=false, the default: the "
                    "caller is redirected to that URL, with its token, when it sent "
                    "one, in the URL's token query parameter"
                )
            },
            502: {
                "description": (
                    f"{_MISSING_SCOPE_EXTERNAL_SOURCE}, which the server fetches "
                    "(OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=true), and "
                    "it could not get the data source configuration there: the "
                    "source failed, or its answer is larger than "
                    "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES"
                )
            },
        },
    )
    async def get_scope_data_config(
        *,
        scope_id: Annotated[str, Path(title="Scope ID")],
        authorization: Annotated[str | None, Header()] = None,
    ) -> DataSourceConfig | Response:
        logger.info("Serving source configuration for scope {scope_id}", scope_id=scope_id)
        try:
            scope = await scopes.get(scope_id)
            return _scoped_data_config(scope_id, scope.data)
        except ScopeNotFoundError as ex:
            missing_scopes.report(scope_id, "data")
            if (
                opal_server_config.SCOPES_MISSING_SCOPE_DATA_NOT_FOUND
                or missing_scope_mode() is MissingScopeMode.not_found
            ):
                logger.warning(
                    "Requested scope {scope_id} not found, returning 404",
                    scope_id=scope_id,
                )
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, detail=f"No such scope: {scope_id}"
                ) from ex
            try:
                config: ServerDataSourceConfig = opal_server_config.DATA_CONFIG_SOURCES

                if bool(config.external_source_url):
                    logger.warning(
                        "Requested scope {scope_id} not found, answering with the "
                        "external_source_url of OPAL_DATA_CONFIG_SOURCES",
                        scope_id=scope_id,
                    )
                    # As GET /data/config answers: a redirect with the token in
                    # the URL, or, with OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH on,
                    # the config the server fetched with it in a header. With
                    # authentication off a request can carry no token.
                    return await external_source_answer(
                        str(config.external_source_url),
                        get_token_from_header(authorization),
                    )
                # The server's own entries are not the scope's, and their
                # topics are none its clients take.
                logger.warning(
                    "Requested scope {scope_id} not found, serving an empty data-source config",
                    scope_id=scope_id,
                )
                return DataSourceConfig(entries=[])
            except ScopeNotFoundError as e:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(ex)) from e

    @router.post("/{scope_id}/data/update", response_model=None)
    async def publish_data_update_event(
        update: DataUpdate,
        claims: Annotated[JWTClaims, Depends(authenticator)],
        scope_id: Annotated[str, Path(description="Scope ID")],
    ) -> dict[str, bool] | None:
        try:
            require_peer_type(authenticator, claims, PeerType.datasource)
            _require_allowed_scope(claims, scope_id, "publish a data update to")

            restrict_optional_topics_to_publish(authenticator, claims, update)

            for entry in update.entries:
                entry.topics = _scoped_data_topics(scope_id, entry.topics)
            _require_topics_of_allowed_scopes(
                claims,
                scope_id,
                [topic for entry in update.entries for topic in entry.topics],
                "publish a data update to",
            )

            publisher = DataUpdatePublisher(ServerSideTopicPublisher(pubsub_endpoint))
            frozen = publisher.would_freeze(update)
            await publisher.publish_data_updates(update)
        except Unauthorized as ex:
            logger.error("Unauthorized to publish update: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise
        # null, as before, unless a broadcaster backbone gap froze the update
        # (OPAL_BROADCAST_FREEZE_ON_DISCONNECT): no client got it.
        if frozen:
            return {"delivered": False}
        return None

    if token_cutoffs is not None:
        _add_token_cutoff_routes(router, authenticator, token_cutoffs)

    return router
