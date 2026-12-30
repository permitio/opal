"""A bundle request survives a pod's not yet fetched branch, and a repoint tells the clients.

A scope's bundle request survives the window in which a pod has not fetched
the scope's branch yet, and a repoint always tells the scope's clients.

Right after PUT /scopes moves a scope to another repository, every pod's clone
of that repository lacks the scope's branch until its own fetch lands. Before
this, GET /scopes/:scope_id/policy answered those requests with a 409 "not
retryable". A client that already has a policy keeps it; one that starts in
that window makes five attempts and then waits, with no policy at all, for the
next policy message, which a pod whose fetch failed or that missed the PUT's
broadcast never sends. Now the route requests a sync of the scope and holds the
request in the clone wait, and every miss of that scope on the worker while the
sync is in flight is held with it. A branch that really does not exist still
gets its 409: at once once a requested sync has had its chance, and after the
hold otherwise.

The other half: a sync triggered by a repoint fetches and then notifies the
scope's clients even when the clone's scope ref already equals the branch
head, which is what a move back to a repository the scope used before looks
like.
"""

import asyncio
import datetime as dt
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, Never, TypedDict, cast, override

import git
import httpx
import httpx2
import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from git import InvalidGitRepositoryError, NoSuchPathError
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.monitoring import metrics
from opal_common.schemas.policy import (
    PolicyBundle,
    PolicyUpdateMessage,
    PolicyUpdateMessageNotification,
)
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import write_clone_id_marker
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    CloneNotPopulatedError,
    GitPolicyFetcher,
    PolicyFetcherCallbacks,
)
from opal_server.scopes import api as scopes_api
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import NewCommitsCallbacks, ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask
from opal_server.tests import scope_policy_clone_wait_test as clone_wait
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT, PutNewOnPut
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import live_scope as _scope
from opal_server.tests.scope_policy_clone_wait_test import idle_clock
from opal_server.tests.scope_policy_clone_wait_test import until as _until
from opal_server.tests.scope_policy_fresh_fetch_test import _now
from starlette.requests import Request

# A fixture of scope_policy_clone_wait_test, which the tests here take by name.
on_idle_clock = clone_wait.on_idle_clock

_WAIT_METRIC = "opal_server.scopes.policy_clone_wait"
_REFRESH_METRIC = "opal_server.scopes.policy_branch_refresh"
_WEBHOOK = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
AUTHOR = git.Actor("test", "test@example.com")
# The fetch a request with no base_hash asks for, with the wait for it at 0.
_ASK = {"force_fetch": True, "honor_backoff": True, "fresh_within": 10.0}

type _Topics = str | list[str]


class FakeScopeRepository(PutNewOnPut):
    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())

    async def put(self, scope: Scope) -> None:
        self._scopes[scope.scope_id] = scope


class RecordingPubSub:
    def __init__(self, *, fail: bool = False) -> None:
        self.published: list[tuple[_Topics, dict[str, Any]]] = []
        self.fail = fail

    async def publish(self, topics: _Topics, data: dict[str, Any] | None = None) -> None:
        if self.fail:
            msg = "broadcaster down"
            raise ConnectionError(msg)
        assert data is not None, "published without its data"
        self.published.append((topics, data))

    def syncs(self) -> list[dict[str, Any]]:
        return [d for t, d in self.published if t == _WEBHOOK]

    def notices(self) -> int:
        """How many policy changes clients were told of."""
        return sum(isinstance(data, PolicyUpdateMessage) for _, data in self.published)


class SlowPubSub(RecordingPubSub):
    """A publish that suspends, as a real broadcaster's does.

    A publish that suspends, as a real broadcaster's does: other requests
    run between a request's claim and the end of its publish.
    """

    def __init__(self, delay: float = 0.05, *, fail: bool = False) -> None:
        super().__init__(fail=False)
        self.delay = delay
        self.fail_after_delay = fail

    @override
    async def publish(self, topics: _Topics, data: dict[str, Any] | None = None) -> None:
        await asyncio.sleep(self.delay)
        if self.fail_after_delay:
            msg = "broadcaster down"
            raise ConnectionError(msg)
        assert data is not None, "published without its data"
        self.published.append((topics, data))


def _service(base_dir: Path, scopes: FakeScopeRepository, pubsub: RecordingPubSub) -> ScopesService:
    """A ScopesService on the fake scope store and pub/sub."""
    return ScopesService(
        base_dir=base_dir,
        scopes=cast(ScopeRepository, scopes),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )


def _mount_scopes_router(
    app: FastAPI, scopes: FakeScopeRepository, pubsub: RecordingPubSub, service: ScopesService
) -> None:
    """Mount the scopes router at /scopes, on the fakes, with authentication off."""
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, scopes),
            cast(JWTAuthenticator, FakeAuthenticator()),
            cast(PubSubEndpoint, pubsub),
            service,
        ),
        prefix="/scopes",
    )


def _app(pubsub: RecordingPubSub, *scopes: Scope) -> FastAPI:
    return _app_with_repository(pubsub, FakeScopeRepository(list(scopes) or [_scope()]))


def _app_with_repository(pubsub: RecordingPubSub, repo: FakeScopeRepository) -> FastAPI:
    service = _service(Path("/unused"), repo, pubsub)
    app = FastAPI()
    _mount_scopes_router(app, repo, pubsub, service)
    return app


def _client(pubsub: RecordingPubSub, *scopes: Scope) -> TestClient:
    return idle_clock.client(_app(pubsub, *scopes))


def _missing() -> Never:
    msg = "Could not find current branch head"
    raise BranchHeadNotFoundError(msg)


def _no_clone() -> Never:
    msg = "/no/such/clone"
    raise NoSuchPathError(msg)


def _half_made() -> Never:
    msg = "/a/clone/just/starting"
    raise InvalidGitRepositoryError(msg)


def _populating() -> Never:
    msg = "No refs/remotes/origin/* yet"
    raise CloneNotPopulatedError(msg)


def _ready() -> PolicyBundle:
    return PolicyBundle(manifest=[], hash="head", data_modules=[], policy_modules=[])


WAIT = 0.3


@pytest.fixture(autouse=True)
def bed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A short wait and poll; per-process state reset.

    The tests whose outcome depends on when a hold ends run on
    ``idle_clock``: through _client, or with the on_idle_clock fixture. Those
    that fetch while a request is held keep the machine's clock, and a wait
    far longer than the fetch.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    # Their defaults, whatever the environment says: the tests that need another cap set it.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 64)
    # No wait for a fresh fetch of a request without base_hash: these requests
    # are about the clone and branch waits (scope_policy_fresh_fetch_test).
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 10.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", WAIT)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 60.0)
    monkeypatch.setattr(scopes_api, "_CLONE_WAIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 0)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight_by_holder", {})
    monkeypatch.setattr(scopes_api, "_branch_refresh_requested", OrderedDict())
    monkeypatch.setattr(scopes_api, "_branch_refresh_publishes", set())
    monkeypatch.setattr(scopes_api, "_branch_refresh_failed_claims", OrderedDict())
    yield
    assert scopes_api._clone_wait_inflight == 0, "a wait slot leaked"
    assert scopes_api._clone_wait_inflight_by_holder == {}, "a scope's slot leaked"
    assert not scopes_api._branch_refresh_publishes, "a publish was left running"


class Emitted(TypedDict):
    """The metrics the route sent: each counter's name and tags, each event's title and tags."""

    increment: list[tuple[str, dict[str, str] | None]]
    event: list[tuple[str, dict[str, str] | None]]


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
    calls: Emitted = {"increment": [], "event": []}

    def event(title: str, message: str, tags: dict[str, str] | None = None) -> None:
        del message  # only the title and tags are asserted on
        calls["event"].append((title, tags))

    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: calls["increment"].append((metric, tags)),
    )
    monkeypatch.setattr(metrics, "event", event)
    monkeypatch.setattr(metrics, "gauge", lambda *_args, **_kwargs: None)
    return calls


def _waits(emitted: Emitted) -> list[dict[str, str]]:
    waits = []
    for metric, tags in emitted["increment"]:
        if metric == _WAIT_METRIC:
            assert tags is not None, "a clone wait counted without its tags"
            waits.append(tags)
    return waits


def _refreshes(emitted: Emitted) -> list[str | None]:
    return [
        (tags or {}).get("outcome")
        for metric, tags in emitted["increment"]
        if metric == _REFRESH_METRIC
    ]


def _key(scope: Scope | None = None) -> tuple[str, ...]:
    """The claim a miss of ``scope``'s branch records: _scope() by default."""
    missing = scope or _scope()
    fetcher = GitPolicyFetcher(Path("/unused"), missing.scope_id, missing.policy)
    return scopes_api._claim_key(missing.scope_id, fetcher, BranchHeadNotFoundError())


def _script(
    monkeypatch: pytest.MonkeyPatch, *outcomes: Callable[[], PolicyBundle]
) -> list[str | None]:
    """make_bundle plays ``outcomes`` in order, the last one repeating.

    The branch wait's one-ref probe defers to it: every poll builds.
    What a poll costs on a real clone is
    test_a_held_poll_is_one_ref_lookup's.
    """
    calls: list[str | None] = []

    def fake(
        _self: GitPolicyFetcher, base_hash: str | None = None, *, head: str | None = None
    ) -> PolicyBundle:
        del head  # the route passes it by keyword; the outcomes are scripted
        calls.append(base_hash)
        return outcomes[min(len(calls) - 1, len(outcomes) - 1)]()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
    monkeypatch.setattr(GitPolicyFetcher, "has_branch_ref", lambda _self: True)
    clone_wait.fetches_work(monkeypatch)
    return calls


class _Gate(TypedDict):
    open: bool
    calls: int


def _gate(monkeypatch: pytest.MonkeyPatch) -> _Gate:
    """make_bundle reports a missing branch until the gate opens.

    make_bundle reports a missing branch until the gate opens: keyed on the
    clone's state, so concurrent requests all see the same thing.
    """
    gate: _Gate = {"open": False, "calls": 0}

    def fake(
        _self: GitPolicyFetcher, _base_hash: str | None = None, *, head: str | None = None
    ) -> PolicyBundle:
        del head  # the route passes it by keyword; the gate decides
        gate["calls"] += 1
        if not gate["open"]:
            _missing()
        return _ready()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
    monkeypatch.setattr(GitPolicyFetcher, "has_branch_ref", lambda _self: True)
    clone_wait.fetches_work(monkeypatch)
    return gate


# --- the bundle route ----------------------------------------------------


