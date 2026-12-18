import os
from pathlib import Path
from typing import AsyncIterator, Callable, List, Optional

import fastapi.responses
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from git.repo import Repo
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.types import JWTClaims
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.git_utils.repo_cloner import RepoClonePathFinder
from opal_common.logger import logger
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.security import PeerType
from opal_server.config import opal_server_config
from opal_server.git_fetcher import diff_base_commit
from opal_server.policy.watcher.manifest import get_active_policy_bundle_sources
from starlette.responses import RedirectResponse

router = APIRouter()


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


async def get_repo(
    source_id: Optional[str] = Query(None),
) -> AsyncIterator[Repo]:
    base_clone_path = opal_server_config.POLICY_REPO_CLONE_PATH
    clone_subdirectory_prefix = opal_server_config.POLICY_REPO_CLONE_FOLDER_PREFIX
    use_fixed_path = opal_server_config.POLICY_REPO_REUSE_CLONE_PATH
    try:
        configured_sources = (await get_active_policy_bundle_sources()).sources
    except Exception as exc:
        logger.warning(
            "Policy bundle source registry is unavailable (error type: {error_type})",
            error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="policy source registry is not ready",
        ) from exc
    if configured_sources or opal_server_config.POLICY_BUNDLE_MANIFEST_URL:
        if source_id is None and len(configured_sources) == 1:
            source = configured_sources[0]
        else:
            source = next(
                (item for item in configured_sources if item.source_id == source_id),
                None,
            )
        if source is None:
            if source_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="source_id is required when multiple API bundle sources are configured",
                )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown API bundle source: {source_id}",
            )
        repo_path = str(
            Path(
                source.clone_path
                or Path(base_clone_path)
                / f"{clone_subdirectory_prefix}_{source.source_id}"
            ).expanduser()
        )
    else:
        if source_id is not None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown API bundle source: {source_id}",
            )
        clone_path_finder = RepoClonePathFinder(
            base_clone_path=base_clone_path,
            clone_subdirectory_prefix=clone_subdirectory_prefix,
            use_fixed_path=use_fixed_path,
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


@router.get("/policy", response_model=PolicyBundle)
async def get_policy(
    repo: Repo = Depends(get_repo),
    input_paths: List[Path] = Depends(get_input_paths_or_throw),
    base_hash: Optional[str] = Query(
        None,
        description=(
            "hash of the previous bundle already downloaded. When it is the full "
            "hash of a commit in the history of the policy repo's tracked branch, "
            "the server returns a diff bundle; otherwise the full bundle."
        ),
    ),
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
            logger.info(
                "base_hash is not the full hash of a commit in the history of the "
                "policy repo's tracked branch; serving the full policy bundle"
            )
        return maker.make_bundle(head)
    return maker.make_diff_bundle(base_commit, head)
