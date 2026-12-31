"""A scope that was refused its policy is told as soon as the policy can be served.

A client that holds no policy asks for it a few times, for some seconds, and then waits for a
notice. The sync that brings what was missing does not always send one: the scope's clients may
have been told of that commit before. Such a client had no policy until the branch's next commit.

Now a worker that refuses a scope its policy says so to the leader of its server, in one note a
second for each branch, and the leader has the scope's clients told to fetch the whole policy once
it can be served.

The same notes name the scopes whose clients got an older policy while a fetch they asked for was
still to come. The leader has them told of the commit it brings before the others on the branch.

The routes, the leader and the clones are real ones here, of a repository on local disk. What the
policy route says in which case is in scope_policy_fresh_fetch_test and scope_policy_base_hash_test.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any, cast, override

import httpx
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy import PolicyUpdateMessage
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.backbone import POSTGRES_NOTIFY_MAX_BYTES, broadcast_bytes
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import api as scopes_api
from opal_server.scopes import refused as refused_module
from opal_server.scopes import service as service_module
from opal_server.scopes.owed import RETRY_PACE, OwedScopes
from opal_server.scopes.refused import (
    MOST_NAMED,
    NOTE_PACE,
    RefusalNotes,
    RefusedScopes,
    RefusedScopesNote,
    read_note,
    this_server,
)
from opal_server.scopes.task import ScopesPolicyWatcherTask
from opal_server.tests import scope_filter_changes_test as filter_changes
from opal_server.tests import scope_policy_clone_wait_test as clone_wait
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.repoint_notify_all_test import SCOPE_ID, PubSub
from opal_server.tests.scope_fakes import RecordingPubSub, git_scope
from opal_server.tests.scope_filter_changes_test import _Bed
from opal_server.tests.scope_leader import GitHost, Leader, _running, polled
from opal_server.tests.scope_move_test import _HeldFetches
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.token_cutoff_fakes import ManualTime

# The settings and caches of a test, and its event loop's clock, of other modules.
_state = filter_changes._state
on_idle_clock = clone_wait.on_idle_clock

_REFUSED_TOPIC = opal_server_config.SCOPES_REFUSED_TOPIC
_WEBHOOK_TOPIC = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
_NO_ANSWER = GitCliError(128, "fatal: unable to access the remote: Failed to connect to its port")
# A clone and a branch of the tests without a repository.
_PLACE = ("clone", "main")


def _refusal(
    scope_id: str | None,
    at: float,
    *,
    since: float | None = None,
    ahead: bool = False,
    copy_failed: bool = False,
    place: tuple[str, str] = _PLACE,
) -> RefusedScopesNote:
    """A note of one scope, or of every scope on the branch, refused at ``at``."""
    source_id, branch = place
    return RefusedScopesNote(
        source_id=source_id,
        branch=branch,
        scope_ids=None if scope_id is None else [scope_id],
        refused_by=this_server(),
        refused_at=at,
        since=at if since is None else since,
        ahead=ahead,
        copy_failed=copy_failed,
    )


# --- a worker's notes ------------------------------------------------------------


class _TimedPubSub(RecordingPubSub):
    """Also keeps when each message was published, by the loop's clock."""

    def __init__(self) -> None:
        super().__init__()
        self.times: list[float] = []

    @override
    async def publish(self, topics: str | list[str], data: object = None) -> None:
        self.times.append(asyncio.get_running_loop().time())
        await super().publish(topics, data)

    def named(self) -> list[list[str] | None]:
        """The scopes each note names."""
        assert {topics for topics, _ in self.published} <= {_REFUSED_TOPIC}
        return [data["scope_ids"] for _, data in self.published]

    def named_early(self) -> list[list[str]]:
        """The scopes each note names whose clients were answered early."""
        return [data["answered_early"] for _, data in self.published]


@pytest.fixture
def pubsub() -> _TimedPubSub:
    return _TimedPubSub()


