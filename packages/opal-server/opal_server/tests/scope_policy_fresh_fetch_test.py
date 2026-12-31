"""A bundle request with no base_hash fetches the scope's branch before it is served.

That is a request from a client that holds no policy yet, on the git command
line only.

A git command-line fetch asks only for the branches its syncs need, so a
server that missed a scope's refresh is not caught up by the fetches of
other scopes. A client starting from nothing would get that server's old
head. Now such a request asks every server for a forced sync of the
scope (the message a refresh sends), and waits up to
OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS for this server's fetch,
read from the clone's fetch marks. A worker asks at most once per clone
and branch per wait: the requests within the wait of its sync request,
for whichever scope on the branch, take that sync's fetch, even one that
has ended. With a wait of 0 a request asks and does not wait. A fetch
that fails or runs past the wait serves what the clone holds; a branch
the clone does not have then is a 503, and one the remote does not have
after a fetch that succeeded the 409.

Real clones of a local origin served over HTTP (conftest's git_http);
the leader is this test, which runs the sync a published request asks
for, or writes the marks itself. A request that a fetch answers waits on
the machine's clock, up to _WAIT, which no fetch here takes; how long one
that no fetch answers was held is read on ``idle_clock`` (_get_held).
"""

import asyncio
import contextlib
import datetime as dt
import math
import os
import shutil
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Hashable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never, TypedDict, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_cli, git_fetcher
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    GitPolicyFetcher,
    fetch_mark_after,
)
from opal_server.scopes import api as scopes_api
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests import git_host_share_test as host_share
from opal_server.tests import scope_policy_clone_wait_test as clone_wait
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import remote_refs
from opal_server.tests.git_host_share_test import _hang, _Release
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import ScopeStore as _Scopes
from opal_server.tests.scope_policy_clone_wait_test import idle_clock, until
from starlette.requests import Request

if TYPE_CHECKING:
    from loguru import Record


# Fixtures of other modules, which the tests here take by name.
on_idle_clock = clone_wait.on_idle_clock
releases = host_share.releases

_METRIC = "opal_server.scopes.policy_fresh_fetch"
_SECONDS_METRIC = "opal_server.scopes.policy_fresh_fetch_seconds"
_SYNC = {"scope_id": "live", "force_fetch": True, "honor_backoff": True}
_REFUSED_METRIC = "opal_server.scopes.git_ops_refused"
# SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS here: far longer than a fetch takes, so
# a request that ends with any outcome but "timeout" did not wait it out.
_WAIT = 40.0

type _Tags = dict[str, str] | None
type _OnPublish = Callable[[dict[str, Any]], Awaitable[None]]


class Emitted(TypedDict):
    """The metrics a test's code counted and gauged, by the facade's call."""

    increment: list[tuple[str, _Tags]]
    gauge: list[tuple[str, float, _Tags]]


def _now() -> dt.datetime:
    """The time now in UTC, as the fetcher records times, for a sync's req_time."""
    return dt.datetime.now(dt.UTC)


class _Leader:
    """The pub/sub endpoint the route publishes to, standing in for every server's leader.

    Each sync request published runs ``on_publish`` (in a task of its own, as
    the watcher's trigger does).
    """

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []
        # The notes of refused scopes (scopes/refused.py).
        self.refused: list[dict[str, Any]] = []
        self.on_publish: _OnPublish | None = None
        self.fail = False
        # A publish ends once this is set.
        self.reachable = asyncio.Event()
        self.reachable.set()
        self.tasks: list[asyncio.Future[None]] = []

    async def publish(self, topics: list[str] | str, data: dict[str, Any] | None = None) -> None:
        await self.reachable.wait()
        if self.fail:
            msg = "broadcaster down"
            raise ConnectionError(msg)
        if topics == opal_server_config.SCOPES_REFUSED_TOPIC:
            assert data is not None, "a note published without its data"
            self.refused.append(data)
        if topics == opal_server_config.POLICY_REPO_WEBHOOK_TOPIC:
            assert data is not None, "a sync request published without its data"
            self.published.append(data)
            if self.on_publish is not None:
                self.tasks.append(asyncio.ensure_future(self.on_publish(data)))


class _Bed:
    def __init__(self, tmp_path: Path, url: str, branch: str) -> None:
        self.scope = Scope(
            scope_id="live",
            policy=GitPolicyScopeSource(
                source_type="git", url=url, branch=branch, auth=NoAuthData()
            ),
        )
        self.leader = _Leader()
        leader = cast(PubSubEndpoint, self.leader)
        self.service = ScopesService(
            base_dir=tmp_path,
            scopes=cast(ScopeRepository, _Scopes([self.scope])),
            pubsub_endpoint=leader,
        )
        self.app = FastAPI()
        self.app.include_router(
            init_scope_router(
                cast(ScopeRepository, _Scopes([self.scope])),
                cast(JWTAuthenticator, _Authenticator()),
                leader,
                self.service,
            ),
            prefix="/scopes",
        )
        self.clone = GitPolicyFetcher.repo_clone_path(tmp_path, self.scope.policy)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    def sync_after(self, delay: float) -> _OnPublish:
        """A leader that runs the sync asked for ``delay`` seconds later."""

        async def run(data: dict[str, Any]) -> None:
            await asyncio.sleep(delay)
            await self.service.sync_scope(
                scope_id=data["scope_id"],
                force_fetch=data["force_fetch"],
                honor_backoff=data["honor_backoff"],
                req_time=_now(),
                fresh_within=data.get("fresh_within"),
            )

        return run

    def mark_after(self, delay: float, name: str) -> _OnPublish:
        """A leader whose fetch writes the mark ``name`` ``delay`` seconds later, dated then."""

        async def run(_data: dict[str, Any]) -> None:
            await asyncio.sleep(delay)
            git_fetcher._write_fetch_marks(
                self.clone / ".git" / "opal-fetched", [name], time.time()
            )

        return run


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 64)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", _WAIT)
    monkeypatch.setattr(scopes_api, "_CLONE_WAIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr(scopes_api, "_FRESH_FETCH_POLL_SECONDS", 0.02)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 0)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight_by_holder", {})
    monkeypatch.setattr(scopes_api, "_fresh_fetch_clamp_logged", False)
    monkeypatch.setattr(scopes_api, "_branch_refresh_requested", OrderedDict())
    monkeypatch.setattr(scopes_api, "_fresh_fetch_claims", OrderedDict())
    monkeypatch.setattr(scopes_api, "_ahead_first_held", OrderedDict())
    monkeypatch.setattr(scopes_api, "_branch_first_missed", OrderedDict())
    monkeypatch.setattr(scopes_api, "_branch_refresh_publishes", set())
    monkeypatch.setattr(scopes_api, "_branch_refresh_failed_claims", OrderedDict())
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_fetch_marks_warned", set())
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    assert scopes_api._clone_wait_inflight == 0, "a wait slot leaked"
    assert scopes_api._clone_wait_inflight_by_holder == {}, "a holder's count leaked"
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
    calls: Emitted = {"increment": [], "gauge": []}
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: calls["increment"].append((metric, tags)),
    )
    monkeypatch.setattr(
        metrics,
        "gauge",
        lambda metric, value, tags=None: calls["gauge"].append((metric, value, tags)),
    )
    monkeypatch.setattr(metrics, "event", lambda *_args, **_kwargs: None)
    return calls


@pytest.fixture
def mark_reads(monkeypatch: pytest.MonkeyPatch) -> list[bool | None]:
    """What each read of the clone's fetch marks for a request found.

    That is one when it comes, then one per poll of its wait.
    """
    found: list[bool | None] = []
    real = scopes_api.fetch_mark_after

    def read(*args: Any) -> bool | None:
        found.append(real(*args))
        return found[-1]

    monkeypatch.setattr(scopes_api, "fetch_mark_after", read)
    return found


