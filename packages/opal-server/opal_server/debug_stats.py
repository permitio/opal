"""Read-only introspection of the git-fetcher in-memory caches.

Used only by the off-by-default /internal stats endpoint so tests can
observe the cache growth that the memory-leak fix (PR2) eliminates.
"""
import os
from pathlib import Path
from typing import Dict

from fastapi import Depends, FastAPI
from opal_common.authentication.authz import require_unscoped_datasource
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.types import JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.logger import logger
from opal_server.git_fetcher import GitPolicyFetcher


def _read_rss_kb() -> int:
    """Resident set size of this process in kilobytes (Linux), else 0."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return 0
    return 0


def git_fetcher_cache_stats() -> Dict:
    """Sizes + keys of the process-global GitPolicyFetcher caches (the three
    the leak tests drain, and the git command-line fetch's batches and branch
    attempts, per source), RSS, and the worker pid (per-process caches: the pid
    identifies WHICH worker answered, so multi-worker bed tests can assert per-
    worker drain)."""
    # Snapshot each cache once (dict.copy() is a single C-level operation,
    # atomic under the GIL): this handler runs on a Starlette worker thread
    # while the caches are mutated on the event-loop/executor threads, so
    # iterating the live dicts can raise "dictionary changed size during
    # iteration", and reading len() and keys() separately can return a
    # self-contradictory count/keys pair.
    repo_locks = GitPolicyFetcher.repo_locks.copy()
    repos = GitPolicyFetcher.repos.copy()
    repos_last_fetched = GitPolicyFetcher.repos_last_fetched.copy()
    pending_branches = GitPolicyFetcher.pending_branches.copy()
    branch_attempts = GitPolicyFetcher.branch_attempts.copy()
    return {
        "pid": os.getpid(),
        "repo_locks": len(repo_locks),
        "repos": len(repos),
        "repos_last_fetched": len(repos_last_fetched),
        "rss_kb": _read_rss_kb(),
        "repo_locks_keys": sorted(repo_locks.keys()),
        "repos_keys": sorted(repos.keys()),
        "repos_last_fetched_keys": sorted(repos_last_fetched.keys()),
        "pending_branches_keys": sorted(pending_branches.keys()),
        "branch_attempts_keys": sorted(branch_attempts.keys()),
    }


def register_internal_stats_route(
    app: FastAPI,
    enabled: bool,
    authenticator: JWTAuthenticator,
) -> None:
    """Mount GET /internal/git-fetcher-cache-stats only when enabled.

    The cache keys it reports are the source ids of the repositories the
    server serves, hashes of their URLs, so a caller could confirm a
    guessed URL. With authentication on, only a ``datasource`` token
    without an ``allowed_scopes`` claim may read it, as only it may list
    every scope; any other token gets 401. With
    authentication off (as in the test bed, which leaves
    ``OPAL_AUTH_PUBLIC_KEY`` unset) it answers any request.
    """
    if not enabled:
        return

    def require_datasource(claims: JWTClaims = Depends(authenticator)) -> None:
        try:
            require_unscoped_datasource(authenticator, claims)
        except Unauthorized as ex:
            logger.error(f"Unauthorized to get the git fetcher cache stats: {repr(ex)}")
            raise

    # Deliberately a sync def: Starlette runs it in its own threadpool, which is
    # independent of the default loop executor opal uses for git fetches
    # (run_sync -> run_in_executor(None, ...)). So this endpoint keeps answering
    # even when hung clones saturate the fetch executor — which is exactly the
    # condition the offline-repo test observes through it.
    @app.get(
        "/internal/git-fetcher-cache-stats",
        include_in_schema=False,
        dependencies=[Depends(require_datasource)],
    )
    def _git_fetcher_cache_stats() -> Dict:
        return git_fetcher_cache_stats()