@pytest.fixture
def notes(pubsub: _TimedPubSub) -> RefusalNotes:
    return RefusalNotes(cast(PubSubEndpoint, pubsub))


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_refusal_is_noted_at_once_and_the_next_ones_together_a_second_later(
    pubsub: _TimedPubSub, notes: RefusalNotes
) -> None:
    """A clone that is gone has every scope on its branches refused within seconds.

    One message for each of them would be thousands. And the first waits for nothing: its client
    may be on the last of its tries.
    """
    started = asyncio.get_running_loop().time()
    notes.refused(*_PLACE, "a", since=1.0)
    await asyncio.sleep(NOTE_PACE / 2)
    for scope_id in ("b", "c", "b"):
        notes.refused(*_PLACE, scope_id, since=1.0)
    notes.refused("clone", "other", "z", since=1.0)
    await asyncio.sleep(2 * NOTE_PACE)
    notes.refused(*_PLACE, "d", since=1.0)
    await loop_turns()

    assert pubsub.named() == [["a"], ["z"], ["b", "c"], ["d"]]
    assert [at - started for at in pubsub.times] == pytest.approx([0.0, 0.5, 1.0, 2.5], abs=0.001)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.parametrize(
    ("scope_ids", "are_named"),
    [
        pytest.param([f"s{n}" for n in range(MOST_NAMED)], True, id="100"),
        pytest.param([f"s{n}" for n in range(MOST_NAMED + 1)], False, id="101"),
        pytest.param([f"{n}-{'x' * 300}" for n in range(30)], False, id="30 with long names"),
    ],
)
@pytest.mark.asyncio
async def test_a_note_of_too_many_scopes_means_every_scope_on_the_branch(
    pubsub: _TimedPubSub, notes: RefusalNotes, scope_ids: list[str], *, are_named: bool
) -> None:
    """Postgres's NOTIFY refuses a message that is too long, and the leader would hear of none."""
    notes.refused(*_PLACE, "first", since=1.0)
    for scope_id in scope_ids:
        notes.refused(*_PLACE, scope_id, since=1.0)
    await asyncio.sleep(1.5 * NOTE_PACE)

    assert pubsub.named() == [["first"], scope_ids if are_named else None]
    sizes = [broadcast_bytes(_REFUSED_TOPIC, data) for _, data in pubsub.published]
    assert max(sizes) < POSTGRES_NOTIFY_MAX_BYTES


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_the_scopes_answered_early_go_in_the_same_notes_as_the_refused_ones(
    pubsub: _TimedPubSub, notes: RefusalNotes
) -> None:
    """One message a second for a branch, whatever happens on it."""
    started = asyncio.get_running_loop().time()
    notes.answered_early(*_PLACE, "a")
    for scope_id in ("b", "c", "b"):
        notes.answered_early(*_PLACE, scope_id)
    notes.refused(*_PLACE, "d", since=1.0)
    await asyncio.sleep(2.5 * NOTE_PACE)

    assert pubsub.named_early() == [["a"], ["b", "c"]]
    assert pubsub.named() == [[], ["d"]]
    assert [at - started for at in pubsub.times] == pytest.approx([0.0, 1.0], abs=0.001)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_no_more_than_100_scopes_answered_early_are_named_and_no_refused_one_is_lost(
    pubsub: _TimedPubSub, notes: RefusalNotes
) -> None:
    """The leader tells the others in its usual order. It would not hear of a refused one."""
    early = [f"s{n}" for n in range(MOST_NAMED + 1)]
    notes.refused(*_PLACE, "first", since=1.0)
    for scope_id in early:
        notes.answered_early(*_PLACE, scope_id)
    notes.refused(*_PLACE, "last", since=1.0)
    await asyncio.sleep(3.5 * NOTE_PACE)

    assert pubsub.named_early() == [[], early[:MOST_NAMED]]
    assert pubsub.named() == [["first"], ["last"]]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_long_names_that_do_not_fit_in_a_note_are_in_the_next_one(
    pubsub: _TimedPubSub, notes: RefusalNotes
) -> None:
    """Postgres's NOTIFY refuses a message that is too long. One that never fits is left out."""
    refused = [f"{n}-{'r' * 300}" for n in range(24)]
    early = [f"{n}-{'x' * 600}" for n in range(30)]
    notes.refused(*_PLACE, "first", since=1.0)
    for scope_id in refused:
        notes.refused(*_PLACE, scope_id, since=1.0)
    for scope_id in early:
        notes.answered_early(*_PLACE, scope_id)
    await asyncio.sleep(9.5 * NOTE_PACE)
    assert [scope_id for named in pubsub.named_early() for scope_id in named] == early
    assert pubsub.named()[:2] == [["first"], refused]
    assert pubsub.named_early()[:2] == [[], []], "the refused ones left room for one"

    sent = len(pubsub.published)
    notes.answered_early(*_PLACE, "y" * POSTGRES_NOTIFY_MAX_BYTES)
    await asyncio.sleep(3.5 * NOTE_PACE)
    assert pubsub.named_early()[sent:] == [[]]
    sizes = [broadcast_bytes(_REFUSED_TOPIC, data) for _, data in pubsub.published]
    assert max(sizes) < POSTGRES_NOTIFY_MAX_BYTES


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_note_asks_for_what_is_enough_for_each_scope_it_names(
    pubsub: _TimedPubSub, notes: RefusalNotes
) -> None:
    """For the latest fetch, and one that worked when a client held a newer commit."""
    notes.refused(*_PLACE, "first", since=1.0)
    notes.refused(*_PLACE, "ahead", since=5.0, ahead=True)
    notes.refused(*_PLACE, "no-copy", since=3.0, copy_failed=True)
    notes.refused(*_PLACE, "no-branch", since=3.0)
    await asyncio.sleep(1.5 * NOTE_PACE)

    (_, first), (_, note) = pubsub.published
    assert (first["ahead"], first["copy_failed"]) == (False, False)
    assert (note["since"], note["ahead"], note["copy_failed"]) == (5.0, True, True)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_notes_that_do_not_go_out_are_logged_as_one_warning() -> None:
    """Every refused request would log one while the broadcaster is down."""

    class _Down:
        up = False

        async def publish(self, _topics: str, _data: object) -> None:
            if not self.up:
                msg = "the broker is gone"
                raise ConnectionError(msg)

    endpoint = _Down()
    notes = RefusalNotes(cast(PubSubEndpoint, endpoint))
    with capture_records() as logs:
        for up in (False, False, True, False):
            endpoint.up = up
            notes.refused(*_PLACE, "s", since=1.0)
            await asyncio.sleep(1.5 * NOTE_PACE)

    lines = starting_with(logs.emitted, "Could not tell this server's leader")
    assert [line["level"].name for line in lines] == ["WARNING", "DEBUG", "WARNING"]


def test_a_note_of_a_later_version_is_read() -> None:
    note = _refusal("s", 10.0)
    assert read_note({**note.model_dump(), "of_a_later_version": 1}) == note


def test_a_note_that_cannot_be_read_is_logged_and_ignored() -> None:
    with capture_records() as logs:
        assert read_note({"scope_ids": 3}) is None

    [line] = starting_with(logs.emitted, "Ignored a note of refused scopes")
    assert line["level"].name == "WARNING"


# --- the leader's list -----------------------------------------------------------


