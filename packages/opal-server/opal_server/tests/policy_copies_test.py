"""The copies of lost branches' policies in Redis: who writes, keeps and removes them, and for whom.

With real git, and lists of the remote's branches made by hand. The scripts run on a real Redis too.
"""

import asyncio
import base64
import gzip
import json
import secrets
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import GitHubTokenAuthData
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import policy_copies, wanted_copies
from opal_server.scopes.policy_copies import _CopyIndex, _Entry, _Held, _Put
from opal_server.scopes.record_encryption import SCOPE_RECORD, RecordKeys, SealedKind
from opal_server.scopes.remote_check import RemoteList
from opal_server.scopes.source_changes import filters_fingerprint
from opal_server.scopes.wanted_copies import branch_id
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.policy_copies_fakes import KEPT, CopiesRedis, Fleet
from opal_server.tests.redis_db_reconnect_test import REDIS_HOST, REDIS_PORT, requires_redis
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.scope_remote_check_test import KEY_REJECTED, NO_ANSWER, _Remote
from opal_server.tests.token_cutoff_fakes import NOW, ManualTime

NOT_FOUND = GitCliError(128, "ERROR: Repository not found.\nfatal: Could not read from remote")
DAY = 86_400


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def fleet(tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    """Servers of the scopes ``s0`` on master, ``s1`` on dev and ``s2`` on feature/x."""
    fleet = Fleet(tmp_path / "servers", git_origin, monkeypatch)
    fleet.puts("s0", "master")
    fleet.puts("s1", "dev")
    fleet.puts("s2", "feature/x")
    return fleet


class _Builds:
    """The bundles that were made from a clone: of which branch, and on which thread."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.branches: list[str] = []
        self.threads: set[str] = set()
        #: The branches no bundle can be made of.
        self.broken: set[str] = set()
        #: Called on the thread of each build.
        self.meanwhile: Callable[[], None] = lambda: None
        make = GitPolicyFetcher.make_bundle

        def _make(
            fetcher: GitPolicyFetcher, base_hash: str | None = None, *, head: str | None = None
        ) -> PolicyBundle:
            self.branches.append(fetcher.branch)
            self.threads.add(threading.current_thread().name)
            self.meanwhile()
            if fetcher.branch in self.broken:
                msg = "the clone cannot be read"
                raise OSError(msg)
            return make(fetcher, base_hash, head=head)

        monkeypatch.setattr(GitPolicyFetcher, "make_bundle", _make)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> _Builds:
    return _Builds(monkeypatch)


def _warnings(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.deployed if r["level"].name == "WARNING"]


# --- a server that never had the branch --------------------------------------------


@pytest.mark.asyncio
async def test_a_server_without_the_branch_is_served_the_policy_of_one_that_has_it(
    fleet: Fleet,
) -> None:
    """It started with an empty disk after the branch was deleted: no fetch brings it."""
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    new = await fleet.server("new")
    assert await new.reads("s1") is None

    await old.hears(lost=lost)

    served = await new.reads("s1")
    assert served == old.fetcher("s1").make_bundle()
    assert served is not None
    assert served.hash == lost["dev"]
    assert {key: entry.commit for key, entry in fleet.entries().items()} == {
        fleet.key("s1"): lost["dev"]
    }
    assert await new.reads("s0") is None, "a policy whose branch is not lost has a copy"


@pytest.mark.parametrize(
    ("source", "finds_it"),
    [
        ({}, True),
        ({"poll_updates": True}, True),
        ({"branch": "feature/x"}, False),
        ({"directories": ["a"]}, False),
        ({"extensions": [".rego"]}, False),
        ({"bundle_ignore": ["a"]}, False),
        ({"manifest": "a/.manifest"}, False),
        ({"auth": GitHubTokenAuthData(token="another")}, False),
        ({"url": "https://git.example.com/another.git"}, False),
    ],
    ids=lambda value: next(iter(value), "the same") if isinstance(value, dict) else None,
)
@pytest.mark.asyncio
async def test_a_copy_is_found_only_by_scopes_that_get_the_very_same_policy(
    fleet: Fleet, source: dict[str, Any], *, finds_it: bool
) -> None:
    """Above all not by one whose credentials may not read the repository.

    Mutation: any of them left out of the key serves one scope the policy of another.
    """
    old = await fleet.server("old")
    await old.hears(lost=fleet.deletes("dev"))

    fleet.puts("other", "dev", **source)

    assert (await fleet.new_server("new").reads("other") is not None) is finds_it


@pytest.mark.asyncio
async def test_scopes_that_get_the_same_policy_share_one_copy(
    fleet: Fleet, builds: _Builds
) -> None:
    """Thousands may be on one branch: one record is read, and one bundle made."""
    for n in range(20):
        fleet.puts(f"twin{n}", "dev", poll_updates=bool(n % 2))
    server = await fleet.server("old")
    lost = fleet.deletes("dev")
    del fleet.store.read[:]

    await server.hears(lost=lost)

    assert len(fleet.store.read) == 1
    assert builds.branches == ["dev"]
    assert len(fleet.entries()) == 1


# --- which commit a copy is of -------------------------------------------------------


@pytest.mark.parametrize("change", ["pushed to", "made again"])
@pytest.mark.asyncio
async def test_a_copy_of_a_commit_that_a_server_does_not_have_is_left_alone(
    fleet: Fleet, change: str
) -> None:
    """The server's clone is older, or has a history that was replaced since.

    Its fetches work all the same: none says that the branch is gone.

    Mutation: writing over every copy of another commit serves the older policy.
    """
    behind = await fleet.server("behind")
    had = fleet.head("dev")
    if change == "made again":
        fleet.origin.delete("dev")
        fleet.origin.branch("dev")
    newest = fleet.origin.commit("dev")
    ahead = await fleet.server("ahead")
    fleet.deletes("dev")
    await behind.syncs()

    await ahead.hears(lost={"dev": newest})
    await behind.hears(lost={"dev": had})

    assert fleet.entries()[fleet.key("s1")].commit == newest
    served = await behind.reads("s1")
    assert served is not None
    assert served.hash == newest


@pytest.mark.asyncio
async def test_a_copy_gives_way_to_one_of_a_commit_that_follows_its_own(fleet: Fleet) -> None:
    """Whoever is first writes one, and the server with the last commit has the last word."""
    behind = await fleet.server("behind")
    had = fleet.head("dev")
    newest = fleet.origin.commit("dev", {"more.rego": "package more\n" * 100})
    ahead = await fleet.server("ahead")
    fleet.deletes("dev")

    await behind.hears(lost={"dev": had})
    assert fleet.entries()[fleet.key("s1")].commit == had
    await ahead.hears(lost={"dev": newest})

    assert fleet.entries()[fleet.key("s1")].commit == newest
    served = await behind.reads("s1")
    assert served is not None
    assert served.hash == newest


@pytest.mark.asyncio
async def test_two_servers_that_make_the_same_copy_at_once_leave_one(fleet: Fleet) -> None:
    """Its size is counted once, whoever's it is."""
    first, second = await fleet.server("first"), await fleet.server("second")
    lost = fleet.deletes("dev", "feature/x")

    await asyncio.gather(first.hears(lost=lost), second.hears(lost=lost))
    await asyncio.gather(first.hears(lost=lost), second.hears(lost=lost))

    assert {key: entry.commit for key, entry in fleet.entries().items()} == {
        fleet.key("s1"): lost["dev"],
        fleet.key("s2"): lost["feature/x"],
    }


@pytest.mark.parametrize("ended", ["before", "after"])
@pytest.mark.asyncio
async def test_a_server_that_ends_while_it_stores_a_copy_leaves_nothing_wrong(
    fleet: Fleet, ended: str
) -> None:
    """Before or after the copy itself is stored, once the index says that it is being stored.

    The next check of any server finds out what is there.
    """

    def _fails(command: str) -> bool:
        if ended == "before":
            return command == policy_copies._COPY_SCRIPT
        return command == policy_copies._INDEX_SCRIPT and bool(fleet.copies())

    first, second = await fleet.server("first"), await fleet.server("second")
    lost = fleet.deletes("dev")
    fleet.redis.fails = _fails
    await first.hears(lost=lost)
    assert [entry.commit for entry in fleet.index().values()] == [None]
    assert fleet.total() > 0

    fleet.redis.fails = lambda _: False
    await second.hears(lost=lost)

    assert fleet.entries()[fleet.key("s1")].commit == lost["dev"]


# --- how long a copy is there --------------------------------------------------------


@pytest.mark.parametrize("has_the_branch", [True, False])
@pytest.mark.asyncio
async def test_a_list_that_lacks_the_branch_keeps_its_copy_for_a_week_more(
    fleet: Fleet, *, has_the_branch: bool
) -> None:
    """On any server: the one that had the branch may be long gone."""
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    server = old if has_the_branch else await fleet.server("new")
    await old.hears(lost=lost)
    stored = fleet.copies()

    for _ in range(3):
        fleet.clock.now += 6 * DAY
        if has_the_branch:
            await server.hears(lost=lost)
        else:
            await server.hears(missing={"dev"})
        assert fleet.entries()[fleet.key("s1")].end == fleet.clock.now + KEPT
    assert fleet.copies() == stored, "a copy that is as it should be was written again"

    fleet.clock.now += KEPT
    assert await server.reads("s1") is None
    assert fleet.redis.values == {}
    assert fleet.redis.hashes == {}


@pytest.mark.parametrize(
    "error", [NO_ANSWER, KEY_REJECTED, NOT_FOUND], ids=["no answer", "key rejected", "not found"]
)
@pytest.mark.asyncio
async def test_a_check_that_failed_makes_keeps_and_removes_no_copy(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, error: GitCliError
) -> None:
    """A host that is down, a refused key and a repository that is not there tell no lost branch.

    With the real check. The good list at the end shows that it would have changed them.
    """
    fleet.sets("SCOPES_REMOTE_CHECK_INTERVAL", 100_000.0)
    fleet.puts("s3", "stays")
    fleet.origin.branch("stays")
    server = await fleet.server("old")
    remote = _Remote(monkeypatch)
    await server.hears(lost=fleet.deletes("dev"))
    fleet.deletes("feature/x")
    fleet.clock.now += DAY
    before = fleet.copies(), dict(fleet.redis.ends)

    remote.fails = error
    clock = LoopClock()
    async with server.checks() as check:
        assert await check.check_now(fleet.source_id) is None
        await loop_turns()
        assert server.is_done()
        assert (fleet.copies(), fleet.redis.ends) == before

        remote.fails = None
        clock.advance(30)
        await until(lambda: len(fleet.copies()) == 2)
        await until(server.is_done)

    ends = {entry.end for entry in fleet.entries().values()}
    assert ends == {fleet.clock.now + KEPT}


@pytest.mark.asyncio
async def test_a_copy_goes_once_a_list_names_its_branch_with_our_commit(fleet: Fleet) -> None:
    """All of the branch's do, and not because a fetch worked, which it does without the branch."""
    fleet.puts("s1-rego", "dev", extensions=[".rego"])
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    await server.hears(lost=lost)
    assert len(fleet.entries()) == 3

    await server.syncs()
    assert len(fleet.entries()) == 3

    await server.hears(lost={"feature/x": lost["feature/x"]}, present={"dev": lost["dev"]})
    assert set(fleet.entries()) == {fleet.key("s2")}


@pytest.mark.parametrize("change", ["deleted", "moved", "filtered", "unreadable"])
@pytest.mark.asyncio
async def test_a_copy_that_no_stored_scope_needs_ends_by_itself(fleet: Fleet, change: str) -> None:
    """What the server last read of the scope may be out of date: its record is read again.

    Mutation: without that read, the policy of a deleted scope stays for as long as its branch is
    lost.
    """
    server = await fleet.server("old")
    lost = fleet.deletes("dev")
    await server.hears(lost=lost)
    end = fleet.entries()[fleet.key("s1")].end
    if change == "deleted":
        del fleet.store.scopes["s1"]
    elif change == "moved":
        fleet.puts("s1", "master")
    elif change == "filtered":
        fleet.puts("s1", "dev", extensions=[".rego"])
    else:
        fleet.store.unreadable.add("s1")

    fleet.clock.now += 6 * DAY
    await server.hears(lost=lost)
    [entry] = fleet.entries().values()
    assert entry.end == end

    fleet.clock.now += DAY
    await server.hears(lost=lost)
    assert fleet.copies() == {}


# --- a Redis that is short of memory -------------------------------------------------


@pytest.mark.asyncio
async def test_a_copy_that_redis_dropped_before_its_end_is_stored_again(
    fleet: Fleet, builds: _Builds
) -> None:
    """At the next check. Until then a policy request finds none, which is nothing to warn of."""
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    await old.hears(lost=lost)
    fleet.evicts("s1")

    with capture_records() as logs:
        assert await old.reads("s1") is None
        assert await old.reads("s1") is None
        await old.hears(lost=lost)

    assert _warnings(logs) == []
    assert set(fleet.entries()) == {fleet.key("s1")}
    assert builds.branches == ["dev", "dev"]
    served = await old.reads("s1")
    assert served is not None
    assert served.hash == lost["dev"]


@pytest.mark.asyncio
async def test_a_copy_that_redis_dropped_takes_no_room_from_the_next_check_on(
    fleet: Fleet, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """Any check of any server, also when nobody can make the copy again.

    Mutation: with the index as the only word on it, it counts for up to a week.
    """
    await (await fleet.server("old")).hears(lost=fleet.deletes("dev", "feature/x"))
    new = await fleet.server("new")
    fleet.evicts("s1")
    del emitted[:]

    await new.hears(missing={"feature/x"})

    assert set(fleet.entries()) == {fleet.key("s2")}
    assert ("opal_server.scopes.policy_copies", {"outcome": "evicted"}) in emitted


@pytest.mark.parametrize(("seconds", "is_there"), [(60, True), (61, False)])
@pytest.mark.asyncio
async def test_a_copy_that_was_never_stored_takes_no_room_after_a_minute(
    fleet: Fleet, seconds: int, *, is_there: bool
) -> None:
    """Until then a server may be storing it, whose entry no other one takes out of the index."""
    old = await fleet.server("old")
    fleet.redis.fails = lambda command: command == policy_copies._COPY_SCRIPT
    await old.hears(lost=fleet.deletes("dev"))
    fleet.redis.fails = lambda _: False
    assert fleet.total() > 0

    fleet.clock.now += seconds
    await fleet.new_server("new").hears()

    assert bool(fleet.index()) is is_there
    assert (fleet.total() > 0) is is_there


@pytest.mark.parametrize("has_the_branches", [True, False])
@pytest.mark.asyncio
async def test_a_full_redis_is_logged_once_and_tried_again_at_each_check(
    fleet: Fleet, *, has_the_branches: bool
) -> None:
    """With what Redis says. A server with the branches stores copies, one without asks for them.

    Between two checks another repository is checked, which needs nothing stored: that works, and
    Redis is as full as before.

    Mutation: with every success as the end of the trouble, there is a warning at each check.
    """
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    if not has_the_branches:
        server = await fleet.server("new")
    heard: dict[str, Any] = {"lost": lost} if has_the_branches else {"missing": set(lost)}
    script = policy_copies._INDEX_SCRIPT if has_the_branches else wanted_copies._ASK_SCRIPT
    fleet.redis.is_full = True

    with capture_records() as logs:
        for checks in range(1, 4):
            await server.hears(**heard)
            assert fleet.redis.sent.count(script) == checks, "it was tried for each branch"
            await server.copies.on_list(RemoteList("another", {}, {}, frozenset()))
            async with server.runs():
                await until(server.is_done)
        [warning] = _warnings(logs)
        assert "used memory > 'maxmemory'" in warning
        assert starting_with(logs.deployed, "Looking after the copies") == []

        fleet.redis.is_full = False
        await server.hears(**heard)
        await server.hears(**heard)

    assert len(_warnings(logs)) == 1
    assert len(starting_with(logs.deployed, "Looking after the copies")) == 1
    assert len(fleet.entries()) == (2 if has_the_branches else 0)
    assert fleet.wanted() == (set() if has_the_branches else fleet.ids(*lost))


@pytest.mark.asyncio
async def test_a_full_redis_serves_and_removes_the_copies_it_has(fleet: Fleet) -> None:
    """And is logged again when it is full another time, once nothing waited to be stored.

    Mutation: what was refused is never forgotten, and the second time is not logged.
    """
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    only_dev = {"dev": lost["dev"]}
    await server.hears(lost=only_dev)
    fleet.redis.is_full = True

    with capture_records() as logs:
        await server.hears(lost=lost)
        assert await server.reads("s1") is not None
        assert len(_warnings(logs)) == 1

        await server.hears(present=lost)
        assert fleet.entries() == {}
        await server.hears(lost=lost)

    assert len(_warnings(logs)) == 2


@pytest.mark.parametrize("has_the_branches", [True, False])
@pytest.mark.asyncio
async def test_a_full_redis_keeps_every_copy_it_has_for_a_week_more(
    fleet: Fleet, *, has_the_branches: bool
) -> None:
    """It stores nothing, but it lets a key end later, and each check found the branches gone.

    Mutation: with all that is due dropped at the first command that Redis refuses, the one copy
    that comes first is kept, or none when it refuses to have another branch asked for.
    """
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    await server.hears(lost=lost)
    if not has_the_branches:
        fleet.puts("s3", "never there")
        server = await fleet.server("new")
    fleet.redis.is_full = True

    fleet.clock.now += DAY
    if has_the_branches:
        await server.hears(lost=lost)
    else:
        await server.hears(missing={*lost, "never there"})

    assert {fleet.redis.ends[policy_copies._COPY_PREFIX + key] for key in fleet.copies()} == {
        fleet.clock.now + KEPT
    }
    assert len(fleet.copies()) == 2
    assert fleet.redis.ends[policy_copies._INDEX_KEY] == fleet.clock.now + KEPT


@pytest.mark.asyncio
async def test_a_copy_that_the_index_lost_is_kept_and_not_made_again(
    fleet: Fleet, builds: _Builds
) -> None:
    """The index is a key too, which a Redis that is short of memory may drop.

    Mutation: a copy that is kept only when the index has it ends before the index says so.
    """
    server = await fleet.server("old")
    lost = fleet.deletes("dev")
    await server.hears(lost=lost)
    del fleet.redis.hashes[policy_copies._INDEX_KEY]

    fleet.clock.now += DAY
    await server.hears(lost=lost)

    assert fleet.entries()[fleet.key("s1")].end == fleet.clock.now + KEPT
    assert builds.branches == ["dev"]


# --- how a copy is sealed ------------------------------------------------------------


@pytest.mark.parametrize(
    "found", ["another copy", "not sealed", "altered", "a scope's record", "no value of ours"]
)
@pytest.mark.asyncio
async def test_a_value_that_is_not_this_copy_is_never_served(fleet: Fleet, found: str) -> None:
    """Whoever can write to Redis could else hand a server's clients a policy.

    A leader whose index says nothing of it stores its own in its place.
    """
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    await server.hears(lost=lost)
    key = fleet.key("s1")
    bundle = server.fetcher("s1").make_bundle().model_dump_json().encode()
    content = json.dumps({"v": 1, "commit": lost["dev"]}).encode() + b"\n" + gzip.compress(bundle)
    ours = json.loads(fleet.copies()[key])
    turned = "B" if ours["ct"][0] == "A" else "A"
    values = {
        "another copy": fleet.copies()[fleet.key("s2")],
        "not sealed": content,
        "altered": json.dumps(
            {**ours, "ct": turned + ours["ct"][1:]}, separators=(",", ":")
        ).encode(),
        "a scope's record": RecordKeys.from_settings()
        .seal(key, content, kind=SCOPE_RECORD)
        .encode(),
        "no value of ours": b"\xff",
    }
    fleet.redis.values[policy_copies._COPY_PREFIX + key] = values[found]

    with capture_records() as logs:
        assert await server.reads("s1") is None
        assert await server.reads("s1") is None
    [warning] = _warnings(logs)
    assert key in warning
    assert "It is not served" in warning

    del fleet.redis.hashes[policy_copies._INDEX_KEY]
    await server.hears(lost={"dev": lost["dev"]})
    served = await server.reads("s1")
    assert served is not None
    assert served.hash == lost["dev"]


@pytest.mark.parametrize("has_the_branch", [True, False])
@pytest.mark.asyncio
async def test_a_copy_sealed_with_an_earlier_key_is_sealed_with_the_new_one(
    fleet: Fleet, builds: _Builds, *, has_the_branch: bool
) -> None:
    """Without it, the copy goes with the key once that is taken out of the settings.

    A server without the branch can do it as well: what is sealed stays as it is.
    """
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    new = await fleet.server("new")
    await old.hears(lost=lost)
    del builds.branches[:]

    fleet.has_keys("k2", "k1")
    server = old if has_the_branch else new
    server.restarts()
    if has_the_branch:
        await server.hears(lost=lost)
    else:
        await server.hears(missing={"dev"})

    assert fleet.entries()[fleet.key("s1")].key_id == "k2"
    assert builds.branches == []
    fleet.has_keys("k2")
    served = await fleet.new_server("newer").reads("s1")
    assert served is not None
    assert served.hash == lost["dev"]


@pytest.mark.parametrize("is_older", [True, False])
@pytest.mark.parametrize("why", ["unknown key", "another form"])
@pytest.mark.asyncio
async def test_a_copy_that_only_others_can_open_gives_way_to_a_later_commit_alone(
    fleet: Fleet, why: str, *, is_older: bool
) -> None:
    """Other servers have the key, or a release that reads the form: they serve it.

    Which commit it is of is what the index says.
    """
    behind = await fleet.server("behind")
    had = fleet.head("dev")
    newest = fleet.origin.commit("dev")
    ahead = await fleet.server("ahead")
    fleet.deletes("dev")
    commits = {behind: had, ahead: newest}
    writer, server = (behind, ahead) if is_older else (ahead, behind)
    await writer.hears(lost={"dev": commits[writer]})
    key = fleet.key("s1")
    if why == "another form":
        redis_key = policy_copies._COPY_PREFIX + key
        sealed = RecordKeys.from_settings().seal(key, b'{"v":2}\n', kind=policy_copies._COPY)
        fleet.redis.values[redis_key] = sealed.encode()
        entry = replace(fleet.index()[key], size=len(sealed)).stored()
        fleet.redis.hashes[policy_copies._INDEX_KEY] = {
            key.encode(): entry.encode(),
            b"bytes": str(len(sealed)).encode(),
        }
    before = fleet.copies()
    fleet.has_keys("k2" if why == "unknown key" else "k1")
    server.restarts()

    with capture_records() as logs:
        assert await server.reads("s1") is None
        await server.hears(lost={"dev": commits[server]})
        await server.hears(lost={"dev": commits[server]})

    assert len(_warnings(logs)) == 1
    assert (fleet.copies() != before) is is_older
    assert fleet.entries()[key].commit == newest


# --- how much there may be -----------------------------------------------------------


@pytest.mark.asyncio
async def test_without_room_for_all_the_policies_of_most_scopes_are_copied(
    fleet: Fleet, builds: _Builds, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """None goes for another one, and what there is no room for is not made over and over."""
    fleet.sets("SCOPES_KEEP_LAST_POLICY_MAX_MB", 1)
    # Each takes about 0.6 MB: random bytes, which no compression makes smaller.
    for branch in ("few", "many"):
        fleet.origin.branch(branch)
        fleet.origin.commit(branch, {"data.json": json.dumps({"x": secrets.token_hex(450_000)})})
    fleet.puts("few-0", "few")
    for n in range(3):
        fleet.puts(f"many-{n}", "many")
    server = await fleet.server("old")
    lost = fleet.deletes("few", "many")
    del emitted[:]

    with capture_records() as logs:
        await server.hears(lost=lost)
        await server.hears(lost=lost)

    assert set(fleet.entries()) == {fleet.key("many-0")}
    assert builds.branches == ["many", "few"]
    [warning] = _warnings(logs)
    assert "OPAL_SCOPES_KEEP_LAST_POLICY_MAX_MB" in warning
    counted = [tags for metric, tags in emitted if metric == "opal_server.scopes.policy_copies"]
    outcomes = [tags["outcome"] for tags in counted if tags is not None]
    assert outcomes == ["written", "over_limit", "over_limit"]

    await server.hears(lost={"few": lost["few"]}, present={"many": lost["many"]})
    assert set(fleet.entries()) == {fleet.key("few-0")}


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.asyncio
async def test_with_a_limit_of_zero_no_copy_is_made(
    fleet: Fleet, builds: _Builds, limit: int
) -> None:
    fleet.sets("SCOPES_KEEP_LAST_POLICY_MAX_MB", limit)
    server = await fleet.server("old")

    await server.hears(lost=fleet.deletes("dev"))

    assert fleet.copies() == {}
    assert builds.branches == []


# --- what it costs, and what goes wrong ----------------------------------------------


@pytest.mark.parametrize(("setting", "key_id"), [("off", "k1"), ("disk", "k1"), ("redis", None)])
@pytest.mark.asyncio
async def test_without_the_setting_or_a_key_nothing_is_read_and_nothing_written(
    fleet: Fleet, builds: _Builds, setting: str, key_id: str | None
) -> None:
    """Also not for a policy request. No copy is ever stored as it is."""
    fleet.sets("SCOPES_KEEP_LAST_POLICY", setting)
    fleet.has_keys(key_id)
    server = await fleet.server("old")
    lost = fleet.deletes("dev")

    await server.hears(lost=lost)

    assert await server.reads("s1") is None
    assert fleet.redis.sent == []
    assert builds.branches == []


@pytest.mark.asyncio
async def test_copies_are_made_one_after_another_beside_the_event_loop(
    fleet: Fleet, builds: _Builds
) -> None:
    """And nothing is done for as long as the last one took: a leader serves policies too.

    Mutation: without the pause, the second one begins a moment after the first one ended.
    """
    clock = LoopClock()
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    began: list[float] = []
    ended: list[float] = []

    def _takes_two_seconds() -> None:
        began.append(clock.time())
        clock.advance(2)
        ended.append(clock.time())

    def _both_are_there() -> bool:
        if len(began) == 1:
            clock.advance(0.05)
        return len(fleet.copies()) == 2

    builds.meanwhile = _takes_two_seconds
    await server.copies.on_list(RemoteList(fleet.source_id, lost, {}, frozenset()))
    async with server.runs():
        await until(lambda: len(fleet.copies()) == 1)
        await until(_both_are_there)

    assert began[1] - ended[0] >= 2
    assert sorted(builds.branches) == ["dev", "feature/x"]
    assert {name.rpartition("_")[0] for name in builds.threads} == {"opal-policy-copies"}


@pytest.mark.asyncio
async def test_a_copy_that_cannot_be_made_holds_no_other_and_is_tried_again(
    fleet: Fleet, builds: _Builds
) -> None:
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    builds.broken = {"dev"}
    with capture_records() as logs:
        await server.hears(lost=lost)
        await server.hears(lost=lost)
    assert set(fleet.entries()) == {fleet.key("s2")}
    [warning] = _warnings(logs)
    assert "the clone cannot be read" in warning

    builds.broken = set()
    await server.hears(lost=lost)
    assert set(fleet.entries()) == {fleet.key("s1"), fleet.key("s2")}


@pytest.mark.asyncio
async def test_what_a_failing_redis_kept_a_leader_from_is_done_after_the_next_list(
    fleet: Fleet,
) -> None:
    """And it is logged once, not at each check of each repository."""
    server = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    fleet.redis.fails = lambda _: True
    with capture_records() as logs:
        await server.hears(lost=lost)
        await server.hears(lost=lost)
        assert len(_warnings(logs)) == 1

        fleet.redis.fails = lambda _: False
        await server.hears(lost=lost)

    assert len(_warnings(logs)) == 1
    assert len(fleet.entries()) == 2


@pytest.mark.asyncio
async def test_a_policy_request_whose_redis_fails_finds_no_copy(fleet: Fleet) -> None:
    server = await fleet.server("old")
    await server.hears(lost=fleet.deletes("dev"))
    fleet.redis.fails = lambda _: True
    with capture_records() as logs:
        assert await server.reads("s1") is None
        assert await server.reads("s1") is None
        fleet.redis.fails = lambda _: False
        assert await server.reads("s1") is not None

    assert len(_warnings(logs)) == 1


@pytest.mark.asyncio
async def test_a_branch_was_found_gone_when_a_list_last_kept_its_copy(fleet: Fleet) -> None:
    """Nothing is known of one without a copy, nor while Redis fails, which is logged once."""
    server = await fleet.server("old")
    lost = fleet.deletes("dev")
    await server.hears(lost=lost)
    fleet.clock.now += DAY
    await server.hears(lost=lost)
    kept_at = fleet.clock.now
    fleet.clock.now += DAY

    async def _found_gone_since(scope_id: str, since: float) -> bool:
        source = server.fetcher(scope_id).source
        filters = filters_fingerprint(source)
        return await server.copies.found_gone_since(fleet.source_id, source.branch, filters, since)

    assert await _found_gone_since("s1", kept_at)
    assert not await _found_gone_since("s1", kept_at + 1)
    assert not await _found_gone_since("s2", 0)
    fleet.redis.fails = lambda _: True
    with capture_records() as logs:
        assert not await _found_gone_since("s1", kept_at)
        assert await server.reads("s1") is None

    assert len(_warnings(logs)) == 1


@pytest.mark.asyncio
async def test_a_redis_that_does_not_answer_holds_no_policy_request_for_long(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = await fleet.server("old")
    await server.hears(lost=fleet.deletes("dev"))

    async def _never(_key: str) -> bytes | None:
        await asyncio.Event().wait()
        return None

    monkeypatch.setattr(fleet.redis, "get", _never)
    clock = LoopClock()
    reading = asyncio.create_task(server.reads("s1"))
    await loop_turns()
    assert not reading.done()

    clock.advance(opal_server_config.SCOPES_STORE_READ_TIMEOUT)
    assert await reading is None


@pytest.mark.asyncio
async def test_a_copy_that_redis_gave_in_time_is_served_once_it_is_open(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The threads that open it build the bundles of other scopes too, and may all be busy.

    Mutation: with one time limit for both, it is refused, and the log says Redis failed.
    """
    server = await fleet.server("old")
    await server.hears(lost=fleet.deletes("dev"))
    began, is_free = threading.Event(), threading.Event()
    bundle_of = server.copies._bundle_of

    def _once_free(key: str, stored: bytes) -> PolicyBundle:
        began.set()
        is_free.wait()
        return bundle_of(key, stored)

    monkeypatch.setattr(server.copies, "_bundle_of", _once_free)
    clock, is_over = LoopClock(), asyncio.Event()
    with capture_records() as logs:
        reading = asyncio.create_task(server.reads("s1"))
        try:
            await until(began.is_set)
            limit = opal_server_config.SCOPES_STORE_READ_TIMEOUT
            asyncio.get_running_loop().call_later(limit, is_over.set)
            clock.advance(limit)
            await is_over.wait()
        finally:
            is_free.set()
        assert await reading is not None

    assert _warnings(logs) == []


# --- what the servers of other releases read -----------------------------------------


def test_the_names_of_a_copy_and_of_a_branch_stay_what_they_are() -> None:
    """Servers of two releases share them: with other names each has copies of its own."""
    source_id = "a" * 64 + "-0"
    filters = filters_fingerprint(git_scope("s", "https://git.example.com/policy.git").policy)
    assert branch_id(source_id, "main") == (
        "189055bdf6070850e60e5bf08ec594b9453740e29569811ff8324f91cbfd4ba0"
    )
    assert policy_copies.copy_key(source_id, "main", filters) == (
        "e5174ad092884384bb7908b3aa618119158b1e2d3803addc88d522ca4f406e91"
    )


@pytest.mark.asyncio
async def test_a_copy_and_what_the_index_says_of_it_have_the_form_that_other_releases_read(
    fleet: Fleet,
) -> None:
    """A change of either needs another version of the form, or another key."""
    server = await fleet.server("old")
    lost = fleet.deletes("dev")
    await server.hears(lost=lost)

    key = fleet.key("s1")
    stored = fleet.redis.values[f"permit.io/PolicyCopy:{key}"]
    kind = SealedKind(b"opal/policy-copy/v1\x00", "copy", "policy")
    content = RecordKeys.from_settings().open_sealed(key, stored, kind=kind)
    header, _, body = content.partition(b"\n")
    assert json.loads(header) == {"v": 1, "commit": lost["dev"]}
    bundle = PolicyBundle.model_validate_json(gzip.decompress(body))
    assert bundle == server.fetcher("s1").make_bundle()

    branch = branch_id(fleet.source_id, "dev")
    assert fleet.redis.hashes["permit.io/PolicyCopies"] == {
        key.encode(): f"{lost['dev']} {len(stored)} {NOW + KEPT} k1 {branch}".encode(),
        b"bytes": str(len(stored)).encode(),
    }


@pytest.mark.asyncio
async def test_what_the_index_holds_of_another_release_is_no_copy(fleet: Fleet) -> None:
    """It is written over, and stops nothing."""
    server = await fleet.server("old")
    fleet.redis.hashes[policy_copies._INDEX_KEY] = {fleet.key("s1").encode(): b"v2 something else"}

    await server.hears(lost=fleet.deletes("dev"))

    assert set(fleet.entries()) == {fleet.key("s1")}


# --- the scripts ---------------------------------------------------------------------


@pytest_asyncio.fixture(params=["stand-in", pytest.param("redis", marks=requires_redis)])
async def db(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RedisDB]:
    """The stand-in, and the Redis on 127.0.0.1:6379 with keys of the test's own."""
    if request.param == "stand-in":
        yield CopiesRedis(ManualTime()).db()
        return
    name = f"opal-test:{uuid4().hex}"
    monkeypatch.setattr(policy_copies, "_INDEX_KEY", f"{name}:index")
    monkeypatch.setattr(policy_copies, "_COPY_PREFIX", f"{name}:copy:")
    db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")
    try:
        yield db
    finally:
        await db.delete(policy_copies._INDEX_KEY)
        await db.delete(policy_copies._COPY_PREFIX + "a")
        await db.close()


def _entry(size: int) -> _Entry:
    return _Entry("c" * 40, size, NOW, "k1", "b" * 64)


def _held(entry: _Entry) -> _Held:
    return _Held(entry.stored().encode(), entry)


_NOTHING = _Held(b"", None)


@pytest.mark.asyncio
async def test_an_entry_is_changed_only_by_who_read_what_it_holds(db: RedisDB) -> None:
    """And the size of all counts each change once, also one that is sent twice."""
    index = _CopyIndex(db)
    first, second = _entry(100), replace(_entry(150), commit=None)
    assert await index.get("a") == (_NOTHING, 0)

    for _ in range(2):
        assert await index.put("a", _NOTHING, first) is _Put.DONE
        assert await index.get("a") == (_held(first), 100)
    assert await index.put("a", _NOTHING, second) is _Put.CHANGED
    for _ in range(2):
        assert await index.put("a", _held(first), second) is _Put.DONE
        assert await index.get("a") == (_held(second), 150)
    there, gone = await index.read()
    assert there | gone == {"a": _held(second)}
    assert 0 < await db.redis_connection.ttl(policy_copies._INDEX_KEY) <= KEPT

    assert await index.put("a", _held(first), None) is _Put.CHANGED
    for _ in range(2):
        assert await index.put("a", _held(second), None) is _Put.DONE
        assert await index.get("a") == (_NOTHING, 0)


@pytest.mark.asyncio
async def test_an_entry_that_takes_too_much_room_is_not_written(db: RedisDB) -> None:
    """One that takes less than the entry before it is, also over the limit."""
    index = _CopyIndex(db)
    assert await index.put("a", _NOTHING, _entry(60), limit=100) is _Put.DONE
    assert await index.put("b", _NOTHING, _entry(41), limit=100) is _Put.NO_ROOM
    assert await index.get("b") == (_NOTHING, 60)
    assert await index.put("b", _NOTHING, _entry(40), limit=100) is _Put.DONE
    assert await index.put("b", _held(_entry(40)), _entry(30), limit=10) is _Put.DONE
    assert await index.put("b", _held(_entry(30)), _entry(500)) is _Put.DONE
    assert await index.get("b") == (_held(_entry(500)), 560)


@pytest.mark.asyncio
async def test_a_copy_is_stored_only_over_the_one_that_was_read(db: RedisDB) -> None:
    key = policy_copies._COPY_PREFIX + "a"
    assert not await db.expire(key, 100)

    async def _store(expected: bytes, value: bytes) -> object:
        return await db.run_script(policy_copies._COPY_SCRIPT, key, expected, value, 100)

    assert [await _store(b"", b"one"), await _store(b"", b"one"), await _store(b"", b"two")] == [
        1,
        1,
        0,
    ]
    assert await db.get(key) == b"one"
    assert [await _store(b"none", b"two"), await _store(b"one", b"two")] == [0, 1]
    assert await db.get(key) == b"two"
    assert 0 < await db.redis_connection.ttl(key) <= 100

    assert await db.expire(key, 1000)
    assert 100 < await db.redis_connection.ttl(key) <= 1000


@pytest.mark.asyncio
async def test_two_copies_of_one_policy_differ_in_their_marks(
    db: RedisDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also with the longest id that a key can have, which comes before what differs.

    Mutation: with a shorter mark, a scope is not told of a copy that was stored again after Redis
    dropped the one it was told of.
    """
    material = base64.b64encode(bytes(range(32))).decode()
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", f"{'k' * 64}:{material}")
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    keys = RecordKeys.from_settings()
    key = policy_copies._COPY_PREFIX + "a"
    stored = b""
    marks: list[bytes] = []
    for _ in range(2):
        sealed = keys.seal("a", b"content" * 100, kind=policy_copies._COPY).encode()
        await db.run_script(policy_copies._COPY_SCRIPT, key, stored, sealed, 100)
        marks += await db.starts_of([key], policy_copies._MARK_BYTES)
        stored = sealed

    assert marks[0] != marks[1]
    assert marks[1] == stored[: policy_copies._MARK_BYTES]
    assert await db.starts_of([key + "-none", key], 3) == [b"", stored[:3]]
    assert await db.starts_of([], 3) == []
