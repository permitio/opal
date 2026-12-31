import asyncio
import contextlib
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from git.repo import Repo
from opal_common.async_utils import run_sync, run_to_its_end
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # FastAPI reads it at runtime
from opal_common.git_utils.branch_tracker import last_fetch_time
from opal_common.git_utils.bundle_maker import BundleMaker, PolicyFileNotUtf8Error
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.git_utils.repo_cloner import RepoClonePathFinder
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.security import PeerType
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.git_fetcher import (
    HELD_COMMIT_SECONDS,
    base_hash_not_reached,
    diff_base_commit,
)
from opal_server.policy_refusals import RefusalLog, file_not_utf8_refusal
from opal_server.shared_builds import SharedBuilds

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from git.objects.commit import Commit
    from opal_common.authentication.deps import JWTAuthenticator

router = APIRouter()

# The Retry-After of the 503 a client gets while this server's clone has not
# reached its base_hash, and how long a worker waits before it asks for another
# pull for such clients: the pull it asked for is on its way.
_RETRY_AFTER_SECONDS = 5
# How many base_hashes a worker keeps (_first_held): the oldest go first.
_FIRST_HELD_MAX = 10_000
# When a request on this worker first sent a base_hash the clone had not
# reached, within HELD_COMMIT_SECONDS before (epoch seconds, as the clone's
# fetch record is dated). Event-loop only.
_first_held_at: OrderedDict[str, float] = OrderedDict()
# How many requests (get_repo) and bundle builds (_build_policy_bundle) of a
# worker read the clone at once; the others wait on the event loop. Each reads
# it through git processes of its own, and in a thread of the default pool,
# which has at least 5. Event-loop only.
_MAX_CLONE_READERS = 4
_clone_readers = asyncio.Semaphore(_MAX_CLONE_READERS)


class PolicyPullAsker:
    """Asks the servers' repo watchers to pull the policy repo, as a push webhook does.

    ``publish`` sends POLICY_REPO_WEBHOOK_TOPIC; with a broadcaster, every
    server's leader gets it. It asks for the GET /policy requests whose
    base_hash this server's clone has not reached.

    One per app (server.py puts it in ``app.state.policy_pull``), so one per
    worker. It asks at most once per _RETRY_AFTER_SECONDS: the pull it asked
    for is on its way, and a repo watcher runs one pull at a time anyway.
    """

    def __init__(self, publish: Callable[[], Awaitable[object]]) -> None:
        self._publish = publish
        # When this worker last asked (monotonic seconds), unless that ask failed.
        self._asked_at: float | None = None
        # The asks still being sent: kept, so that none is collected before it ends.
        self._sending: set[asyncio.Future[object]] = set()

    async def ask(self) -> str:
        """Ask for a pull, unless this worker asked within the last _RETRY_AFTER_SECONDS.

        The request waits for the ask at most _RETRY_AFTER_SECONDS, so that a
        slow broadcaster does not hold it, and never cancels it: an ask still
        being sent then may still go out. An ask that fails, then or later,
        is logged, and the next call asks again.

        Returns:
            What came of it, for a log line.
        """
        now = time.monotonic()
        asked_at = self._asked_at
        if asked_at is not None and 0 <= now - asked_at < _RETRY_AFTER_SECONDS:
            return "a pull was asked for already"
        self._asked_at = now
        sending = asyncio.ensure_future(self._publish())
        self._sending.add(sending)
        sending.add_done_callback(partial(self._sent, asked_at=now))
        done, _ = await asyncio.wait({sending}, timeout=_RETRY_AFTER_SECONDS)
        if not done:
            return "the ask for a pull is still being sent"
        if sending.cancelled() or sending.exception() is not None:
            return "the ask for a pull failed"
        return "asked for a pull"

    def _sent(self, sending: asyncio.Future[object], *, asked_at: float) -> None:
        self._sending.discard(sending)
        if sending.cancelled():
            error = "it was cancelled"
        elif (failure := sending.exception()) is not None:
            error = describe_error(failure)
        else:
            return
        if self._asked_at == asked_at:
            self._asked_at = None
        logger.warning(
            "Could not ask the repo watchers to pull the policy repo for a client "
            "that holds a commit this server's clone has not reached: {error}",
            error=error,
        )


def policy_pull_asker(request: Request) -> PolicyPullAsker | None:
    """The app's PolicyPullAsker; None for an app that has none.

    Args:
        request: The request to the app.

    Returns:
        The asker, or None.
    """
    asker = getattr(request.app.state, "policy_pull", None)
    return asker if isinstance(asker, PolicyPullAsker) else None