def test_a_scope_told_since_it_was_refused_is_off_the_list_and_one_refused_since_is_not() -> None:
    """The second one's client may have asked because of that notice, and got nothing."""
    refused = RefusedScopes()
    refused.note(_refusal("told", 10.0))
    refused.note(_refusal("again", 12.0))
    for scope_id in ("told", "again"):
        refused.told(scope_id, 11.0)
    # A note that comes after the notice it would ask for.
    refused.note(_refusal("told", 10.5))

    assert refused.take(*_PLACE, met={None}, on_branch=()) == ["again"]
    assert len(refused) == 0


def test_every_scope_on_the_branch_is_told_but_those_told_since() -> None:
    refused = RefusedScopes()
    refused.told("told", 11.0)
    refused.note(_refusal(None, 10.0))

    assert refused.take(*_PLACE, met={None}, on_branch=("told", "s", "t")) == ["s", "t"]
    assert len(refused) == 0


def test_newer_and_newer_commits_do_not_keep_the_first_client_from_being_told() -> None:
    """On a branch that gets commits all the time no fetch would be new enough for all of them."""
    refused = RefusedScopes()
    refused.note(_refusal("s", 10.0, ahead=True))
    refused.note(_refusal("s", 20.0, ahead=True))
    assert refused.needs(*_PLACE) == {10.0, 20.0}

    assert refused.take(*_PLACE, met={10.0}, on_branch=()) == ["s"]
    assert refused.needs(*_PLACE) == {20.0}
    assert refused.waits_since(*_PLACE) == 20.0
    assert refused.take(*_PLACE, met={10.0}, on_branch=()) == []
    assert refused.take(*_PLACE, met={20.0}, on_branch=()) == ["s"]
    assert refused.waits_since(*_PLACE) is None


def test_a_scope_that_moved_or_is_gone_leaves_the_list() -> None:
    refused = RefusedScopes()
    old = ("clone", "old")
    for scope_id in ("moved", "gone"):
        refused.note(_refusal(scope_id, 10.0, place=old))
    refused.note(_refusal("moved", 11.0))
    refused.forget("gone")

    assert refused.take(*old, met={None}, on_branch=()) == []
    assert refused.take(*_PLACE, met={None}, on_branch=()) == ["moved"]
    assert refused.scope_ids() == set()


@pytest.mark.asyncio
async def test_a_fetch_has_the_branches_looked_at_that_it_brought() -> None:
    """As the fetch does: it asks for ``release*``."""
    refused = RefusedScopes()
    places = [("clone", branch) for branch in ("release", "release-2", "dev")]
    for n, place in enumerate(places):
        refused.note(_refusal(f"s{n}", 10.0, place=place))
    assert [await refused.next_branch() for _ in places] == places

    refused.fetched("another", None)
    refused.fetched("clone", {"release"})
    refused.note(_refusal("s", 10.0, place=("clone", "last")))

    looked_at = [await refused.next_branch() for _ in range(3)]
    assert looked_at == [*places[:2], ("clone", "last")]


@pytest.mark.parametrize(("seconds", "is_looked_for"), [(3599, True), (3600, False)])
def test_a_copy_is_looked_for_within_the_hour_after_a_refusal(
    monkeypatch: pytest.MonkeyPatch, seconds: int, *, is_looked_for: bool
) -> None:
    """A branch that no server has stays on the list, and would be looked for in Redis for ever."""
    clock = ManualTime()
    monkeypatch.setattr(refused_module, "time", clock)
    refused = RefusedScopes()
    refused.note(_refusal("s", clock.now))

    clock.now += seconds

    assert refused.look_for_copies_of() == ([_PLACE] if is_looked_for else [])
    assert len(refused) == 1


def test_a_scope_is_told_of_a_copy_once_and_of_the_next_one_again() -> None:
    """Its clients were refused again after the notice, as they would be after another one."""
    refused = RefusedScopes()
    refused.note(_refusal("s", 10.0))
    refused.note(_refusal("t", 10.0))
    assert refused.wait_for_copy(*_PLACE, ("s", "t", "not-refused"), copy=b"1") == ["s", "t"]

    refused.told_of_copy("s", 11.0, b"1")
    assert refused.wait_for_copy(*_PLACE, ("s", "t"), copy=b"1") == ["t"]
    refused.note(_refusal("s", 12.0))

    assert refused.wait_for_copy(*_PLACE, ("s", "t")) == ["s", "t"]
    assert refused.wait_for_copy(*_PLACE, ("s", "t"), copy=b"1") == ["t"]
    assert refused.wait_for_copy(*_PLACE, ("s", "t"), copy=b"2") == ["s", "t"]


@pytest.mark.parametrize("named", ["s", None])
def test_a_scope_whose_worker_got_no_copy_is_told_of_the_same_one_once_a_minute(
    monkeypatch: pytest.MonkeyPatch, named: str | None
) -> None:
    """Not at each of its client's tries, while its worker still gets none.

    Another client of the scope that is refused for its commit changes nothing.

    Mutation: without the minute, each try that fails makes a notice, and each notice more tries.
    """
    clock = ManualTime()
    monkeypatch.setattr(refused_module, "time", clock)
    refused = RefusedScopes()
    refused.note(_refusal("s", clock.now))
    for _ in range(2):
        told_at = clock.now + 1
        refused.told_of_copy("s", told_at, b"1")
        clock.now = told_at + 1
        refused.note(_refusal(named, clock.now, copy_failed=True))
        refused.note(_refusal(named, clock.now))

        clock.now = told_at + refused_module._COPY_TOLD_AGAIN_SECONDS - 1
        assert refused.wait_for_copy(*_PLACE, ("s",), copy=b"1") == []
        clock.now += 1
        assert refused.wait_for_copy(*_PLACE, ("s",), copy=b"1") == ["s"]

    refused.told_of_copy("s", clock.now, b"1")
    refused.note(_refusal(named, clock.now + 1))
    clock.now += 2 * refused_module._COPY_TOLD_AGAIN_SECONDS
    assert refused.wait_for_copy(*_PLACE, ("s",), copy=b"1") == [], "it was given to its worker"


