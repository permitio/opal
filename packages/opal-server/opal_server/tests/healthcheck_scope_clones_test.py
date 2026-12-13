"""OPAL_SCOPES_READY_REQUIRED_REPOS: /healthcheck answers 503 until one clone of
each required repository has landed, as each worker sees it once.

A clone counts only once it has finished (git_fetcher.clone_landed): a
directory a clone is still writing never does. Once a worker has seen a clone
of a repository landed it does not look at that repository again, so a later
failed fetch, a remote that is down, the clone deleted and cloned again, or
another clone of the repository that never lands never fails readiness.
"""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple

import opal_server.scopes.readiness as readiness_module
import opal_server.scopes.task as task_module
import pygit2
import pytest
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.pubsub_resilience import ReconnectingBroadcaster
from opal_server.scopes.readiness import (
    RequiredClonesLatch,
    required_clones,
    required_source_ids,
    validate_required_repos,
    warn_unmatched_required_repos,
)
from opal_server.scopes.service import ScopesService
from opal_server.server import OpalServer
from starlette.testclient import TestClient

_URL = "https://git.example/policy.git"
_OTHER = "git@git.example:org/other.git"


def _id(url: str) -> str:
    """The clone directory name of ``url``, worked out here rather than by the
    code under test."""
    return f"{hashlib.sha256(url.encode('utf-8')).hexdigest()}-0"


def _missing(response, ids: List[str]) -> int:
    """How many clones the 503 body says are missing, checking that it names
    none of ``ids`` (nor any id at all: the body is the count alone)."""
    for source_id in ids:
        assert source_id not in response.text
        assert source_id.rsplit("-", 1)[0] not in response.text
    return response.json()["missing"]


def _git_dir(base: Path, source_id: str) -> Path:
    return base / "git_sources" / source_id / ".git"


def _landed(base: Path, source_id: str) -> Path:
    """A clone whose config records that its clone finished, as _clone() writes
    it."""
    clone = base / "git_sources" / source_id
    pygit2.init_repository(str(clone))
    pygit2.Config(str(clone / ".git" / "config"))["opal.cloned"] = True
    return clone


def _mid_clone(base: Path, source_id: str) -> Path:
    """What an earlier release's clone (libgit2's, made in place) left there
    while it still wrote its refs: a repository, an empty FETCH_HEAD, no
    checkout and no record."""
    clone = base / "git_sources" / source_id
    pygit2.init_repository(str(clone))
    (clone / ".git" / "FETCH_HEAD").write_text("")
    return clone


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    """A latch that has seen nothing, scopes on, and a BASE_DIR of the test's
    own; the setting itself is left to each test."""
    monkeypatch.setattr(required_clones, "_landed", set())
    monkeypatch.setattr(required_clones, "_stored", {})
    monkeypatch.setattr(required_clones, "_logged_missing", set())
    monkeypatch.setattr(required_clones, "_on_disk", {})
    monkeypatch.setattr(required_clones, "_scanned", {})
    monkeypatch.setattr(readiness_module, "_unmatched_warned", set())
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [])


@pytest.fixture
def required(monkeypatch):
    def _set(*urls: str) -> None:
        monkeypatch.setattr(
            opal_server_config, "SCOPES_READY_REQUIRED_REPOS", list(urls)
        )

    return _set


@pytest.fixture(scope="module")
def _server():
    """One server for the module, built with scopes off (no Redis, no git
    checks): the route reads the settings at each request."""
    scopes = opal_server_config.SCOPES
    opal_server_config.SCOPES = False
    try:
        return OpalServer(
            init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False
        )
    finally:
        opal_server_config.SCOPES = scopes


class _Probe:
    """GET /healthcheck when called; ``server`` is the server."""

    def __init__(self, server: OpalServer) -> None:
        self.server = server
        self._client = TestClient(server.app)

    def __call__(self):
        return self._client.get("/healthcheck")


@pytest.fixture
def probe(_server, monkeypatch):
    """The module's server, whose broadcaster a test may replace for itself."""
    monkeypatch.setattr(_server.pubsub, "broadcaster", _server.pubsub.broadcaster)
    return _Probe(_server)


@pytest.fixture
def gauges(monkeypatch):
    seen = []
    monkeypatch.setattr(
        metrics,
        "gauge",
        lambda name, value, tags=None: seen.append((name, value, tags)),
    )
    return seen


@pytest.fixture
def infos():
    messages = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="INFO")
    yield messages
    logger.remove(sink)


# --- the route --------------------------------------------------------------------


def test_healthcheck_waits_for_the_clone_of_a_required_repo(probe, required, tmp_path):
    required(_URL)
    ids = [_id(_URL)]

    first = probe()
    _mid_clone(tmp_path, ids[0])
    mid_clone = probe()
    pygit2.Config(str(_git_dir(tmp_path, ids[0]) / "config"))["opal.cloned"] = True
    landed = probe()

    assert first.status_code == 503
    assert first.json() == {
        "status": "error",
        "scopes": "clones missing",
        "missing": 1,
    }
    assert mid_clone.status_code == 503 and _missing(mid_clone, ids) == 1
    assert landed.status_code == 200 and landed.json() == {"status": "ok"}


