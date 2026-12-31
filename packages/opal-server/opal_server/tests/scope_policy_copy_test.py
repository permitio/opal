"""A policy request for a branch that this server's clone lacks is answered from the copy in Redis.

A branch is deleted, and a server that has it in its clone stores a copy of its policy. A server
that started since, with an empty disk, never gets the branch. It answered each request with a 503
or a 409, and its clients had no policy. Now it serves the copy, asks Git all the same, and tells
the clients that asked before there was a copy.

The routes, the leaders and the clones are real ones, of a repository on local disk. Redis is a
stand-in. Who writes and removes the copies is in policy_copies_test.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Mapping
from pathlib import Path
from typing import Any, cast, override
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy import PolicyBundle, PolicyUpdateMessage
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.scopes import api as scopes_api
from opal_server.scopes import policy_copies
from opal_server.scopes import refused as refused_module
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.policy_copies import PolicyCopies
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService, _notice_of
from opal_server.scopes.source_changes import SourceChanges, move_field
from opal_server.tests import scope_filter_changes_test as filter_changes
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.policy_copies_fakes import Fleet, Server
from opal_server.tests.policy_copies_test import _warnings
from opal_server.tests.repoint_notify_all_test import PubSub
from opal_server.tests.scope_fakes import DisabledAuthenticator
from opal_server.tests.scope_leader import _running
from opal_server.tests.scope_move_test import _fetched_an_hour_ago
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.scope_refused_test import (
    _REFUSED_TOPIC,
    _WEBHOOK_TOPIC,
    _Backbone,
    _refusal,
)

# The settings and caches of a test. No request waits for a fetch or a clone.
_state = filter_changes._state

type _Emitted = list[tuple[str, dict[str, str] | None]]


class _Endpoint(_Backbone):
    """What a server publishes on. Its leader hears of the scopes that were refused."""

    def __init__(self) -> None:
        super().__init__()
        #: Whether the leader hears of the syncs that requests ask for. If not, nothing is fetched.
        self.asks_are_heard = False
        #: Whether the notices to clients fail now.
        self.refuses_notices = False

    @override
    async def publish(self, topics: str | list[str], data: object = None) -> None:
        if self.refuses_notices and isinstance(data, PolicyUpdateMessage):
            msg = "the broker is gone"
            raise ConnectionError(msg)
        if topics == _WEBHOOK_TOPIC and not self.asks_are_heard:
            await PubSub.publish(self, topics, data)
            return
        await super().publish(topics, data)


class _NewServer:
    """A server that started with an empty disk: its leader, and the routes of a worker."""

    def __init__(self, fleet: Fleet, *, knows_moves: bool = False) -> None:
        self.endpoint = _Endpoint()
        self.server = fleet.new_server("new", endpoint=self.endpoint)
        self.leader = self.server.leader
        self.endpoint.leader = self.leader.task
        self.refused = self.leader.service.refused
        self._redis = fleet.redis
        self._changes = SourceChanges(fleet.store.db)
        fleet.sets("BASE_DIR", str(self.server.base_dir))
        scopes = cast(ScopeRepository, fleet.store)
        endpoint = cast(PubSubEndpoint, self.endpoint)
        worker = ScopesService(self.server.base_dir, scopes, endpoint)
        app = FastAPI()
        app.include_router(
            init_scope_router(
                scopes,
                cast(JWTAuthenticator, DisabledAuthenticator()),
                endpoint,
                worker,
                source_changes=self._changes if knows_moves else None,
                policy_copies=PolicyCopies.if_on(scopes, worker),
            ),
            prefix="/scopes",
        )
        self._http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        )

    async def notes_move(self, scope_id: str) -> None:
        """Store that a scope moves now to where its record has it, as the PUT does."""
        fetcher = self.server.fetcher(scope_id)
        place = move_field(scope_id, fetcher.clone_source_id, fetcher.branch)
        await self._changes.note_move(place)

    async def policy(self, scope_id: str, base_hash: str | None = None) -> httpx.Response:
        params = {} if base_hash is None else {"base_hash": base_hash}
        return await self._http.get(f"/scopes/{scope_id}/policy", params=params)

    async def refuses(self, scope_id: str, base_hash: str | None = None) -> int:
        """Ask for a policy that is refused, and wait until the leader knows: the status."""
        noted = self._times_noted(scope_id)
        answer = await self.policy(scope_id, base_hash)
        assert "policy_modules" not in answer.json()
        await until(lambda: self._times_noted(scope_id) > noted)
        await self._has_told()
        return answer.status_code

    def _times_noted(self, scope_id: str) -> int:
        return sum(
            topics == _REFUSED_TOPIC and scope_id in data["scope_ids"]
            for topics, data in self.endpoint.published
        )

    async def _has_told(self) -> None:
        """Wait until the leader has looked at the branch that it is to look at by now.

        With a copy that is no help to a scope, each look for copies has it look once more, and it
        is never done: then the look that began after this one has ended.
        """
        began = self._looks.await_count
        await until(
            lambda: not self.refused._changed.is_set() or self._looks.await_count >= began + 2
        )

    async def has_looked(self) -> None:
        """Wait until the leader looked for copies as they are now, and did what comes of it.

        A look begins with the wanted list: it has ended once the next one but one reads that.
        """
        before = self._redis.sent.count("hash")
        await until(lambda: self._redis.sent.count("hash") >= before + 2)
        await self._has_told()

    async def settled(self) -> None:
        """Wait until every sync that the leader was asked for has ended."""
        await until(lambda: all(sync.done() for sync in self.endpoint.syncs))
        await asyncio.gather(*self.endpoint.syncs)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """The leader looks after the copies, and tells refused scopes, within the block.

        It runs no fetch by itself: those are due after some seconds, and change the answers.
        """
        service = self.leader.service
        look = service._look_at_refused
        with patch.object(service, "_look_at_refused", wraps=look) as self._looks:
            async with (
                _running(service.tell_owed_scopes()),
                _running(service.tell_refused_scopes()),
                self.server.runs(),
            ):
                yield

    def asks(self) -> list[dict[str, Any]]:
        """The fetches that policy requests asked for."""
        return [
            data
            for topics, data in self.endpoint.published
            if topics == _WEBHOOK_TOPIC and "fresh_within" in data
        ]


@pytest.fixture
def fleet(tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    """Servers of the scopes ``s0`` on master and ``s1`` on dev.

    Their leaders look for copies every millisecond. Without that pause they hold the GIL, and on
    Linux a request can then wait seconds for its thread to get it.
    """
    monkeypatch.setattr(refused_module, "NOTE_PACE", 0.02)
    monkeypatch.setattr(policy_copies, "_WANTED_PACE", 0.001)
    fleet = Fleet(tmp_path / "servers", git_origin, monkeypatch)
    fleet.puts("s0", "master")
    fleet.puts("s1", "dev")
    return fleet


async def _dev_is_lost(
    fleet: Fleet, *, has_clone: bool = True
) -> tuple[Server, _NewServer, Mapping[str, str]]:
    """A server that has dev, one that started once dev was deleted, and the commit dev was at."""
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    new = _NewServer(fleet)
    if has_clone:
        await new.server.syncs()
    return old, new, lost


def _outcomes(emitted: _Emitted) -> list[str]:
    """How the requests ended that looked for a copy."""
    return [
        tags["outcome"]
        for metric, tags in emitted
        if metric == scopes_api._FROM_COPY_METRIC and tags is not None
    ]


# --- a request that finds a copy -----------------------------------------------------


@pytest.mark.parametrize("has_clone", [True, False])
@pytest.mark.parametrize("holds_the_copy_s_commit", [True, False])
@pytest.mark.asyncio
async def test_a_branch_the_server_never_had_is_served_from_the_copy_at_once(
    fleet: Fleet,
    emitted: _Emitted,
    monkeypatch: pytest.MonkeyPatch,
    *,
    has_clone: bool,
    holds_the_copy_s_commit: bool,
) -> None:
    """All of the policy, also to a client that has that commit. Git is asked behind its back.

    Mutation: with the copy as the last resort, each request waits for a fetch first, which is
    counted. Without the ask, a branch that is back is only found by the next check.
    """
    old, new, lost = await _dev_is_lost(fleet, has_clone=has_clone)
    await old.hears(lost=lost)
    fleet.sets("SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 1.0)
    fleet.sets("SCOPES_POLICY_CLONE_WAIT_SECONDS", 1.0)
    # However long the two requests take here.
    monkeypatch.setattr(scopes_api, "_ASK_AGAIN_SECONDS", 3600.0)
    del emitted[:]

    base_hash = lost["dev"] if holds_the_copy_s_commit else None
    answers = [await new.policy("s1", base_hash) for _ in range(2)]

    assert [answer.status_code for answer in answers] == [200, 200]
    policy = old.fetcher("s1").make_bundle()
    assert policy.old_hash is None
    assert [PolicyBundle.model_validate(answer.json()) for answer in answers] == [policy] * 2
    assert {metric for metric, _ in emitted} == {scopes_api._FROM_COPY_METRIC}
    assert _outcomes(emitted) == ["served", "served"]
    await until(new.asks)
    [ask] = new.asks()
    assert (ask["scope_id"], ask["honor_backoff"]) == ("s1", True)


@pytest.mark.parametrize("has_clone", [True, False])
@pytest.mark.asyncio
async def test_a_client_of_another_commit_keeps_the_policy_it_has(
    fleet: Fleet, emitted: _Emitted, *, has_clone: bool
) -> None:
    """Its commit may be a newer one, and some clients load an older policy without a check."""
    old, new, lost = await _dev_is_lost(fleet, has_clone=has_clone)
    await old.hears(lost=lost)
    del emitted[:]

    answer = await new.policy("s1", fleet.head("master"))

    assert (answer.status_code, answer.headers["retry-after"]) == (503, "5")
    assert _outcomes(emitted) == ["other_commit"]
    await until(new.asks)


@pytest.mark.asyncio
async def test_a_branch_that_the_clone_has_comes_before_its_copy(fleet: Fleet) -> None:
    """The copy is of the commit that another server had, which can be an older one."""
    behind = await fleet.server("behind")
    had = fleet.head("dev")
    newest = fleet.origin.commit("dev")
    new = _NewServer(fleet)
    await new.server.syncs()
    fleet.deletes("dev")
    await behind.hears(lost={"dev": had})
    del fleet.redis.gets[:]

    answer = await new.policy("s1")

    assert (answer.status_code, answer.json()["hash"]) == (200, newest)
    assert fleet.redis.gets == []


@pytest.mark.asyncio
async def test_a_branch_that_comes_back_while_the_copy_is_read_is_served(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its clients were told of the new commit then, and would get the old policy after that.

    Mutation: without a second look at the clone the answer is the copy.
    """
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    fleet.sets("SCOPES_STORE_READ_TIMEOUT", 0.0)
    fleet.origin.branch("dev")
    newest = fleet.origin.commit("dev")
    get = fleet.redis.get
    del fleet.redis.gets[:]

    async def _get(key: str) -> bytes | None:
        stored = await get(key)
        await new.leader.refresh("s1")
        return stored

    monkeypatch.setattr(fleet.redis, "get", _get)

    answer = await new.policy("s1")

    assert len(fleet.redis.gets) == 1
    assert (answer.status_code, answer.json()["hash"]) == (200, newest)