def test_a_branch_fetched_while_held_is_served(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The pod's clone lacks the branch, the requested sync brings it, and the client is served.

    The window this exists for: the pod's clone lacks the branch, the sync
    the route requested brings it, and the client gets its bundle.

    Mutation: answering BranchHeadNotFoundError straight away (as before)
    returns 409 and fails here.
    """
    pubsub = RecordingPubSub()
    calls = _script(monkeypatch, _missing, _missing, _ready)

    resp = _client(pubsub).get("/scopes/live/policy?base_hash=abc")

    assert resp.status_code == 200, resp.text
    assert resp.json()["hash"] == "head"
    assert calls == ["abc", "abc", "abc"], "the client's base_hash was not kept"
    # Not forced: only servers whose clone lacks the branch fetch.
    assert pubsub.syncs() == [{"scope_id": "live", "force_fetch": False, "honor_backoff": True}]
    assert _refreshes(emitted) == ["requested"]
    assert _waits(emitted) == [{"outcome": "served", "for": "branch"}]


def test_a_branch_that_never_arrives_gets_the_409_after_the_hold(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The 409 logged after a hold says how long the request waited.

    Mutation: logging the 409 without the exception's waited_seconds says
    "after waiting 0.0s" for a request that was held.
    """
    pubsub = RecordingPubSub()
    calls = _script(monkeypatch, _missing)

    with capture_records() as logs:
        resp = _client(pubsub).get("/scopes/live/policy")

    assert resp.status_code == 409
    assert "retry-after" not in {k.lower() for k in resp.headers}
    assert len(calls) > 1, "the route never re-checked while holding"
    assert len(pubsub.syncs()) == 1
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}]
    [line] = [m["message"] for m in logs.emitted if "non-retryable" in m["message"]]
    assert _waited_figure(line) >= 0.9 * WAIT


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_concurrent_misses_ride_the_first_requests_sync(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """Clients that start on the scope at once are all held and served; only the first asks.

    Several clients start on the scope at once (replicas of one PDP, or many
    PDPs right after a repoint). Every one of them is held and served, and only
    the first asks for the sync.

    Mutation: answering the immediate 409 to a miss while the first request's
    sync is in flight (the claim-only throttle) fails all but one request;
    recording the claim after the publish instead of before it requests one
    sync per request. The publish suspends, so the other misses arrive while
    the first request is still publishing.
    """
    pubsub = SlowPubSub()
    gate = _gate(monkeypatch)
    transport = httpx.ASGITransport(app=_app(pubsub))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:

        async def open_soon() -> None:
            # Opens once every request has missed at least once.
            await _until(lambda: gate["calls"] >= 5)
            gate["open"] = True

        results, _ = await asyncio.gather(
            asyncio.gather(*(client.get("/scopes/live/policy") for _ in range(5))), open_soon()
        )

    assert [r.status_code for r in results] == [200] * 5
    assert len(pubsub.syncs()) == 1, "a concurrent miss requested a second sync"
    assert [w["outcome"] for w in _waits(emitted)] == ["served"] * 5


def test_after_a_requested_sync_has_had_its_chance_a_miss_is_answered_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch that does not exist does not hold every request within the interval.

    A branch that really does not exist must not hold every request: once
    the hold of the first request has run out, misses within the interval get
    the old, immediate 409.
    """
    pubsub = RecordingPubSub()
    client = _client(pubsub)
    _script(monkeypatch, _missing)
    assert client.get("/scopes/live/policy").status_code == 409

    calls = _script(monkeypatch, _missing)
    resp = client.get("/scopes/live/policy")

    assert resp.status_code == 409
    assert len(calls) == 1, "the second miss was held"
    assert len(pubsub.syncs()) == 1, "a second sync was requested"


def test_a_new_interval_requests_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """With an interval shorter than the hold, the next miss requests a sync of its own.

    An interval shorter than the hold: by the time the first hold runs out
    the interval is over, so the next miss requests a sync of its own.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", WAIT / 3)
    pubsub = RecordingPubSub()
    client = _client(pubsub)
    _script(monkeypatch, _missing)
    assert client.get("/scopes/live/policy").status_code == 409
    _script(monkeypatch, _missing, _ready)

    assert client.get("/scopes/live/policy").status_code == 200
    assert len(pubsub.syncs()) == 2


def test_the_interval_is_per_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    pubsub = RecordingPubSub()
    client = _client(pubsub, _scope("one"), _scope("two"))
    _script(monkeypatch, _missing, _ready)
    assert client.get("/scopes/one/policy").status_code == 200
    _script(monkeypatch, _missing, _ready)
    assert client.get("/scopes/two/policy").status_code == 200
    assert [d["scope_id"] for d in pubsub.syncs()] == ["one", "two"]


@pytest.mark.parametrize(
    ("url", "branch"),
    [("https://git/live.git", "right"), ("https://git/other.git", "stale")],
    ids=["branch", "repository"],
)
def test_a_scope_moved_within_the_interval_requests_a_sync_for_its_new_branch(
    monkeypatch: pytest.MonkeyPatch, url: str, branch: str
) -> None:
    """A pod that missed a corrective PUT's broadcast still serves the scope's new branch.

    A stale PUT points the scope at a branch this pod's clone lacks: a miss
    requests a sync and is held, then answered 409. Within the interval the
    corrective PUT moves the scope again, and this pod missed its broadcast, so
    its clone lacks the new branch as well.

    Mutation: keying the claim by the scope alone answers the new branch's
    miss with an immediate 409 and requests nothing, for the rest of the
    interval.
    """
    pubsub = RecordingPubSub()
    scopes = FakeScopeRepository([_scope(branch="stale")])
    client = idle_clock.client(_app_with_repository(pubsub, scopes))
    _script(monkeypatch, _missing)
    assert client.get("/scopes/live/policy").status_code == 409

    scopes._scopes["live"] = _scope(url=url, branch=branch)
    _script(monkeypatch, _missing, _ready)

    assert client.get("/scopes/live/policy").status_code == 200
    assert len(pubsub.syncs()) == 2


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_scopes_without_a_clone_share_one_sync_request(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A pod with no clone of a repository requests one sync per clone for all its scopes.

    A pod with no clone of a repository: every scope on that clone misses
    at once (its preload's clone failed, say). One sync of any of them clones
    it for all, so each worker requests one per clone, and every scope's
    request is held on it. A scope on another repository requests its own.

    Mutation: keying a missing clone's claim by the scope publishes one sync
    request per scope.
    """
    shared = [_scope(f"s{n}", "https://git/shared.git", f"env{n}") for n in range(5)]
    other = _scope("elsewhere", "https://git/other.git", "main")
    pubsub = RecordingPubSub()
    _script(monkeypatch, _no_clone)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_app_with_repository(pubsub, FakeScopeRepository([*shared, other]))
        ),
        base_url="http://bed",
    ) as client:
        responses = await asyncio.gather(
            *(client.get(f"/scopes/{s.scope_id}/policy") for s in [*shared, other])
        )

    assert {r.status_code for r in responses} == {503}
    synced = {d["scope_id"] for d in pubsub.syncs()}
    assert len(pubsub.syncs()) == 2, pubsub.syncs()
    assert "elsewhere" in synced, pubsub.syncs()
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}] * 6


@pytest.mark.parametrize("interval", [0.0, -1.0, float("nan"), float("inf")])
def test_a_disabled_interval_keeps_the_immediate_409(
    monkeypatch: pytest.MonkeyPatch, interval: float
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", interval)
    pubsub = RecordingPubSub()
    calls = _script(monkeypatch, _missing, _ready)

    resp = _client(pubsub).get("/scopes/live/policy")

    assert resp.status_code == 409
    assert len(calls) == 1
    assert not pubsub.syncs()


@pytest.mark.parametrize(
    ("miss", "status", "retry_after"),
    [(_missing, 409, None), (_no_clone, 503, "5")],
    ids=["missing_branch", "no_clone"],
)
def test_with_the_interval_off_a_full_cap_sheds_nothing(
    monkeypatch: pytest.MonkeyPatch,
    emitted: Emitted,
    miss: Callable[[], Never],
    status: int,
    retry_after: str | None,
) -> None:
    """A deployment that has not opted in gets the 409 at once, and the shed count stays.

    The answers and the metrics of a deployment that has not opted in: a
    miss is not a wait, so the shed count the cap is tuned on does not grow.

    Mutation: deciding only after the cap check counts `shed`.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 1)
    pubsub = RecordingPubSub()
    _script(monkeypatch, miss)
    try:
        resp = _client(pubsub).get("/scopes/live/policy")
    finally:
        scopes_api._clone_wait_inflight = 0

    assert resp.status_code == status
    assert resp.headers.get("retry-after") == retry_after
    assert not pubsub.syncs()
    assert _waits(emitted) == []


def test_the_defaults_are_the_wait_off_and_no_prune() -> None:
    """The settings are off in their declaration, so a deployment gets neither without opting in.

    Read from the declaration, which the fixture's values do not touch: a
    deployment gets neither without opting in.
    """
    entries = opal_server_config.entries
    assert entries["SCOPES_POLICY_BRANCH_REFRESH_INTERVAL"].default == 0.0
    assert entries["SCOPES_GIT_FETCH_PRUNE"].default is False


def test_no_clone_wait_means_no_branch_wait_either(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    pubsub = RecordingPubSub()
    calls = _script(monkeypatch, _missing, _ready)

    assert _client(pubsub).get("/scopes/live/policy").status_code == 409
    assert len(calls) == 1
    assert not pubsub.syncs()


def test_a_sync_that_cannot_be_requested_gives_the_interval_back(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A request that cannot hold gets the 409, and its claim is dropped.

    Holding would wait for a fetch nobody asked for, so the request gets the
    409; and the claim is dropped, so the next miss asks again instead of
    getting the immediate 409 for the rest of the interval. The log says why
    the sync could not be requested.

    Mutation: keeping the claim on a failed publish makes the second request
    ride a sync nobody requested: it is answered without any sync being
    published.
    """
    pubsub = RecordingPubSub(fail=True)
    client = _client(pubsub)
    calls = _script(monkeypatch, _missing, _ready)
    with capture_records() as logs:
        assert client.get("/scopes/live/policy").status_code == 409
    assert len(calls) == 1
    [line] = [m["message"] for m in logs.emitted if "could not be requested" in m["message"]]
    assert line.endswith(": ConnectionError: broadcaster down")

    pubsub.fail = False
    _script(monkeypatch, _missing, _ready)
    assert client.get("/scopes/live/policy").status_code == 200
    assert len(pubsub.syncs()) == 1
    assert _refreshes(emitted) == ["publish_failed", "requested"]


def test_a_shed_request_neither_requests_a_sync_nor_uses_up_the_interval(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    pubsub = RecordingPubSub()
    client = _client(pubsub)
    calls = _script(monkeypatch, _missing, _ready)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 1)
    try:
        with capture_records() as logs:
            resp = client.get("/scopes/live/policy")
    finally:
        # The slot is held by "another request"; give it back either way so
        # the fixture's leak check points at a real leak.
        scopes_api._clone_wait_inflight = 0

    assert resp.status_code == 409, "a shed branch wait must answer as before"
    assert len(calls) == 1
    assert not pubsub.syncs(), "a shed request requested a sync"
    assert _waits(emitted) == [{"outcome": "shed", "for": "branch"}]
    # Mutation: a fixed "503" in the cap's line misreports the shed 409.
    [line] = [m["message"] for m in logs.emitted if "-request cap" in m["message"]]
    assert "branch wait" in line, line
    assert "answering 503 or 409" in line, line

    _script(monkeypatch, _missing, _ready)
    assert client.get("/scopes/live/policy").status_code == 200
    assert len(pubsub.syncs()) == 1


def test_a_clone_that_lands_without_the_branch_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The in-loop arm: the clone was still being populated, then lands without the scope's branch.

    The request asks for the sync once and keeps holding.
    """
    pubsub = RecordingPubSub()
    _script(monkeypatch, _populating, _missing, _missing, _ready)

    resp = _client(pubsub).get("/scopes/live/policy")

    assert resp.status_code == 200
    assert pubsub.syncs() == [{"scope_id": "live", "force_fetch": False, "honor_backoff": True}]
    assert _waits(emitted) == [{"outcome": "served", "for": "branch"}]


def test_a_clone_that_lands_without_the_branch_for_good_gets_the_409(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    pubsub = RecordingPubSub()
    _script(monkeypatch, _populating, _missing)

    resp = _client(pubsub).get("/scopes/live/policy")

    assert resp.status_code == 409
    assert len(pubsub.syncs()) == 1
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}]


def test_a_plain_clone_wait_is_tagged_as_one(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    _script(monkeypatch, _populating, _ready)

    assert _client(RecordingPubSub()).get("/scopes/live/policy").status_code == 200
    assert _waits(emitted) == [{"outcome": "served", "for": "clone"}]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("miss", "status"), [(_missing, 409), (_no_clone, 503)], ids=["branch", "no_clone"]
)
async def test_a_client_that_hangs_up_during_a_branch_wait_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted, miss: Callable[[], Never], status: int
) -> None:
    """The 409, or a missing clone's 503, logs no ERROR or WARNING and sends no event.

    The 409, or a missing clone's 503, is shaped for a socket nobody is
    reading: no ERROR or WARNING line and no unavailable event for it, as on
    the clone wait's 503.
    """
    polls = {"n": 0}

    async def hung_up_after_two_polls(_self: Request) -> bool:
        polls["n"] += 1
        return polls["n"] > 2

    monkeypatch.setattr(Request, "is_disconnected", hung_up_after_two_polls)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5.0)
    _script(monkeypatch, miss)

    transport = httpx.ASGITransport(app=_app(RecordingPubSub()))
    with capture_records() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
            resp = await client.get("/scopes/live/policy")

    assert resp.status_code == status
    assert _waits(emitted) == [{"outcome": "disconnected", "for": "branch"}]
    assert not [r["message"] for r in logs.emitted if r["level"].name in ("WARNING", "ERROR")]
    assert not [t for t, _ in emitted["event"] if t == "ScopePolicyUnavailable"], (
        "a client that had hung up still produced a 409 event"
    )


def test_the_claims_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_TRACKED_MAX", 3)
    for n in range(5):
        scopes_api._record_branch_refresh((f"s{n}",), float(n))
    assert list(scopes_api._branch_refresh_requested) == [("s2",), ("s3",), ("s4",)]


def test_a_re_recorded_claim_is_the_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: dropping `move_to_end` evicts a, the scope just claimed again, instead of b."""
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_TRACKED_MAX", 2)
    for n, scope_id in enumerate("abac"):
        scopes_api._record_branch_refresh((scope_id,), float(n))
    assert list(scopes_api._branch_refresh_requested) == [("a",), ("c",)]


@pytest.mark.usefixtures("emitted")
def test_the_failed_claims_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Claims whose publish failed after a newer claim replaced them.

    Mutation: dropping the bound keeps every one of them for the life of the
    worker.
    """
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_TRACKED_MAX", 3)
    key = _key()
    scopes_api._branch_refresh_requested[key] = 99.0  # the newer claim
    for n in range(5):
        scopes_api._branch_refresh_failed(
            key, float(n), None, ConnectionError("no local subscriber"), scope_id="live"
        )
    assert list(scopes_api._branch_refresh_failed_claims) == [
        (key, 2.0),
        (key, 3.0),
        (key, 4.0),
    ]


# --- a repoint fetches and always notifies -------------------------------


def _put(client: TestClient, scope: Scope) -> httpx2.Response:
    return client.put("/scopes", json=scope.model_dump())


def test_put_marks_a_changed_or_unknown_source_as_a_repoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed source, or a scope with no record, notifies and forces the fetch.

    A changed source, and a scope with no previous record (a sibling may
    have left the scope's old ref in a surviving clone), notify and force the
    fetch; an unchanged source keeps the caller's force_fetch.
    """
    monkeypatch.setattr(scopes_api, "verify_private_key_or_throw", lambda _s: None)
    pubsub = RecordingPubSub()
    client = _client(pubsub, _scope(url="https://git/a.git"))

    assert _put(client, _scope(url="https://git/b.git")).status_code == 201
    assert _put(client, _scope(url="https://git/b.git")).status_code == 201
    assert _put(client, _scope("new", url="https://git/b.git")).status_code == 201

    assert [(d["repointed"], d["force_fetch"]) for d in pubsub.syncs()] == [
        (True, True),
        (False, False),
        (True, True),
    ]


@pytest.mark.asyncio
async def test_the_trigger_passes_the_repoint_on() -> None:
    """The watcher hands the sync every flag of a sync request, or that flag's default.

    The watcher hands the sync every flag a published sync request carries,
    and each flag's default for a payload that carries none (one from a server
    without them).

    Mutation: dropping any of these keywords from trigger's sync_scope call
    fails here.
    """
    seen: list[dict[str, Any]] = []

    class Service:
        async def sync_scope(self, **kwargs: Any) -> None:
            seen.append(kwargs)

    task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    task._service = cast(ScopesService, Service())
    every_flag = {
        "scope_id": "s",
        "force_fetch": True,
        "repointed": True,
        "honor_backoff": True,
        "fresh_within": 2.5,
    }
    await task.trigger(_WEBHOOK, every_flag)
    await task.trigger(_WEBHOOK, {"scope_id": "s"})

    flags = ("force_fetch", "notify_all", "honor_backoff", "fresh_within")
    assert [{flag: k[flag] for flag in flags} for k in seen] == [
        {
            "force_fetch": True,
            "notify_all": True,
            "honor_backoff": True,
            "fresh_within": 2.5,
        },
        {
            "force_fetch": False,
            "notify_all": False,
            "honor_backoff": False,
            "fresh_within": None,
        },
    ]
    assert all(isinstance(k["req_time"], dt.datetime) for k in seen)


def _commit(repo: git.Repo, relpath: str, contents: str) -> git.Commit:
    assert repo.working_tree_dir is not None
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    return repo.index.commit(f"update {relpath}", author=AUTHOR, committer=AUTHOR)


@pytest.fixture
def clear_fetcher_caches() -> Iterator[None]:
    def clear() -> None:
        GitPolicyFetcher.repos.clear()
        GitPolicyFetcher.repo_locks.clear()
        GitPolicyFetcher.repos_last_fetched.clear()
        GitPolicyFetcher.source_backoff.clear()

    clear()
    yield
    clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(("repointed", "publishes"), [(False, 1), (True, 2)])
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_repoint_sync_of_an_unmoved_head_notifies(
    tmp_path: Path, *, repointed: bool, publishes: int
) -> None:
    """Through the watcher, the service and a real clone, only a repoint notifies an unmoved head.

    End to end through the watcher, the service and a real clone of a local
    origin: the clone already holds the scope's ref at the branch head (what a
    move back to an earlier repository finds), so only a repoint notifies.

    Mutation: dropping `notify_all=notify_all` where sync_scope builds its
    callbacks makes the repoint case publish once.
    """
    remote = git.Repo.init(tmp_path / "remote", initial_branch="main")
    _commit(remote, "policy/a.rego", "package a\n")
    source = GitPolicyScopeSource(
        source_type="git", url=str(tmp_path / "remote"), auth=NoAuthData()
    )
    scope = Scope(scope_id="s", policy=source)
    pubsub = RecordingPubSub()
    service = _service(tmp_path / "opal", FakeScopeRepository([scope]), pubsub)
    await service.sync_scope(scope_id="s")  # clones; the first sync notifies
    assert pubsub.notices() == 1

    task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    task._service = service
    await task.trigger(_WEBHOOK, {"scope_id": "s", "force_fetch": True, "repointed": repointed})

    assert pubsub.notices() == publishes


@pytest.mark.asyncio
@pytest.mark.parametrize("notify_all", [False, True])
async def test_on_update_names_every_directory_only_for_a_repoint(
    tmp_path: Path, *, notify_all: bool
) -> None:
    """A repoint names every directory, not only the changed one.

    With a head that did move, a repoint still names every directory, not
    only the changed one: the client may have fetched from the other
    repository in between.

    Mutation: changing `previous_head is None or self._notify_all` back to
    `previous_head is None` fails the repoint case.
    """
    source = GitPolicyScopeSource(source_type="git", url="https://git/a.git", auth=NoAuthData())
    repo = git.Repo.init(GitPolicyFetcher.repo_clone_path(tmp_path, source))
    _commit(repo, "one/a.rego", "package one\n")
    old = _commit(repo, "two/b.rego", "package two\n").hexsha
    head = _commit(repo, "one/a.rego", "package one\n\ndefault x := 1\n").hexsha
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(
        tmp_path, "s", source, cast(PubSubEndpoint, pubsub), notify_all=notify_all
    )

    await callbacks.on_update(old, head)

    [(topics, _)] = pubsub.published
    named = " ".join(topics)
    assert "one" in named
    assert ("two" in named) is notify_all


# --- review round 2: bounds, riders, the cap after a publish ---------------


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_rider_is_held_no_longer_than_the_first_requests_deadline(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A request that rides another's sync gets that request's deadline.

    A request that rides another's sync gets that request's deadline, not a
    fresh one: a branch that does not exist holds requests for at most one
    clone wait after the sync was requested.

    Mutation: giving a rider `now + wait` instead of `requested + wait` holds B
    for a full extra wait.
    """
    _script(monkeypatch, _missing)
    transport = httpx.ASGITransport(app=_app(RecordingPubSub()))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:

        async def request_after(delay: float) -> tuple[httpx.Response, float]:
            await asyncio.sleep(delay)
            resp = await client.get("/scopes/live/policy")
            return resp, idle_clock.now

        # The rider arrives late in the first request's hold, so that its own
        # deadline would be well after the first request's.
        (first, first_done), (rider, rider_done) = await asyncio.gather(
            request_after(0), request_after(0.7 * WAIT)
        )

    assert first.status_code == rider.status_code == 409
    gap = rider_done - first_done
    assert gap == pytest.approx(0, abs=1e-6), f"held {gap:.2f}s past the first"
    # Both held to that deadline, not the rider released early.
    assert [w["outcome"] for w in _waits(emitted)] == ["timeout", "timeout"]