def test_every_required_repo_is_waited_for_in_the_settings_order(
    probe, required, tmp_path
):
    required(_URL, _OTHER)
    ids = [_id(_URL)] + [_id(_OTHER)]
    assert _missing(probe(), ids) == 2
    _landed(tmp_path, _id(_URL))
    assert _missing(probe(), ids) == 1


def test_a_repo_named_twice_is_waited_for_once(probe, required):
    required(_URL, _URL)
    assert _missing(probe(), [_id(_URL)]) == 1


@pytest.mark.parametrize(
    "leftover",
    ["empty FETCH_HEAD", "no .git", "corrupt config"],
)
def test_what_a_clone_still_writing_leaves_is_not_landed(
    probe, required, tmp_path, leftover
):
    required(_URL)
    sid = _id(_URL)
    if leftover == "empty FETCH_HEAD":
        _mid_clone(tmp_path, sid)
    elif leftover == "no .git":
        (tmp_path / "git_sources" / sid).mkdir(parents=True)
    else:
        clone = _mid_clone(tmp_path, sid)
        (clone / ".git" / "config").write_text("[opal\n\tcloned = true\n")

    assert probe().status_code == 503


def test_readiness_stays_200_after_the_clone_is_deleted_once_landed(
    probe, required, tmp_path
):
    """A clone deleted to be cloned again (an invalid repository, say), or a
    remote that is down, must not take a Ready worker out of service."""
    required(_URL)
    clone = _landed(tmp_path, _id(_URL))
    assert probe().status_code == 200

    shutil.rmtree(clone)
    assert probe().status_code == 200


def test_healthcheck_ignores_clones_with_no_required_repos(probe):
    assert probe().json() == {"status": "ok"}


def test_healthcheck_ignores_required_repos_with_scopes_off(
    probe, required, gauges, monkeypatch
):
    required(_URL)
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    assert probe().json() == {"status": "ok"}
    assert not [
        n for n, _, _ in gauges if n == "opal_server.scopes.ready_clones_missing"
    ]


def test_the_answer_never_carries_a_url(probe, required):
    url = "https://user:s3cr3t-token@git.example/private.git"
    required(url)
    body = probe().text
    assert "s3cr3t" not in body and "git.example" not in body
    assert _missing(probe(), [_id(url)]) == 1


def test_the_answer_names_no_clone_of_a_source_with_credentials(
    probe, required, tmp_path
):
    """/healthcheck answers anyone. The id of a clone of a source with
    credentials is a hash of the URL and of them (a password's stretched): in
    the body it would let a caller who knows the URL test guesses offline. The
    body gives the number of missing clones alone.

    Mutation: answering the ids, as the body did, fails here.
    """
    required(_URL)
    scope = _scope_with_a_token("a", _URL)
    sid = GitPolicyFetcher.source_id(scope.policy)
    required_clones.note_stored_sources([(scope, sid)])

    response = probe()

    assert response.status_code == 503
    assert response.json() == {
        "status": "error",
        "scopes": "clones missing",
        "missing": 1,
    }
    assert _missing(response, [sid] + [_id(_URL)]) == 1


def test_the_missing_clones_are_logged_once_each_per_process(
    probe, required, tmp_path, warned
):
    """The log names the missing clones, as their directories on disk do:

    once per clone per process, not at every probe.
    """
    required(_URL, _OTHER)
    for _ in range(3):
        probe()
    _landed(tmp_path, _id(_URL))
    probe()

    lines = [
        r["message"]
        for r in warned
        if "Readiness waits for the required" in r["message"]
    ]
    assert len(lines) == 1, lines
    assert all(sid in lines[0] for sid in [_id(_URL)] + [_id(_OTHER)])


def test_a_clone_missing_later_is_logged_on_its_own(probe, required, warned):
    required(_URL)
    probe()
    required(_URL, _OTHER)
    probe()
    probe()

    lines = [
        r["message"]
        for r in warned
        if "Readiness waits for the required" in r["message"]
    ]
    assert len(lines) == 2, lines
    assert _id(_URL) in lines[0] and _id(_OTHER) not in lines[0]
    assert _id(_OTHER) in lines[1] and _id(_URL) not in lines[1]


def test_live_stays_200_while_readiness_waits_for_clones(probe, required):
    """A liveness probe that failed on a missing clone would restart the pod
    while the clone is still cloning, and again after every restart."""
    required(_URL)
    assert probe().status_code == 503
    client = TestClient(probe.server.app)
    assert client.get("/healthz/live").status_code == 200


def test_broadcaster_503_still_wins(probe, required):
    required(_URL)
    broadcaster = ReconnectingBroadcaster(
        "memory://", notifier=probe.server.pubsub.notifier, channel="test"
    )
    broadcaster._listen_count = 1
    broadcaster._subscription_task = None
    probe.server.pubsub.broadcaster = broadcaster

    response = probe()
    assert response.status_code == 503
    assert response.json() == {"status": "error", "broadcaster": "unhealthy"}


def test_ready_clones_missing_gauge_counts_the_missing_clones(
    probe, required, gauges, tmp_path
):
    required(_URL, _OTHER)
    _landed(tmp_path, _id(_URL))
    probe()
    _landed(tmp_path, _id(_OTHER))
    probe()

    readings = [
        (v, t) for n, v, t in gauges if n == "opal_server.scopes.ready_clones_missing"
    ]
    assert readings == [(1, {"pid": str(os.getpid())}), (0, {"pid": str(os.getpid())})]


