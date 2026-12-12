import asyncio
import os
import time
from functools import partial
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, List, Optional, Set

import fastapi.responses
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from git.objects.commit import Commit
from git.repo import Repo
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.types import JWTClaims
from opal_common.git_utils.branch_tracker import last_fetch_time
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.git_utils.repo_cloner import RepoClonePathFinder
from opal_common.logger import logger
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.security import PeerType
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.git_fetcher import base_hash_not_reached, diff_base_commit
from starlette.responses import RedirectResponse

router = APIRouter()

# The Retry-After of the 503 a client gets while this server's clone has not
# reached its base_hash, and how long a worker waits before it asks for another
# pull for such clients: the pull it asked for is on its way.
_RETRY_AFTER_SECONDS = 5
# How recently the clone's last fetch of the tracked branch (its fetch record)
# must have ended for a base_hash the clone has not reached to get the full
# bundle: such a fetch shows that the branch does not hold that commit. Longer
# than opal-client waits between two tries of a bundle by default (at most 10
# seconds), so that its next try after the pull it was told to wait for sees
# the fetch as recent, however long the fetch took.
_RECENT_FETCH_SECONDS = 10.0


class PolicyPullAsker:
    """Asks the servers' repo watchers to pull the policy repo, as a push
    webhook does (``publish`` sends POLICY_REPO_WEBHOOK_TOPIC; with a
    broadcaster, every server's leader gets it), for the GET /policy requests
    whose base_hash this server's clone has not reached.

    One per app (server.py puts it in ``app.state.policy_pull``), so one per
    worker. It asks at most once per _RETRY_AFTER_SECONDS: the pull it asked
    for is on its way, and a repo watcher runs one pull at a time anyway.
    """

    def __init__(self, publish: Callable[[], Awaitable[object]]):
        self._publish = publish
        # When this worker last asked (monotonic seconds), unless that ask failed.
        self._asked_at: Optional[float] = None
        # The asks still being sent: kept, so that none is collected before it ends.
        self._sending: Set["asyncio.Future[object]"] = set()

    async def ask(self) -> str:
        """Ask for a pull, unless this worker asked within the last
        _RETRY_AFTER_SECONDS; what came of it, for a log line.

        The request waits for the ask at most _RETRY_AFTER_SECONDS, so that a
        slow broadcaster does not hold it, and never cancels it: an ask still
        being sent then may still go out. An ask that fails, then or later,
        is logged, and the next call asks again.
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

    def _sent(self, sending: "asyncio.Future[object]", *, asked_at: float) -> None:
        self._sending.discard(sending)
        if sending.cancelled():
            error = "it was cancelled"
        elif sending.exception() is not None:
            error = repr(sending.exception())
        else:
            return
        if self._asked_at == asked_at:
            self._asked_at = None
        logger.warning(
            "Could not ask the repo watchers to pull the policy repo for a client "
            "that holds a commit this server's clone has not reached: {error}",
            error=error,
        )


def policy_pull_asker(request: Request) -> Optional[PolicyPullAsker]:
    """The app's PolicyPullAsker; None for an app that has none."""
    return getattr(request.app.state, "policy_pull", None)


def refuse_scoped_and_listener_tokens(
    authenticator: JWTAuthenticator,
) -> Callable[..., None]:
    """A dependency of the bundle routes that authenticates the caller and
    refuses (403) a listener token and a token with an ``allowed_scopes``
    claim.

    GET /policy serves the bundle of the server's own policy repo. A token
    held to some scopes gets its scope's bundle from GET
    /scopes/{scope_id}/policy; a listener token is for an opal-client's
    own API, as ``/ws`` and GET /data/config hold it. With authentication
    off the claims are empty, and nothing is refused.
    """

    def refuse(claims: JWTClaims = Depends(authenticator)) -> None:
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


async def get_repo() -> AsyncIterator[Repo]:
    """The policy repo's clone, at the location the server's configuration
    gives, closed once the request is answered: an open git.Repo keeps `git
    cat-file` processes, and the packs they read, until it is closed.

    It takes no parameters: FastAPI would make each a query parameter of
    the routes that depend on it. The routes of a request share one
    (FastAPI caches a dependency per request).
    """
    clone_path_finder = RepoClonePathFinder(
        base_clone_path=opal_server_config.POLICY_REPO_CLONE_PATH,
        clone_subdirectory_prefix=opal_server_config.POLICY_REPO_CLONE_FOLDER_PREFIX,
        use_fixed_path=opal_server_config.POLICY_REPO_REUSE_CLONE_PATH,
    )
    repo_path = clone_path_finder.get_clone_path()

    policy_repo_not_found_error = HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="policy repo was not found",
    )

    if not repo_path:
        raise policy_repo_not_found_error

    git_path = Path(os.path.join(repo_path, Path(".git")))
    # TODO: at the moment opal server will 503 until it finishes cloning the policy repo
    # we might fix this in the future by signaling to the client that the repo is ready
    if not git_path.exists():
        raise policy_repo_not_found_error
    repo = Repo(repo_path)
    try:
        yield repo
    finally:
        repo.close()