def test_after_a_note_without_names_every_scope_waits_for_a_copy_but_those_told_since() -> None:
    refused = RefusedScopes()
    refused.note(_refusal(None, 10.0))
    refused.told_of_copy("told", 11.0, b"1")

    assert refused.wait_for_copy(*_PLACE, ("told", "s"), copy=b"2") == ["s"]
    assert refused.named_but_not_in(*_PLACE, ()) == []


# --- the leader ------------------------------------------------------------------


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> GitHost:
    return GitHost(monkeypatch)


async def _leader(tmp_path: Path, *scopes: Scope) -> Leader:
    """A leader after its first pass, whose clients were told everything so far."""
    leader = Leader(tmp_path / "base", scopes)
    await leader.service.sync_scopes()
    del leader.clients.notices[:]
    return leader


def _source_id(origin: GitOrigin) -> str:
    return GitPolicyFetcher.source_id(git_scope("s", origin.url).policy)


def _head(origin: GitOrigin, branch: str = "master") -> str:
    return str(origin.repo.references[f"refs/heads/{branch}"].target)


def _note(
    origin: GitOrigin, scope_id: str | None, branch: str = "master", *, ahead: bool = False
) -> dict[str, Any]:
    """What a worker of this server says of a scope it refused just now."""
    place = (_source_id(origin), branch)
    return _refusal(scope_id, time.time(), ahead=ahead, place=place).model_dump()