def test_no_gauge_without_required_repos(probe, gauges):
    probe()
    assert not [
        n for n, _, _ in gauges if n == "opal_server.scopes.ready_clones_missing"
    ]


# --- the latch ----------------------------------------------------------------------


def test_the_latch_reads_disk_only_for_clones_it_has_not_seen_landed(
    required, tmp_path, monkeypatch
):
    required(_URL, _OTHER)
    latch = RequiredClonesLatch()
    _landed(tmp_path, _id(_URL))
    assert latch.missing(tmp_path) == [_id(_OTHER)]

    read = []
    real = readiness_module.clone_landed
    monkeypatch.setattr(
        readiness_module, "clone_landed", lambda d: read.append(d) or real(d)
    )
    assert latch.missing(tmp_path) == [_id(_OTHER)]
    assert read == [_git_dir(tmp_path, _id(_OTHER))]


def test_the_latch_logs_each_clone_it_sees_landed_once(required, tmp_path, infos):
    required(_URL)
    latch = RequiredClonesLatch()
    latch.missing(tmp_path)
    _landed(tmp_path, _id(_URL))
    latch.missing(tmp_path)
    latch.missing(tmp_path)

    landed = [m for m in infos if _id(_URL) in m]
    assert len(landed) == 1 and "readiness" in landed[0]


def _scope_with_a_token(scope_id: str, url: str, token: str = "t" * 40) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch="main",
            auth=GitHubTokenAuthData(auth_type="github_token", token=token),
        ),
    )


def _with_ids(*scopes: Scope) -> List[Tuple[Scope, str]]:
    """``scopes``, each with its source id, as a sync pass gives them to the
    latch."""
    return [(scope, GitPolicyFetcher.source_id(scope.policy)) for scope in scopes]


def test_a_ready_server_stays_ready_when_a_scope_with_other_credentials_is_stored(
    probe, required, tmp_path
):
    """A scope stored on a required URL with credentials of its own has a clone
    of its own, made in the leader's next pass. Its clone never landing
    (credentials that are wrong or revoked, a refused size) must not take a
    Ready leader out of service: the repository has a clone that landed.

    Mutation: waiting again for every clone the last pass named answers 503
    here.
    """
    required(_URL)
    first = _scope_with_a_token("a", _URL)
    required_clones.note_stored_sources(_with_ids(first))
    _landed(tmp_path, GitPolicyFetcher.source_id(first.policy))
    assert probe().status_code == 200

    second = _scope_with_a_token("b", _URL, token="u" * 40)
    required_clones.note_stored_sources(_with_ids(first, second))

    assert probe().status_code == 200
    assert required_clones.missing(tmp_path) == []


def test_one_landed_clone_of_a_required_url_is_enough_for_a_new_server(
    required, tmp_path
):
    """A new server whose preload read two scopes on a required URL with other
    credentials: once one of their clones has landed, the other one never
    landing does not keep the server from starting. Until one has landed,
    the log names both.

    Mutation: waiting for every clone the pass named keeps the second missing
    for the life of the process.
    """
    required(_URL, _OTHER)
    scopes = _with_ids(
        _scope_with_a_token("a", _URL), _scope_with_a_token("b", _URL, token="u" * 40)
    )
    (_, first), (_, second) = scopes
    latch = RequiredClonesLatch()
    latch.note_stored_sources(scopes)
    assert latch.missing(tmp_path) == [first, second, _id(_OTHER)]

    _mid_clone(tmp_path, first)
    _landed(tmp_path, second)
    assert latch.missing(tmp_path) == [_id(_OTHER)]


def test_a_worker_that_ran_no_pass_counts_the_clone_a_rotated_token_made(
    required, tmp_path
):
    """A worker that is not the leader runs no sync pass: the clones it knows
    the scopes use are the preload's. A clone of the URL made since, for a
    token rotated after the preload's clone failed, is found by its remote
    and counts once it has landed, with no pass in this process.

    Mutation: waiting only for the clones the preload named keeps the old
    clone missing for the life of the worker.
    """
    required(_URL)
    preloaded = _with_ids(_scope_with_a_token("a", _URL))
    old_sid = preloaded[0][1]
    new_sid = GitPolicyFetcher.source_id(
        _scope_with_a_token("a", _URL, token="u" * 40).policy
    )
    latch = RequiredClonesLatch()
    latch.note_stored_sources(preloaded)
    assert latch.missing(tmp_path) == [old_sid]

    new_clone = _cloned_from(tmp_path, new_sid, _URL, landed=False)
    assert latch.missing(tmp_path) == [old_sid]

    pygit2.Config(str(new_clone / ".git" / "config"))["opal.cloned"] = True
    assert latch.missing(tmp_path) == []


def test_a_rotated_token_after_the_clone_landed_keeps_the_worker_ready(
    required, tmp_path
):
    """The leader's clone landed and the latch saw it; the token was then
    rotated and the orphan sweep removed the old clone. A pass naming only
    the new clone, still being made, does not take the worker out of
    service.

    Mutation: forgetting a landed clone once no stored scope uses it answers
    the new clone missing here.
    """
    required(_URL)
    old = _with_ids(_scope_with_a_token("a", _URL))
    new = _with_ids(_scope_with_a_token("a", _URL, token="u" * 40))
    latch = RequiredClonesLatch()
    latch.note_stored_sources(old)
    clone = _landed(tmp_path, old[0][1])
    assert latch.missing(tmp_path) == []

    shutil.rmtree(clone)
    latch.note_stored_sources(new)
    _cloned_from(tmp_path, new[0][1], _URL, landed=False)
    assert latch.missing(tmp_path) == []