def refuse_scoped_and_listener_tokens(
    authenticator: JWTAuthenticator,
) -> Callable[..., None]:
    """Create a dependency of the bundle routes that refuses listener and scoped tokens.

    The dependency authenticates the caller and refuses (403) a listener token
    and a token with an ``allowed_scopes`` claim.

    GET /policy serves the bundle of the server's own policy repo. A token
    held to some scopes gets its scope's bundle from GET
    /scopes/{scope_id}/policy; a listener token is for an opal-client's
    own API, as ``/ws`` and GET /data/config hold it. With authentication
    off the claims are empty, and nothing is refused.

    Args:
        authenticator: Authenticates the caller.

    Returns:
        The dependency.
    """

    def refuse(claims: Annotated[JWTClaims, Depends(authenticator)]) -> None:
        if claims.get("peer_type") == PeerType.listener:
            logger.warning(
                "Refused GET /policy to a listener token: a listener token is for "
                "an opal-client's own API; use a client or datasource token"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "A listener token may not get the server's policy bundle: use "
                    "a client or datasource token"
                ),
            )
        if "allowed_scopes" in claims:
            logger.warning(
                "Refused GET /policy to a token with allowed_scopes {allowed_scopes!r}: "
                "it serves the server's own policy repo",
                allowed_scopes=claims["allowed_scopes"],
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "A token with an 'allowed_scopes' claim may not get the server's "
                    "policy bundle: get a scope's bundle with "
                    "GET /scopes/{scope_id}/policy"
                ),
            )

    return refuse


def _policy_repo_clone_path() -> str | None:
    """The path of the policy repo's clone, or None until a clone with a .git exists."""
    clone_path_finder = RepoClonePathFinder(
        base_clone_path=opal_server_config.POLICY_REPO_CLONE_PATH,
        clone_subdirectory_prefix=opal_server_config.POLICY_REPO_CLONE_FOLDER_PREFIX,
        use_fixed_path=opal_server_config.POLICY_REPO_REUSE_CLONE_PATH,
    )
    repo_path = clone_path_finder.get_clone_path()
    if repo_path is None or repo_path == "":
        return None
    # At the moment opal server answers 503 until it finishes cloning the policy repo;
    # signaling to the client that the repo is ready would be a fix for later.
    if not (Path(repo_path) / ".git").exists():
        return None
    return repo_path


async def get_repo() -> AsyncGenerator[Repo]:
    """Yield the policy repo's clone, at the location the server's configuration gives.

    At most _MAX_CLONE_READERS requests and bundle builds (_build_policy_bundle)
    have it open: an open git.Repo keeps `git cat-file` processes, and the packs
    they read, until it is closed. The others wait for their turn with nothing
    open.

    Whatever depends on it takes it with ``scope="function"``: it is closed
    once the answer is made, before it is sent, however slowly the client reads
    it. Two scopes in one route would open it twice for a request.

    It takes no parameters: FastAPI would make each a query parameter of
    the routes that depend on it. The routes of a request share one
    (FastAPI caches a dependency per request).

    Yields:
        The clone, as a git.Repo.

    Raises:
        HTTPException: 503, while the server has no clone of the policy repo.
    """
    repo_path = _policy_repo_clone_path()
    if repo_path is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="policy repo was not found",
        )
    async with _clone_readers:
        with Repo(repo_path) as repo:
            yield repo


# get_repo for GET /policy, which holds the clone while it finds what to build,
# and lets go of it before it waits for the build.
_open_clone = contextlib.asynccontextmanager(get_repo)


def normalize_path(path: str) -> Path:
    """Return ``path`` relative to the repo's root, without its leading slash.

    Args:
        path: A path the request names.

    Returns:
        The path, relative.
    """
    return Path(path[1:]) if path.startswith("/") else Path(path)


async def get_input_paths_or_throw(
    repo: Annotated[Repo, Depends(get_repo, scope="function")],
    paths: Annotated[list[str] | None, Query(alias="path")] = None,
) -> list[Path]:
    """Validates the :path query param, and return valid paths.

    if an invalid path is provided, will throw 404.

    Args:
        repo: The policy repo's clone.
        paths: The ``path`` query parameters.

    Returns:
        The paths, relative to the repo's root; the root alone without any.

    Raises:
        HTTPException: 503 while the clone has no branch yet, 404 for a path
            the clone's head does not have.
    """
    input_paths = [normalize_path(p) for p in paths or []]
    await run_to_its_end(partial(_require_paths, repo, input_paths))

    # the default of GET /policy (without path params) is to return all
    # the (opa) files in the repo.
    return input_paths or [Path()]


