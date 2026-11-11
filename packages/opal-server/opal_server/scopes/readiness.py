"""Readiness waits for the scope clones of SCOPES_READY_REQUIRED_REPOS.

Each process keeps one latch (``required_clones``). Once it has seen a
required clone landed, it never reads that clone again, so a later failed
fetch, a remote that is down, or the clone deleted and cloned again does not
take a Ready worker out of service. A worker forked from the gunicorn master
inherits what the master's pre-fork preload saw.

A repository's clones are those of the stored scopes on it: sources on one
URL share a clone only when their credentials are the same, or when they have
none (GitPolicyFetcher.source_id), so a URL alone does not name the clone of a
source with credentials. Each sync pass tells the latch which clones the
stored scopes on each required URL use (note_stored_sources); a worker forked
from the master starts with what the preload's pass told it.
"""

import os
import string
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Set, Tuple

from decouple import Csv
from opal_common.confi.confi import config as settings_reader
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, clone_landed, git_cli_enabled

_SETTING = "OPAL_SCOPES_READY_REQUIRED_REPOS"

# (pid, url) for each required URL warn_unmatched_required_repos warned about:
# once per URL per process, a worker forked after a warning included.
_unmatched_warned: Set[Tuple[int, str]] = set()


def validate_required_repos() -> None:
    """Stop a scopes server whose SCOPES_READY_REQUIRED_REPOS would keep it
    from Ready for good, before it waits for a clone that never comes.

    The setting is a comma-separated list, read through shlex: a # starts
    a comment, and quotes and backslashes are removed, so an entry holding
    one is not the URL it writes. The entries are checked as the value
    writes them. Written as a JSON list, its first entry starts with "["
    and its last ends with "]". With libgit2 and more than one shard, a
    shard no scope's branch maps to never clones. The entries are never
    logged: a URL can carry a credential.

    Raises:
        ValueError: an entry is blank, starts with "[" or ends with "]", or
            is not what the list was read as; or the setting is set with
            libgit2 and SCOPES_REPO_CLONES_SHARDS above 1.
    """
    if not opal_server_config.SCOPES:
        return
    urls = list(opal_server_config.SCOPES_READY_REQUIRED_REPOS)
    for position, entry in enumerate(_entries_as_written(urls), 1):
        if not entry.strip():
            raise _malformed(position, "is blank")
        if entry.strip().startswith("[") or entry.strip().endswith("]"):
            raise _malformed(position, "starts with [ or ends with ] (a JSON list?)")
        if position > len(urls) or entry != urls[position - 1]:
            raise ValueError(
                f"{_SETTING} entry {position} is not the URL the value writes: "
                "the list is read like a shell word list, so a # starts a "
                "comment and quotes and backslashes are removed. Write each URL "
                "without #, quotes or backslashes (percent-encode them in a "
                "URL's userinfo, as %23, %22, %27 and %5C)"
            )
    if (
        urls
        and not git_cli_enabled()
        and opal_server_config.SCOPES_REPO_CLONES_SHARDS > 1
    ):
        raise ValueError(
            f"{_SETTING} is set while OPAL_SCOPES_GIT_FETCH_WITH_CLI is off and "
            "OPAL_SCOPES_REPO_CLONES_SHARDS is above 1: a shard that no scope's "
            "branch maps to is never cloned, so the server would never get "
            "Ready. Set OPAL_SCOPES_REPO_CLONES_SHARDS=1, turn "
            f"OPAL_SCOPES_GIT_FETCH_WITH_CLI on, or leave {_SETTING} empty"
        )


def _malformed(position: int, problem: str) -> ValueError:
    return ValueError(
        f"{_SETTING} entry {position} {problem}: write the repository URLs "
        "comma-separated, each exactly as the scopes' policy sources write it, "
        "with no brackets or quotes"
    )


def _entries_as_written(urls: List[str]) -> List[str]:
    """The setting's entries as its value writes them, split on commas alone,
    when it was read from the environment or a settings file; else ``urls`` (a
    value given another way, such as a command-line option)."""
    raw = settings_reader(_SETTING, default=None)
    if not isinstance(raw, str) or not raw.strip():
        return urls
    if Csv(strip=string.whitespace)(raw) != urls:
        return urls
    return [part.strip() for part in raw.split(",")]


