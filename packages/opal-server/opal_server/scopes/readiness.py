"""Readiness waits for one landed clone of each SCOPES_READY_REQUIRED_REPOS URL.

Each process keeps one latch (``required_clones``). Once it has seen one clone
of a required repository landed, it never looks at that repository again, so
a later failed fetch, a remote that is down, the clone deleted and cloned
again, or another clone of it (a scope stored with other credentials, a
rotated token) that has not landed or never does, does not take a Ready
worker out of service. A worker forked from the gunicorn master inherits what
the master's pre-fork preload saw.

A repository's clones are those of the stored scopes on it: sources on one
URL share a clone only when their credentials are the same, or when they have
none (GitPolicyFetcher.source_id), so a URL alone does not name the clone of a
source with credentials. Any one of them landed will do: those the stored
scopes on it use, as the last sync pass of the process told the latch
(note_stored_sources; a worker forked from the master starts with the
preload's), the URL's own, and the clones on disk whose remote is the URL,
which whichever worker synced a scope stored since that pass made (a worker
that is not the leader runs no pass).
"""

import os
import string
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
from decouple import Csv
from opal_common.confi.confi import config as settings_reader
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_server.config import opal_server_config
from opal_server.git_cli import stored_remote_url
from opal_server.git_fetcher import GitPolicyFetcher, clone_landed

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from opal_common.schemas.scopes import Scope

_SETTING = "OPAL_SCOPES_READY_REQUIRED_REPOS"

# (pid, url) for each required URL warn_unmatched_required_repos warned about:
# once per URL per process, a worker forked after a warning included.
_unmatched_warned: set[tuple[int, str]] = set()


def validate_required_repos() -> None:
    """Stop a scopes server whose SCOPES_READY_REQUIRED_REPOS keeps it from Ready for good.

    It is stopped before it waits for a clone that never comes.

    Written comma-separated, the setting is read through shlex: a # starts
    a comment, and quotes and backslashes are removed, so an entry holding
    one is not the URL it writes. The entries are checked as the value
    writes them. A JSON array of strings is read as written (Confi's list
    parser); an entry that starts with "[" or ends with "]" is left from a
    list bracketed some other way. The entries are never logged: a URL can
    carry a credential.

    Raises:
        ValueError: an entry is blank, starts with "[" or ends with "]", or
            is not what the list was read as.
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
            msg = (
                f"{_SETTING} entry {position} is not the URL the value writes: "
                "the list is read like a shell word list, so a # starts a "
                "comment and quotes and backslashes are removed. Write each URL "
                "without #, quotes or backslashes (percent-encode them in a "
                "URL's userinfo, as %23, %22, %27 and %5C)"
            )
            raise ValueError(msg)


def _malformed(position: int, problem: str) -> ValueError:
    return ValueError(
        f"{_SETTING} entry {position} {problem}: write the repository URLs "
        "comma-separated, each exactly as the scopes' policy sources write it, "
        "with no brackets or quotes"
    )


def _entries_as_written(urls: list[str]) -> list[str]:
    """The setting's entries as its value writes them, split on commas alone.

    That is when it was read from the environment or a settings file; else
    ``urls`` (a value given another way, such as a command-line option).
    """
    raw = settings_reader(_SETTING, default=None)
    if not isinstance(raw, str) or not raw.strip():
        return urls
    if Csv(strip=string.whitespace)(raw) != urls:
        return urls
    return [part.strip() for part in raw.split(",")]


def warn_unmatched_required_repos(scopes: Sequence[Scope]) -> None:
    """WARN about each SCOPES_READY_REQUIRED_REPOS URL no stored scope's policy uses.

    Once per URL per process: nothing clones it, so /healthcheck and
    /healthz/started stay 503 until a stored scope's policy source uses that
    URL.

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
            "/healthcheck and /healthz/started answer 503 until a stored scope uses "
            "that URL, and a startup probe on /healthz/started restarts the server "
            "each time its budget runs out. Write each URL exactly as the scopes' "
            "policy sources write it.",
            url=redact_url(url),
            count=len(scopes),
        )


def required_source_ids(
    scopes_with_ids: Iterable[tuple[Scope, str]],
) -> dict[str, list[str]]:
    """Map the required URLs the stored scopes use to their clones' source ids.

    Each SCOPES_READY_REQUIRED_REPOS URL a stored scope's policy source uses
    -> the source ids of those scopes' clones, in the scopes' order.

    Args:
        scopes_with_ids: stored scopes, each with its source id
            (GitPolicyFetcher.source_id of its policy).

    Returns:
        The source ids of each required URL's clones, by URL.
    """
    required = set(opal_server_config.SCOPES_READY_REQUIRED_REPOS)
    ids: dict[str, list[str]] = {}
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
# within the same tick as the scan keeps it.
_SCAN_SETTLED_NS = 2_000_000_000


def _settled_mtime(clones: Path) -> int | None:
    """git_sources' mtime in nanoseconds, while it is at least _SCAN_SETTLED_NS old.

    None when it is younger or cannot be read.
    """
    try:
        stamp = clones.stat().st_mtime_ns
    except OSError:
        return None
    return stamp if time.time_ns() - stamp >= _SCAN_SETTLED_NS else None