def _require_paths(repo: Repo, input_paths: list[Path]) -> None:
    """Refuse paths the clone's head does not have; blocking, it reads the folders above each.

    Raises:
        HTTPException: as get_input_paths_or_throw.
    """
    # if the repo is currently being cloned - the repo.heads is empty
    if len(repo.heads) == 0:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="policy repo is not ready",
        )

    # verify all input paths exists under the commit hash
    with CommitViewer(repo.head.commit) as viewer:
        for path in input_paths:
            if not viewer.exists(path):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"requested path {path} was not found in the policy repo!",
                )


def _first_held(base_hash: str, now: float) -> float:
    """When a request on this worker first sent ``base_hash``, within HELD_COMMIT_SECONDS.

    That is within HELD_COMMIT_SECONDS before ``now`` (this request's time,
    epoch seconds): a client held that commit then, so it was pushed before.

    So a fetch dated after it, which still did not bring the commit, shows
    that the branch does not hold it to every request with that base_hash,
    the retries of the first one included.
    """
    first = _first_held_at.get(base_hash)
    if first is None or not (0 <= now - first < HELD_COMMIT_SECONDS):
        first = now
    _first_held_at[base_hash] = first
    _first_held_at.move_to_end(base_hash)
    while len(_first_held_at) > _FIRST_HELD_MAX:
        _first_held_at.popitem(last=False)
    return first


async def _refuse_a_bundle_behind_the_client(
    repo: Repo,
    base_hash: str,
    head: Commit,
    asker: PolicyPullAsker | None,
) -> None:
    """Answer 503 with Retry-After, after asking for a pull, to a client ahead of the clone.

    That is after asking for a pull (``asker``), when the clone has not reached
    ``base_hash`` (base_hash_not_reached) and its fetch record
    (last_fetch_time) is not dated after the first time a request on this
    worker sent that base_hash (_first_held).

    Every server's clone is fetched on its own schedule: a client that holds
    such a commit most likely got it from a server whose clone was fetched
    later, and keeps it rather than go back to this clone's older head. A
    fetch that started before any request held the commit may predate its push,
    as the pull behind this server's own notification of its older head does.
    After a fetch that started later, a commit the clone still has not reached is
    not on the branch (a force push took it off, or it was never the
    repository's), and the request gets the full bundle, as before. The
    repo watcher makes the pull the 503 asks for after the ask
    (PolicyWatcherTask.trigger), so the client's retry finds it. A record
    dated after now (the clock was set back since) dates no fetch.

    Only for a git policy source whose clone has a fetch record (see
    BranchTracker.pull). The commits of an API bundle source are made by
    each server, and differ on every one by design. A clone with no record
    (one an earlier release made, or one no repo watcher of this server
    keeps) cannot tell how old it is; it gets one with its next pull.

    The check starts git processes and reads the record off the event loop:
    the request's own ``repo`` is used by nothing else meanwhile.
    """
    if PolicySourceTypes.Git != opal_server_config.POLICY_SOURCE_TYPE:
        return
    if not await run_to_its_end(partial(base_hash_not_reached, repo, base_hash, head)):
        return
    fetched = await run_sync(last_fetch_time, os.fspath(repo.git_dir))
    if fetched is None:
        return
    now = time.time()
    held_since = _first_held(base_hash, now)
    if held_since < fetched <= now:
        return
    if asker is None:
        asked = "this app has no way to ask for a pull"
    else:
        asked = await asker.ask()
    logger.info(
        "base_hash is the full hash of a commit the policy repo's clone has not "
        "reached, and the clone's last fetch ({since:.0f}s ago) is not dated after "
        "a request first sent it ({held:.0f}s ago): {asked}; returning 503",
        since=now - fetched,
        held=now - held_since,
        asked=asked,
    )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "This server's clone of the policy repo has not reached base_hash yet, retry shortly"
        ),
        headers={"Retry-After": str(_RETRY_AFTER_SECONDS)},
    )


def _head_and_diff_base(repo: Repo, base_hash: str | None) -> tuple[Commit, Commit | None]:
    """The clone's head, and the commit to diff it from (diff_base_commit); blocking."""
    # GitPython builds Head.commit with property(), which leaves it untyped.
    head = cast("Commit", repo.head.commit)
    return head, diff_base_commit(repo, base_hash, head)


def _optional_tuple(values: list[str] | None) -> tuple[str, ...] | None:
    return None if values is None else tuple(values)


def _optional_list(values: tuple[str, ...] | None) -> list[str] | None:
    return None if values is None else list(values)