def test_the_latch_waits_for_the_clone_a_scope_with_credentials_uses(
    required, tmp_path
):
    """Sources on one URL with other credentials have clones of their own
    (SCOPES_GIT_CLONE_PER_CREDENTIALS), which the URL alone does not name: the
    latch names and waits for the clones the stored scopes use, as a sync
    pass told it.

    Mutation: waiting for the URL's own clone alone, which nothing makes,
    keeps the URL missing once the scope's clone has landed, and fails here.
    """
    required(_URL, _OTHER)
    scope = _scope_with_a_token("a", _URL)
    sid = GitPolicyFetcher.source_id(scope.policy)
    assert sid not in [_id(_URL)]
    latch = RequiredClonesLatch()
    latch.note_stored_sources([(scope, sid)])
    assert latch.missing(tmp_path) == [sid] + [_id(_OTHER)]

    _landed(tmp_path, sid)
    assert latch.missing(tmp_path) == [_id(_OTHER)]


def _cloned_from(base: Path, source_id: str, url: str, *, landed: bool) -> Path:
    """A clone directory whose remote "origin" is ``url``, landed or still
    being written."""
    clone = (_landed if landed else _mid_clone)(base, source_id)
    pygit2.Repository(str(clone)).remotes.create("origin", url)
    return clone


def test_a_worker_that_ran_no_pass_since_a_scope_was_stored_finds_its_clone_by_its_remote(
    required, tmp_path
):
    """A scope with credentials on a required URL stored after this process's
    last sync pass (a worker that is not the leader runs none, and the
    leader's next may be a poll interval away): its clone is named by a hash
    of the URL and the credentials, which the latch does not know. It waits
    for the clone on disk whose remote is the URL, whichever worker made it,
    not for the URL's own clone, which nothing makes.

    Mutation: waiting for the URL's own clone alone keeps it missing for the
    life of the process, and fails here.
    """
    required(_URL, _OTHER)
    scope = _scope_with_a_token("a", _URL)
    sid = GitPolicyFetcher.source_id(scope.policy)
    latch = RequiredClonesLatch()
    assert latch.missing(tmp_path) == [_id(_URL)] + [_id(_OTHER)]

    # A clone being made beside its place, and a clone of another URL: none.
    _cloned_from(tmp_path, f".{sid}.clone-x1", _URL, landed=True)
    _cloned_from(
        tmp_path, "e" * 64 + "-0", _OTHER.replace("other", "third"), landed=True
    )
    assert latch.missing(tmp_path) == [_id(_URL)] + [_id(_OTHER)]

    _cloned_from(tmp_path, sid, _URL, landed=False)
    assert latch.missing(tmp_path) == [sid] + [_id(_OTHER)]

    pygit2.Config(str(_git_dir(tmp_path, sid) / "config"))["opal.cloned"] = True
    assert latch.missing(tmp_path) == [_id(_OTHER)]


def _counted_scans(monkeypatch) -> List[Path]:
    """Every scan of git_sources clones_on_disk_of makes, by its directory."""
    scans: List[Path] = []
    scan = readiness_module.clones_on_disk_of

    def _counting(clones: Path, url: str) -> List[str]:
        scans.append(clones)
        return scan(clones, url)

    monkeypatch.setattr(readiness_module, "clones_on_disk_of", _counting)
    return scans


def _settled(clones: Path) -> None:
    """git_sources' mtime an hour back: no change in it for a while."""
    stamp = time.time_ns() - 3600 * 10**9
    os.utime(clones, ns=(stamp, stamp))


def test_probes_scan_git_sources_once_until_it_changes(required, tmp_path, monkeypatch):
    """A required URL no stored scope uses and no clone on disk has (a
    misconfiguration, which the sync passes warn about): each worker reads
    every clone's config once, not at every probe. A clone renamed into place,
    which changes git_sources' mtime, is found at the next probe.

    Mutation: scanning at every probe fails the count here.
    """
    required(_URL)
    scans = _counted_scans(monkeypatch)
    clones = tmp_path / "git_sources"
    _cloned_from(tmp_path, "e" * 64 + "-0", _OTHER, landed=True)
    latch = RequiredClonesLatch()
    # Changed just now: a file system dates changes in coarse ticks, and a
    # clone made in place writes its remote right after its directory.
    for _ in range(2):
        assert latch.missing(tmp_path) == [_id(_URL)]
    assert len(scans) == 2

    _settled(clones)
    for _ in range(5):
        assert latch.missing(tmp_path) == [_id(_URL)]
    assert len(scans) == 3

    scope = _scope_with_a_token("a", _URL)
    sid = GitPolicyFetcher.source_id(scope.policy)
    made = _cloned_from(tmp_path / "beside", sid, _URL, landed=True)
    made.rename(clones / sid)
    assert latch.missing(tmp_path) == []
    assert len(scans) == 4
    _settled(clones)
    latch.missing(tmp_path)
    assert len(scans) == 4


