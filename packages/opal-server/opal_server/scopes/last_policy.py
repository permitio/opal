"""What a server keeps of the policies it served, for when Git cannot give them again.

SCOPES_KEEP_LAST_POLICY says it. With ``disk``, a server that finds clones of its stored scopes on
its disk serves them as they are, and fetches them once it runs. A clone that a sync would not use
does not count: it is made again, as at any other start. With ``redis`` it does the same, and
the servers keep copies in Redis of the policies of branches that a repository lost
(policy_copies).
"""

import datetime as dt
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

import pygit2
from opal_common.logger import logger
from opal_server.config import opal_server_config
from opal_server.git_cli import clone_id_problem
from opal_server.git_fetcher import GitPolicyFetcher, RepoInterface, clone_landed
from opal_server.scopes.remote_check import remote_check_interval

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from opal_common.schemas.scopes import Scope

# The most clones a log line names.
_NAMED_AT_MOST = 20


class KeepLastPolicy(StrEnum):
    """What a server keeps of the policies it served last."""

    off = "off"
    disk = "disk"
    redis = "redis"


def keep_last_policy() -> KeepLastPolicy:
    """SCOPES_KEEP_LAST_POLICY, which the settings load reads as one of the values."""
    return KeepLastPolicy(opal_server_config.SCOPES_KEEP_LAST_POLICY)


def starts_from_disk() -> bool:
    """Whether a server that restarts serves the clones on its disk before it fetches them."""
    return keep_last_policy() is not KeepLastPolicy.off


def note_start_from_disk() -> None:
    """Have this process, and those forked from it, know that clones may be served unfetched.

    Called before any git runs and before anything can ask for a sync: by the pre-fork preload,
    and by each worker as it starts, for a server without a preload. The first call counts.
    """
    if starts_from_disk() and GitPolicyFetcher.started_from_disk_at is None:
        GitPolicyFetcher.started_from_disk_at = dt.datetime.now(dt.UTC)


def validate_keep_last_policy_settings() -> None:
    """Stop a scopes server that is to keep copies in Redis and could not, or not safely.

    Raises:
        ValueError: SCOPES_KEEP_LAST_POLICY is ``redis``, and other settings do not fit it.
            The message names each one, and what it has to be.
    """
    if not opal_server_config.SCOPES or keep_last_policy() is not KeepLastPolicy.redis:
        return
    needs = []
    if not (opal_server_config.SCOPES_SECRETS_KEY or "").strip():
        needs.append(
            "OPAL_SCOPES_SECRETS_KEY set, because the copies are only stored encrypted with it"
        )
    if not opal_server_config.SCOPES_GIT_CLONE_PER_CREDENTIALS:
        needs.append(
            "OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS on, because a scope must not get a policy "
            "that was fetched with the credentials of another one"
        )
    if opal_server_config.SCOPES_GIT_FETCH_PRUNE:
        needs.append(
            "OPAL_SCOPES_GIT_FETCH_PRUNE off, because a fetch that prunes removes the branch "
            "from the clone that the copy is made of"
        )
    if not remote_check_interval():
        needs.append(
            "OPAL_SCOPES_REMOTE_CHECK_INTERVAL above 0, because only that check finds the "
            "branches that a repository lost"
        )
    if needs:
        msg = (
            "OPAL_SCOPES_KEEP_LAST_POLICY is redis, which keeps copies of policies in Redis. It "
            f"needs {'; and '.join(needs)}. Change that, or set OPAL_SCOPES_KEEP_LAST_POLICY to "
            "disk or off"
        )
        raise ValueError(msg)