def test_a_branch_miss_late_in_a_clone_wait_keeps_the_clone_waits_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clone that lands late without the branch does not restart the wait's budget.

    The in-loop `min`: a clone that lands without the branch late in its
    wait does not restart the budget, which is clamped below the load
    balancer's idle timeout.

    Mutation: `deadline = branch_deadline` instead of the `min` polls well
    past the budget and fails the bound on the polls.
    """
    poll = 0.02
    calls = _script(monkeypatch, *([_populating] * 10 + [_missing]))

    resp = _client(RecordingPubSub()).get("/scopes/live/policy")

    assert resp.status_code == 409
    assert len(calls) <= WAIT / poll + 2, f"{len(calls)} polls for a {WAIT}s budget"


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_an_in_loop_miss_without_a_sync_ends_as_the_clone_wait_it_was(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The clone lands without the branch, and the request may not wait for it.

    The clone lands without the branch, and the request may not wait for it
    (here: no sync can be requested, as on the default-scope path).

    It is the clone wait's end: counted `for: clone`, and its hold is
    carried to the 409 so the route reports it.
    """
    _script(monkeypatch, _populating, _populating, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    with pytest.raises(BranchHeadNotFoundError) as raised:
        await scopes_api._make_bundle_waiting_for_clone(fetcher, None, "live")

    assert raised.value.waited_seconds > 0
    assert _waits(emitted) == [{"outcome": "error", "for": "clone"}]
    # Mutation: settling the miss without the `request_refresh is None` guard
    # counts a failed publish for a sync this path never asks for.
    assert _refreshes(emitted) == []


def test_an_in_loop_miss_after_the_sync_had_its_chance_is_answered_at_once(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    pubsub = RecordingPubSub()
    client = _client(pubsub)
    _script(monkeypatch, _missing)
    assert client.get("/scopes/live/policy").status_code == 409  # its chance

    calls = _script(monkeypatch, _populating, _missing, _ready)
    resp = client.get("/scopes/live/policy")

    assert resp.status_code == 409
    assert len(calls) == 2, "the miss was held after its sync had had its chance"
    assert len(pubsub.syncs()) == 1
    assert _waits(emitted)[-1] == {"outcome": "error", "for": "clone"}


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_riders_of_a_failed_publish_are_released(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A request riding a sync whose publish fails gets the 409 at its next poll.

    A request that rides a sync whose publish then fails is not held for a
    sync nobody requested: at its next poll it gets the 409.

    Mutation: dropping the rider's claim check holds it until the first
    request's deadline (outcome timeout).
    """
    pubsub = SlowPubSub(delay=0.1, fail=True)
    _script(monkeypatch, _missing)
    transport = httpx.ASGITransport(app=_app(pubsub))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:

        async def rider() -> tuple[httpx.Response, float]:
            await asyncio.sleep(0.03)
            started = idle_clock.now
            resp = await client.get("/scopes/live/policy")
            return resp, idle_clock.now - started

        first, (ridden, held) = await asyncio.gather(client.get("/scopes/live/policy"), rider())

    assert first.status_code == ridden.status_code == 409
    # The publish ends 0.07 s after the rider came, and its polls are 0.02 s apart.
    assert held == pytest.approx(0.08), f"the rider was held {held:.2f}s"
    assert {"outcome": "unrequested", "for": "branch"} in _waits(emitted)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_slow_publish_holds_its_slot_while_it_publishes(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """Two scopes' first misses with slow publishes: the second finds the first's slot taken.

    Two scopes' first misses, each with a slow publish: the second finds the
    first's slot taken, before either publish ends.

    Mutation: taking the slot after the publish lets both in, past the cap.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    peak = {"n": 0}
    real = scopes_api._publish_clone_wait_inflight

    def tracking() -> None:
        peak["n"] = max(peak["n"], scopes_api._clone_wait_inflight)
        real()

    monkeypatch.setattr(scopes_api, "_publish_clone_wait_inflight", tracking)
    gate = _gate(monkeypatch)
    transport = httpx.ASGITransport(app=_app(SlowPubSub(), _scope("a"), _scope("b")))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:

        async def open_soon() -> None:
            await asyncio.sleep(0.15)
            gate["open"] = True

        a, b, _ = await asyncio.gather(
            client.get("/scopes/a/policy"), client.get("/scopes/b/policy"), open_soon()
        )

    assert sorted([a.status_code, b.status_code]) == [200, 409]
    assert peak["n"] <= 1, f"{peak['n']} requests held under a cap of 1"
    assert {"outcome": "shed", "for": "branch"} in _waits(emitted)


# --- what is served and stored stays the scope's own -----------------------
#
# Real clones of a local origin, no mocked git: the claims the change rests on
# for the policy a client ends up with.


def _shared_bed(tmp_path: Path) -> tuple[git.Repo, str]:
    """An origin with `main`, and a service whose clone of it every scope on it shares.

    An origin with `main`, and a service whose clone of it is shared by
    every scope on it (the default single shard).
    """
    origin = git.Repo.init(tmp_path / "origin", initial_branch="main")
    _commit(origin, "policy/app.rego", 'package app\n\nmarker := "main"\n')
    return origin, str(tmp_path / "origin")


def _git_scope(scope_id: str, url: str, branch: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData()),
    )


def _push_branch(origin: git.Repo, branch: str, marker: str) -> str:
    """Create ``branch`` on the origin from main, with its own marker; return its head."""
    origin.git.checkout("-b", branch, "main")
    head = _commit(origin, "policy/app.rego", f'package app\n\nmarker := "{marker}"\n').hexsha
    origin.git.checkout("main")
    return head


def _rego(bundle: PolicyBundle) -> list[str]:
    return [m.rego for m in bundle.policy_modules]


class SyncingPubSub(RecordingPubSub):
    """Delivers the webhook topic to a watcher task, and records everything.

    Delivers the webhook topic to a watcher task, as the broadcaster does on
    every leader, and records everything.
    """

    def __init__(self, task: ScopesPolicyWatcherTask) -> None:
        super().__init__()
        self._task = task
        self.syncs_running: list[asyncio.Future[None]] = []

    @override
    async def publish(self, topics: _Topics, data: dict[str, Any] | None = None) -> None:
        await super().publish(topics, data)
        if topics == _WEBHOOK:
            self.syncs_running.append(asyncio.ensure_future(self._task.trigger(_WEBHOOK, data)))


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_held_request_is_served_exactly_its_own_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held request's sync fetches the branch, and the bundle is that branch's own head.

    A pod that missed a PUT's broadcast: the scope's record names a branch
    its shared clone has never fetched. The request is held, its sync fetches,
    and the bundle is the branch's own head, byte for byte, not the content of
    the other branch living in the same clone; the other scope's bundle is
    unchanged by the fetch.

    Mutation: building the bundle from any ref but the scope's branch head
    (the scope ref, or the clone's checked-out branch) fails the content or
    hash assertions.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 30.0)
    origin, url = _shared_bed(tmp_path)
    main_head = origin.head.commit.hexsha
    warm = _git_scope("warm", url, "main")
    scopes = FakeScopeRepository([warm])
    task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    pubsub = SyncingPubSub(task)
    service = _service(tmp_path, scopes, pubsub)
    task._service = service
    await service.sync_scope(scope_id="warm")  # the clone, with main only

    env_head = _push_branch(origin, "env2", "env2")
    # The record a pod that missed the broadcast holds: no sync of it ran here.
    await scopes.put(_git_scope("moved", url, "env2"))

    async with _route_app(scopes, pubsub, service) as client:
        moved = await client.get("/scopes/moved/policy")
        still = await client.get("/scopes/warm/policy")
    await asyncio.gather(*pubsub.syncs_running)

    assert moved.status_code == 200, moved.text
    moved_bundle = PolicyBundle(**moved.json())
    assert moved_bundle.hash == env_head
    assert _rego(moved_bundle) == ['package app\n\nmarker := "env2"\n']

    assert still.status_code == 200
    warm_bundle = PolicyBundle(**still.json())
    assert warm_bundle.hash == main_head
    assert _rego(warm_bundle) == ['package app\n\nmarker := "main"\n']

    # The fetched branch is the origin's, commit for commit.
    clone = git.Repo(GitPolicyFetcher.repo_clone_path(tmp_path, warm.policy))
    assert clone.commit("refs/remotes/origin/env2").hexsha == env_head
    assert clone.commit("refs/remotes/origin/main").hexsha == main_head


class _During(TypedDict, total=False):
    """What the fetch's wrapper does once armed, and the branch it pushed during the fetch."""

    arm: bool
    head: str
    asked: dt.datetime


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_coalesced_sync_finds_a_branch_another_scopes_fetch_brought(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync skips the fetch only after a fetch of the clone that started after the request.

    The coalescing in `_should_fetch` skips a fetch for a branch missing
    from the clone only when a fetch of the same clone started after the
    request. That is sound because a fetch of every branch
    (SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES 0) brings every branch, whichever
    scope asked for it: a branch the origin had when such a fetch started is
    in the clone, so the skip is reached only for a branch the origin did not
    have after the request arrived. Here the sync after another scope's fetch
    finds its branch, at the origin's head, without fetching, and notifies its
    clients. It is the sync a bundle request asks for (``honor_backoff``),
    which skips the notification only while the branch is still missing. A
    fetch that started BEFORE the request does not count, nor does one under
    way when the branch was pushed.

    Mutation: a fetch narrowed to the asking scope's branch fails the first
    part, and so does skipping that sync's notification whether or not the
    branch is there; treating any earlier fetch as an answer fails the second;
    recording a fetch's completion time instead of its start fails the third.
    Dropping the coalescing is
    test_a_burst_for_a_missing_branch_costs_one_fetch's.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 0)
    origin, url = _shared_bed(tmp_path)
    scopes = FakeScopeRepository([_git_scope("warm", url, "main")])
    pubsub = RecordingPubSub()
    service = _service(tmp_path, scopes, pubsub)
    await service.sync_scope(scope_id="warm")
    source_id = GitPolicyFetcher.source_id(_git_scope("warm", url, "main").policy)

    # 1. The branch is pushed, the request arrives, then another scope's
    #    forced sync fetches the shared clone.
    env2_head = _push_branch(origin, "env2", "env2")
    await scopes.put(_git_scope("s2", url, "env2"))
    asked = _now()
    await service.sync_scope(scope_id="warm", force_fetch=True)
    fetched_at = GitPolicyFetcher.repos_last_fetched[source_id]
    assert fetched_at > asked
    told = pubsub.notices()

    await service.sync_scope(scope_id="s2", req_time=asked, honor_backoff=True)

    assert GitPolicyFetcher.repos_last_fetched[source_id] == fetched_at, (
        "the coalesced sync fetched again"
    )
    assert pubsub.notices() == told + 1, "s2's clients were not told"
    clone = git.Repo(GitPolicyFetcher.repo_clone_path(tmp_path, scopes._scopes["s2"].policy))
    assert clone.commit("refs/remotes/origin/env2").hexsha == env2_head

    # 2. A branch pushed after the last fetch started, asked for after the
    #    push: that fetch does not answer the request, so the sync fetches.
    env3_head = _push_branch(origin, "env3", "env3")
    await scopes.put(_git_scope("s3", url, "env3"))
    asked = _now()
    assert fetched_at < asked

    await service.sync_scope(scope_id="s3", req_time=asked)

    assert GitPolicyFetcher.repos_last_fetched[source_id] > asked
    assert clone.commit("refs/remotes/origin/env3").hexsha == env3_head

    # 3. A branch pushed WHILE a fetch runs, after that fetch read the
    #    origin's refs, and asked for before it completes: the fetch did not
    #    bring it, so it must not count as answering the request. This is why
    #    the fetch's start time is recorded, not its completion.
    real_run = git_fetcher_module.run_git_cli_op
    during: _During = {}

    async def run(op: Callable[..., Awaitable[None]], **kwargs: Any) -> None:
        await real_run(op, **kwargs)
        if during.pop("arm", False):
            during["head"] = _push_branch(origin, "env4", "env4")
            during["asked"] = _now()

    monkeypatch.setattr(git_fetcher_module, "run_git_cli_op", run)
    during["arm"] = True
    await service.sync_scope(scope_id="warm", force_fetch=True)
    assert "head" in during, "the fetch did not run"
    await scopes.put(_git_scope("s4", url, "env4"))

    await service.sync_scope(scope_id="s4", req_time=during["asked"])

    assert clone.commit("refs/remotes/origin/env4").hexsha == during["head"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_repoint_whose_fetch_fails_tells_nobody(tmp_path: Path) -> None:
    """A repoint forces the fetch so that its update-all never names a stale head.

    When that fetch fails, nothing is published and the scope's ref does not move: a client is not
    sent back to whatever the clone held from the last time the scope used this repository.

    Mutation: notifying before the fetch, or on its failure, publishes.
    """
    origin, url = _shared_bed(tmp_path)
    scope = _git_scope("s", url, "main")
    pubsub = RecordingPubSub()
    service = _service(tmp_path, FakeScopeRepository([scope]), pubsub)
    await service.sync_scope(scope_id="s")
    published = len(pubsub.published)
    clone = git.Repo(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy))
    ref_before = clone.commit("scopes/s").hexsha

    _commit(origin, "policy/app.rego", 'package app\n\nmarker := "newer"\n')
    (tmp_path / "origin").rename(tmp_path / "gone")  # the remote is unreachable

    task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    task._service = service
    await task.trigger(_WEBHOOK, {"scope_id": "s", "force_fetch": True, "repointed": True})

    # The fetch was attempted, and failed: a failed fetch records a backoff.
    assert GitPolicyFetcher.source_id(scope.policy) in GitPolicyFetcher.source_backoff
    assert len(pubsub.published) == published, "a failed repoint fetch notified clients"
    assert clone.commit("scopes/s").hexsha == ref_before


def test_put_stores_the_record_exactly_as_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The change adds keys to the sync message PUT /scopes publishes, and nothing else.

    The change adds keys to the sync message PUT /scopes publishes, and
    nothing else: the stored record, its data entries included, is the request
    body, and the repoint purge names the old source as before.
    """
    monkeypatch.setattr(scopes_api, "verify_private_key_or_throw", lambda _s: None)
    old = _scope(url="https://git/a.git")
    new = Scope(
        scope_id="live",
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git/b.git",
            branch="env",
            auth=NoAuthData(auth_type="none"),
            directories=["policy"],
        ),
        data={
            "entries": [
                {
                    "url": "https://data.example/v1/facts",
                    "topics": ["policy_data"],
                    "dst_path": "/facts",
                }
            ]
        },
    )
    repo = FakeScopeRepository([old])
    pubsub = RecordingPubSub()
    app = _app_with_repository(pubsub, repo)

    assert TestClient(app).put("/scopes", json=new.model_dump()).status_code == 201

    assert repo._scopes["live"] == new
    assert repo._scopes["live"].model_dump() == new.model_dump()
    purges = [d for t, d in pubsub.published if t == [opal_server_config.SCOPES_PURGE_CHANNEL]]
    assert [(p["source_id"], p["reason"]) for p in purges] == [
        (GitPolicyFetcher.source_id(old.policy), "repoint")
    ]


# --- review round 3: what a hold costs, a missing clone, pruning, claims -----


def _waited_figure(line: str) -> float:
    waited = re.search(r"after waiting (\d+\.\d)s", line)
    assert waited is not None, line
    return float(waited[1])


def _route_app(
    scopes: FakeScopeRepository, pubsub: RecordingPubSub, service: ScopesService
) -> httpx.AsyncClient:
    app = FastAPI()
    _mount_scopes_router(app, scopes, pubsub, service)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bed")


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_held_poll_is_one_ref_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held request polls the scope's one remote-tracking ref and lists no other ref.

    A held request polls the scope's one remote-tracking ref and builds a
    bundle only once it is there, and nothing on its path lists every ref: on a
    clone of a repository with tens of thousands of branches, a listing costs
    seconds, on the shared executor. The miss is logged once, by the route's
    503.

    Mutation: polling make_bundle (as before) builds once per poll, lists
    every ref each time, and logs an ERROR per poll.
    """
    _origin, url = _shared_bed(tmp_path)
    warm = _git_scope("warm", url, "main")
    scopes = FakeScopeRepository([warm, _git_scope("moved", url, "env2")])
    pubsub = RecordingPubSub()  # the sync is requested, and never runs
    service = _service(tmp_path, scopes, pubsub)
    await service.sync_scope(scope_id="warm")  # the clone, without env2

    builds: list[str | None] = []
    real_make_bundle = GitPolicyFetcher.make_bundle

    def counting_make_bundle(
        self: GitPolicyFetcher, base_hash: str | None = None, *, head: str | None = None
    ) -> PolicyBundle:
        builds.append(base_hash)
        return real_make_bundle(self, base_hash, head=head)

    listings: list[int] = []
    real_listall = pygit2.Repository.listall_references

    def counting_listall(self: pygit2.Repository) -> list[str]:
        listings.append(1)
        return real_listall(self)

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", counting_make_bundle)
    monkeypatch.setattr(pygit2.Repository, "listall_references", counting_listall)

    with capture_records() as logs, idle_clock.driving():
        async with _route_app(scopes, pubsub, service) as client:
            resp = await client.get("/scopes/moved/policy")

    assert resp.status_code == 503
    assert [sync["force_fetch"] for sync in pubsub.syncs()] == [True, False]
    assert len(builds) == 1, f"{len(builds)} bundle builds for one held request"
    assert listings == [], "a held request listed every ref in the clone"
    misses = [r for r in logs.emitted if "returning 503" in r["message"]]
    assert len(misses) == 1, [r["message"] for r in misses]
    assert not [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_pod_without_the_clone_requests_a_sync_and_is_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope moved to a repository this pod never cloned is cloned by the sync and served.

    A scope moved to a repository this pod has never cloned, on a pod that
    missed the PUT's broadcast: the request asks for the sync, which clones,
    and is served.

    Mutation: answering NoSuchPathError at once (as before) returns the 503
    with no sync requested.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 30.0)
    origin, url = _shared_bed(tmp_path)
    scopes = FakeScopeRepository([_git_scope("moved", url, "main")])
    task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    pubsub = SyncingPubSub(task)
    service = _service(tmp_path, scopes, pubsub)
    task._service = service

    async with _route_app(scopes, pubsub, service) as client:
        resp = await client.get("/scopes/moved/policy")
    await asyncio.gather(*pubsub.syncs_running)

    assert resp.status_code == 200, resp.text
    assert PolicyBundle(**resp.json()).hash == origin.head.commit.hexsha
    assert len(pubsub.syncs()) == 1


@pytest.mark.usefixtures("on_idle_clock", "clear_fetcher_caches")
@pytest.mark.asyncio
async def test_a_pod_without_the_clone_answers_503_once_the_hold_runs_out(
    tmp_path: Path, emitted: Emitted
) -> None:
    """A sync that brings no clone leaves the request the retryable 503, after the hold.

    The sync is requested but no clone appears: the request gets the
    retryable 503 it got before, after the hold.
    """
    pubsub = RecordingPubSub()
    scopes = FakeScopeRepository([_git_scope("moved", str(tmp_path / "none"), "main")])
    service = _service(tmp_path, scopes, pubsub)

    with capture_records() as logs:
        async with _route_app(scopes, pubsub, service) as client:
            resp = await client.get("/scopes/moved/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert len(pubsub.syncs()) == 1
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}]
    # The hold is reported, as on the other two answers.
    [line] = [m["message"] for m in logs.emitted if "is live but" in m["message"]]
    assert _waited_figure(line) >= 0.9 * WAIT


@pytest.mark.usefixtures("on_idle_clock", "clear_fetcher_caches")
@pytest.mark.asyncio
async def test_a_no_clone_hold_whose_clone_lands_without_the_branch_gets_the_409(
    tmp_path: Path, emitted: Emitted
) -> None:
    """A clone without the branch gets the permanent 409 at the end of the hold.

    The sync clones the repository, and the branch is not in it: the answer
    is the permanent 409 for that, not "clone unavailable", at the end of the
    hold, since a fetch may still bring the branch.

    Mutation: polling only the ref keeps the first attempt's NoSuchPathError
    for the whole hold, and answers 503; raising at the first miss ends the
    hold early as `error`.
    """
    _, url = _shared_bed(tmp_path)
    scope = _git_scope("moved", url, "no-such-branch")
    clone_path = GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy)

    class ClonesOnPublish(RecordingPubSub):
        @override
        async def publish(self, topics: _Topics, data: dict[str, Any] | None = None) -> None:
            await super().publish(topics, data)
            if clone_path.exists():
                return
            started = time.time()
            git.Repo.clone_from(url, clone_path).close()
            write_clone_id_marker(clone_path / ".git", clone_path.name)
            git_fetcher_module._write_fetch_marks(
                clone_path / ".git" / git_fetcher_module._FETCH_MARKS_DIR,
                [git_fetcher_module._FETCH_MARK_ALL],
                started,
            )

    pubsub = ClonesOnPublish()
    scopes = FakeScopeRepository([scope])
    service = _service(tmp_path, scopes, pubsub)

    async with _route_app(scopes, pubsub, service) as client:
        resp = await client.get("/scopes/moved/policy")

    assert resp.status_code == 409, resp.text
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}]