# A git_sources mtime, in nanoseconds since the epoch.
_STAMP = 1_700_000_000_000_000_000


@pytest.mark.parametrize(
    "stamp, now, scans",
    [
        (_STAMP, _STAMP + 2_000_000_000, 1),
        (_STAMP, _STAMP + 1_999_999_999, 2),
        (10**9, _STAMP, 1),
    ],
    ids=["two-seconds-old", "a-nanosecond-younger", "dated-at-the-epoch"],
)
def test_a_scan_is_kept_once_git_sources_is_two_seconds_old(
    required, tmp_path, monkeypatch, stamp, now, scans
):
    """A scan of git_sources is kept, until its mtime changes, only once that
    mtime is two seconds old or more: one a nanosecond younger is read again
    at the next probe. An mtime a second after the epoch, as a file system
    restored with normalized timestamps dates its files, is old enough.

    Mutation: a window shorter or longer by a nanosecond, or an age worked
    out by anything but subtracting the mtime from the clock, fails here.
    """
    required(_URL)
    counted = _counted_scans(monkeypatch)
    _cloned_from(tmp_path, "e" * 64 + "-0", _OTHER, landed=True)
    os.utime(tmp_path / "git_sources", ns=(stamp, stamp))
    monkeypatch.setattr(readiness_module, "time", SimpleNamespace(time_ns=lambda: now))
    latch = RequiredClonesLatch()

    for _ in range(2):
        assert latch.missing(tmp_path) == [_id(_URL)]
    assert len(counted) == scans


def test_a_symlink_in_git_sources_is_no_clone(required, tmp_path):
    """git_sources is read without following symlinks, as the orphan sweep
    reads it: a link there to a landed clone of the URL is not one of its
    clones, and readiness waits for the URL's own.

    Mutation: following the link takes it for a landed clone, answers that
    none is missing, and fails here.
    """
    required(_URL)
    target = _cloned_from(tmp_path / "elsewhere", "f" * 64 + "-0", _URL, landed=True)
    (tmp_path / "git_sources").mkdir()
    (tmp_path / "git_sources" / target.name).symlink_to(target)

    assert RequiredClonesLatch().missing(tmp_path) == [_id(_URL)]


def test_scopes_that_share_a_clone_name_it_once(required):
    """Two stored scopes on a required URL with the same credentials use one
    clone: it is named once, for the latch and the orphan sweep alike."""
    required(_URL)
    scopes = [_scope_with_a_token(scope_id, _URL) for scope_id in ("a", "b")]

    named = required_source_ids(
        (scope, GitPolicyFetcher.source_id(scope.policy)) for scope in scopes
    )

    assert named == {_URL: [GitPolicyFetcher.source_id(scopes[0].policy)]}


def test_a_found_clone_removed_before_it_landed_stops_counting(required, tmp_path):
    required(_URL)
    scope = _scope_with_a_token("a", _URL)
    sid = GitPolicyFetcher.source_id(scope.policy)
    clone = _cloned_from(tmp_path, sid, _URL, landed=False)
    latch = RequiredClonesLatch()
    assert latch.missing(tmp_path) == [sid]

    shutil.rmtree(clone)
    assert latch.missing(tmp_path) == [_id(_URL)]


def test_a_found_clone_that_landed_counts_after_it_is_removed(required, tmp_path):
    """Once a worker has seen a required clone landed it does not look again:
    deleting it (to clone it again) does not fail readiness."""
    required(_URL)
    scope = _scope_with_a_token("a", _URL)
    sid = GitPolicyFetcher.source_id(scope.policy)
    clone = _cloned_from(tmp_path, sid, _URL, landed=True)
    latch = RequiredClonesLatch()
    assert latch.missing(tmp_path) == []

    shutil.rmtree(clone)
    assert latch.missing(tmp_path) == []


def test_a_required_url_with_a_credential_finds_the_clone_that_keeps_it_without(
    required, tmp_path
):
    """A clone keeps its remote's URL without the password or token in it
    (stored_remote_url), so a required URL written with one finds its clone
    by that."""
    written = "https://user:secret@git.example/policy.git"
    required(written)
    _cloned_from(tmp_path, "d" * 64 + "-0", _URL, landed=True)
    assert RequiredClonesLatch().missing(tmp_path) == []


def test_the_urls_own_clone_on_disk_is_named_until_a_clone_of_the_url_lands(
    required, tmp_path
):
    """A source without credentials on the URL uses the URL's own clone: while
    it is on disk, landed or not (here an earlier release's clone just
    started, its remote not written yet), it is the clone the log names. A
    clone of the URL with credentials that lands is enough all the same."""
    required(_URL)
    _mid_clone(tmp_path, _id(_URL))
    other = _cloned_from(tmp_path, "f" * 64 + "-0", _URL, landed=False)
    latch = RequiredClonesLatch()
    assert latch.missing(tmp_path) == [_id(_URL)]

    pygit2.Config(str(other / ".git" / "config"))["opal.cloned"] = True
    assert latch.missing(tmp_path) == []