@pytest.fixture
def records() -> Iterator[list[Record]]:
    seen: list[Record] = []
    sink = logger.add(lambda m: seen.append(m.record), level="DEBUG")
    yield seen
    logger.remove(sink)


def _published(bed: _Bed) -> list[dict[str, Any]]:
    """The sync requests published, without the fresh_within each carries.

    The fresh_within is the wait: see
    test_a_bundle_without_base_hash_waits_for_this_pods_fetch.
    """
    return [{k: v for k, v in data.items() if k != "fresh_within"} for data in bed.leader.published]


def _outcomes(emitted: Emitted) -> list[str]:
    return [(tags or {})["outcome"] for metric, tags in emitted["increment"] if metric == _METRIC]


async def _bed(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    *,
    branch: str = "master",
    aged: bool = True,
) -> tuple[_Bed, GitOrigin, str]:
    """A scope on ``branch`` of a served origin whose clone this server has.

    The clone is made by a sync, as the leader makes it, and dated an hour
    back unless not ``aged``. Returns the bed, the origin and the head the
    clone holds.
    """
    origin = make_origin(git_http.root / "repo.git")
    bed = _Bed(tmp_path, git_http.url("repo.git"), branch)
    await bed.service.sync_scope(scope_id="live")
    assert bed.clone.is_dir()
    if aged:
        _cloned_an_hour_ago(bed)
    return bed, origin, str(origin.repo.references["refs/heads/master"].target)


def _cloned_an_hour_ago(bed: _Bed) -> None:
    """Date the clone, its marks and the leader's record of it an hour back."""
    hour = 3600
    marks = bed.clone / ".git" / "opal-fetched"
    for mark in marks.iterdir() if marks.is_dir() else ():
        dated = mark.stat().st_mtime - hour
        os.utime(mark, (dated, dated))
    source_id = GitPolicyFetcher.source_id(bed.scope.policy)
    GitPolicyFetcher.repos_last_fetched[source_id] -= dt.timedelta(seconds=hour)


async def _get(bed: _Bed, **params: Any) -> httpx.Response:
    async with bed.client() as client:
        try:
            return await client.get("/scopes/live/policy", params=params)
        finally:
            await asyncio.gather(*bed.leader.tasks, return_exceptions=True)


async def _get_held(bed: _Bed, **params: Any) -> tuple[httpx.Response, float]:
    """The answer to a request that no fetch answers, and how long it was held for it."""
    with idle_clock.driving():
        started = idle_clock.now
        response = await _get(bed, **params)
        return response, idle_clock.now - started


def _age_claims(seconds: float) -> None:
    """Date this worker's fresh-fetch claims ``seconds`` further back."""
    claims = scopes_api._fresh_fetch_claims
    for key in claims:
        claims[key] -= seconds


def _date_claims_now() -> None:
    """Date this worker's fresh-fetch claims now, by the clock of _get_held as well."""
    now = max(idle_clock.now, asyncio.get_running_loop().time())
    scopes_api._fresh_fetch_claims.update(dict.fromkeys(scopes_api._fresh_fetch_claims, now))


def _claimed_branches() -> list[str]:
    """The branches this worker holds fresh-fetch claims for, oldest first."""
    return [branch for _, branch in scopes_api._fresh_fetch_claims]


# --- the wait -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_bundle_without_base_hash_waits_for_this_pods_fetch(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0.3)

    r = await _get(bed)

    assert _published(bed) == [_SYNC]
    assert bed.leader.published[0]["fresh_within"] == _WAIT
    assert r.status_code == 200, r.text
    assert r.json()["hash"] == new
    assert _outcomes(emitted) == ["fetched"]
    (waited,) = [v for m, v, t in emitted["gauge"] if m == _SECONDS_METRIC]
    assert waited >= 0.3