@pytest.mark.asyncio
async def test_a_copy_that_comes_while_a_request_waits_for_git_answers_it(
    fleet: Fleet, emitted: _Emitted, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: with one look, before the wait, the client gets a 409 and is told later."""
    monkeypatch.setattr(scopes_api, "_FRESH_FETCH_POLL_SECONDS", 0.02)
    old, new, lost = await _dev_is_lost(fleet)
    fleet.sets("SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", scopes_api._CLONE_WAIT_MAX_SECONDS)
    del emitted[:]

    request = asyncio.create_task(new.policy("s1"))
    await until(new.asks)
    await old.hears(lost=lost)
    assert not request.done()
    [ask] = new.asks()
    await new.leader.hears(ask)
    answer = await request

    assert (answer.status_code, answer.json()["hash"]) == (200, lost["dev"])
    assert _outcomes(emitted) == ["served"]


# --- a scope that moved onto the branch ----------------------------------------------


@pytest.mark.parametrize("holds_the_copy_s_commit", [True, False])
@pytest.mark.asyncio
async def test_a_scope_that_moves_onto_a_branch_that_is_back_gets_the_branch_as_it_is_now(
    fleet: Fleet, *, holds_the_copy_s_commit: bool
) -> None:
    """No scope was on the branch when it was pushed again, so no check removed its copy.

    Mutation: with the copy before the wait for the fetch, the answer is the policy of the commit
    the branch was at when it was deleted, days ago.
    """
    fleet.clock.now = time.time() - 3600
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    new = _NewServer(fleet, knows_moves=True)
    await new.server.syncs()
    _fetched_an_hour_ago(new.server.fetcher("s1")._repo_path)
    await old.hears(lost=lost)
    fleet.origin.branch("dev")
    newest = fleet.origin.commit("dev")
    new.endpoint.asks_are_heard = True

    await new.notes_move("s1")
    answer = await new.policy("s1", lost["dev"] if holds_the_copy_s_commit else None)
    await new.settled()

    assert (answer.status_code, answer.json()["hash"]) == (200, newest)


@pytest.mark.parametrize("has_clone", [True, False])
@pytest.mark.asyncio
async def test_a_scope_whose_branch_was_found_gone_after_it_moved_there_gets_the_copy_at_once(
    fleet: Fleet, emitted: _Emitted, *, has_clone: bool
) -> None:
    """The time of the move stays stored: every scope that was ever stored has one.

    Mutation: with a wait for each scope that has one, the request waits for one more fetch,
    which cannot bring the branch.
    """
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    new = _NewServer(fleet, knows_moves=True)
    if has_clone:
        await new.server.syncs()
        _fetched_an_hour_ago(new.server.fetcher("s1")._repo_path)
    await new.notes_move("s1")
    fleet.clock.now = time.time() + 1
    await old.hears(lost=lost)
    del emitted[:]

    answer = await new.policy("s1")

    assert (answer.status_code, answer.json()["hash"]) == (200, lost["dev"])
    assert {metric for metric, _ in emitted} == {scopes_api._FROM_COPY_METRIC}


# --- no copy: the answer is what it is without them ----------------------------------


@pytest.mark.parametrize(
    ("trouble", "outcome", "warnings"),
    [("dropped", "none", 0), ("not ours", "unreadable", 1), ("redis is down", "failed", 1)],
)
@pytest.mark.asyncio
async def test_a_copy_that_cannot_be_read_is_none(
    fleet: Fleet, emitted: _Emitted, trouble: str, outcome: str, warnings: int
) -> None:
    """Also one that the index still names, which Redis dropped for want of memory.

    A client asks again every few seconds: not each request may log a warning.
    """
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    if trouble == "dropped":
        fleet.evicts("s1")
    elif trouble == "not ours":
        fleet.redis.values[policy_copies._COPY_PREFIX + fleet.key("s1")] = b"\xff"
    else:
        fleet.redis.fails = lambda _: True
    del emitted[:]

    with capture_records() as logs:
        answers = [await new.policy("s1") for _ in range(2)]

    assert [(a.status_code, a.headers["retry-after"]) for a in answers] == [(503, "5")] * 2
    assert _outcomes(emitted) == [outcome] * 2
    assert len(_warnings(logs)) == warnings


@pytest.mark.parametrize("setting", ["disk", "off"])
@pytest.mark.asyncio
async def test_without_the_setting_no_copy_is_looked_for(
    fleet: Fleet, emitted: _Emitted, setting: str
) -> None:
    """Other servers may have stored some, before the setting was changed or beside this one."""
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    await old.hears(lost=lost)
    fleet.sets("SCOPES_KEEP_LAST_POLICY", setting)
    new = _NewServer(fleet)
    await new.server.syncs()
    del fleet.redis.sent[:], emitted[:]

    answer = await new.policy("s1")

    assert (answer.status_code, answer.headers["retry-after"]) == (503, "5")
    assert fleet.redis.sent == []
    assert _outcomes(emitted) == []


@pytest.mark.asyncio
async def test_the_copy_of_the_default_scope_s_policy_is_for_the_default_scope_alone(
    fleet: Fleet,
) -> None:
    """A scope that is not stored gets the default scope's policy, but never from a copy."""
    fleet.puts("default", "dev")
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    del fleet.redis.gets[:]

    assert (await new.policy("not-stored")).status_code == 503
    assert fleet.redis.gets == []
    assert (await new.policy("default")).status_code == 200


@pytest.mark.asyncio
async def test_a_source_that_the_settings_refuse_is_not_served_from_a_copy(fleet: Fleet) -> None:
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    fleet.sets("SCOPES_GIT_ALLOW_LOCAL_SOURCES", value=False)
    del fleet.redis.gets[:]

    assert (await new.policy("s1")).status_code == 503
    assert fleet.redis.gets == []


# --- a copy that comes after the clients gave up -------------------------------------


@pytest.mark.parametrize(
    ("has_clone", "git_is_asked", "status"),
    [
        pytest.param(True, False, 503, id="not fetched yet"),
        pytest.param(True, True, 409, id="the remote has no such branch"),
        pytest.param(False, False, 503, id="no clone yet"),
    ],
)
@pytest.mark.asyncio
async def test_a_client_that_gave_up_is_told_of_the_copy_and_ends_with_the_policy(
    fleet: Fleet, *, has_clone: bool, git_is_asked: bool, status: int
) -> None:
    """Its five tries took seconds, and since then it waits for a notice.

    Only the scopes that asked are told: a branch can have thousands. Each is told of its own
    copy, which those with the same filters share.

    Mutation: without the leader's look for copies nobody is told before the branch is back.
    """
    fleet.puts("asked-too", "dev", extensions=[".json"])
    fleet.puts("silent", "dev")
    old, new, lost = await _dev_is_lost(fleet, has_clone=has_clone)
    new.endpoint.asks_are_heard = git_is_asked
    before = len(new.endpoint.published)

    async with new.running():
        for _ in range(5):
            tries = [await new.refuses(scope_id) for scope_id in ("s1", "asked-too")]
            await new.settled()
        assert tries == [status, status]
        await new.has_looked()
        assert new.endpoint.told(before) == [], "told of a copy that is not there"

        await old.hears(lost=lost)
        await new.has_looked()
        told = sorted(new.endpoint.told(before))
        served = [await new.policy(scope_id) for scope_id in ("s1", "asked-too")]
        await new.settled()
        await new.has_looked()

    assert told == [("asked-too", lost["dev"]), ("s1", lost["dev"])]
    assert [answer.status_code for answer in served] == [200, 200]
    assert [answer.json()["hash"] for answer in served] == [lost["dev"]] * 2
    assert sorted(new.endpoint.told(before)) == told, "told again of the same copy"
    assert len(new.refused) == 0
    # What makes a clone is the sync of its scopes, at a pace of its own.
    assert has_clone or not new.leader.service.fetches


@pytest.mark.asyncio
async def test_a_scope_is_told_again_only_of_a_copy_that_was_stored_since(fleet: Fleet) -> None:
    """Redis can drop a copy between the notice and the request: 503, notice, request, 503.

    Mutation: with the index as the word on what is there, that goes on for a week.
    """
    old, new, lost = await _dev_is_lost(fleet)
    before = len(new.endpoint.published)
    notice = ("s1", lost["dev"])

    async with new.running():
        assert await new.refuses("s1") == 503
        await old.hears(lost=lost)
        await new.has_looked()
        assert new.endpoint.told(before) == [notice]

        fleet.evicts("s1")
        for _ in range(3):
            assert await new.refuses("s1") == 503
            await new.has_looked()
        assert new.endpoint.told(before) == [notice]

        await old.hears(lost=lost)
        await new.has_looked()
        assert new.endpoint.told(before) == [notice] * 2
        assert (await new.policy("s1")).status_code == 200


@pytest.mark.asyncio
async def test_a_scope_is_told_again_of_a_copy_that_redis_did_not_give_its_worker(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The leader read it and had the scope told, and then Redis failed for a moment.

    Mutation: with each copy told of once, whatever came of it, the client has no policy until the
    branch is back.
    """
    monkeypatch.setattr(refused_module, "_COPY_TOLD_AGAIN_SECONDS", 0.0)
    old, new, lost = await _dev_is_lost(fleet)
    before = len(new.endpoint.published)
    notice = ("s1", lost["dev"])

    async with new.running():
        assert await new.refuses("s1") == 503
        await old.hears(lost=lost)
        await new.has_looked()
        assert new.endpoint.told(before) == [notice]

        fleet.redis.fails = lambda command: command == "get"
        assert await new.refuses("s1") == 503
        assert new.endpoint.told(before) == [notice], "told while nobody can read it"
        fleet.redis.fails = lambda _: False
        await new.has_looked()

        assert new.endpoint.told(before) == [notice] * 2
        assert (await new.policy("s1")).status_code == 200


@pytest.mark.asyncio
async def test_a_client_of_another_commit_is_told_once_and_again_when_the_branch_is_back(
    fleet: Fleet,
) -> None:
    """It is refused although there is a copy, and would be after every notice of it.

    Mutation: without what the scope was told of, each refusal has it told again at once.
    """
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    holds = fleet.head("master")
    before = len(new.endpoint.published)

    async with new.running():
        for _ in range(3):
            assert await new.refuses("s1", holds) == 503
            await new.has_looked()
        assert new.endpoint.told(before) == [("s1", lost["dev"])]

        fleet.origin.branch("dev")
        newest = fleet.origin.commit("dev")
        await new.leader.refresh("s1")
        await until(lambda: ("s1", newest) in new.endpoint.told(before))
        await until(lambda: not new.leader.service.owed)
        answer = await new.policy("s1", holds)

    assert (answer.status_code, answer.json()["hash"]) == (200, newest)


@pytest.mark.asyncio
async def test_a_client_that_was_served_a_copy_is_told_once_the_branch_is_back(
    fleet: Fleet,
) -> None:
    """It was never refused, so it is on no list."""
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    assert (await new.policy("s1")).json()["hash"] == lost["dev"]
    before = len(new.endpoint.published)

    fleet.origin.branch("dev")
    newest = fleet.origin.commit("dev")
    await new.leader.refresh("s1")

    assert new.endpoint.told(before) == [("s1", newest)]


@pytest.mark.asyncio
async def test_a_notice_of_a_copy_that_does_not_go_out_is_sent_with_a_later_look(
    fleet: Fleet,
) -> None:
    """And it is logged as a warning once, not with each try."""
    old, new, lost = await _dev_is_lost(fleet)
    before = len(new.endpoint.published)
    with capture_records() as logs:
        async with new.running():
            await new.refuses("s1")
            new.endpoint.refuses_notices = True
            await old.hears(lost=lost)
            await new.has_looked()
            await new.has_looked()
            assert new.endpoint.told(before) == []

            new.endpoint.refuses_notices = False
            await new.has_looked()

    assert new.endpoint.told(before) == [("s1", lost["dev"])]
    levels = [
        line["level"].name for line in starting_with(logs.emitted, "Could not tell the clients")
    ]
    assert levels[0] == "WARNING"
    assert set(levels[1:]) == {"DEBUG"}


@pytest.mark.asyncio
async def test_nobody_is_told_of_a_value_that_the_server_cannot_open(fleet: Fleet) -> None:
    """The leader opens a copy as the route does, before it has a client ask for it."""
    old, new, lost = await _dev_is_lost(fleet)
    await old.hears(lost=lost)
    fleet.redis.values[policy_copies._COPY_PREFIX + fleet.key("s1")] = b"\xff"
    before = len(new.endpoint.published)

    async with new.running():
        assert await new.refuses("s1") == 503
        await new.has_looked()

    assert new.endpoint.told(before) == []


@pytest.mark.asyncio
async def test_a_scope_whose_put_this_server_did_not_hear_of_is_told_of_its_copy(
    fleet: Fleet,
) -> None:
    """Unless it was deleted, or moved to another branch, since it was refused."""
    new = _NewServer(fleet)
    await new.server.syncs()
    fleet.origin.branch("late")
    late = ("stays", "goes", "moves")
    for scope_id in late:
        fleet.puts(scope_id, "late")
    old = await fleet.server("old")
    lost = fleet.deletes("late")
    before = len(new.endpoint.published)
    assert [(await new.policy(scope_id)).status_code for scope_id in late] == [503] * 3
    await until(lambda: len(new.refused) == len(late))

    del fleet.store.scopes["goes"]
    fleet.puts("moves", "master")
    async with new.running():
        await old.hears(lost=lost)
        await new.has_looked()

    assert new.endpoint.told(before) == [("stays", lost["late"])]
    assert len(new.refused) == 0


@pytest.mark.asyncio
async def test_nobody_is_told_of_a_copy_of_a_branch_that_the_clone_has(fleet: Fleet) -> None:
    """Its client holds a commit that the clone has not reached, and a copy is no answer to it.

    Mutation: without a look at the clone it is told of the copy, and refused again.
    """
    old = await fleet.server("old")
    new = _NewServer(fleet)
    await new.server.syncs()
    lost = fleet.deletes("dev")
    await old.hears(lost=lost)
    del fleet.redis.gets[:]
    before = len(new.endpoint.published)

    async with new.running():
        note = _refusal("s1", time.time(), ahead=True, place=(fleet.source_id, "dev"))
        await new.leader.hears_of_refusals(note.model_dump())
        await new.has_looked()

    assert new.endpoint.told(before) == []
    assert fleet.redis.gets == []


@pytest.mark.parametrize(
    ("files", "directories"),
    [(["a/b/x.rego", "data.json"], {".", "a", "a/b"}), ([], {"."})],
)
def test_the_notice_of_a_copy_names_every_directory_of_its_policy(
    files: list[str], directories: set[str]
) -> None:
    """A client hears of the directories it subscribed to, also when there is no file in any."""
    bundle = PolicyBundle(manifest=files, hash="c" * 40, data_modules=[], policy_modules=[])

    notice = _notice_of(bundle)

    assert set(notice.update.changed_directories) == directories
    assert set(notice.topics) == {f"policy:{directory}" for directory in directories}
    assert (notice.update.old_policy_hash, notice.update.new_policy_hash) == ("c" * 40,) * 2