@pytest.mark.asyncio
async def test_a_sync_pass_tells_the_latch_the_stored_scopes_clones(
    required, tmp_path, monkeypatch
):
    required(_URL)
    scopes = [_scope_with_a_token("a", _URL), _scope("b", _URL), _scope("c", _OTHER)]

    class _Store:
        async def all(self):
            return scopes

    async def _no_sync(self, *args, **kwargs):
        return None

    monkeypatch.setattr(ScopesService, "sync_scope", _no_sync)
    service = ScopesService(base_dir=tmp_path, scopes=_Store(), pubsub_endpoint=None)
    await service.sync_scopes(notify_on_changes=False, run_due_repacks=False)

    expected = [GitPolicyFetcher.source_id(s.policy) for s in scopes[:2]]
    assert expected[1] == _id(_URL)
    assert required_clones.missing(tmp_path) == expected


def test_the_latch_requires_nothing_with_scopes_off(required, monkeypatch, tmp_path):
    required(_URL)
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    assert RequiredClonesLatch().missing(tmp_path) == []


def test_a_forked_worker_inherits_the_latch(tmp_path):
    """gunicorn forks each worker from the master: a worker forked after the
    preload saw a clone landed starts Ready, even while the leader deletes
    that clone to clone it again."""
    script = textwrap.dedent(
        """
        import os, shutil, sys
        from pathlib import Path
        from opal_server.config import opal_server_config as config
        config.SCOPES = True
        config.SCOPES_READY_REQUIRED_REPOS = [sys.argv[2]]
        from opal_server.scopes.readiness import required_clones
        base = Path(sys.argv[1])
        assert required_clones.missing(base) == [], "the clone has not landed"
        shutil.rmtree(base / "git_sources")
        pid = os.fork()
        if pid == 0:
            os._exit(0 if required_clones.missing(base) == [] else 3)
        _, status = os.waitpid(pid, 0)
        print("child", os.waitstatus_to_exitcode(status))
        print("fresh", len(type(required_clones)().missing(base)))
        """
    )
    _landed(tmp_path, _id(_URL))
    out = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), _URL],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["child", "0", "fresh", "1"], out.stdout


# --- the setting ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        ["[git@github.com:org/policy.git]"],
        ["[git@github.com:org/a.git", "https://h.example/b.git]"],
        ["https://h.example/a.git", "[git@github.com:org/b.git"],
        ["git@github.com:org/a.git", "https://h.example/b.git]"],
        [""],
        ["  "],
    ],
    ids=["json-list", "json-list-of-two", "opening", "closing", "empty", "blank"],
)
def test_a_setting_that_cannot_name_a_repository_stops_a_scopes_server(
    monkeypatch, value
):
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", value)
    with pytest.raises(ValueError, match="OPAL_SCOPES_READY_REQUIRED_REPOS") as e:
        validate_required_repos()
    assert "github.com" not in str(e.value) and "h.example" not in str(e.value)