def warn_unmatched_required_repos(scopes: Sequence[Scope]) -> None:
    """WARN about each SCOPES_READY_REQUIRED_REPOS URL that no stored scope's
    policy source uses, once per URL per process: nothing clones it, so
    /healthcheck stays 503 until a stored scope uses that URL.

    The URL is logged masked, as the fetcher logs URLs.

    Args:
        scopes: every stored scope, as a sync pass read them.
    """
    if not opal_server_config.SCOPES_READY_REQUIRED_REPOS:
        return
    used = {scope.policy.url for scope in scopes}
    pid = os.getpid()
    for url in opal_server_config.SCOPES_READY_REQUIRED_REPOS:
        if url in used or (pid, url) in _unmatched_warned:
            continue
        _unmatched_warned.add((pid, url))
        logger.warning(
            "OPAL_SCOPES_READY_REQUIRED_REPOS names {url}, which no stored scope's "
            "policy source uses (stored scopes: {count}): nothing clones it, so "
            "/healthcheck stays 503 until a stored scope uses that URL. Write "
            "each URL exactly as the scopes' policy sources write it.",
            url=redact_url(url),
            count=len(scopes),
        )


def required_source_ids(
    scopes_with_ids: Iterable[Tuple[Scope, str]],
) -> Dict[str, List[str]]:
    """Each SCOPES_READY_REQUIRED_REPOS URL a stored scope's policy source uses
    -> the source ids of those scopes' clones, in the scopes' order.

    Args:
        scopes_with_ids: stored scopes, each with its source id
            (GitPolicyFetcher.source_id of its policy).
    """
    required = set(opal_server_config.SCOPES_READY_REQUIRED_REPOS)
    ids: Dict[str, List[str]] = {}
    for scope, source_id in scopes_with_ids:
        url = scope.policy.url
        if url not in required:
            continue
        of_url = ids.setdefault(url, [])
        if source_id not in of_url:
            of_url.append(source_id)
    return ids


class RequiredClonesLatch:
    """The clones of SCOPES_READY_REQUIRED_REPOS this process has seen landed
    (git_fetcher.clone_landed), never forgotten."""

    def __init__(self) -> None:
        self._landed: Set[str] = set()
        # (pid, source id) of each missing clone log_missing named: once per
        # clone per process, a worker forked after a line included.
        self._logged_missing: Set[Tuple[int, str]] = set()
        # Required URL -> its stored scopes' source ids, as the last sync pass
        # of this process (or of the master, for a forked worker) read them.
        self._stored: Dict[str, List[str]] = {}

    def note_stored_sources(self, scopes_with_ids: Iterable[Tuple[Scope, str]]) -> None:
        """Take the clones the stored scopes on each required URL use, as a
        sync pass read the scopes: what missing() waits for from then on.

        Args:
            scopes_with_ids: every stored scope, each with its source id.
        """
        self._stored = required_source_ids(scopes_with_ids)

    def _clones_of(self, url: str) -> List[str]:
        """The source ids of the clones of ``url`` readiness waits for: those
        of the stored scopes on it; with none known, the clones that sources
        without credentials use (GitPolicyFetcher.repo_source_ids)."""
        return self._stored.get(url) or GitPolicyFetcher.repo_source_ids(url)

    def missing(self, base_dir: Path) -> List[str]:
        """The source ids of the required clones this process has not yet seen
        landed, in the setting's order; empty with scopes off.

        Reads the disk only for those. Every clone of a required repository
        counts: each that a stored scope on it uses (note_stored_sources),
        one per set of credentials; with no stored scope known, the one that
        sources without credentials use with the git command line, one per
        shard index below SCOPES_REPO_CLONES_SHARDS with libgit2.

        Args:
            base_dir: BASE_DIR, whose git_sources directory holds the clones.
        """
        if not opal_server_config.SCOPES:
            return []
        clones = GitPolicyFetcher.base_dir(base_dir)
        missing: List[str] = []
        for url in opal_server_config.SCOPES_READY_REQUIRED_REPOS:
            for source_id in self._clones_of(url):
                if source_id in self._landed or source_id in missing:
                    continue
                if clone_landed(clones / source_id / ".git"):
                    self._landed.add(source_id)
                    logger.info(
                        "Required scope clone {source_id} has landed: readiness "
                        "no longer waits for it",
                        source_id=source_id,
                    )
                else:
                    missing.append(source_id)
        return missing

    def log_missing(self, missing: Sequence[str]) -> None:
        """WARN, once per clone per process, of each of ``missing`` (source
        ids, as missing() returns them) not named before: what an operator
        looks for when /healthcheck or /healthz/started answers 503, whose
        bodies give only their number or the word "clones".

        A source id of a source with credentials is a hash of them (a
        password's stretched), so it is never put in an answer of the
        unauthenticated health routes, only in the log, as the clone's
        directory name is on disk.
        """
        pid = os.getpid()
        new = [sid for sid in missing if (pid, sid) not in self._logged_missing]
        if not new:
            return
        self._logged_missing.update((pid, sid) for sid in new)
        logger.warning(
            "Readiness waits for the required scope clones {missing} in "
            "BASE_DIR's git_sources directory: /healthcheck and /healthz/started "
            "answer 503 until they land",
            missing=new,
        )


# This process's latch: the /healthcheck route reads it, and the pre-fork
# preload fills it in the gunicorn master before any worker is forked.
required_clones = RequiredClonesLatch()