def clones_on_disk_of(clones: Path, url: str) -> list[str]:
    """The names of the clone directories in ``clones`` whose remote "origin" is ``url``.

    ``url`` as the scope writes it or as its clone keeps it
    (stored_remote_url); the names in name order.

    A dot-named directory (a clone being made beside its place) and one
    whose config cannot be read are none.
    """
    wanted = {url, stored_remote_url(url)}
    try:
        entries = sorted(os.scandir(clones), key=lambda entry: entry.name)
    except OSError:
        return []
    found: list[str] = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
            continue
        config = Path(entry.path) / ".git" / "config"
        try:
            if config.is_file() and pygit2.Config(str(config))["remote.origin.url"] in wanted:
                found.append(entry.name)
        except KeyError, OSError, pygit2.GitError:
            continue
    return found


class RequiredClonesLatch:
    """The required repositories one of whose clones this process has seen landed.

    Those of SCOPES_READY_REQUIRED_REPOS, as git_fetcher.clone_landed tells,
    never forgotten.
    """

    def __init__(self) -> None:
        # The required URLs one of whose clones this process has seen landed.
        self._landed: set[str] = set()
        # (pid, source id) of each missing clone log_missing named: once per
        # clone per process, a worker forked after a line included.
        self._logged_missing: set[tuple[int, str]] = set()
        # Required URL -> its stored scopes' source ids, as the last sync pass
        # of this process (or of the master, for a forked worker) read them.
        self._stored: dict[str, list[str]] = {}
        # Required URL -> the clones on disk whose remote is it, as the last
        # scan found them (_found_on_disk), and git_sources' settled mtime
        # that scan read (None: none settled).
        self._on_disk: dict[str, list[str]] = {}
        self._scanned: dict[str, int | None] = {}

    def note_stored_sources(self, scopes_with_ids: Iterable[tuple[Scope, str]]) -> None:
        """Take the clones the stored scopes on each required URL use.

        As a sync pass read the scopes: those missing() names for a
        repository none of whose clones has landed.

        Args:
            scopes_with_ids: every stored scope, each with its source id.
        """
        self._stored = required_source_ids(scopes_with_ids)

    def _found_on_disk(self, url: str, clones: Path) -> list[str]:
        """The clones on disk whose remote is ``url`` (clones_on_disk_of).

        Looked for again only once git_sources' mtime changed
        (_settled_mtime), so a probe reads every clone's config only after a
        clone came or went.
        """
        stamp = _settled_mtime(clones)
        if stamp is None or self._scanned.get(url) != stamp:
            self._on_disk[url] = clones_on_disk_of(clones, url)
            self._scanned[url] = stamp
        return self._on_disk[url]

    def _a_landed_clone(self, url: str, clones: Path) -> str | None:
        """The source id of a landed clone of ``url``, or None.

        The clones the stored scopes on it use and the URL's own are read
        first. Only while none of them has landed, the clones on disk whose
        remote is the URL are (_found_on_disk): one made since this process's
        last sync pass, for a scope stored or a token rotated since.
        """
        named = list(
            dict.fromkeys(self._stored.get(url, []) + GitPolicyFetcher.repo_source_ids(url))
        )
        for source_id in named:
            if clone_landed(clones / source_id / ".git"):
                return source_id
        for source_id in self._found_on_disk(url, clones):
            if source_id not in named and clone_landed(clones / source_id / ".git"):
                return source_id
        return None

    def _waited_for(self, url: str, clones: Path) -> list[str]:
        """The clones of ``url`` missing() names while none of them has landed.

        Those the stored scopes on it use; with none known, the URL's own
        while it is on disk, else those on disk whose remote is the URL (as
        _a_landed_clone has just scanned them), else the URL's own.
        """
        stored = self._stored.get(url, [])
        if stored:
            return stored
        own = GitPolicyFetcher.repo_source_ids(url)
        if any((clones / source_id).exists() for source_id in own):
            return own
        return self._on_disk.get(url) or own

    def missing(self, base_dir: Path) -> list[str]:
        """The source ids of the clones of each required repository with none landed.

        Those of each required repository none of whose clones this process
        has seen landed (_waited_for), in the setting's order; empty with
        scopes off.

        One landed clone of a repository is enough (_a_landed_clone), and the
        disk is read only for the repositories without one. Once every
        required repository has one, this is empty for the life of the
        process.

        Args:
            base_dir: BASE_DIR, whose git_sources directory holds the clones.

        Returns:
            The source ids of the missing clones.
        """
        if not opal_server_config.SCOPES:
            return []
        clones = GitPolicyFetcher.base_dir(base_dir)
        missing: list[str] = []
        for url in dict.fromkeys(opal_server_config.SCOPES_READY_REQUIRED_REPOS):
            if url in self._landed:
                continue
            landed = self._a_landed_clone(url, clones)
            if landed is None:
                missing.extend(sid for sid in self._waited_for(url, clones) if sid not in missing)
                continue
            self._landed.add(url)
            logger.info(
                "Required scope clone {source_id} has landed: readiness no "
                "longer waits for its repository",
                source_id=landed,
            )
        return missing

    def log_missing(self, missing: Sequence[str]) -> None:
        """WARN, once per clone per process, of each of ``missing`` not named before.

        ``missing`` holds source ids, as missing() returns them. The line is
        what an operator looks for when /healthcheck or /healthz/started
        answers 503, whose bodies give only their number or the word "clones".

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