def test_the_server_refuses_to_start_on_such_a_setting(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", ["[x.git]"])
    with pytest.raises(ValueError, match="comma-separated"):
        OpalServer(
            init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False
        )


def test_the_setting_is_not_checked_with_scopes_off(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", ["[x.git]"])
    validate_required_repos()


def test_urls_of_every_written_form_pass(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(
        opal_server_config,
        "SCOPES_READY_REQUIRED_REPOS",
        [
            "https://github.com/org/policy.git",
            "git@github.com:org/policy.git",
            "ssh://git@[::1]:2222/org/policy.git",
            "file:///srv/git/policy.git",
            "/srv/git/policy.git",
        ],
    )
    validate_required_repos()


@pytest.mark.parametrize("urls", [[_URL], []], ids=["required", "nothing-required"])
def test_required_repos_pass_the_start_check(required, urls):
    required(*urls)
    validate_required_repos()


def _as_read(monkeypatch, raw: str) -> None:
    """Set the setting as the server reads it from the environment."""
    from opal_server.config import OpalServerConfig

    monkeypatch.setenv("OPAL_SCOPES_READY_REQUIRED_REPOS", raw)
    monkeypatch.setattr(
        opal_server_config,
        "SCOPES_READY_REQUIRED_REPOS",
        OpalServerConfig(prefix="OPAL_").SCOPES_READY_REQUIRED_REPOS,
    )


@pytest.mark.parametrize(
    "raw",
    [
        "git@git.example:org/a.git, https://x:p#s3cr3t@h.example/b.git",
        '"https://h.example/a.git"',
        "https://h.example/a\\b.git",
        "https://h.example/a#x.git, https://h.example/b.git",
        "https://h.example/a.git, #https://h.example/b.git",
        "https://h.example/a.git,#https://h.example/b.git",
    ],
    ids=[
        "hash-starts-a-comment",
        "quotes-removed",
        "backslash-removed",
        "hash-drops-later-entries",
        "hash-blanks-an-entry",
        "hash-drops-the-last-entry",
    ],
)
def test_an_entry_the_list_parser_changed_stops_a_scopes_server(monkeypatch, raw):
    """The list is read through shlex: what it hands over is not the URL the
    value writes, so it would name a clone nothing makes."""
    _as_read(monkeypatch, raw)
    assert opal_server_config.SCOPES_READY_REQUIRED_REPOS != [
        part.strip() for part in raw.split(",")
    ]
    with pytest.raises(ValueError, match="OPAL_SCOPES_READY_REQUIRED_REPOS") as e:
        validate_required_repos()
    assert "h.example" not in str(e.value) and "s3cr3t" not in str(e.value)
    assert "#" in str(e.value)


@pytest.mark.parametrize(
    "raw, expected",
    [(f" {_URL} ,{_OTHER} ", [_URL, _OTHER]), ("", [])],
    ids=["two-urls", "empty"],
)
def test_a_plain_value_read_from_the_environment_passes(monkeypatch, raw, expected):
    _as_read(monkeypatch, raw)
    assert opal_server_config.SCOPES_READY_REQUIRED_REPOS == expected
    validate_required_repos()


@pytest.mark.parametrize(
    "urls",
    [
        [_URL, _OTHER],
        ["https://x:p#s3cr3t@h.example/a.git", 'https://h.example/a"b\\c.git'],
    ],
    ids=["two-urls", "hash-quote-and-backslash-kept"],
)
def test_a_json_array_read_from_the_environment_passes_as_written(monkeypatch, urls):
    """A JSON array is read as its strings, not like a shell word list, so a
    URL in it keeps a #, a quote or a backslash."""
    _as_read(monkeypatch, json.dumps(urls))
    assert opal_server_config.SCOPES_READY_REQUIRED_REPOS == urls
    validate_required_repos()


@pytest.mark.parametrize(
    "raw, position",
    [(f"{_URL},", 2), (f"{_URL}, ", 2), (f"{_URL},,{_OTHER}", 2), ("   ", 1)],
    ids=["trailing-comma", "trailing-comma-space", "two-commas", "spaces"],
)
def test_a_blank_entry_read_from_the_environment_stops_a_scopes_server(
    monkeypatch, raw, position
):
    """Read as is, a blank entry names the clone of an empty URL, which nothing
    makes; the list parser keeps some blanks and drops others."""
    _as_read(monkeypatch, raw)
    with pytest.raises(ValueError, match=f"entry {position} is blank"):
        validate_required_repos()


def test_a_value_set_other_than_from_the_environment_is_checked_as_set(
    monkeypatch,
):
    """A value given another way (a command-line option, say) is not the
    environment's text, which then says nothing about it."""
    monkeypatch.setenv("OPAL_SCOPES_READY_REQUIRED_REPOS", "https://h.example/a#b.git")
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_URL])
    validate_required_repos()


def test_the_setting_reads_a_comma_separated_list(monkeypatch):
    from opal_server.config import OpalServerConfig

    monkeypatch.setenv("OPAL_SCOPES_READY_REQUIRED_REPOS", f"{_URL}, {_OTHER}")
    assert OpalServerConfig(prefix="OPAL_").SCOPES_READY_REQUIRED_REPOS == [
        _URL,
        _OTHER,
    ]


def test_the_setting_is_sensitive():
    from opal_server.config import OpalServerConfig

    entry = OpalServerConfig(prefix="OPAL_").entries["SCOPES_READY_REQUIRED_REPOS"]
    assert entry.sensitive


# --- a required URL no stored scope uses -------------------------------------------------


def _scope(scope_id: str, url: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
        ),
    )


@pytest.fixture
def warned():
    """The records logged at WARNING or above while the test runs."""
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    yield records
    logger.remove(sink)


def _unmatched(records) -> List[str]:
    return [
        r["message"]
        for r in records
        if "no stored scope's policy source" in r["message"]
    ]


def test_a_required_url_no_stored_scope_uses_is_warned_about_once(required, warned):
    """A URL written unlike the scopes' (a typo, a missing .git) hashes to a
    clone nothing makes: readiness would wait for it with nothing said."""
    required(_URL, _OTHER)
    scopes = [_scope("a", _OTHER), _scope("b", _OTHER)]
    warn_unmatched_required_repos(scopes)
    warn_unmatched_required_repos(scopes)

    messages = _unmatched(warned)
    assert len(messages) == 1, messages
    assert _URL in messages[0] and _OTHER not in messages[0]
    assert "stored scopes: 2" in messages[0]
    assert "/healthcheck stays 503 until a stored scope uses that URL" in messages[0]


def test_each_required_url_is_warned_about_on_its_own(required, warned):
    required(_URL, _OTHER)
    warn_unmatched_required_repos([])
    messages = _unmatched(warned)
    assert len(messages) == 2
    assert all("stored scopes: 0" in m for m in messages)


def test_each_process_warns_on_its_own(required, warned, monkeypatch):
    """The gunicorn master's preload and the leader worker forked from it each
    log it once."""
    required(_URL)
    warn_unmatched_required_repos([])
    monkeypatch.setattr(readiness_module.os, "getpid", lambda: 1)
    warn_unmatched_required_repos([])
    warn_unmatched_required_repos([])
    assert len(_unmatched(warned)) == 2


def test_no_warning_when_every_required_url_is_a_stored_scopes(required, warned):
    required(_URL)
    warn_unmatched_required_repos([_scope("a", _URL), _scope("b", _OTHER)])
    assert _unmatched(warned) == []


def test_no_warning_without_required_urls(warned):
    warn_unmatched_required_repos([])
    assert _unmatched(warned) == []