@pytest.mark.asyncio
async def test_a_delta_request_publishes_nothing(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")

    r = await _get(bed, base_hash=old)

    assert r.status_code == 200, r.text
    assert bed.leader.published == []
    assert _outcomes(emitted) == []


@pytest.mark.asyncio
async def test_a_fetch_past_the_wait_serves_the_clones_head(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.5)
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")

    r, held = await _get_held(bed)

    assert held == pytest.approx(0.5)
    assert r.status_code == 200, r.text
    assert r.json()["hash"] == old
    assert _outcomes(emitted) == ["timeout"]


@pytest.mark.asyncio
async def test_a_fetch_the_remote_refuses_ends_the_wait_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """End to end: the leader's real fetch fails, and writes the FAILED mark."""
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")
    git_http.error = "refused for the test"
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == old
    assert _outcomes(emitted) == ["failed"]


@pytest.mark.asyncio
async def test_a_sync_refused_at_the_zombie_cap_ends_the_wait_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sync refused at SCOPES_GIT_MAX_ZOMBIES answers the request at once from the clone.

    The leader's sync is refused at SCOPES_GIT_MAX_ZOMBIES, which lasts
    until a remote answers again, so nothing fetches for the request: it is
    answered at once from what the clone holds, as after a failed fetch,
    instead of waiting out SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS.
    """
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 1)
    bed.leader.on_publish = bed.sync_after(0.0)
    git_fetcher._mark_git_op_started("a-source-whose-remote-hangs")
    try:
        r = await _get(bed)
    finally:
        git_fetcher._mark_git_op_done("a-source-whose-remote-hangs")

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == old
    assert _outcomes(emitted) == ["failed"]


@pytest.mark.asyncio
async def test_a_sync_refused_for_its_host_s_share_ends_the_wait_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    releases: list[_Release],
) -> None:
    """A sync refused for SCOPES_GIT_HOST_SHARE answers the request at once from the clone.

    The leader's sync is refused for SCOPES_GIT_HOST_SHARE: the source's
    host has taken its share of ops past their timeout, which lasts until one
    of its ops answers within its timeout. As at the zombie cap, the request
    is answered at once from what the clone holds.

    Mutation: a sync refused for its host's share writing no FAILED fetch
    mark holds the request for the whole wait.
    """
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 4)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", 0.5)
    for _ in range(2):
        await _hang(releases, host="127.0.0.1")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == old
    assert _outcomes(emitted) == ["failed"]
    reasons = [(t or {}).get("reason") for m, t in emitted["increment"] if m == _REFUSED_METRIC]
    assert reasons == ["host_share"]


@pytest.mark.asyncio
async def test_a_mark_from_before_the_request_does_not_count(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """Success marks dated within the wait before the request do not answer it.

    Success marks (the branch's, ALL) dated within the wait before the
    request: the fetch they mark may predate a push since.

    Mutation: counting a success that started within the wait before the
    request answers it at once ("fetched").
    """
    bed, _origin, _old = await _bed(tmp_path, git_http, make_origin)
    marks = bed.clone / ".git" / "opal-fetched"
    before = time.time() - 0.1
    git_fetcher._write_fetch_marks(marks, ["ALL", git_fetcher._fetch_mark_name("master")], before)

    r, _ = await _get_held(bed)

    assert r.status_code == 200, r.text
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["timeout"]


@pytest.mark.asyncio
async def test_a_failure_within_the_wait_before_the_request_answers_it_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """A source in its failure backoff serves the clone's head at once.

    A fetch of the branch that failed within the wait before the request:
    the source is in its failure backoff, which the sync asked for would
    honour, so the clone's head is served at once, with nothing published.
    A fetch that succeeded after that failure (and before the request) does
    not answer it: the request asks for a fetch.

    Mutation: answering only from fetches after the request publishes a
    sync request per request while the source fails.
    """
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    marks = bed.clone / ".git" / "opal-fetched"
    failed_at = time.time() - 1
    git_fetcher._write_fetch_marks(
        marks, [git_fetcher._fetch_failed_mark_name("master")], failed_at
    )

    r = await _get(bed)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == old
    assert bed.leader.published == []
    assert _outcomes(emitted) == ["failed"]

    git_fetcher._write_fetch_marks(marks, [git_fetcher._fetch_mark_name("master")], failed_at + 0.5)
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.json()["hash"] == new
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["failed", "fetched"]


@pytest.mark.asyncio
async def test_requests_within_the_wait_of_a_claim_whose_fetch_ended_publish_nothing(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """Back-to-back requests within the wait of this worker's sync request take its fetch.

    Back-to-back requests within the wait of this worker's sync request,
    after the fetch it asked for has ended: that fetch answers them, and
    nothing is published, so a client that sends one request after another
    costs every server one forced fetch per wait, not one per request. A
    commit pushed after that fetch is served once the wait has passed since
    the sync request.

    Mutation: asking again once the claim's fetch has ended publishes a sync
    request, and every server fetches, per request.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    first_head = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0.0)
    first = await _get(bed)
    second_head = origin.commit("master")

    looped = [await _get(bed) for _ in range(3)]

    assert first.json()["hash"] == first_head
    assert [r.json()["hash"] for r in looped] == [first_head] * 3
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"] * 4

    _age_claims(_WAIT)
    later = await _get(bed)

    assert later.json()["hash"] == second_head
    assert _published(bed) == [_SYNC, _SYNC]
    assert _outcomes(emitted) == ["fetched"] * 5


@pytest.mark.asyncio
async def test_a_request_while_its_claims_fetch_runs_rides_it(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second request takes the fetch the first one asked for, though it started before it.

    A second request that arrives while the fetch the first one asked for
    runs takes that fetch, though it started before the second: one sync
    request, one fetch.

    Mutation: never riding a claim publishes twice and fetches twice.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    calls: list[dict[str, Any]] = []
    running, both_wait = asyncio.Event(), asyncio.Event()
    real = git_fetcher.cli_fetch

    async def slow(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        running.set()
        await both_wait.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_fetch", slow)
    bed.leader.on_publish = bed.sync_after(0.0)

    async with bed.client() as client:
        first = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await running.wait()
        second = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await until(lambda: scopes_api._clone_wait_inflight == 2)
        both_wait.set()
        answers = await asyncio.gather(first, second)
    await asyncio.gather(*bed.leader.tasks)

    assert len(calls) == 1
    assert _published(bed) == [_SYNC]
    assert [r.json()["hash"] for r in answers] == [new, new]
    assert _outcomes(emitted) == ["fetched", "fetched"]


@pytest.mark.parametrize("moved", ["branch", "repository"])
@pytest.mark.asyncio
async def test_a_request_for_a_scope_moved_since_the_last_ask_asks_again(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    mark_reads: list[bool | None],
    *,
    moved: str,
) -> None:
    """A request after a PUT moved the scope asks for a fetch of its own.

    The request comes within the wait of this worker's last ask for the
    scope, after a PUT /scopes moved the scope to another branch or
    repository: that ask's fetch was of the old source, so the request waits
    for its own fetch from its own start. A new branch, pushed after the
    last fetch, is served; so is a commit on another repository whose clone
    is an hour old.

    Mutation: claiming per scope id alone rides the old source's ask: nothing
    is published, and the request waits what is left of that claim for a
    fetch nobody asked for, then gets a 503 (the new branch) or the clone's
    old head (the other repository).
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    if moved == "repository":
        origin = make_origin(git_http.root / "other.git")
        other = _Bed(tmp_path, git_http.url("other.git"), "master")
        await other.service.sync_scope(scope_id="live")
        _cloned_an_hour_ago(other)
        source = other.scope.policy
    else:
        source = GitPolicyScopeSource(
            source_type="git",
            url=bed.scope.policy.url,
            branch="moved",
            auth=NoAuthData(),
        )
    bed.leader.on_publish = bed.sync_after(0.0)
    assert (await _get(bed)).status_code == 200
    if moved == "branch":
        origin.branch("moved")
    new = origin.commit(source.branch)
    bed.scope.policy = source
    # The fetch lands after the old claim's wait would have ended.
    _age_claims(_WAIT - 1.0)
    clock = LoopClock()

    async def lands_later(data: dict[str, Any]) -> None:
        read = len(mark_reads)
        await until(lambda: len(mark_reads) > read)  # the request waits
        clock.advance(2.0)
        await bed.sync_after(0.0)(data)

    bed.leader.on_publish = lands_later

    r = await _get(bed)

    assert _published(bed) == [_SYNC, _SYNC]
    assert r.status_code == 200, r.text
    assert r.json()["hash"] == new
    assert _outcomes(emitted) == ["fetched", "fetched"]


# --- a storm of clients starting ---------------------------------------------------


@pytest.fixture
def cli_fetches(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """How many git command-line fetches this server ran."""
    calls: list[dict[str, Any]] = []
    real = git_fetcher.cli_fetch

    async def fetch(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_fetch", fetch)
    return calls


@pytest.mark.asyncio
async def test_a_branch_pushed_after_a_clone_that_started_before_the_request_is_fetched(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    cli_fetches: list[dict[str, Any]],
) -> None:
    """A branch pushed after a recent clone is fetched and served, not the 409.

    The scope's clone (its ALL mark) is dated within the wait before the
    request, and its branch pushed after the clone: the request asks for a
    fetch rather than get the 409 of a branch missing after a fetch.

    Mutation: counting a clone or fetch that started within the wait before
    the request answers it from the clone, which lacks the branch: 409.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin, branch="cold", aged=False)
    origin.branch("cold")
    head = origin.commit("cold")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == head
    assert _published(bed) == [_SYNC]
    assert len(cli_fetches) == 1
    assert _outcomes(emitted) == ["fetched"]


@pytest.mark.asyncio
async def test_a_fetch_that_ended_before_the_request_does_not_answer_it(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    cli_fetches: list[dict[str, Any]],
) -> None:
    """A commit pushed after the last fetch is fetched and served.

    The last fetch of the branch ended just before the request: the request
    asks for a fetch of its own.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    await bed.service.sync_scope(scope_id="live", force_fetch=True, req_time=_now())
    assert len(cli_fetches) == 1
    new = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.json()["hash"] == new
    assert _published(bed) == [_SYNC]
    assert len(cli_fetches) == 2
    assert _outcomes(emitted) == ["fetched"]


@pytest.mark.asyncio
async def test_a_storm_of_clients_within_the_wait_costs_one_fetch(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100 clients start within the wait of the first one's sync request.

    Half start while the fetch it asked for runs, half once that fetch has
    ended.

    The requests that arrive before that fetch has ended take it, and so do
    those after: one sync request, and one fetch.

    Mutation: asking again once the claim's fetch has ended makes a sync
    request for the second half; never riding a claim makes one per client.
    """
    # Authentication is off here, so the 100 requests are all the scope's: a
    # cap whose share (a quarter) holds them all.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 400)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetches: list[dict[str, Any]] = []
    half_wait = asyncio.Event()
    real = git_fetcher.cli_fetch

    async def held(*args: Any, **kwargs: Any) -> None:
        fetches.append(kwargs)
        await half_wait.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_fetch", held)
    bed.leader.on_publish = bed.sync_after(0.0)

    async with bed.client() as client:

        def fifty_start() -> asyncio.Future[list[httpx.Response]]:
            return asyncio.gather(*(client.get("/scopes/live/policy") for _ in range(50)))

        during = fifty_start()
        await until(lambda: scopes_api._clone_wait_inflight == 50)
        half_wait.set()
        answers = [*await during, *await fifty_start()]
    await asyncio.gather(*bed.leader.tasks)

    assert {a.status_code for a in answers} == {200}
    assert _published(bed) == [_SYNC]
    assert len(fetches) == 1
    assert _outcomes(emitted) == ["fetched"] * 100


@pytest.mark.asyncio
async def test_a_fetch_that_started_before_a_request_and_ended_after_it_does_not_count(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request's sync fetches again after a refresh that started before it.

    A commit is pushed while that refresh's fetch runs: the request's sync
    waits for the clone, fetches again, and the request is served the
    commit.

    Mutation: counting a fetch that started within the wait before the
    request serves the head that fetch brought, with one fetch.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    calls: list[dict[str, Any]] = []
    fetched, asked = asyncio.Event(), asyncio.Event()
    real = git_fetcher.cli_fetch

    async def slow_first(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        result = await real(*args, **kwargs)
        if len(calls) == 1:
            fetched.set()
            await asked.wait()
        return result

    async def leader(data: dict[str, Any]) -> None:
        asked.set()
        await bed.sync_after(0.0)(data)

    monkeypatch.setattr(git_fetcher, "cli_fetch", slow_first)
    bed.leader.on_publish = leader
    refresh = asyncio.ensure_future(
        bed.service.sync_scope(scope_id="live", force_fetch=True, req_time=_now())
    )
    await fetched.wait()
    new = origin.commit("master")

    r = await _get(bed)
    await refresh

    assert r.json()["hash"] == new
    assert len(calls) == 2
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"]


@pytest.mark.parametrize(
    ("published", "used"),
    [
        (10, 10.0),
        (100, 55.0),
        (0, None),
        (-1, None),
        ("nan", None),
        ("x", None),
        (None, None),
    ],
)
def test_a_sync_takes_a_sane_fresh_within_only(published: object, used: float | None) -> None:
    assert git_fetcher._bounded_fresh_within(published) == used


@pytest.mark.asyncio
async def test_a_failed_fetch_of_another_branch_does_not_end_the_wait(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    mark_reads: list[bool | None],
) -> None:
    """Only a failure of a fetch that asked for this branch ends the wait."""
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    other = GitPolicyScopeSource(
        source_type="git", url=bed.scope.policy.url, branch="other", auth=NoAuthData()
    )

    async def leader(data: dict[str, Any]) -> None:
        git_http.error = "refused for the test"
        try:
            with contextlib.suppress(GitCliError):
                await GitPolicyFetcher(tmp_path, "other-scope", other).fetch_and_notify_on_changes(
                    force_fetch=True, req_time=_now()
                )
        finally:
            git_http.error = None
        GitPolicyFetcher.source_backoff.clear()
        # The request reads the marks at least once after the failure.
        read = len(mark_reads)
        await until(lambda: len(mark_reads) >= read + 2 or _outcomes(emitted))
        await bed.sync_after(0.0)(data)

    bed.leader.on_publish = leader

    r = await _get(bed)

    assert _outcomes(emitted) == ["fetched"]
    assert r.json()["hash"] == new


@pytest.mark.asyncio
async def test_a_request_riding_a_claim_whose_publish_failed_stops_waiting(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    bed.leader.reachable.clear()
    bed.leader.fail = True

    async with bed.client() as client:
        first = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await until(lambda: scopes_api._clone_wait_inflight == 1)
        rider = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await until(lambda: scopes_api._clone_wait_inflight == 2)
        with capture_records() as logs:
            bed.leader.reachable.set()
            await first
            second = await rider

    assert second.status_code == 200, second.text
    assert sorted(_outcomes(emitted)) == ["published_failed", "published_failed"]
    [line] = starting_with(logs.emitted, "Could not ask the servers to fetch the branch")
    assert line["message"].endswith(": ConnectionError: broadcaster down")


@pytest.mark.asyncio
async def test_a_publish_slower_than_the_wait_gives_its_claim_back_when_it_fails(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.3)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    bed.leader.reachable.clear()
    bed.leader.fail = True

    r, _ = await _get_held(bed)
    assert _claimed_branches() == ["master"]
    bed.leader.reachable.set()
    await until(lambda: not scopes_api._branch_refresh_publishes)

    assert r.status_code == 200, r.text
    assert _outcomes(emitted) == ["timeout"]
    assert _claimed_branches() == []


@pytest.mark.asyncio
async def test_a_cancelled_request_frees_its_slot_and_is_counted_cancelled(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    mark_reads: list[bool | None],
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    waiting = asyncio.ensure_future(
        scopes_api._fresh_fetch_wait(
            fetcher,
            bed.clone,
            "live",
            None,
            lambda: bed.leader.publish(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, _SYNC),
        )
    )
    await until(lambda: len(mark_reads) >= 2)  # it polls
    assert scopes_api._clone_wait_inflight == 1

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert scopes_api._clone_wait_inflight == 0
    assert _outcomes(emitted) == ["cancelled"]


@pytest.mark.asyncio
async def test_no_wait_while_too_many_publishes_are_pending(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_PUBLISHES_MAX", 0)
    bed, _, old = await _bed(tmp_path, git_http, make_origin)

    r = await _get(bed)

    assert r.json()["hash"] == old
    assert bed.leader.published == []
    assert _outcomes(emitted) == ["shed"]


@pytest.mark.asyncio
async def test_the_waits_of_one_request_stay_within_the_ceiling(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the fresh wait took comes off the clone wait's 55 s."""
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    seen: dict[str, float] = {}
    real_build = scopes_api._make_bundle_waiting_for_clone

    async def slow_wait(*_args: object, **_kwargs: object) -> str:
        await asyncio.sleep(0.3)
        return "timeout"

    async def build(*args: Any, **kwargs: Any) -> PolicyBundle:
        seen["max_wait"] = kwargs["max_wait"]
        return await real_build(*args, **kwargs)

    monkeypatch.setattr(scopes_api, "_fresh_fetch_wait", slow_wait)
    monkeypatch.setattr(scopes_api, "_make_bundle_waiting_for_clone", build)

    await _get_held(bed)

    assert seen["max_wait"] == pytest.approx(scopes_api._CLONE_WAIT_MAX_SECONDS - 0.3)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_clone_wait_is_held_no_longer_than_its_max_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5.0)

    def populating(
        _self: GitPolicyFetcher, _base_hash: str | None = None, *, head: str | None = None
    ) -> Never:
        del head  # the route passes it by keyword; the clone is never populated
        msg = "No refs yet"
        raise git_fetcher.CloneNotPopulatedError(msg)

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", populating)
    fetcher = GitPolicyFetcher(
        tmp_path, "live", _Bed(tmp_path, "https://git.example/r.git", "m").scope.policy
    )

    started = idle_clock.now
    with pytest.raises(git_fetcher.CloneNotPopulatedError):
        await scopes_api._make_bundle_waiting_for_clone(fetcher, None, "live", max_wait=0.2)

    assert idle_clock.now - started == pytest.approx(0.2)


# --- the branch -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_missing_branch_after_an_incomplete_fetch_is_503(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.3)
    bed, _origin, _ = await _bed(tmp_path, git_http, make_origin, branch="later")

    r, _ = await _get_held(bed)

    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "5"
    assert r.json()["detail"] == (
        "Policy branch for scope live is not in this server's clone yet, retry shortly"
    )
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["timeout"]


@pytest.mark.asyncio
async def test_a_missing_branch_after_a_failed_fetch_is_503(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin, branch="later")
    bed.leader.on_publish = bed.mark_after(0.0, "FAILED")

    r = await _get(bed)

    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "5"
    assert _outcomes(emitted) == ["failed"]


@pytest.mark.asyncio
async def test_a_missing_branch_after_a_fetch_is_409(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """The remote has no such branch: the 409 at once.

    The remote has no such branch: the 409 at once, without the branch wait
    of SCOPES_POLICY_BRANCH_REFRESH_INTERVAL and its second sync request.
    """
    bed, _, _ = await _bed(tmp_path, git_http, make_origin, branch="nope")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.status_code == 409, r.text
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"]
    assert (
        "branch",
        "live",
        GitPolicyFetcher.source_id(bed.scope.policy),
        "nope",
    ) not in scopes_api._branch_refresh_requested


def _shed_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fresh-fetch wait finds its one slot held by another request.

    That request is answered before this request's bundle is built.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    fresh_fetch_wait = scopes_api._fresh_fetch_wait

    async def while_another_request_holds_the_slot(*args: Any, **kwargs: Any) -> str | None:
        scopes_api._clone_wait_inflight += 1
        try:
            return await fresh_fetch_wait(*args, **kwargs)
        finally:
            scopes_api._clone_wait_inflight -= 1

    monkeypatch.setattr(scopes_api, "_fresh_fetch_wait", while_another_request_holds_the_slot)


@pytest.mark.asyncio
async def test_a_missing_branch_shed_at_the_cap_is_409_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no slot free, after a fetch that showed the branch missing, the 409 at once.

    An earlier request missed the branch, and the fetch it asked for worked
    and did not bring it. Served without waiting and with nothing published,
    though the request that held the slot is answered before this one's
    bundle is built: the branch wait of SCOPES_POLICY_BRANCH_REFRESH_INTERVAL
    does not hold it for the whole clone wait.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 2.0)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin, branch="nope")
    bed.leader.on_publish = bed.sync_after(0.0)
    assert (await _get(bed)).status_code == 409
    _shed_at_the_cap(monkeypatch)
    _date_claims_now()

    r, held = await _get_held(bed)

    assert r.status_code == 409, r.text
    assert held == 0
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched", "shed"]


@pytest.mark.asyncio
async def test_a_fetch_from_before_a_shed_request_does_not_show_its_branch_missing(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branch may have been pushed since that fetch started: 503, and a fetch is asked for.

    Mutation: taking any fetch within the wait before the request for one
    that showed the branch missing tells the client of a branch that was
    pushed a moment ago that it does not exist.
    """
    _shed_at_the_cap(monkeypatch)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin, branch="later")
    git_fetcher._write_fetch_marks(
        bed.clone / ".git" / "opal-fetched",
        [git_fetcher._fetch_mark_name("later")],
        time.time() - 1,
    )

    r, held = await _get_held(bed)

    assert (r.status_code, r.headers.get("retry-after")) == (503, "5"), r.text
    assert held == 0
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["shed"]


@pytest.mark.asyncio
async def test_a_branch_shed_at_the_cap_while_its_fetch_hangs_is_503_at_once(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The remote has the branch, and no fetch of it on this server has ended within the wait.

    The fetch hangs: nothing marks it. A request shed at the cap cannot tell
    that the branch is missing, so it gets 503 Retry-After 5 at once, not the
    409 that tells a client its branch is not pushed. It asks for the fetch
    all the same: only waiting for one takes a slot.

    Mutation: asking only with a slot free leaves the branch to the next pass.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 2.0)
    _shed_at_the_cap(monkeypatch)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin, branch="later")
    origin.branch("later")

    r, held = await _get_held(bed)

    answer = f"{r.status_code} Retry-After {r.headers.get('retry-after')} after {held:.2f}s"
    assert (r.status_code, r.headers.get("retry-after")) == (503, "5"), answer
    assert held == 0, answer
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["shed"]


@pytest.mark.asyncio
async def test_a_client_with_a_policy_is_held_for_a_branch_the_clone_lacks(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its scope moved, and this server did not hear of it: it gets the new branch's policy.

    Mutation: asking only for a client with no policy answers this one 409.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 0.0)
    bed, origin, old = await _bed(tmp_path, git_http, make_origin, branch="later")
    origin.branch("later")
    pushed = origin.commit("later")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed, base_hash=old)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == pushed
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["fetched"]
    assert bed.leader.refused == []


@pytest.mark.parametrize("pushed", [True, False], ids=["503", "409"])
@pytest.mark.asyncio
async def test_a_scope_refused_for_its_branch_is_named_to_the_leader(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    pushed: bool,
) -> None:
    """Its client may not ask again. After a 409 too: the branch may be pushed later.

    Mutation: without the note nobody tells a client that gave up once the branch is here.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin, branch="later")
    if pushed:
        origin.branch("later")
        monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    else:
        bed.leader.on_publish = bed.sync_after(0.0)
    before = time.time()

    r = await _get(bed)

    assert r.status_code == (503 if pushed else 409), r.text
    await until(lambda: bed.leader.refused)
    [note] = bed.leader.refused
    assert note["source_id"] == GitPolicyFetcher.source_id(bed.scope.policy)
    assert (note["branch"], note["scope_ids"], note["ahead"]) == ("later", ["live"], False)
    assert before <= note["since"] <= note["refused_at"] <= time.time()


async def _its_fetch_ends(bed: _Bed) -> None:
    await bed.service.sync_scope(scope_id="live", force_fetch=True)


async def _the_clone_goes(bed: _Bed) -> None:
    shutil.rmtree(bed.clone)


@pytest.mark.parametrize("meanwhile", [_its_fetch_ends, _the_clone_goes])
@pytest.mark.asyncio
async def test_a_branch_that_no_fetch_showed_missing_is_a_503(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    meanwhile: Callable[[_Bed], Awaitable[None]],
) -> None:
    """The clone changes after the request missed the branch in it, and before the answer.

    A fetch worked since and brought the branch, or there is no clone to look in any more.

    Mutation: the 409 after any fetch that worked, or with no wait for one, tells the client that
    its branch does not exist, and not to ask again.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 0.0)
    bed, origin, old = await _bed(tmp_path, git_http, make_origin, branch="later")
    origin.branch("later")
    build = scopes_api._make_bundle_waiting_for_clone

    async def _build(*args: Any, **options: Any) -> PolicyBundle:
        try:
            return await build(*args, **options)
        except BranchHeadNotFoundError:
            await meanwhile(bed)
            raise

    monkeypatch.setattr(scopes_api, "_make_bundle_waiting_for_clone", _build)

    r = await _get(bed, base_hash=old)

    assert (r.status_code, r.headers.get("retry-after")) == (503, "5"), r.text
    await until(lambda: bed.leader.refused)
    assert [note["scope_ids"] for note in bed.leader.refused] == [["live"]]


@pytest.mark.asyncio
async def test_a_client_that_left_its_missing_branch_is_not_named_to_the_leader(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody was refused anything. The fetch it asked for goes on all the same."""
    bed, _, old = await _bed(tmp_path, git_http, make_origin, branch="later")

    async def hung_up(_self: Request) -> bool:
        return True

    monkeypatch.setattr(Request, "is_disconnected", hung_up)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 0.0)

    await _get_held(bed, base_hash=old)

    await loop_turns()
    assert bed.leader.refused == []
    assert _published(bed) == [_SYNC]
    assert _outcomes(emitted) == ["disconnected"]


@pytest.mark.parametrize("cap", [0, -1], ids=["0", "negative"])
@pytest.mark.asyncio
async def test_with_no_cap_on_held_requests_none_is_shed(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cap: int,
) -> None:
    """SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT 0 or negative: no cap.

    So the request waits for the fetch.

    Mutation: treating a negative cap as a cap sheds the request at -1, and
    fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", cap)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin, branch="later")
    origin.branch("later")
    head = origin.commit("later")
    bed.leader.on_publish = bed.sync_after(0.0)

    r = await _get(bed)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == head
    assert _outcomes(emitted) == ["fetched"]


# --- when it does not wait --------------------------------------------------------


@pytest.mark.parametrize("wait", [0.0, -1.0, math.nan], ids=["0", "negative", "nan"])
@pytest.mark.asyncio
async def test_a_wait_of_0_asks_for_a_fetch_and_never_waits(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    wait: float,
) -> None:
    """Served the clone at once, with one ask per branch and 10 seconds.

    Mutation: asking for nothing leaves a server that missed a refresh behind
    until the next pass, and the client with it; an ask per request has a
    client that asks in a loop fetch as often.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", wait)
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")

    for asked in (1, 1, 2):
        if asked == 2:
            _age_claims(10.0)
        r, held = await _get_held(bed)
        assert r.status_code == 200, r.text
        assert r.json()["hash"] == old
        assert held == 0
        assert _published(bed) == [_SYNC] * asked
        assert all(note["scope_ids"] == [] for note in bed.leader.refused)

    assert [data["fresh_within"] for data in bed.leader.published] == [10.0, 10.0]
    assert _outcomes(emitted) == ["asked"] * 3


@pytest.mark.parametrize(
    ("outcome", "most_held"), [("asked", 64), ("timeout", 64), ("shed", 1)], ids=str
)
@pytest.mark.asyncio
async def test_a_client_served_before_the_fetch_it_shares_is_over_has_its_scope_named(
    *,
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    most_held: int,
) -> None:
    """The leader then tells it first of the commit that the fetch brings.

    Not the scope that the ask for the fetch names, whose own sync tells it. One new client makes
    no message but that ask.
    """
    wait = 0.0 if outcome == "asked" else _WAIT
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", wait)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", most_held)
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")

    async with bed.client() as client:
        with idle_clock.driving():
            both = [client.get("/scopes/live/policy") for _ in range(2)]
            answers = await asyncio.gather(*both)
        await until(lambda: bed.leader.refused)

    assert [r.json()["hash"] for r in answers] == [old, old]
    assert outcome in _outcomes(emitted)
    assert _published(bed) == [_SYNC]
    [note] = bed.leader.refused
    assert (note["source_id"], note["branch"]) == (
        GitPolicyFetcher.source_id(bed.scope.policy),
        "master",
    )
    assert (note["scope_ids"], note["answered_early"]) == ([], ["live"])


@pytest.mark.parametrize("worked", [True, False], ids=["fetched", "failed"])
@pytest.mark.asyncio
async def test_a_client_is_named_after_a_fetch_that_failed_and_not_after_one_that_worked(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    *,
    worked: bool,
) -> None:
    """The leader tries a failed one again. After one that worked the client has its commit."""
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    pushed = origin.commit("master")
    if worked:
        bed.leader.on_publish = bed.sync_after(0.0)
        await _get(bed)
    else:
        failed = git_fetcher._fetch_failed_mark_name("master")
        marks = bed.clone / ".git" / "opal-fetched"
        git_fetcher._write_fetch_marks(marks, [failed], time.time() - 1)

    r = await _get(bed)
    await loop_turns()

    assert r.json()["hash"] == (pushed if worked else old)
    assert _outcomes(emitted)[-1] == ("fetched" if worked else "failed")
    named = [(note["scope_ids"], note["answered_early"]) for note in bed.leader.refused]
    assert named == ([] if worked else [([], ["live"])])


@pytest.mark.asyncio
async def test_no_wait_without_a_landed_clone(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    """No clone: the clone wait covers it, and the branch wait asks for the clone.

    The branch wait asks for the clone with a sync that is not forced.
    """
    make_origin(git_http.root / "repo.git")
    bed = _Bed(tmp_path, git_http.url("repo.git"), "master")

    await _get(bed)

    assert _SYNC not in _published(bed)
    assert _outcomes(emitted) == []


@pytest.mark.asyncio
async def test_no_wait_for_a_branch_that_cannot_be_a_ref(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin, branch="x~1")

    r = await _get(bed)

    assert r.status_code == 409, r.text
    assert bed.leader.published == []
    assert _outcomes(emitted) == []


@pytest.mark.asyncio
async def test_the_wait_holds_a_slot_of_the_clone_wait_cap(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bed, _origin, _old = await _bed(tmp_path, git_http, make_origin)
    seen: list[int] = []

    async def observe(_data: dict[str, Any]) -> None:
        seen.append(scopes_api._clone_wait_inflight)
        git_fetcher._write_fetch_marks(bed.clone / ".git" / "opal-fetched", ["ALL"], time.time())

    bed.leader.on_publish = observe
    await _get(bed)
    assert seen == [1]
    _cloned_an_hour_ago(bed)

    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 1)
    try:
        r = await _get(bed)
    finally:
        scopes_api._clone_wait_inflight = 0

    assert r.status_code == 200, r.text
    assert len(bed.leader.published) == 1
    assert _outcomes(emitted) == ["fetched", "shed"]


class _Waits:
    """Fresh-fetch waits of the scope of a _Bed, started by hand.

    Each is counted against the holder (_wait_holder) it is given.
    """

    def __init__(self, tmp_path: Path, bed: _Bed) -> None:
        self._fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
        self._clone = bed.clone

    def _start(self, holder: tuple[str, Hashable]) -> asyncio.Future[str | None]:
        async def request_fetch() -> None:
            pass

        return asyncio.ensure_future(
            scopes_api._fresh_fetch_wait(
                self._fetcher, self._clone, "live", None, request_fetch, holder=holder
            )
        )

    async def held(self, holder: tuple[str, Hashable]) -> asyncio.Future[str | None]:
        """A request of ``holder``, once it holds a slot of the cap."""
        before = scopes_api._clone_wait_inflight
        waiting = self._start(holder)
        while scopes_api._clone_wait_inflight == before:
            assert not waiting.done(), f"not held: {waiting.result()}"
            await asyncio.sleep(0.01)
        return waiting

    async def answered(self, holder: tuple[str, Hashable]) -> str | None:
        """How a request of ``holder`` ended."""
        return await self._start(holder)

    def fetched(self) -> None:
        """The fetch every held request waits for: each ends ``fetched``."""
        git_fetcher._write_fetch_marks(self._clone / ".git" / "opal-fetched", ["ALL"], time.time())


async def _ended(waiting: asyncio.Future[str | None]) -> None:
    """End a held request as a server cancels one: its slot is given back."""
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting


@pytest.mark.asyncio
async def test_a_cap_of_one_holds_one_request(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cap of 1 holds one request; the next holder's request is served without waiting.

    Its holder's share, a quarter of the cap rounded up and at least one, is
    that slot. The next request, another holder's, finds the cap reached.

    Mutation: a share of 0 under a cap of 1 sheds the first request too, and
    fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    waits = _Waits(tmp_path, bed)

    first = await waits.held(("sub", "a"))
    assert await waits.answered(("sub", "b")) == "shed"
    waits.fetched()

    assert await first == "fetched"
    assert _outcomes(emitted) == ["shed", "fetched"]


@pytest.mark.asyncio
async def test_each_request_that_ends_gives_its_holder_one_slot_back(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a cap of 12 one holder's share is 3.

    It holds three requests and its fourth is served without waiting. Each
    of its requests that ends gives back one slot: from three held to two,
    then to one, it can hold one more request, then two more.

    Mutation: counting a holder's requests up or down by anything but one,
    or forgetting a holder that still holds a request, lets a request past
    its share wait, and fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 12)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    waits = _Waits(tmp_path, bed)
    holder = ("sub", "a")

    first = [await waits.held(holder) for _ in range(3)]
    assert await waits.answered(holder) == "shed"

    await _ended(first[0])
    then = [await waits.held(holder)]
    assert await waits.answered(holder) == "shed"

    for waiting in first[1:]:
        await _ended(waiting)
    then += [await waits.held(holder) for _ in range(2)]
    assert await waits.answered(holder) == "shed"
    waits.fetched()

    assert [await waiting for waiting in then] == ["fetched"] * 3
    assert _outcomes(emitted) == [
        "shed",
        "cancelled",
        "shed",
        "cancelled",
        "cancelled",
        "shed",
        "fetched",
        "fetched",
        "fetched",
    ]


@pytest.mark.asyncio
async def test_a_cap_lowered_below_the_requests_held_sheds_the_next(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap is read at each request.

    Lowered while requests are held, the next request is served without waiting when its holder
    holds more than its share (two held, a share of 1 under a cap of 4) or more requests are held
    than the cap (three under a cap of 2), not only when a count equals its limit.

    Mutation: shedding only at a count equal to its limit lets both wait,
    and fails here.
    """
    cap = "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT"
    monkeypatch.setattr(opal_server_config, cap, 8)
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    waits = _Waits(tmp_path, bed)
    held = [await waits.held(("sub", "a")) for _ in range(2)]

    monkeypatch.setattr(opal_server_config, cap, 4)
    assert await waits.answered(("sub", "a")) == "shed"
    held.append(await waits.held(("sub", "b")))

    monkeypatch.setattr(opal_server_config, cap, 2)
    assert await waits.answered(("sub", "c")) == "shed"
    waits.fetched()

    assert [await waiting for waiting in held] == ["fetched"] * 3
    assert _outcomes(emitted) == ["shed", "shed", "fetched", "fetched", "fetched"]


@pytest.mark.asyncio
async def test_a_publish_that_fails_serves_the_clone_and_gives_the_claim_back(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
) -> None:
    bed, origin, old = await _bed(tmp_path, git_http, make_origin)
    origin.commit("master")
    bed.leader.fail = True

    r = await _get(bed)

    assert r.status_code == 200, r.text
    assert r.json()["hash"] == old
    assert _outcomes(emitted) == ["published_failed"]
    assert _claimed_branches() == []


@pytest.mark.parametrize(("configured", "used"), [(100.0, 55.0), (math.inf, 0.0), (10.0, 10.0)])
def test_the_wait_is_clamped_like_the_clone_wait(
    configured: float, used: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", configured)
    assert scopes_api._bounded_fresh_fetch_wait() == used


@pytest.mark.parametrize(("configured", "warnings"), [(100.0, 1), (55.0, 0)])
def test_a_wait_past_the_ceiling_is_logged_once(
    configured: float, warnings: int, monkeypatch: pytest.MonkeyPatch, records: list[Record]
) -> None:
    """The ceiling itself is no clamp."""
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", configured)

    assert [scopes_api._bounded_fresh_fetch_wait() for _ in range(3)] == [55.0] * 3

    warned = [r["message"] for r in records if r["level"].name == "WARNING"]
    clamped = (
        f"SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS={configured}s exceeds the 55.0s "
        "ceiling and is clamped: a hold longer than the load balancer's idle "
        "timeout is served as a 504, not as a bundle"
    )
    assert warned == [clamped] * warnings


def test_a_client_with_no_policy_does_not_wait_by_default() -> None:
    unset = OpalServerConfig(prefix="OPAL_UNSET_FOR_DEFAULTS_")
    assert unset.SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS == 0.0


# --- the marks the wait reads -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_fetch_mark_is_written_before_the_size_is_read(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    emitted: Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request goes on once the fetch worked, however long the clone takes to measure.

    Mutation: measuring the clone before its fetch is on record holds the request until the read
    ends, which here is after its wait ("timeout").
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    bed.leader.on_publish = bed.sync_after(0)
    measured = git_cli.git_dir_bytes
    read_begun, read_on = threading.Event(), threading.Event()

    def _held(git_dir: Path) -> int:
        read_begun.set()
        read_on.wait(2 * _WAIT)
        return measured(git_dir)

    monkeypatch.setattr(git_cli, "git_dir_bytes", _held)

    try:
        async with bed.client() as client:
            r = await client.get("/scopes/live/policy")
        assert not read_on.is_set()
    finally:
        read_on.set()
        await asyncio.gather(*bed.leader.tasks)

    assert _outcomes(emitted) == ["fetched"]
    assert r.json()["hash"] == new
    assert read_begun.is_set(), "the clone was not measured after its fetch"


@pytest.mark.parametrize("total", [0, 1024**4], ids=["one-limit", "both-limits"])
@pytest.mark.asyncio
async def test_the_size_is_read_once_for_each_fetch(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    total: int,
) -> None:
    """The refs of a clone can be tens of thousands of files, and each read walks them all.

    Mutation: a read of its own before git starts, for the limit of one clone or for the total,
    fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES", total)
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    new = origin.commit("master")
    disk_bytes = git_cli._disk_bytes
    refs_read: list[Path] = []

    def _counted(path: Path) -> int:
        if (path.parent.name, path.name) == (".git", "refs"):
            refs_read.append(path)
        return disk_bytes(path)

    monkeypatch.setattr(git_cli, "_disk_bytes", _counted)

    await bed.service.sync_scope(scope_id="live", force_fetch=True)

    assert remote_refs(bed.clone)["refs/remotes/origin/master"] == new
    assert refs_read == [bed.clone / ".git" / "refs"]


def test_fetch_mark_after_reads_the_branch_all_and_failed_marks(tmp_path: Path) -> None:
    marks = tmp_path / ".git" / "opal-fetched"
    marks.parent.mkdir()
    t = time.time()
    assert fetch_mark_after(tmp_path, "b", t) is None
    git_fetcher._write_fetch_marks(marks, ["FAILED"], t + 1)
    assert fetch_mark_after(tmp_path, "b", t) is False
    git_fetcher._write_fetch_marks(marks, [git_fetcher._fetch_mark_name("b")], t + 1)
    assert fetch_mark_after(tmp_path, "b", t) is True
    assert fetch_mark_after(tmp_path, "other", t) is False
    git_fetcher._write_fetch_marks(marks, ["ALL"], t + 1)
    assert fetch_mark_after(tmp_path, "other", t) is True
    assert fetch_mark_after(tmp_path, "other", t + 1) is None
    assert fetch_mark_after(tmp_path / "no-clone", "b", t) is None


@pytest.mark.asyncio
async def test_a_sync_skipped_for_backoff_writes_the_failed_mark(
    tmp_path: Path, git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """Its request's wait ends at once instead of at its end."""
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    fetcher._record_source_failure(RuntimeError("down"))
    before = time.time() - 0.001

    await fetcher.fetch_and_notify_on_changes(force_fetch=True, honor_backoff=True)

    assert fetch_mark_after(bed.clone, "master", before) is False


@pytest.mark.asyncio
async def test_a_sync_that_finds_the_backoff_under_the_lock_writes_the_failed_mark(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backoff a sync that waited for the clone's lock finds there.

    It is there once another sync's fetch failed.
    """
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    fetcher._record_source_failure(RuntimeError("down"))
    entry = GitPolicyFetcher.source_backoff[fetcher.clone_source_id]
    looks = iter([None, entry])
    monkeypatch.setattr(fetcher, "_backoff_entry", lambda: next(looks))
    before = time.time() - 0.001

    await fetcher.fetch_and_notify_on_changes(force_fetch=True, honor_backoff=True)

    assert fetch_mark_after(bed.clone, "master", before) is False


def _hold_fetches(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold every fetch before its git; what is set once one runs, and what lets them go on."""
    runs, goes_on = asyncio.Event(), asyncio.Event()
    real = git_fetcher.cli_fetch

    async def held(*args: Any, **kwargs: Any) -> None:
        runs.set()
        await goes_on.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_fetch", held)
    return runs, goes_on


@pytest.mark.asyncio
async def test_a_sync_a_request_waits_for_is_not_skipped_while_a_refresh_may_end_the_backoff(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh has the clone: it does not honour the backoff, and its fetch works.

    The request's sync waits for it, and then fetches: the backoff is over.

    Mutation: looking at the backoff before the clone's lock writes the failed mark, and the
    request gives up on a branch that is about to be fetched.
    """
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    fetcher._record_source_failure(RuntimeError("down"))
    refresh_fetches, goes_on = _hold_fetches(monkeypatch)
    refresh = asyncio.ensure_future(
        bed.service.sync_scope(scope_id="live", force_fetch=True, req_time=_now())
    )
    await refresh_fetches.wait()
    # After the start of the refresh's fetch: only the request's own is dated later.
    before = time.time()

    syncing = asyncio.ensure_future(
        fetcher.fetch_and_notify_on_changes(
            force_fetch=True, honor_backoff=True, req_time=_now(), fresh_within=10.0
        )
    )
    await loop_turns()
    goes_on.set()
    await asyncio.gather(refresh, syncing)

    assert fetch_mark_after(bed.clone, "master", before) is True
    assert git_fetcher._asked_syncs == [], "the refresh is over, and still waited for"


@pytest.mark.asyncio
async def test_a_sync_for_a_missing_branch_waits_for_a_refresh_that_may_end_the_backoff(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request for a scope whose branch the clone lacks asks for a sync without a wait of its own.

    Mutation: skipped in the backoff while the refresh fetches, it writes the failed mark, which
    is every branch's: the requests that wait for the refresh give up, and its branch stays away.
    """
    bed, origin, _ = await _bed(tmp_path, git_http, make_origin)
    origin.branch("later")
    new = origin.commit("later")
    source = bed.scope.policy.model_copy(update={"branch": "later"})
    fetcher = GitPolicyFetcher(tmp_path, "on-later", source)
    fetcher._record_source_failure(RuntimeError("down"))
    assert "refs/remotes/origin/later" not in remote_refs(bed.clone)
    refresh_fetches, goes_on = _hold_fetches(monkeypatch)
    refresh = asyncio.ensure_future(
        bed.service.sync_scope(scope_id="live", force_fetch=True, req_time=_now())
    )
    await refresh_fetches.wait()
    before = time.time()

    syncing = asyncio.ensure_future(
        fetcher.fetch_and_notify_on_changes(honor_backoff=True, req_time=_now())
    )
    await loop_turns()
    goes_on.set()
    await asyncio.gather(refresh, syncing)

    assert fetch_mark_after(bed.clone, "master", before) is not False
    assert remote_refs(bed.clone)["refs/remotes/origin/later"] == new


async def _try_again(bed: _Bed) -> None:
    await bed.service.sync_scope(
        scope_id="live",
        force_fetch=True,
        req_time=_now(),
        also_branches=["master"],
        counts_in_backoff=False,
    )


async def _late_try_again(bed: _Bed) -> None:
    """A try of a clone whose fetches have failed for so long that they count in the backoff."""
    await bed.service.sync_scope(
        scope_id="live", force_fetch=True, req_time=_now(), also_branches=["master"]
    )


async def _pass_of_every_scope(bed: _Bed) -> None:
    """The pass a refresh of every scope asks for, which does not honour the backoff either."""
    await bed.service.sync_scopes(honor_backoff=False)


@pytest.mark.parametrize(
    "fetch_nobody_waits_for", [_try_again, _late_try_again, _pass_of_every_scope]
)
@pytest.mark.asyncio
async def test_a_sync_a_request_waits_for_is_skipped_at_once_while_another_fetch_hangs(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    fetch_nobody_waits_for: Callable[[_Bed], Coroutine[Any, Any, None]],
) -> None:
    """A fetch tried again, or a pass's, has the clone, and its git host does not answer.

    The source is in backoff, so the request is answered at once with what the clone has.

    Mutation: waiting for whoever has the clone holds every new client for its whole wait while
    a host hangs. Here the sync waits for the hanging fetch until the guard ends it.
    """
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    fetcher._record_source_failure(RuntimeError("down"))
    fetches, goes_on = _hold_fetches(monkeypatch)
    hanging = asyncio.ensure_future(fetch_nobody_waits_for(bed))
    await fetches.wait()
    before = time.time() - 0.001

    async with asyncio.timeout(clone_wait._GUARD_SECONDS):
        await fetcher.fetch_and_notify_on_changes(
            force_fetch=True, honor_backoff=True, req_time=_now(), fresh_within=10.0
        )

    assert not hanging.done()
    assert fetch_mark_after(bed.clone, "master", before) is False
    goes_on.set()
    await hanging


@pytest.mark.asyncio
async def test_a_sync_skipped_for_backoff_on_a_source_with_no_clone_writes_nothing(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    records: list[Record],
) -> None:
    make_origin(git_http.root / "repo.git")
    bed = _Bed(tmp_path, git_http.url("repo.git"), "master")
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    fetcher._record_source_failure(RuntimeError("down"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True, honor_backoff=True)

    assert not bed.clone.exists()
    assert not [r for r in records if "Could not record" in r["message"]]


@pytest.mark.asyncio
async def test_a_pass_s_sync_skipped_for_backoff_writes_no_mark(
    tmp_path: Path, git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    fetcher._record_source_failure(RuntimeError("down"))
    before = time.time() - 0.001

    with GitPolicyFetcher.sync_pass():
        await fetcher.fetch_and_notify_on_changes(force_fetch=True, honor_backoff=True)

    assert fetch_mark_after(bed.clone, "master", before) is None


@pytest.mark.asyncio
async def test_a_sync_that_gives_up_behind_a_running_op_writes_the_failed_mark(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    monkeypatch.setattr(git_fetcher, "git_op_in_flight", lambda _key: True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0)
    before = time.time() - 0.001

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetch_mark_after(bed.clone, "master", before) is False


@pytest.mark.asyncio
async def test_a_sync_whose_wait_for_a_running_op_runs_out_writes_the_failed_mark(
    tmp_path: Path,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bed, _, _ = await _bed(tmp_path, git_http, make_origin)
    fetcher = GitPolicyFetcher(tmp_path, "live", bed.scope.policy)
    monkeypatch.setattr(git_fetcher, "git_op_in_flight", lambda _key: True)

    async def never_gone(_key: str, _timeout: float) -> bool:
        return False

    monkeypatch.setattr(git_fetcher, "wait_for_git_op_gone", never_gone)
    before = time.time() - 0.001

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetch_mark_after(bed.clone, "master", before) is False


@pytest.mark.asyncio
async def test_fresh_claims_never_push_a_branch_refresh_claim_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh-fetch claims are kept apart from the branch-refresh claims.

    A burst of cold starts on more branches than the claims list holds evicts
    only older fresh claims, never the claim of a request held for a missing
    branch.

    Mutation: recording fresh claims in _branch_refresh_requested pushes the
    branch-refresh claim out.
    """
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_TRACKED_MAX", 3)
    held = ("branch", "held-scope", "main")
    scopes_api._record_branch_refresh(held, 1.0)

    async def _published() -> None:
        return None

    for i in range(5):
        asked = scopes_api._ask_for_a_fetch(
            ("a-clone", f"cold-{i}"), _published, 5.0, scope_id="cold"
        )
        assert asked is not None
        assert asked.publish is not None
        await asked.publish

    assert dict(scopes_api._branch_refresh_requested) == {held: 1.0}
    assert _claimed_branches() == ["cold-2", "cold-3", "cold-4"]