@dataclass(frozen=True)
class ClonesOnDisk:
    """What a server that restarts found of its scopes' clones.

    Attributes:
        stored: Every stored scope, each with its source id.
        usable: The source ids of the clones that can be served, each with the time (epoch
            seconds) of its last fetch or clone that succeeded, None when that is not known.
        to_clone: A scope of each clone that is missing or damaged. Of a damaged one it is a
            scope on a branch that shows the damage, so that its sync sees it as well.
    """

    stored: Sequence[tuple[Scope, str]]
    usable: Mapping[str, float | None]
    to_clone: Sequence[Scope]

    def to_clone_before_ready(self) -> list[Scope]:
        """Those of ``to_clone`` that the start waits for; the first sync pass clones the rest.

        With SCOPES_READY_REQUIRED_REPOS set only the clones of these repositories, else all.
        """
        required = set(opal_server_config.SCOPES_READY_REQUIRED_REPOS)
        return [scope for scope in self.to_clone if not required or scope.policy.url in required]

    def log(self) -> None:
        """Say what is served from the disk, and how old it is."""
        now = time.time()
        ages = {
            source_id: max(0.0, now - fetched)
            for source_id, fetched in self.usable.items()
            if fetched is not None
        }
        logger.info(
            "Starting from the scope clones on the disk: {usable} are served as they are until "
            "the first sync pass fetches them, {missing} are missing or damaged, and {first} of "
            "those are cloned before the workers start. The usable clone that was fetched "
            "longest ago was fetched {oldest} ago",
            usable=len(self.usable),
            missing=len(self.to_clone),
            first=len(self.to_clone_before_ready()),
            oldest=f"{max(ages.values()) / 3600:.1f} hours" if ages else "an unknown time",
        )
        undated = [source_id for source_id in self.usable if source_id not in ages]
        if undated:
            logger.warning(
                "Cannot tell how old the policy is in {count} of the scope clones that are "
                "served from the disk: they have no record of their last fetch. It may be older "
                "than the repository's until a fetch of them succeeds. Clones: {clones}",
                count=len(undated),
                clones=undated[:_NAMED_AT_MOST],
            )


def look_at_clones(base_dir: Path, stored: Sequence[tuple[Scope, str]]) -> ClonesOnDisk:
    """Look which clones of the stored scopes are on the disk and can be served; blocking.

    For a start, before any git runs: it takes no lock, and changes nothing.

    Args:
        base_dir: BASE_DIR.
        stored: Every stored scope, each with its source id.
    """
    on_branch: dict[str, dict[str, Scope]] = {}
    for scope, source_id in stored:
        on_branch.setdefault(source_id, {}).setdefault(scope.policy.branch, scope)
    usable: dict[str, float | None] = {}
    to_clone: list[Scope] = []
    for source_id, scopes in on_branch.items():
        clone = GitPolicyFetcher.base_dir(base_dir) / source_id
        at_fault = _scope_at_fault(clone, scopes)
        if at_fault is None:
            usable[source_id] = _last_fetched(clone)
        else:
            to_clone.append(at_fault)
    return ClonesOnDisk(stored, usable, to_clone)


def _scope_at_fault(clone: Path, on_branch: Mapping[str, Scope]) -> Scope | None:
    """A scope whose sync would not use the clone as it is, or None when all of them would.

    At least as strict as a sync (GitPolicyFetcher._get_valid_repo), whose judgement counts: a
    clone that is given up here for no good reason is fetched by the sync that was to replace it.

    Args:
        clone: The clone's directory, which may be missing.
        on_branch: The branches that the clone's stored scopes are on, each with one of them.
    """
    any_scope = next(iter(on_branch.values()))
    try:
        if not clone_landed(clone / ".git") or clone_id_problem(clone) is not None:
            return any_scope
        repo = pygit2.Repository(str(clone))
        try:
            RepoInterface.verify_found_repo_matches_remote(repo, any_scope.policy.url)
            for branch, scope in on_branch.items():
                if not _head_can_be_read(repo, branch):
                    return scope
        finally:
            repo.free()
    except (OSError, ValueError, pygit2.GitError) as e:
        # The scope's sync meets the same error, and logs it as what it is.
        logger.debug("Not serving scope clone {path} from the disk: {err!r}", path=clone, err=e)
        return any_scope
    return None


def _head_can_be_read(repo: pygit2.Repository, branch: str) -> bool:
    """Whether the clone has the commit that ``branch`` names, or does not have the branch."""
    try:
        ref = repo.lookup_reference(f"refs/remotes/origin/{branch}").resolve()
    except KeyError, ValueError:
        # Not fetched yet, or no name of a branch: that is no damage.
        return True
    return repo.get(ref.target) is not None


def _last_fetched(clone: Path) -> float | None:
    """When a fetch or clone last succeeded, in epoch seconds: each dates FETCH_HEAD."""
    try:
        return (clone / ".git" / "FETCH_HEAD").stat().st_mtime
    except OSError:
        return None