def test_a_credential_in_a_required_url_never_reaches_the_log(required, warned):
    url = "https://user:s3cr3t-pass@git.example/private.git?private_token=t0ken-zz"
    required(url)
    warn_unmatched_required_repos([_scope("a", _OTHER)])

    assert _unmatched(warned), "nothing was logged"
    logged = repr([(r["message"], r["extra"]) for r in warned])
    assert "s3cr3t" not in logged and "t0ken" not in logged
    assert redact_url(url) in _unmatched(warned)[0]


def test_the_warning_masks_the_url_without_the_log_scrubber(required, monkeypatch):
    """configure_logs() also scrubs every record; the warning must not rely on
    a scrubber some other setup may not install."""
    url = "https://user:s3cr3t-pass@git.example/private.git?private_token=t0ken-zz"
    required(url)
    calls = []

    class _Logger:
        def warning(self, message, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(readiness_module, "logger", _Logger())
    warn_unmatched_required_repos([])

    assert calls == [{"url": redact_url(url), "count": 0}]
    assert "s3cr3t" not in repr(calls) and "t0ken" not in repr(calls)


class _Store:
    def __init__(self, scopes):
        self._scopes = scopes

    async def all(self):
        return self._scopes


@pytest.mark.asyncio
async def test_a_sync_pass_warns_from_the_scopes_it_read(required, warned, tmp_path):
    """Every pass, the leader's and the pre-fork preload's, goes through
    ScopesService.sync_scopes."""
    required(_URL)
    service = ScopesService(base_dir=tmp_path, scopes=_Store([]), pubsub_endpoint=None)
    await service.sync_scopes(notify_on_changes=False)

    messages = _unmatched(warned)
    assert len(messages) == 1 and "stored scopes: 0" in messages[0]


# --- the preload ----------------------------------------------------------------------


@pytest.fixture
def preload(monkeypatch, preload_sandbox, no_redis):
    """preload_scopes with the scope sync stubbed out: ``on_sync`` runs in its
    place."""
    calls = {"on_sync": lambda: None}

    class _Service:
        def __init__(self, *a, **k):
            pass

        async def sync_scopes(self, *a, **k):
            calls["on_sync"]()

    monkeypatch.setattr(task_module, "ScopesService", _Service)
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)
    monkeypatch.setattr(task_module, "drain_git_ops", lambda timeout: True)
    monkeypatch.setattr(task_module, "shutdown_git_executor", lambda: None)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    return calls


def test_the_preload_records_the_clones_it_saw_landed(preload, required, tmp_path):
    """What the gunicorn master's latch holds is what each worker forked from
    it starts with."""
    required(_URL, _OTHER)
    preload["on_sync"] = lambda: _landed(tmp_path, _id(_URL))
    task_module.ScopesPolicyWatcherTask.preload_scopes()
    shutil.rmtree(tmp_path / "git_sources")
    assert required_clones.missing(tmp_path) == [_id(_OTHER)]


def test_the_preload_warns_about_the_required_clones_it_did_not_land(preload, required):
    messages = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        required(_URL)
        task_module.ScopesPolicyWatcherTask.preload_scopes()
    finally:
        logger.remove(sink)
    assert [m for m in messages if _id(_URL) in m and "readiness" in m]


def test_the_preload_refuses_such_a_setting_before_any_clone(preload, monkeypatch):
    synced = []
    preload["on_sync"] = lambda: synced.append(1)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", ["[x.git]"])
    with pytest.raises(ValueError, match="OPAL_SCOPES_READY_REQUIRED_REPOS"):
        task_module.ScopesPolicyWatcherTask.preload_scopes()
    assert synced == []


def test_the_preload_warns_about_a_required_url_no_stored_scope_uses(
    preload_sandbox, no_redis, required, warned, monkeypatch
):
    """Through the preload's own sync pass (no scopes stored, so no git)."""
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)
    required(_URL)
    task_module.ScopesPolicyWatcherTask.preload_scopes()
    messages = _unmatched(warned)
    assert len(messages) == 1 and _URL in messages[0]


# --- end to end, through real clones ---------------------------------------------------


class _Recorder(PolicyFetcherCallbacks):
    async def on_update(self, old_head, head):
        pass


@pytest.mark.asyncio
async def test_readiness_follows_a_real_clone_and_never_counts_it_mid_clone(
    probe, required, tmp_path, monkeypatch, git_http, make_origin
):
    """Polled while a real clone stalls mid-pack (git writes it beside its
    path), then after a clone that landed."""
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0)
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": b"x" * (512 * 1024)})
    url = git_http.url("repo.git")
    required(url)
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData(auth_type="none")
    )

    def _sync():
        fetcher = GitPolicyFetcher(tmp_path, "scope-1", source, callbacks=_Recorder())
        return fetcher.fetch_and_notify_on_changes(force_fetch=True)

    git_http.stall_after = 1024
    stalled_sync = asyncio.create_task(_sync())
    for _ in range(500):
        if git_http.stalled.is_set():
            break
        await asyncio.sleep(0.01)
    assert git_http.stalled.is_set(), "the clone never reached the server"
    mid_clone = [(await asyncio.to_thread(probe)).status_code for _ in range(3)]
    git_http.stall_after = None
    git_http.release.set()
    await asyncio.wait_for(stalled_sync, 30)
    git_http.release.clear()
    await asyncio.wait_for(_sync(), 30)
    landed = await asyncio.to_thread(probe)

    assert mid_clone == [503, 503, 503]
    assert landed.status_code == 200, landed.text