@pytest.mark.asyncio
async def test_a_scope_whose_note_comes_after_the_fetch_is_told_the_same_commit_again(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """That is the usual order for a quick fetch. The notice is one of the whole policy.

    Without it the client hears of nothing until the branch's next commit. The leader does not
    wait for a fetch: the policy can be served.
    """
    leader = await _leader(tmp_path, git_scope("s", git_origin.url, "master"))
    pushed = git_origin.commit()
    await leader.refresh("s")
    assert leader.clients.notices == [("s", pushed)]
    fetches = len(host.asked)

    async with leader.telling_refused_scopes():
        await leader.hears_of_refusals(_note(git_origin, "s"))
        await until(lambda: len(leader.clients.notices) == 2)
        await until(lambda: not leader.service.owed)

    assert leader.clients.notices == [("s", pushed)] * 2
    assert leader.clients.topics[-1] == ["s:policy:."]
    assert len(host.asked) == fetches
    assert len(leader.service.refused) == 0
    assert not leader.service.fetches


@pytest.mark.asyncio
async def test_a_note_without_names_has_every_scope_on_that_branch_told(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    on_master = [f"s{n}" for n in range(20)]
    leader = await _leader(
        tmp_path,
        git_scope("on-dev", git_origin.url, "dev"),
        *(git_scope(s, git_origin.url, "master") for s in on_master),
    )

    async with leader.telling_refused_scopes():
        await leader.hears_of_refusals(_note(git_origin, None))
        await until(lambda: len(leader.clients.notices) == len(on_master))
        await until(lambda: not leader.service.owed)

    head = _head(git_origin)
    assert sorted(leader.clients.notices) == sorted((s, head) for s in on_master)


@pytest.mark.asyncio
async def test_a_note_of_another_server_puts_nothing_on_the_list(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Told by this one, whose clone has the branch, a client asks the other again too early."""
    leader = await _leader(tmp_path, git_scope("s", git_origin.url, "master"))

    await leader.hears_of_refusals({**_note(git_origin, "s"), "refused_by": "another"})

    assert len(leader.service.refused) == 0
    assert leader.service.refused._due == {}


@pytest.mark.asyncio
async def test_a_branch_that_a_fetch_for_another_scope_brings_is_told_to_who_was_refused_it(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This server did not hear of the PUT that put the scope on it."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 0)
    leader = await _leader(tmp_path, git_scope("other", git_origin.url, "master"))
    await leader.store.put(git_scope("s", git_origin.url, "new"))

    async with leader.telling_refused_scopes():
        await leader.hears_of_refusals(_note(git_origin, "s", "new"))
        await until(lambda: _source_id(git_origin) in leader.service.fetches)
        assert leader.clients.notices == [], "told of a branch that cannot be served"
        git_origin.branch("new")
        pushed = git_origin.commit("new")
        await leader.refresh("other")
        await until(lambda: leader.clients.notices)
        await until(lambda: not leader.service.owed and not leader.service.refused)

    assert set(leader.clients.notices) == {("s", pushed)}
    assert not leader.service.fetches, "the branch is still to be fetched"


@pytest.mark.asyncio
async def test_a_branch_that_nothing_fetches_after_the_refusal_is_fetched_by_the_leader(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The request's own ask was lost: the scope would wait for the next pass."""
    clock = LoopClock()
    leader = await _leader(tmp_path, git_scope("other", git_origin.url, "master"))
    await leader.store.put(git_scope("s", git_origin.url, "new"))
    git_origin.branch("new")
    pushed = git_origin.commit("new")

    async with leader.telling_refused_scopes():
        await leader.hears_of_refusals(_note(git_origin, "s", "new"))
        await until(lambda: _source_id(git_origin) in leader.service.fetches)
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: leader.clients.notices)
        await until(lambda: not leader.service.owed and not leader.service.refused)

    assert host.asked == [frozenset({"new"})]
    assert set(leader.clients.notices) == {("s", pushed)}


@pytest.mark.asyncio
async def test_a_client_ahead_of_the_clone_is_told_once_a_fetch_from_after_it_asked_worked(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The branch was there all along, and a client told before that fetch is refused again.

    Told also when the fetch brings nothing: then the commit the client holds is off the branch.
    """
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, "master") for s in ("s", "other"))
    )
    host.fails = _NO_ANSWER

    async with leader.telling_refused_scopes():
        await leader.hears_of_refusals(_note(git_origin, "s", ahead=True))
        await until(lambda: _source_id(git_origin) in leader.service.fetches)
        await leader.refresh("other")
        assert len(leader.service.refused) == 1, "a fetch that failed was enough"
        assert leader.clients.notices == [], "told before a fetch worked"
        host.fails = None
        await leader.refresh("other")
        await until(lambda: leader.clients.notices)
        await until(lambda: not leader.service.owed)

    assert leader.clients.notices == [("s", _head(git_origin))]


@pytest.mark.asyncio
async def test_a_branch_that_no_stored_scope_is_on_leaves_the_list_and_is_not_fetched(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The scope was deleted after it was refused."""
    leader = await _leader(tmp_path, git_scope("other", git_origin.url, "master"))

    async with leader.telling_refused_scopes():
        await leader.hears_of_refusals(_note(git_origin, "gone", "new"))
        await until(lambda: not leader.service.refused)

    assert not leader.service.fetches
    assert host.asked == []


@pytest.mark.asyncio
async def test_a_pass_forgets_the_refusals_of_scopes_that_are_not_stored(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Another server deleted the scope, and this leader did not hear of it."""
    leader = await _leader(
        tmp_path, *(git_scope(s, git_origin.url, "master") for s in ("gone", "stays"))
    )
    for scope_id in ("gone", "stays"):
        await leader.hears_of_refusals(_note(git_origin, scope_id))
    del leader.store.scopes["gone"]

    await leader.service.sync_scopes()

    assert leader.service.refused.scope_ids() == {"stays"}


@pytest.mark.asyncio
async def test_a_look_that_fails_is_logged_and_does_not_end_the_looking(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop is one task for every clone: ended by one, no refused scope is told any more."""
    leader = await _leader(tmp_path, git_scope("s", git_origin.url, "master"))
    can_be_served = service_module.can_be_served
    fails = [OSError(5, "Input/output error")]

    async def flaky(clone: Path, branch: str, *, fetched_since: float | None = None) -> bool:
        if fails:
            raise fails.pop()
        return await can_be_served(clone, branch, fetched_since=fetched_since)

    monkeypatch.setattr(service_module, "can_be_served", flaky)
    with capture_records() as logs:
        async with leader.telling_refused_scopes():
            await leader.hears_of_refusals(_note(git_origin, "s"))
            await until(lambda: not fails)
            await leader.hears_of_refusals(_note(git_origin, "s"))
            await until(lambda: leader.clients.notices)

    [line] = starting_with(logs.emitted, "Could not find out whether clone")
    assert line["level"].name == "WARNING"
    assert leader.clients.told("s")[0] == _head(git_origin)


# --- the leader, and who was answered early ------------------------------------------


@pytest.fixture
def one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run over what is owed syncs one scope after the other, so the notices keep its order."""
    monkeypatch.setattr(service_module, "_SCOPES_IN_FLIGHT_PER_CLONE", 1)


def _early(origin: GitOrigin, *scope_ids: str) -> dict[str, Any]:
    """What a worker of this server says of scopes on master it gave an older policy."""
    return {**_note(origin, None), "scope_ids": [], "answered_early": list(scope_ids)}


async def _many(tmp_path: Path, origin: GitOrigin) -> tuple[Leader, list[str]]:
    """A leader of 30 scopes on master, and their ids."""
    scope_ids = [f"s{n}" for n in range(30)]
    return await _leader(tmp_path, *(git_scope(s, origin.url, "master") for s in scope_ids)), (
        scope_ids
    )


async def _all_told(leader: Leader) -> list[str]:
    """Have everything that is owed told; the scopes in the order they were told in."""
    async with leader.telling_owed_scopes():
        await until(lambda: not leader.service.owed)
    return [scope_id for scope_id, _ in leader.clients.notices]


@pytest.mark.usefixtures("one_at_a_time")
@pytest.mark.parametrize("noted", ["before the fetch", "after the fetch", "during the run"])
@pytest.mark.asyncio
async def test_the_scopes_answered_early_are_told_of_the_new_commit_before_the_others(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, noted: str
) -> None:
    """Their clients have an older policy, and the branch can have thousands of scopes."""
    leader, scope_ids = await _many(tmp_path, git_origin)
    pushed = git_origin.commit()
    note = _early(git_origin, "s20", "s11")
    told_before = 5 if noted == "during the run" else 1
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        await publish(topics, data)
        if noted == "during the run" and len(leader.clients.notices) == told_before:
            await leader.hears_of_refusals(note)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    if noted == "before the fetch":
        await leader.hears_of_refusals(note)
    await leader.refresh("s0")
    if noted == "after the fetch":
        await leader.hears_of_refusals(note)
    told = await _all_told(leader)

    assert sorted(told[told_before : told_before + 2]) == ["s11", "s20"]
    assert sorted(leader.clients.notices) == sorted((s, pushed) for s in scope_ids)


@pytest.mark.asyncio
async def test_a_fetch_that_brings_nothing_tells_nobody_who_was_answered_early(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The usual case: they got the newest policy. A notice has each client fetch it again."""
    leader, _ = await _many(tmp_path, git_origin)

    await leader.hears_of_refusals(_early(git_origin, "s20", "s11"))
    await leader.refresh("s0", fresh_within=10.0)

    assert not leader.service.owed
    assert leader.clients.notices == []
    assert leader.service.refused._due == {}, "looked for scopes that were refused"


@pytest.mark.usefixtures("one_at_a_time")
@pytest.mark.asyncio
async def test_each_worker_s_scopes_answered_early_are_told_first(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    leader, scope_ids = await _many(tmp_path, git_origin)
    git_origin.commit()

    class _ToTheLeader:
        async def publish(self, _topic: str, data: dict[str, Any]) -> None:
            await leader.hears_of_refusals(data)

    for scope_id in ("s20", "s11"):
        worker = RefusalNotes(cast(PubSubEndpoint, _ToTheLeader()))
        worker.answered_early(_source_id(git_origin), "master", scope_id)
    await loop_turns()
    await leader.refresh("s0")
    told = await _all_told(leader)

    assert sorted(told[1:3]) == ["s11", "s20"]
    assert sorted(told) == sorted(scope_ids)


@pytest.mark.usefixtures("one_at_a_time")
@pytest.mark.asyncio
async def test_a_scope_deleted_or_moved_since_its_client_was_answered_holds_up_no_other(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """By another server, and this leader did not hear of it."""
    leader, scope_ids = await _many(tmp_path, git_origin)
    pushed = git_origin.commit()
    await leader.hears_of_refusals(_early(git_origin, "s20", "s21", "s11"))
    del leader.store.scopes["s20"]
    await leader.store.put(git_scope("s21", git_origin.url, "dev"))

    await leader.refresh("s0")
    told = await _all_told(leader)

    assert sorted(told[1:3]) == ["s11", "s21"]
    assert leader.clients.told("s21") == [_head(git_origin, "dev")]
    others = sorted((s, pushed) for s in scope_ids if s not in {"s20", "s21"})
    assert sorted(n for n in leader.clients.notices if n[0] != "s21") == others


@pytest.mark.usefixtures("one_at_a_time")
@pytest.mark.asyncio
async def test_the_scope_whose_ask_for_a_fetch_failed_is_told_first_once_one_works(
    tmp_path: Path, git_origin: GitOrigin, host: GitHost
) -> None:
    """The ask names it, and no note does."""
    leader, scope_ids = await _many(tmp_path, git_origin)
    git_origin.commit()
    host.fails = _NO_ANSWER
    await leader.refresh("s20", fresh_within=10.0)
    assert leader.clients.notices == []
    host.fails = None

    await leader.refresh("s0")
    told = await _all_told(leader)

    assert told[:2] == ["s0", "s20"]
    assert sorted(told) == sorted(scope_ids)


@pytest.mark.parametrize("noted_first", [True, False], ids=["before the fetch", "after it"])
@pytest.mark.asyncio
async def test_while_a_pass_runs_those_answered_early_are_told_before_it_ends(
    *,
    tmp_path: Path,
    git_origin: GitOrigin,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    host: GitHost,
    noted_first: bool,
) -> None:
    """A pass tells the scopes of a branch with many in its own order, or compares them at its end.

    Here it is held at a scope of another repository. A scope that the note names and that is not
    stored any more, or has nothing new, is told nothing.
    """
    held_origin = make_origin(tmp_path / "held.git")
    many = [f"s{n}" for n in range(30)]
    leader = await _leader(
        tmp_path,
        git_scope("held", held_origin.url, "master"),
        *(git_scope(s, git_origin.url, "master") for s in many),
    )
    held_origin.commit()
    held, go_on = asyncio.Event(), asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        if topics[0].startswith("held:"):
            held.set()
            await go_on.wait()
        await publish(topics, data)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    note = _early(git_origin, "s20", "gone", "s11")
    a_pass = asyncio.create_task(leader.runs_pass())
    async with leader.telling_owed_scopes():
        await until(held.is_set)
        await until(lambda: len(host.asked) == 2)
        if noted_first:
            await leader.hears_of_refusals(note)
            assert "gone" not in leader.service.owed
            await until(lambda: not leader.service.owed)
            assert leader.clients.notices == [], "told of nothing new"
        pushed = git_origin.commit()
        await leader.refresh("s0")
        if not noted_first:
            await leader.hears_of_refusals(note)
        await until(lambda: not leader.service.owed)

        assert leader.clients.notices[0] == ("s0", pushed)
        assert sorted(leader.clients.notices[1:]) == [("s11", pushed), ("s20", pushed)]
        assert not a_pass.done()
        assert len(host.asked) == 3
        go_on.set()
        await a_pass
        await until(lambda: not leader.service.owed)

    on_master = [notice for notice in leader.clients.notices if notice[0] != "held"]
    assert sorted(on_master) == sorted((s, pushed) for s in many), "told twice, or not at all"


@pytest.mark.asyncio
async def test_a_fetch_during_a_pass_has_nobody_looked_at_that_it_brought_nothing_for(
    tmp_path: Path, git_origin: GitOrigin, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """Each look is a sync of the scope, up to a thousand for each fetch.

    A note of another server's worker has none looked at either: its scopes are only told first.
    """
    elsewhere = git_scope("elsewhere", make_origin(tmp_path / "other.git").url, "master")
    many = [git_scope(f"s{n}", git_origin.url, "master") for n in range(30)]
    leader = await _leader(tmp_path, elsewhere, *many)
    note = _early(git_origin, "s20", "elsewhere", "s11", "gone")
    with leader.service._pass_running(every_scope=True):
        await leader.hears_of_refusals({**note, "refused_by": "another server"})
        await leader.refresh("s0")
        assert not leader.service.owed

        git_origin.commit()
        await leader.refresh("s0")
        assert [s for s in leader.store.scopes if s in leader.service.owed] == ["s11", "s20"]


@pytest.mark.asyncio
async def test_the_commit_a_poll_brings_is_told_to_those_answered_early_before_the_poll_ends(
    tmp_path: Path,
    git_origin: GitOrigin,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scopes on the branch that are not polled are told once it is through with every one.

    That can take long: here it is held at a scope of another repository.
    """
    held_origin = make_origin(tmp_path / "held.git")
    scope_ids = ["s1", "s2", "s3"]
    leader = await _leader(
        tmp_path,
        polled(git_scope("held", held_origin.url, "master")),
        polled(git_scope("polled", git_origin.url, "master")),
        *(git_scope(s, git_origin.url, "master") for s in scope_ids),
    )
    held_origin.commit()
    pushed = git_origin.commit()
    go_on = asyncio.Event()
    publish = leader.clients.publish

    async def _publish(topics: list[str], data: object = None) -> None:
        if topics[0].startswith("held:"):
            await go_on.wait()
        await publish(topics, data)

    monkeypatch.setattr(leader.clients, "publish", _publish)
    await leader.hears_of_refusals(_early(git_origin, "s2"))
    poll = asyncio.create_task(leader.runs_pass(only_poll_updates=True))
    async with leader.telling_owed_scopes():
        await until(lambda: len(leader.clients.notices) == 2)
        assert leader.clients.notices == [("polled", pushed), ("s2", pushed)]
        assert not poll.done()
        go_on.set()
        await poll
        await until(lambda: not leader.service.owed)

    assert all(leader.clients.told(scope_id) == [pushed] for scope_id in scope_ids)


# --- a server: its routes and its leader -------------------------------------------


class _Backbone(PubSub):
    """Hands each message to the server's leader too, each sync in a task of its own."""

    def __init__(self) -> None:
        super().__init__()
        self.leader: ScopesPolicyWatcherTask | None = None
        self.syncs: list[asyncio.Future[None]] = []

    @override
    async def publish(self, topics: str | list[str], data: object = None) -> None:
        await super().publish(topics, data)
        if self.leader is None:
            return
        if topics == _WEBHOOK_TOPIC:
            self.syncs.append(asyncio.ensure_future(self.leader.trigger(_WEBHOOK_TOPIC, data)))
        elif topics == _REFUSED_TOPIC:
            await self.leader._on_refused(None, data)

    def told(self, since: int = 0) -> list[tuple[str, str]]:
        """The scope and the commit of each notice to clients published after ``since``."""
        return [
            (topics[0].partition(":policy:")[0], data.new_policy_hash)
            for topics, data in self.published[since:]
            if isinstance(data, PolicyUpdateMessage)
        ]


class _Server(_Bed):
    """A worker's routes and its server's leader, which hears each message as it is published."""

    def __init__(self, base_dir: Path) -> None:
        self.backbone = _Backbone()
        super().__init__(base_dir, pubsub=self.backbone)
        self.backbone.leader = self._leader

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """The leader's own tasks run within the block."""
        service = self._leader._service
        async with (
            _running(service.tell_owed_scopes()),
            _running(service.fetch_owed_clones()),
            _running(service.tell_refused_scopes()),
        ):
            yield

    async def settled(self) -> None:
        """Wait until every sync that was asked for has ended."""
        await until(lambda: all(sync.done() for sync in self.backbone.syncs))
        await asyncio.gather(*self.backbone.syncs)

    async def policy_of(self, scope_id: str) -> httpx.Response:
        return await self._http.get(f"/scopes/{scope_id}/policy")

    @property
    def owed(self) -> OwedScopes:
        """The leader's list of what it owes."""
        return self._leader._service.owed

    def asks(self) -> list[dict[str, Any]]:
        """The syncs the policy requests asked for."""
        return [data for data in self.syncs() if "fresh_within" in data]


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Server:
    monkeypatch.setattr(scopes_api, "_FRESH_FETCH_POLL_SECONDS", 0.02)
    monkeypatch.setattr(refused_module, "NOTE_PACE", 0.02)
    return _Server(tmp_path / "base")


def _on(branch: str, url: str) -> Scope:
    policy = GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData())
    return Scope(scope_id=SCOPE_ID, policy=policy)


async def _has_a_clone(server: _Server, origin: GitOrigin) -> None:
    """The scope is on master, and the server has its clone."""
    assert (await server.put(_on("master", origin.url))).status_code == 201
    await server.settled()


@pytest.mark.usefixtures("one_at_a_time")
@pytest.mark.parametrize("most_named", [MOST_NAMED, 2])
@pytest.mark.asyncio
async def test_new_clients_that_get_the_older_policy_are_told_before_the_rest_of_the_branch(
    server: _Server,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    host: GitHost,
    most_named: int,
) -> None:
    """They share one ask, which names the first one's scope. The notes name the others.

    When more ask than the notes name, everybody is still told, in the usual order.
    """
    monkeypatch.setattr(refused_module, "MOST_NAMED", most_named)
    # However long the requests take here.
    monkeypatch.setattr(scopes_api, "_ASK_AGAIN_SECONDS", 3600.0)
    scope_ids = [f"s{n}" for n in range(30)]
    for scope_id in scope_ids:
        put = await server.put(git_scope(scope_id, git_origin.url, "master"))
        assert put.status_code == 201
    await server.settled()
    old, pushed = _head(git_origin), git_origin.commit()
    fetches = _HeldFetches(monkeypatch)
    asked_before, fetched_before = len(server.asks()), len(host.asked)
    before = len(server.backbone.published)
    askers = scope_ids[10:20]

    async with server.running():
        answers = await asyncio.gather(*(server.policy_of(scope_id) for scope_id in askers))
        assert {answer.json()["hash"] for answer in answers} == {old}
        if most_named == MOST_NAMED:
            await until(lambda: set(server.owed.coming_first()) == set(askers))
        fetches.let_go.set()
        await until(lambda: len(server.backbone.told(before)) == len(scope_ids))
        await server.settled()

    told = server.backbone.told(before)
    assert sorted(told) == sorted((scope_id, pushed) for scope_id in scope_ids)
    if most_named == MOST_NAMED:
        assert {scope_id for scope_id, _ in told[: len(askers)]} == set(askers)
    assert len(server.asks()) - asked_before == 1
    assert len(host.asked) - fetched_before == 1


@pytest.mark.usefixtures("one_at_a_time")
@pytest.mark.asyncio
async def test_a_client_that_another_server_told_already_is_told_first_by_this_one_too(
    server: _Server, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other server's fetch was over first. This one's is not when the client asks it next.

    It holds the commit that this server has, so the request neither waits nor asks for a fetch.
    """
    scope_ids = [f"s{n}" for n in range(30)]
    for scope_id in scope_ids:
        await server.put(git_scope(scope_id, git_origin.url, "master"))
    await server.settled()
    old, pushed = _head(git_origin), git_origin.commit()
    fetches = _HeldFetches(monkeypatch)
    before = len(server.backbone.published)

    async with server.running():
        note = {**_early(git_origin, "s20"), "refused_by": "another server"}
        await server.backbone.publish(_REFUSED_TOPIC, note)
        ask = {"scope_id": "s0", "force_fetch": True, "honor_backoff": True, "fresh_within": 10.0}
        await server.backbone.publish(_WEBHOOK_TOPIC, ask)
        await until(fetches.started.is_set)
        asked = len(server.backbone.published)
        answer = await server._http.get("/scopes/s20/policy", params={"base_hash": old})
        assert answer.json()["hash"] == old
        assert len(server.backbone.published) == asked
        fetches.let_go.set()
        await until(lambda: len(server.backbone.told(before)) == len(scope_ids))
        await server.settled()

    told = server.backbone.told(before)
    assert told[:2] == [("s0", pushed), ("s20", pushed)]


@pytest.mark.asyncio
async def test_one_new_client_of_an_up_to_date_server_makes_no_message_but_its_ask(
    server: _Server, git_origin: GitOrigin
) -> None:
    await _has_a_clone(server, git_origin)
    before = len(server.backbone.published)

    async with server.running():
        assert (await server.policy()).status_code == 200
        await until(lambda: len(server.backbone.published) > before)
        await server.settled()
        await loop_turns()

    assert [topics for topics, _ in server.backbone.published[before:]] == [_WEBHOOK_TOPIC]


@pytest.mark.parametrize("setting", [0.0, 0.05])
@pytest.mark.asyncio
async def test_a_client_that_starts_after_a_put_to_a_new_branch_ends_on_that_branch(
    server: _Server, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, setting: float
) -> None:
    """The fetch takes longer than its five tries, after which it only waits for a notice.

    None of them is answered with the policy of the branch the scope was on, and none with the
    409 that says the branch does not exist.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", setting)
    monkeypatch.setattr(scopes_api, "_MOVED_SCOPE_WAIT_SECONDS", 0.05)
    await _has_a_clone(server, git_origin)
    git_origin.branch("own")
    head = git_origin.commit("own", {"own.rego": "package own\n"})
    fetches = _HeldFetches(monkeypatch)

    async with server.running():
        assert (await server.put(_on("own", git_origin.url))).status_code == 201
        await until(fetches.started.is_set)
        tries = [await server.policy() for _ in range(5)]
        last_try = len(server.backbone.published)
        fetches.let_go.set()
        await until(lambda: server.backbone.told(last_try))
        await server.settled()

        served = await server.policy()
        assert (served.status_code, served.json()["hash"]) == (200, head)
        await server.settled()

    answers = [(answer.status_code, answer.headers.get("retry-after")) for answer in tries]
    assert answers == [(503, "5")] * 5
    assert set(server.backbone.told(last_try)) == {(SCOPE_ID, head)}


@pytest.mark.asyncio
async def test_a_hundred_scopes_refused_one_branch_cost_one_ask_and_are_all_told(
    server: _Server, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, host: GitHost
) -> None:
    """An ask for each scope has every server fetch the branch as often.

    Without the notes the one scope whose sync fetched is told, and no other: this server did not
    hear of the PUTs that put them on the branch.
    """
    # However long the hundred requests take here.
    monkeypatch.setattr(scopes_api, "_ASK_AGAIN_SECONDS", 3600.0)
    await _has_a_clone(server, git_origin)
    git_origin.branch("shared")
    head = git_origin.commit("shared", {"shared.rego": "package shared\n"})
    scope_ids = [f"s{n}" for n in range(100)]
    for scope_id in scope_ids:
        scope = git_scope(scope_id, git_origin.url, "shared")
        server.redis.values[f"permit.io/Scope:{scope_id}"] = scope.model_dump_json().encode()
    fetches = _HeldFetches(monkeypatch)
    asked_before, fetched_before = len(server.asks()), len(host.asked)

    async with server.running():
        answers = await asyncio.gather(*(server.policy_of(scope_id) for scope_id in scope_ids))
        assert {answer.status_code for answer in answers} == {503}
        fetches.let_go.set()
        told = {(scope_id, head) for scope_id in scope_ids}
        await until(lambda: told <= set(server.backbone.told()))
        await server.settled()

        served = await asyncio.gather(*(server.policy_of(scope_id) for scope_id in scope_ids))
        assert {answer.json()["hash"] for answer in served} == {head}

    assert len(server.asks()) - asked_before == 1
    assert len(host.asked) - fetched_before <= 2