@pytest.mark.parametrize("making", [_half_made, _populating], ids=["half-made", "populating"])
def test_a_no_clone_hold_keeps_holding_through_a_clone_being_made(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted, making: Callable[[], Never]
) -> None:
    """A clone that is not a repository yet, then one with no refs yet.

    Mutation: leaving InvalidGitRepositoryError or CloneNotPopulatedError out
    of the poll's catch ends the hold as `error`, with an early 503.
    """
    pubsub = RecordingPubSub()
    _script(monkeypatch, _no_clone, making, _ready)

    assert _client(pubsub).get("/scopes/live/policy").status_code == 200
    assert _waits(emitted) == [{"outcome": "served", "for": "branch"}]


def test_a_clone_deleted_during_a_branch_hold_keeps_the_hold(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A clone deleted while a request holds for its branch is a miss like any other.

    The clone goes while a request holds for its branch (a recovery deletes
    it to clone again): the poll's one-ref lookup finds no repository, which is
    a miss like any other.

    Mutation: letting that lookup's GitError out ends the hold as `error`,
    with an early 503.
    """
    monkeypatch.setattr(
        GitPolicyFetcher, "make_bundle", lambda _self, _base_hash=None, **_kwargs: _missing()
    )

    resp = _client(RecordingPubSub()).get("/scopes/live/policy")

    assert (resp.status_code, resp.headers.get("retry-after")) == (503, "5")
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloned", [True, False])
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_branch_name_that_cannot_be_a_ref_is_answered_at_once(
    tmp_path: Path, emitted: Emitted, *, cloned: bool
) -> None:
    """No fetch can ever bring ``x~1``: it cannot name a ref.

    The route answers the 409 of a missing branch at once, whether the scope's clone is there or not
    (a clone that is not there would otherwise be a 503 to retry forever), and asks no server for a
    sync, which would fail on the name on every server.

    Mutation: offering such a name the branch wait holds the request for the
    whole wait and publishes a sync request.
    """
    _, url = _shared_bed(tmp_path)
    warm = _git_scope("warm", url, "main")
    moved_url = url if cloned else str(tmp_path / "never-cloned")
    scopes = FakeScopeRepository([warm, _git_scope("moved", moved_url, "x~1")])
    pubsub = RecordingPubSub()
    service = _service(tmp_path, scopes, pubsub)
    await service.sync_scope(scope_id="warm")

    async with _route_app(scopes, pubsub, service) as client:
        resp = await client.get("/scopes/moved/policy")

    assert resp.status_code == 409, resp.text
    assert _waits(emitted) == []
    assert pubsub.syncs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("prune", [True, False])
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_branch_deleted_on_the_remote_leaves_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, prune: bool
) -> None:
    """SCOPES_GIT_FETCH_PRUNE prunes the remote-tracking ref of a branch the remote deleted.

    With SCOPES_GIT_FETCH_PRUNE on, a fetch that asks for a branch the
    remote deleted (its scope's refresh) prunes the branch's remote-tracking
    ref, so the scope that names it misses (and a bundle request waits for the
    branch) instead of being served the deleted branch's last head. The other
    branches' refs, and the scopes' own refs/heads/scopes/* refs, are not
    pruned.

    Mutation: fetching without prune keeps refs/remotes/origin/env2, and its
    stale head is served.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", prune)
    origin, url = _shared_bed(tmp_path)
    _push_branch(origin, "env2", "env2")
    warm = _git_scope("warm", url, "main")
    moved = _git_scope("moved", url, "env2")
    service = _service(tmp_path, FakeScopeRepository([warm, moved]), RecordingPubSub())
    await service.sync_scope(scope_id="warm")
    await service.sync_scope(scope_id="moved")
    clone_path = str(GitPolicyFetcher.repo_clone_path(tmp_path, warm.policy))

    def refs() -> set[str]:
        repo = pygit2.Repository(clone_path)
        try:
            return set(repo.listall_references())
        finally:
            repo.free()

    scope_refs = {r for r in refs() if r.startswith("refs/heads/scopes/")}
    assert scope_refs == {"refs/heads/scopes/warm", "refs/heads/scopes/moved"}
    assert "refs/remotes/origin/env2" in refs()

    origin.git.branch("-D", "env2")
    await service.sync_scope(scope_id="moved", force_fetch=True)

    after = refs()
    assert "refs/remotes/origin/main" in after
    assert scope_refs <= after, "a scope's own ref was pruned"
    if not prune:
        # The default: the stale ref stays, and is what a bundle is built from.
        assert "refs/remotes/origin/env2" in after
        GitPolicyFetcher(tmp_path, "moved", moved.policy).make_bundle()
        return
    assert "refs/remotes/origin/env2" not in after
    with pytest.raises(BranchHeadNotFoundError):
        GitPolicyFetcher(tmp_path, "moved", moved.policy).make_bundle()


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_publish_that_does_not_return_is_bounded_by_the_hold(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A slow broadcast backend does not hold the request past its hold; the claim is kept.

    A slow broadcast backend does not hold the request past its hold, and
    the claim is kept, since the publish may still go out.

    Mutation: awaiting the publish unbounded never answers (the wait_for fails
    it).
    """
    stuck = asyncio.Event()

    async def never_returns() -> None:
        await stuck.wait()

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(BranchHeadNotFoundError) as raised:
        await asyncio.wait_for(
            scopes_api._make_bundle_waiting_for_clone(
                fetcher, None, "live", request_refresh=never_returns
            ),
            5 * WAIT,
        )

    assert loop.time() - started == pytest.approx(WAIT)
    assert _refreshes(emitted) == ["publish_timeout"]
    # Still a wait, reported as one.
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}]
    assert raised.value.waited_seconds == pytest.approx(WAIT)
    assert _key() in scopes_api._branch_refresh_requested
    [publish] = scopes_api._branch_refresh_publishes  # still referenced
    stuck.set()
    await publish
    assert not scopes_api._branch_refresh_publishes


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_failed_publish_gives_back_only_its_own_claim(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A failed publish restores the claim it replaced, and leaves a newer one alone.

    It restores the claim it replaced, and leaves a newer one alone: the
    requests holding for either are not its to release.

    Mutation: popping the scope's entry on any failed publish (as before)
    drops both.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", WAIT / 3)
    claims = scopes_api._branch_refresh_requested

    async def fails() -> Never:
        msg = "no local subscriber"
        raise ConnectionError(msg)

    loop = asyncio.get_running_loop()

    # The claim it replaced, older than the interval, comes back.
    now = loop.time()
    claims[_key()] = now - WAIT
    assert (
        await scopes_api._branch_wait_claim(_key(), fails, now, WAIT, now + WAIT, scope_id="live")
        is None
    )
    assert claims[_key()] == now - WAIT

    # A newer claim recorded while it was publishing stays.
    release = asyncio.Event()

    async def fails_late() -> Never:
        await release.wait()
        msg = "no local subscriber"
        raise ConnectionError(msg)

    now = loop.time()
    pending = asyncio.ensure_future(
        scopes_api._branch_wait_claim(_key(), fails_late, now, WAIT, now + WAIT, scope_id="live")
    )
    await _until(lambda: claims.get(_key()) == now)  # its claim is recorded
    claims[_key()] = now + 1.0  # a newer request's
    release.set()
    assert await pending is None
    assert claims[_key()] == now + 1.0
    assert _refreshes(emitted) == ["publish_failed", "publish_failed"]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_branch_that_lands_as_the_claim_goes_is_served(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A branch that arrives at the poll that would find the claim gone is served.

    The release check runs after the bundle attempt: a branch that arrives
    at the poll that would find the claim gone is served, not answered 409.

    Mutation: checking the claim before the attempt (as before) answers 409.
    """
    claims = scopes_api._branch_refresh_requested
    # A rider: the sync was requested by another request just now.
    claims[_key()] = asyncio.get_running_loop().time()
    real_sleep = asyncio.sleep
    polls: list[float] = []

    async def withdrawn_as_the_second_poll_wakes(delay: float) -> None:
        # Another request's publish failed between the two polls: before
        # anything the second poll does, wherever the check is.
        await real_sleep(delay)
        polls.append(delay)
        if len(polls) == 2:
            del claims[_key()]

    monkeypatch.setattr(asyncio, "sleep", withdrawn_as_the_second_poll_wakes)
    _script(monkeypatch, _missing, _missing, _ready)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    async def not_asked() -> Never:
        msg = "a rider requested a sync"
        raise AssertionError(msg)

    bundle = await scopes_api._make_bundle_waiting_for_clone(
        fetcher, None, "live", request_refresh=not_asked
    )

    assert bundle.hash == "head"
    assert _waits(emitted) == [{"outcome": "served", "for": "branch"}]


def _hold(
    fetcher: GitPolicyFetcher, request_refresh: Callable[[], Awaitable[None]]
) -> asyncio.Task[PolicyBundle]:
    return asyncio.ensure_future(
        scopes_api._make_bundle_waiting_for_clone(
            fetcher, None, "live", request_refresh=request_refresh
        )
    )


async def _not_asked() -> Never:
    msg = "a rider requested a sync"
    raise AssertionError(msg)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_publish_that_fails_after_its_hold_is_given_back_and_reported(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A failed publish drops the claim, and is counted and logged.

    Mutation: only retrieving the exception (as before) leaves the claim for
    the whole interval, with every miss riding a sync that was never sent, and
    nothing counted or logged.
    """
    release = asyncio.Event()

    async def fails_late() -> Never:
        await release.wait()
        msg = "no local subscriber"
        raise ConnectionError(msg)

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    with pytest.raises(BranchHeadNotFoundError):
        await _hold(fetcher, fails_late)
    assert _key() in scopes_api._branch_refresh_requested

    with capture_records() as logs:
        release.set()
        await _until(lambda: "publish_failed" in _refreshes(emitted))

    assert _key() not in scopes_api._branch_refresh_requested
    assert _refreshes(emitted) == ["publish_timeout", "publish_failed"]
    assert [r for r in logs.emitted if r["level"].name == "WARNING"]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_publish_that_took_time_and_failed_reports_that_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer's "after waiting" is what the request was held for.

    Mutation: raising without `_note_wait` reports 0.0s.
    """

    async def fails_late() -> Never:
        await asyncio.sleep(0.05)
        msg = "no local subscriber"
        raise ConnectionError(msg)

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    with pytest.raises(BranchHeadNotFoundError) as raised:
        await _hold(fetcher, fails_late)

    assert raised.value.waited_seconds == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_a_clone_repair_asks_for_no_sync_while_the_publishes_are_at_the_bound(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """With as many publishes pending as the bound, a clone lacking its commit starts none.

    As for a missing branch: with as many publishes pending as the bound,
    a clone that lacks its branch's commit starts none and claims nothing.
    """
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_PUBLISHES_MAX", 1)
    release = asyncio.Event()

    async def pending_publish() -> None:
        await release.wait()

    first = asyncio.ensure_future(pending_publish())
    scopes_api._branch_refresh_publishes.add(first)
    first.add_done_callback(scopes_api._branch_refresh_publishes.discard)

    async def _unexpected() -> Never:
        msg = "a publish started at the bound"
        raise AssertionError(msg)

    key = ("commit", "live", "source", "main")
    now = asyncio.get_running_loop().time()
    await scopes_api._request_clone_repair(key, _unexpected, now, WAIT, scope_id="live")

    assert key not in scopes_api._branch_refresh_requested
    assert _refreshes(emitted) == ["publish_backlog"]
    release.set()
    await first
    await asyncio.sleep(0)  # its done callback


@pytest.mark.asyncio
async def test_a_stuck_broadcast_backend_does_not_pile_up_publishes(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The bound on pending publishes holds per scope per interval.

    Mutation: dropping the bound starts one more publish per scope per
    interval, for the life of the worker.
    """
    monkeypatch.setattr(scopes_api, "_BRANCH_REFRESH_PUBLISHES_MAX", 1)
    release = asyncio.Event()

    async def pending_publish() -> None:
        await release.wait()

    first = asyncio.ensure_future(pending_publish())
    scopes_api._branch_refresh_publishes.add(first)
    first.add_done_callback(scopes_api._branch_refresh_publishes.discard)

    async def _unexpected() -> Never:
        msg = "a publish started past the bound"
        raise AssertionError(msg)

    now = asyncio.get_running_loop().time()
    assert (
        await scopes_api._branch_wait_claim(
            _key(), _unexpected, now, WAIT, now + WAIT, scope_id="live"
        )
        is None
    )
    assert _key() not in scopes_api._branch_refresh_requested
    assert _refreshes(emitted) == ["publish_backlog"]
    release.set()
    await first
    await asyncio.sleep(0)  # its done callback


@pytest.mark.asyncio
@pytest.mark.usefixtures("emitted")
async def test_a_failed_publish_does_not_put_back_a_claim_whose_publish_failed() -> None:
    """Two failed publishes in turn leave no rider holding for a sync nobody published.

    A's publish fails while B's newer claim is current, then B's fails: A's
    riders must not hold for a sync nobody published.

    Mutation: restoring ``previous`` whatever became of it brings A's claim back.
    """
    claims = scopes_api._branch_refresh_requested
    scopes_api._branch_refresh_failed(
        _key(), 1.0, None, ConnectionError("no local subscriber"), scope_id="live"
    )  # nothing current: a's claim is simply gone, and marked failed
    claims[_key()] = 2.0  # b's, which replaced a's
    scopes_api._branch_refresh_failed(
        _key(), 2.0, 1.0, ConnectionError("no local subscriber"), scope_id="live"
    )
    assert _key() not in claims


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ({"origin/main": "sha\n"}, True),
        ({"origin/feature/x": "sha\n"}, True),
        ({"origin/feature/": None}, False),
        ({"origin/main.lock": ""}, False),
        ({"origin/feature/x.lock": ""}, False),
        ({}, False),
    ],
    ids=["ref", "nested", "empty-dir", "lock", "nested-lock", "none"],
)
def test_only_a_written_ref_says_the_clone_has_refs(
    tmp_path: Path, *, layout: dict[str, str | None], expected: bool
) -> None:
    """A clone still being populated is no permanent 409.

    Mutation: answering on the directory's first entry turns a clone still
    being populated into a permanent 409.
    """
    (tmp_path / "refs" / "remotes").mkdir(parents=True)
    for name, content in layout.items():
        path = tmp_path / "refs" / "remotes" / name
        if content is None:
            path.mkdir(parents=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    fetcher = GitPolicyFetcher(tmp_path / "unused", "live", _scope().policy)
    assert fetcher._has_remote_tracking_refs(tmp_path) is expected


def _as_the_fetcher_holds_them(callbacks: NewCommitsCallbacks) -> PolicyFetcherCallbacks:
    """The scope's callbacks as its fetcher holds them, which passes no old head on a first sync."""
    return callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notify_all", "topics", "directories"),
    [(True, ["policy:."], ["."]), (False, [], [])],
    ids=["repoint", "first-sync"],
)
async def test_only_a_repoint_to_a_head_with_no_policy_notifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    notify_all: bool,
    topics: list[str],
    directories: list[str],
) -> None:
    """A repoint drops the old repository's policy, deleted files included.

    A repoint must drop the old repo's policy, deleted files included; an
    ordinary first sync of such a head has nothing to tell.

    Mutation: dropping the root topic leaves a repoint's clients on the old
    policy; dropping the guard on notify_all publishes it on a first sync.
    """
    source = _scope().policy
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    clone.mkdir(parents=True)
    repo = git.Repo.init(clone, initial_branch="main")
    head = _commit(repo, "README.md", "no policy here\n").hexsha
    sent: list[PolicyUpdateMessageNotification] = []

    async def trigger(
        _self: NewCommitsCallbacks,
        notification: PolicyUpdateMessageNotification,
        *,
        reused: bool = False,
    ) -> None:
        assert not reused
        sent.append(notification)

    monkeypatch.setattr(NewCommitsCallbacks, "trigger_notification", trigger)
    callbacks = _as_the_fetcher_holds_them(
        NewCommitsCallbacks(tmp_path, "live", source, UNUSED_PUBSUB_ENDPOINT, notify_all=notify_all)
    )
    await callbacks.on_update(head if notify_all else None, head)
    [notification] = sent
    assert notification.topics == topics
    assert notification.update.changed_directories == directories


def test_a_branch_change_on_one_repository_is_a_repoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """With one shard the branches of a repository share a clone, so the source id stays the same.

    Mutation: comparing only the source id neither forces the fetch nor tells
    the clients, and an already cached branch serves its old head.
    """
    monkeypatch.setattr(scopes_api, "verify_private_key_or_throw", lambda _s: None)
    old = _git_scope("live", "https://git/a.git", "one")
    new = _git_scope("live", "https://git/a.git", "two")
    repo = FakeScopeRepository([old])
    pubsub = RecordingPubSub()
    app = _app_with_repository(pubsub, repo)
    resp = TestClient(app).put("/scopes", json=new.model_dump())
    assert resp.status_code == 201
    synced = [data for _, data in pubsub.published if data.get("scope_id") == "live"]
    assert synced[-1]["repointed"] is True
    assert synced[-1]["force_fetch"] is True
    purges = [t for t, _ in pubsub.published if t == [opal_server_config.SCOPES_PURGE_CHANNEL]]
    assert not purges  # the clone stays: only the branch changed


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_publish_that_raises_timeout_error_itself_is_a_failed_publish(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """A hold that runs out is told apart from a publish that failed.

    Mutation: `wait_for` (as before) takes it for the hold running out: the
    claim is kept and the request held for a sync never sent.
    """

    async def times_out() -> Never:
        msg = "the broadcast backend timed out"
        raise TimeoutError(msg)

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    with pytest.raises(BranchHeadNotFoundError) as raised:
        await _hold(fetcher, times_out)

    assert raised.value.waited_seconds == 0
    assert _refreshes(emitted) == ["publish_failed"]
    assert _key() not in scopes_api._branch_refresh_requested


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_riders_of_a_failed_publish_are_released_when_it_restores_a_claim(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The failed publish puts back the older claim it replaced.

    The failed publish puts back the older claim it replaced, so the entry
    is there, but older than the claim its riders hold for.

    Mutation: releasing only on `current is None` holds the rider until its
    deadline.
    """
    claims = scopes_api._branch_refresh_requested
    loop = asyncio.get_running_loop()
    # Older than the fixture's 60 s interval: the first miss requests a sync.
    seeded = claims[_key()] = loop.time() - 120.0
    release = asyncio.Event()

    async def fails_when_released() -> Never:
        await release.wait()
        msg = "no local subscriber"
        raise ConnectionError(msg)

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    first = _hold(fetcher, fails_when_released)
    await _until(lambda: claims[_key()] != seeded)
    rider = _hold(fetcher, _not_asked)
    await _until(lambda: scopes_api._clone_wait_inflight == 2)
    release.set()

    with pytest.raises(BranchHeadNotFoundError):
        await first
    with pytest.raises(BranchHeadNotFoundError) as raised:
        await rider

    assert claims[_key()] == seeded
    assert raised.value.waited_seconds == pytest.approx(scopes_api._CLONE_WAIT_POLL_SECONDS)
    assert _waits(emitted) == [{"outcome": "unrequested", "for": "branch"}]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_newer_claim_does_not_release_a_request_holding_for_an_older_one(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """With an interval shorter than the wait, a later miss records a claim of its own.

    An interval shorter than the wait: a later miss records a claim of its
    own, and the sync the first request holds for did go out.

    Mutation: releasing on `current != claim` ends the first request
    `unrequested`.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", WAIT / 3)
    claims = scopes_api._branch_refresh_requested
    loop = asyncio.get_running_loop()
    requested = []

    async def publishes() -> None:
        requested.append(loop.time())

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    first = _hold(fetcher, publishes)
    await _until(lambda: requested)
    claimed = claims[_key()]
    await _until(lambda: loop.time() - claimed >= WAIT / 3)
    later = _hold(fetcher, publishes)

    for held in (first, later):
        with pytest.raises(BranchHeadNotFoundError):
            await held

    assert len(requested) == 2
    assert _waits(emitted) == [{"outcome": "timeout", "for": "branch"}] * 2


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_an_in_loop_publish_is_bounded_by_the_clone_waits_deadline(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The in-loop claim keeps the request's deadline within the clone wait's budget.

    Mutation: passing a later deadline to the in-loop `_branch_wait_claim`
    holds the request past the clone wait's budget.
    """
    stuck = asyncio.Event()

    async def never_returns() -> None:
        await stuck.wait()

    _script(monkeypatch, _populating, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(BranchHeadNotFoundError):
        await asyncio.wait_for(_hold(fetcher, never_returns), 5 * WAIT)

    assert loop.time() - started == pytest.approx(WAIT)
    assert _refreshes(emitted) == ["publish_timeout"]
    [publish] = scopes_api._branch_refresh_publishes
    stuck.set()
    await publish


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_request_cancelled_in_its_publish(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted, *, fails: bool
) -> None:
    """A client that goes away during the publish leaves the claim unless the publish fails.

    The client goes away while the sync request is being published: the
    publish still ends, and the claim stands unless it then fails.

    Mutation: not watching the publish on cancellation leaves a late failure
    unreported, with the claim kept.
    """
    release = asyncio.Event()

    async def publishes() -> None:
        await release.wait()
        if fails:
            msg = "no local subscriber"
            raise ConnectionError(msg)

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)
    held = _hold(fetcher, publishes)
    await _until(lambda: scopes_api._branch_refresh_publishes)

    held.cancel()
    with pytest.raises(asyncio.CancelledError):
        await held
    assert _key() in scopes_api._branch_refresh_requested
    assert scopes_api._clone_wait_inflight == 0

    release.set()
    await _until(lambda: not scopes_api._branch_refresh_publishes)

    assert (_key() in scopes_api._branch_refresh_requested) is not fails
    assert _refreshes(emitted) == (["publish_failed"] if fails else [])


@pytest.mark.parametrize(
    ("fails", "source"),
    # An unchanged source and a new scope publish no purge.
    [
        ("put", "moved"),
        ("purge", "moved"),
        ("sync", "moved"),
        ("put", "same"),
        ("sync", "same"),
        ("put", "new"),
        ("sync", "new"),
        ("put", "unreadable"),
        ("sync", "unreadable"),
    ],
)
def test_a_put_that_loses_the_repoint_flag_says_so(
    monkeypatch: pytest.MonkeyPatch, fails: str, source: str
) -> None:
    """The retry cannot tell: it sees old == new.

    The request that failed can. A create logs it too: a deleted scope's ref can outlive it in a
    shared clone, so its retry is not sure to notify. So does a PUT that could not read the previous
    record, which it treats as a repoint.

    Mutation: dropping the `except` logs nothing; skipping a create, or a PUT
    whose previous record could not be read, logs nothing for that case.
    """
    monkeypatch.setattr(scopes_api, "verify_private_key_or_throw", lambda _s: None)

    class FailingPubSub(RecordingPubSub):
        @override
        async def publish(self, topics: _Topics, data: dict[str, Any] | None = None) -> None:
            purge = topics == [opal_server_config.SCOPES_PURGE_CHANNEL]
            if fails == ("purge" if purge else "sync"):
                msg = "no local subscriber"
                raise ConnectionError(msg)
            await super().publish(topics, data)

    class FailingScopes(FakeScopeRepository):
        @override
        async def put(self, scope: Scope) -> None:
            await super().put(scope)
            if fails == "put":
                msg = "the store answered with an error"
                raise ConnectionError(msg)

        @override
        async def get(self, scope_id: str) -> Scope:
            if source == "unreadable":
                msg = "the store answered with an error"
                raise ConnectionError(msg)
            return await super().get(scope_id)

    old = _scope(url="https://git/a.git")
    new = _scope(url="https://git/a.git" if source == "same" else "https://git/b.git")
    repo = FailingScopes([] if source == "new" else [old])
    pubsub = FailingPubSub()
    app = _app_with_repository(pubsub, repo)

    with capture_records() as logs:
        resp = TestClient(app, raise_server_exceptions=False).put("/scopes", json=new.model_dump())

    assert resp.status_code == 500
    warned = [
        r
        for r in logs.emitted
        if r["level"].name == "WARNING" and r["message"].startswith("Repoint of scope")
    ]
    assert len(warned) == (0 if source == "same" else 1)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_publish_that_ends_cancelled_gives_its_claim_back(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The publish is cancelled and its request is not.

    Mutation: treating only a raised exception as a failure lets the
    CancelledError through the request, with the claim kept and nothing
    counted.
    """

    async def cancelled() -> Never:
        raise asyncio.CancelledError

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    with pytest.raises(BranchHeadNotFoundError):
        await _hold(fetcher, cancelled)

    assert _key() not in scopes_api._branch_refresh_requested
    assert _refreshes(emitted) == ["publish_failed"]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_an_abandoned_publish_that_ends_cancelled_gives_its_claim_back(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """Mutation: the done callback skipping a cancelled publish keeps the claim for the interval."""
    stuck = asyncio.Event()

    async def never_returns() -> None:
        await stuck.wait()

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)
    with pytest.raises(BranchHeadNotFoundError):
        await _hold(fetcher, never_returns)
    [publish] = scopes_api._branch_refresh_publishes

    publish.cancel()
    await _until(lambda: "publish_failed" in _refreshes(emitted))

    assert _key() not in scopes_api._branch_refresh_requested
    assert _refreshes(emitted) == ["publish_timeout", "publish_failed"]


def test_a_request_that_finds_a_clone_just_starting_is_held(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
    """The first attempt agrees with the polls about a half-made clone.

    Mutation: leaving InvalidGitRepositoryError out of the first attempt's
    catch answers the immediate 503.
    """
    pubsub = RecordingPubSub()
    _script(monkeypatch, _half_made, _ready)

    assert _client(pubsub).get("/scopes/live/policy").status_code == 200
    assert len(pubsub.syncs()) == 1
    assert _waits(emitted) == [{"outcome": "served", "for": "branch"}]


def test_a_hold_that_ends_in_an_unclassified_error_reports_its_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait's ``except Exception`` arm logs how long the request held.

    Mutation: not carrying the hold in the wait's `except Exception` arm
    logs "after waiting 0.0s" next to the line that says how long it held.
    """

    def tree_walk_failed() -> Never:
        msg = "tree walk failed"
        raise OSError(msg)

    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5.0)
    _script(monkeypatch, *([_populating] * 10 + [tree_walk_failed]))

    with capture_records() as logs:
        resp = _client(RecordingPubSub()).get("/scopes/live/policy")

    assert resp.status_code == 503
    [line] = [m["message"] for m in logs.emitted if "is live but" in m["message"]]
    assert _waited_figure(line) >= 0.1


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize("abandoned", [False, True], ids=["awaited", "abandoned"])
async def test_a_failed_publish_restores_the_claim_a_request_is_still_riding(
    monkeypatch: pytest.MonkeyPatch, emitted: Emitted, *, abandoned: bool
) -> None:
    """A request cancelled during its publish while another is held for its sync is abandoned.

    An interval shorter than the wait: request A's sync went out and A is
    still held for it when B's publish fails. Abandoned is B cancelled during
    its publish, since a hold of B's own would outlast A's.

    Mutation: deleting the claim instead of restoring the one it replaced ends
    A `unrequested`; in the abandoned case, so does passing no `previous` to
    the done callback.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", WAIT / 3)
    claims = scopes_api._branch_refresh_requested
    loop = asyncio.get_running_loop()
    release = asyncio.Event()

    async def publishes() -> None:
        pass

    async def fails_when_released() -> Never:
        await release.wait()
        msg = "no local subscriber"
        raise ConnectionError(msg)

    _script(monkeypatch, _missing)
    fetcher = GitPolicyFetcher(Path("/unused"), "live", _scope().policy)

    first = _hold(fetcher, publishes)
    await _until(lambda: _refreshes(emitted) == ["requested"])
    claimed = claims[_key()]
    await _until(lambda: loop.time() - claimed >= WAIT / 3)

    later = _hold(fetcher, fails_when_released)
    await _until(lambda: claims[_key()] != claimed)
    if abandoned:
        later.cancel()
    release.set()
    await _until(lambda: "publish_failed" in _refreshes(emitted))
    assert claims[_key()] == claimed

    with pytest.raises(BranchHeadNotFoundError):
        await first
    with pytest.raises(asyncio.CancelledError if abandoned else BranchHeadNotFoundError):
        await later

    assert _refreshes(emitted) == ["requested", "publish_failed"]
    # A request cancelled in its publish held a slot, so it counts as a wait.
    timed_out = {"outcome": "timeout", "for": "branch"}
    cancelled = {"outcome": "cancelled", "for": "branch"}
    assert _waits(emitted) == ([cancelled, timed_out] if abandoned else [timed_out])


# --- a branch whose commit the clone lost ------------------------------------


def _gut_object_store(clone_path: Path) -> None:
    """What a crash mid-gc or a corrupt disk leaves: refs intact, objects gone."""
    git_dir = Path(clone_path) / ".git"
    (git_dir / "objects").rename(Path(clone_path).parent / "objects-moved-away")
    (git_dir / "objects" / "pack").mkdir(parents=True)


@pytest.mark.parametrize(
    ("interval", "wait"),
    [(60.0, WAIT), (0.0, WAIT), (60.0, 0.0)],
    ids=["interval-on", "interval-off", "wait-off"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("clear_fetcher_caches")
async def test_a_branch_whose_commit_is_gone_requests_the_sync_that_repairs_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: Emitted,
    interval: float,
    wait: float,
) -> None:
    """A clone with the branch's ref but not its commit gets a retryable 503 and one sync.

    The clone has the branch's ref but not the commit it names: the request
    gets the retryable 503 at once, and, as for a missing branch, asks for one
    sync of the scope per interval. That sync finds the commit gone, deletes
    the clone and clones it again, and the next request is served. With the
    interval or the wait off it asks for none, as for the branch wait. The
    fetch that a client with no policy asks for repairs the clone then.

    Mutation: answering the 503 without asking for the sync fails the
    interval-on case.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", interval)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", wait)
    origin, url = _shared_bed(tmp_path)
    scope = _git_scope("live", url, "main")
    scopes = FakeScopeRepository([scope])
    pubsub = RecordingPubSub()
    service = _service(tmp_path, scopes, pubsub)
    await service.sync_scope(scope_id="live")
    pubsub.published.clear()
    _gut_object_store(GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy))
    GitPolicyFetcher.reset_caches()

    async with _route_app(scopes, pubsub, service) as client:
        first = await client.get("/scopes/live/policy")
        again = await client.get("/scopes/live/policy")
        requested = pubsub.syncs()
        for sync in requested:
            await service.sync_scope(**sync)
        repaired = await client.get("/scopes/live/policy")

    assert first.status_code == 503, first.text
    assert first.headers["retry-after"] == "5"
    assert again.status_code == 503
    fetch, *refreshes = requested
    assert fetch == {"scope_id": "live", **_ASK}
    if interval and wait:
        assert refreshes == [{"scope_id": "live", "force_fetch": False, "honor_backoff": True}], (
            "one sync per interval"
        )
        assert _refreshes(emitted) == ["requested"]
    else:
        assert refreshes == []
    assert repaired.status_code == 200, repaired.text
    assert PolicyBundle(**repaired.json()).hash == origin.head.commit.hexsha