@dataclass(frozen=True)
class _PolicyBuild:
    """What a bundle of the policy repo is made of: all that its bytes depend on.

    The bundle is made from these and nothing else (_make_policy_bundle), so
    requests with equal ones get the same bundle (_policy_builds).
    """

    repo_path: str
    head: str
    # The commit the bundle is a diff from; None for the full bundle.
    base: str | None
    directories: frozenset[Path]
    extensions: tuple[str, ...] | None
    manifest: str
    bundle_ignore: tuple[str, ...] | None


# The builds of bundles of the policy repo under way on this worker: requests
# for the same bundle at the same time share one.
_policy_builds: SharedBuilds[_PolicyBuild, PolicyBundle] = SharedBuilds("policy bundle")
# Which requests refused for a policy file that is not UTF-8 this worker logs.
_refusals = RefusalLog()


async def _build_policy_bundle(build: _PolicyBuild) -> PolicyBundle:
    """Make the bundle ``build`` names, through a git.Repo of its own.

    Not the request's: the build goes on when the request that started it is
    cancelled, for the others that wait for it. It reads the clone for one of
    the worker's _MAX_CLONE_READERS turns, and on a thread: it reads every
    policy file through git processes, which takes as long as the repo is
    large. The repo is closed once the thread is done with it.
    """
    async with _clone_readers:
        with Repo(build.repo_path) as repo:
            return await run_to_its_end(partial(_make_policy_bundle, repo, build))


def _make_policy_bundle(repo: Repo, build: _PolicyBuild) -> PolicyBundle:
    """The bundle ``build`` names, from ``repo``; blocking."""
    maker = BundleMaker(
        repo,
        in_directories=set(build.directories),
        extensions=_optional_list(build.extensions),
        root_manifest_path=build.manifest,
        bundle_ignore=_optional_list(build.bundle_ignore),
    )
    head = repo.commit(build.head)
    if build.base is None:
        return maker.make_bundle(head)
    return maker.make_diff_bundle(repo.commit(build.base), head)


@router.get("/policy", response_model=PolicyBundle)
async def get_policy(
    *,
    base_hash: Annotated[
        str | None,
        Query(
            description=(
                "hash of the previous bundle already downloaded. When it is the full "
                "hash of a commit in the history of the policy repo's tracked branch, "
                "the server returns a diff bundle. From a git policy repository whose "
                "clone has a fetch record, when it is the full hash of a commit the "
                "server's clone has not reached (one the clone does not have, or one "
                "whose history holds the clone's head: a newer commit, from a server "
                "whose clone was fetched later) and no fetch of the clone has started "
                "since the first request in the last 10 minutes that sent it, the "
                "server asks for a pull and answers 503 with Retry-After. Otherwise "
                "(an API bundle source included) the full bundle."
            ),
        ),
    ] = None,
    paths: Annotated[list[str] | None, Query(alias="path")] = None,
    asker: Annotated[PolicyPullAsker | None, Depends(policy_pull_asker)],
) -> PolicyBundle:
    """Serve the policy bundle of the server's policy repo: in full, or a diff from base_hash.

    The request reads the clone to find which bundle that is: the head, the
    commit to diff it from, and the folders (``path``). It then waits for
    the build of that bundle, without the clone: requests for the same bundle
    at the same time share one build (_policy_builds). A commit with a policy
    file that is not UTF-8 is a 409.
    """
    # What reads the clone runs on a thread: _open_clone closes the request's
    # repo, so a cancelled request waits for the thread to be done with it.
    async with _open_clone() as repo:
        input_paths = await get_input_paths_or_throw(repo, paths)
        head, base_commit = await run_to_its_end(partial(_head_and_diff_base, repo, base_hash))
        if base_commit is None and base_hash is not None and base_hash != "":
            await _refuse_a_bundle_behind_the_client(repo, base_hash, head, asker)
            logger.info(
                "base_hash is not the full hash of a commit in the history of the "
                "policy repo's tracked branch; serving the full policy bundle"
            )
        build = _PolicyBuild(
            repo_path=os.fspath(repo.working_dir),
            head=head.hexsha,
            base=None if base_commit is None else base_commit.hexsha,
            directories=frozenset(input_paths),
            extensions=_optional_tuple(opal_server_config.FILTER_FILE_EXTENSIONS),
            manifest=opal_server_config.POLICY_REPO_MANIFEST_PATH,
            bundle_ignore=_optional_tuple(opal_server_config.BUNDLE_IGNORE),
        )
    try:
        return await _policy_builds.run(build, partial(_build_policy_bundle, build))
    except PolicyFileNotUtf8Error as exc:
        raise file_not_utf8_refusal(exc, _refusals, "file", "The policy repo's policy") from exc