def normalize_path(path: str) -> Path:
    return Path(path[1:]) if path.startswith("/") else Path(path)


async def get_input_paths_or_throw(
    repo: Repo = Depends(get_repo),
    paths: Optional[List[str]] = Query(None, alias="path"),
) -> List[Path]:
    """Validates the :path query param, and return valid paths.

    if an invalid path is provided, will throw 404.
    """
    input_paths = [normalize_path(p) for p in paths or []]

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

    # the default of GET /policy (without path params) is to return all
    # the (opa) files in the repo.
    return input_paths or [Path(".")]


async def _refuse_a_bundle_behind_the_client(
    repo: Repo,
    base_hash: str,
    head: Commit,
    asker: Optional[PolicyPullAsker],
) -> None:
    """The 503 with Retry-After, after asking for a pull (``asker``), when the
    clone has not reached ``base_hash`` (base_hash_not_reached) and its last
    fetch of the tracked branch did not end within _RECENT_FETCH_SECONDS.

    Every server's clone is fetched on its own schedule: a client that holds
    such a commit most likely got it from a server whose clone was fetched
    later, and keeps it rather than go back to this clone's older head.
    After a recent fetch, a commit the clone still has not reached is not on
    the branch (a force push took it off, or it was never the repository's),
    and the request gets the full bundle, as before.

    Only for a git policy source whose clone has a fetch record (see
    BranchTracker.pull). The commits of an API bundle source are made by
    each server, and differ on every one by design. A clone with no record
    (one an earlier release made, or one no repo watcher of this server
    keeps) cannot tell how old it is; it gets one with its next pull.
    """
    if opal_server_config.POLICY_SOURCE_TYPE != PolicySourceTypes.Git:
        return
    if not base_hash_not_reached(repo, base_hash, head):
        return
    fetched = last_fetch_time(repo.git_dir)
    if fetched is None:
        return
    since = time.time() - fetched
    if 0 <= since < _RECENT_FETCH_SECONDS:
        return
    if asker is None:
        asked = "this app has no way to ask for a pull"
    else:
        asked = await asker.ask()
    logger.info(
        "base_hash is the full hash of a commit the policy repo's clone has not "
        "reached, and the clone's last fetch is not recent ({since:.0f}s ago): "
        "{asked}; returning 503",
        since=since,
        asked=asked,
    )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "This server's clone of the policy repo has not reached base_hash "
            "yet, retry shortly"
        ),
        headers={"Retry-After": str(_RETRY_AFTER_SECONDS)},
    )


@router.get("/policy", response_model=PolicyBundle)
async def get_policy(
    repo: Repo = Depends(get_repo),
    input_paths: List[Path] = Depends(get_input_paths_or_throw),
    base_hash: Optional[str] = Query(
        None,
        description=(
            "hash of the previous bundle already downloaded. When it is the full "
            "hash of a commit in the history of the policy repo's tracked branch, "
            "the server returns a diff bundle. When it is the full hash of a "
            "commit the server's clone has not reached (one the clone does not "
            "have, or one whose history holds the clone's head: a newer commit, "
            "from a server whose clone was fetched later) and the clone's last "
            "fetch did not end within the last 10 seconds, the server asks for a "
            "pull and answers 503 with Retry-After. Otherwise the full bundle."
        ),
    ),
    asker: Optional[PolicyPullAsker] = Depends(policy_pull_asker),
):
    maker = BundleMaker(
        repo,
        in_directories=set(input_paths),
        extensions=opal_server_config.FILTER_FILE_EXTENSIONS,
        root_manifest_path=opal_server_config.POLICY_REPO_MANIFEST_PATH,
        bundle_ignore=opal_server_config.BUNDLE_IGNORE,
    )
    head = repo.head.commit
    base_commit = diff_base_commit(repo, base_hash, head)
    if base_commit is None:
        if base_hash:
            await _refuse_a_bundle_behind_the_client(repo, base_hash, head, asker)
            logger.info(
                "base_hash is not the full hash of a commit in the history of the "
                "policy repo's tracked branch; serving the full policy bundle"
            )
        return maker.make_bundle(head)
    return maker.make_diff_bundle(base_commit, head)
