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
from the master starts with what the preload's pass told it. For a required
URL that no scope the last pass read uses (a scope stored since: a worker that
is not the leader runs no pass), the latch waits for the URL's own clone while
it is on disk, else for the clones on disk whose remote is the URL, which
whichever worker synced the scope made.
"""

import os
import string
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import pygit2
from decouple import Csv
from opal_common.confi.confi import config as settings_reader
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_cli import stored_remote_url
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


# A scan of git_sources (clones_on_disk_of) is taken again only once its mtime
# changed, which a clone renamed into place or removed changes, and only for an
# mtime this old: a file system dates changes in coarse ticks, so a change
# within the same tick as the scan keeps it, and a clone libgit2 makes in place
# writes its remote just after its directory.
_SCAN_SETTLED_NS = 2_000_000_000


def _settled_mtime(clones: Path) -> Optional[int]:
    """git_sources' mtime in nanoseconds, while it is at least _SCAN_SETTLED_NS
    old; None when it is younger or cannot be read."""
    try:
        stamp = os.stat(clones).st_mtime_ns
    except OSError:
        return None
    return stamp if time.time_ns() - stamp >= _SCAN_SETTLED_NS else None


def clones_on_disk_of(clones: Path, url: str) -> List[str]:
    """The names of the clone directories in ``clones`` whose remote "origin"
    is ``url``, as the scope writes it or as its clone keeps it
    (stored_remote_url), in name order.

    A dot-named directory (a clone being made beside its place) and one
    whose config cannot be read are none.
    """
    wanted = {url, stored_remote_url(url)}
    try:
        entries = sorted(os.scandir(clones), key=lambda entry: entry.name)
    except OSError:
        return []
    found: List[str] = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
            continue
        config = Path(entry.path) / ".git" / "config"
        try:
            if (
                config.is_file()
                and pygit2.Config(str(config))["remote.origin.url"] in wanted
            ):
                found.append(entry.name)
        except KeyError, OSError, pygit2.GitError:
            continue
    return found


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
        # Required URL -> the clones on disk whose remote is it, found while
        # no stored scope the last pass read used it (_clones_of), and
        # git_sources' settled mtime that scan read (None: none settled).
        self._on_disk: Dict[str, List[str]] = {}
        self._scanned: Dict[str, Optional[int]] = {}

    def note_stored_sources(self, scopes_with_ids: Iterable[Tuple[Scope, str]]) -> None:
        """Take the clones the stored scopes on each required URL use, as a
        sync pass read the scopes: what missing() waits for from then on.

        Args:
            scopes_with_ids: every stored scope, each with its source id.
        """
        self._stored = required_source_ids(scopes_with_ids)

    def _clones_of(self, url: str, clones: Path) -> List[str]:
        """The source ids of the clones of ``url`` readiness waits for: those
        of the stored scopes on it, as the last sync pass read them.

        With none known (no scope the pass read uses the URL): the clones
        that sources without credentials use (GitPolicyFetcher.repo_source_ids)
        while one has landed or is on disk, else the clones on disk whose
        remote is the URL (clones_on_disk_of): a scope with credentials
        stored since has a clone the URL alone does not name. Those are
        looked for again only while none of them has landed and once
        git_sources' mtime changed (_settled_mtime), so a probe reads every
        clone's config only after a clone came or went.
        """
        stored = self._stored.get(url)
        if stored:
            return stored
        own = GitPolicyFetcher.repo_source_ids(url)
        if any(sid in self._landed or (clones / sid).exists() for sid in own):
            return own
        found = self._on_disk.get(url, [])
        if any(sid in self._landed for sid in found):
            return found
        stamp = _settled_mtime(clones)
        if stamp is None or self._scanned.get(url) != stamp:
            found = clones_on_disk_of(clones, url)
            self._on_disk[url] = found
            self._scanned[url] = stamp
        return found or own

    def missing(self, base_dir: Path) -> List[str]:
        """The source ids of the required clones this process has not yet seen
        landed, in the setting's order; empty with scopes off.

        Reads the disk only for those. Every clone of a required repository
        counts: each that a stored scope on it uses (note_stored_sources),
        one per set of credentials; with no stored scope known, the one that
        sources without credentials use with the git command line, one per
        shard index below SCOPES_REPO_CLONES_SHARDS with libgit2, or, while
        none of those is on disk, those on disk whose remote is the URL.

        Args:
            base_dir: BASE_DIR, whose git_sources directory holds the clones.
        """
        if not opal_server_config.SCOPES:
            return []
        clones = GitPolicyFetcher.base_dir(base_dir)
        missing: List[str] = []
        for url in opal_server_config.SCOPES_READY_REQUIRED_REPOS:
            for source_id in self._clones_of(url, clones):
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
