"""The wanted list: a new server asks for the copies it lacks, and those that can make them do.

With real git. A start is what the preload does, on a disk of the server's own.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import policy_copies, wanted_copies
from opal_server.scopes.wanted_copies import WantedCopies
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.policy_copies_fakes import CopiesRedis, Fleet
from opal_server.tests.redis_db_reconnect_test import REDIS_HOST, REDIS_PORT, requires_redis
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.scope_remote_check_test import KEY_REJECTED, NO_ANSWER, _Remote
from opal_server.tests.token_cutoff_fakes import NOW, ManualTime

NOT_FOUND = GitCliError(128, "ERROR: Repository not found.\nfatal: Could not read from remote")
HOUR = 3600
NOT_ASKED = "Could not ask the other servers"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(GitPolicyFetcher, "started_from_disk_at", None)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def fleet(tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    """Servers of the scopes ``s0`` on master, ``s1`` on dev and ``s2`` on feature/x.

    Their regular checks of the repository are more than a day apart.
    """
    fleet = Fleet(tmp_path / "servers", git_origin, monkeypatch)
    fleet.sets("SCOPES_REMOTE_CHECK_INTERVAL", 100_000.0)
    fleet.puts("s0", "master")
    fleet.puts("s1", "dev")
    fleet.puts("s2", "feature/x")
    return fleet


@pytest.fixture
def _no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leader looks at the list every millisecond.

    Without that pause it holds the GIL, and on Linux another thread can then wait seconds for it.
    """
    monkeypatch.setattr(policy_copies, "_WANTED_PACE", 0.001)


async def _is_asked(fleet: Fleet, *branches: str) -> None:
    """Have some server ask for copies."""
    await WantedCopies(fleet.store.db).ask_for(fleet.ids(*branches))


async def _looks(fleet: Fleet) -> None:
    """Wait until a leader has seen the list as it is now, and done what comes of it.

    It has once it reads the list for the second time from now.
    """
    before = fleet.redis.sent.count("hash")
    await until(lambda: fleet.redis.sent.count("hash") >= before + 2)


# --- the server that asks ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_start_asks_for_the_branches_that_its_clone_did_not_bring(fleet: Fleet) -> None:
    """In the form that servers of other releases read, and for an hour."""
    fleet.deletes("dev")

    await fleet.starts(fleet.new_server("new"))

    [dev] = fleet.ids("dev")
    assert fleet.redis.hashes == {"permit.io/PolicyCopiesWanted": {dev.encode(): str(NOW).encode()}}
    assert await fleet.redis.ttl("permit.io/PolicyCopiesWanted") == HOUR


@pytest.mark.asyncio
async def test_a_start_asks_before_it_looks_at_every_scope(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With many scopes that takes a while, in which the others can make the copies.

    Here it takes until the test lets it go on. Mutation: asked after it, nothing is on the list.
    """
    fleet.deletes("dev")
    new = fleet.new_server("new")
    goes_on = asyncio.Event()
    sync_scope = new.leader.service.sync_scope

    async def _sync_scope(**options: Any) -> None:
        if options["scope_id"] != "s0":
            await goes_on.wait()
        await sync_scope(**options)

    monkeypatch.setattr(new.leader.service, "sync_scope", _sync_scope)

    start = asyncio.create_task(fleet.starts(new))
    await until(fleet.wanted)
    assert not start.done()

    goes_on.set()
    await start
    assert fleet.wanted() == fleet.ids("dev")


@pytest.mark.parametrize("has_a_clone", [True, False])
@pytest.mark.parametrize(
    "error", [NO_ANSWER, KEY_REJECTED, NOT_FOUND], ids=["no answer", "key rejected", "not found"]
)
@pytest.mark.asyncio
async def test_a_fetch_that_failed_has_nothing_asked_for(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, error: GitCliError, *, has_a_clone: bool
) -> None:
    """A host that is down or refuses us tells no lost branch.

    Mutation: asked by what the clone lacks alone, the branch is on the list at once.
    """
    server = await fleet.server("old") if has_a_clone else fleet.new_server("new")
    fleet.puts("s3", "never-fetched")
    remote = _Remote(monkeypatch)

    async def _syncs() -> None:
        GitPolicyFetcher.reset_caches()
        GitPolicyFetcher.source_backoff.clear()
        await server.leader.service.sync_scopes(on_fetched=server.copies.ask_for_unfetched)

    remote.fails = error
    await _syncs()
    assert fleet.wanted() == set()

    remote.fails = None
    await _syncs()
    assert fleet.wanted() == fleet.ids("never-fetched")


@pytest.mark.asyncio
async def test_a_restart_asks_for_nothing_until_its_leader_checked(fleet: Fleet) -> None:
    """It serves the clones on its disk, and asks no git host before its workers run."""
    fleet.deletes("dev")
    server = await fleet.server("new")

    await fleet.starts(server)
    assert fleet.redis.sent == []

    await server.hears(missing={"dev"})
    assert fleet.wanted() == fleet.ids("dev")


@pytest.mark.asyncio
async def test_what_there_is_a_copy_of_is_not_asked_for(fleet: Fleet) -> None:
    """Neither at the start nor after a check."""
    old = await fleet.server("old")
    await old.hears(lost=fleet.deletes("dev"))

    new = fleet.new_server("new")
    await fleet.starts(new)
    await new.hears(missing={"dev"})

    assert fleet.wanted() == set()


@pytest.mark.parametrize("asks", ["at its start", "after a check"])
@pytest.mark.asyncio
async def test_a_copy_that_redis_dropped_is_asked_for_and_made_again(
    fleet: Fleet, asks: str
) -> None:
    """The index still says that there is one.

    Mutation: believed, it keeps the new server from asking until another one happens to check.
    """
    old = await fleet.server("old")
    await old.hears(lost=fleet.deletes("dev"))
    fleet.evicts("s1")

    new = fleet.new_server("new")
    if asks == "at its start":
        await fleet.starts(new)
    else:
        await new.hears(missing={"dev"})
    assert fleet.wanted() == fleet.ids("dev")

    async with old.checks():
        await until(lambda: not fleet.wanted())
    assert await new.reads("s1") is not None


@pytest.mark.asyncio
async def test_a_copy_whose_server_ended_before_it_was_stored_is_asked_for(fleet: Fleet) -> None:
    """The index says that it is being stored, which it says for a week if nobody comes by."""
    old = await fleet.server("old")
    lost = fleet.deletes("dev")
    fleet.redis.fails = lambda command: command == policy_copies._COPY_SCRIPT
    await old.hears(lost=lost)
    fleet.redis.fails = lambda _: False
    assert [entry.commit for entry in fleet.index().values()] == [None]

    await fleet.starts(fleet.new_server("new"))

    assert fleet.wanted() == fleet.ids("dev")


@pytest.mark.asyncio
async def test_a_start_goes_on_when_redis_fails(fleet: Fleet) -> None:
    fleet.deletes("dev")
    new = fleet.new_server("new")
    fleet.redis.fails = lambda _: True

    with capture_records() as logs:
        await fleet.starts(new)

    [line] = starting_with(logs.deployed, NOT_ASKED)
    assert line["level"].name == "WARNING"
    assert new.fetcher("s0").make_bundle().hash == fleet.head("master")


@pytest.mark.asyncio
async def test_a_redis_that_does_not_answer_holds_a_start_for_ten_seconds(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.deletes("dev")
    new = fleet.new_server("new")
    is_asked = asyncio.Event()

    async def _never(_key: str, _cursor: int, *, count: int) -> tuple[int, dict[bytes, bytes]]:
        is_asked.set()
        await asyncio.Event().wait()
        return count, {}

    monkeypatch.setattr(fleet.redis, "hscan", _never)
    clock = LoopClock()
    with capture_records() as logs:
        start = asyncio.create_task(fleet.starts(new))
        await until(is_asked.is_set)
        clock.advance(10)
        await until(start.done)
        await start

    assert len(starting_with(logs.deployed, NOT_ASKED)) == 1
    assert new.fetcher("s0").make_bundle().hash == fleet.head("master")


@pytest.mark.parametrize(("setting", "key_id"), [("off", "k1"), ("disk", "k1"), ("redis", None)])
@pytest.mark.asyncio
async def test_without_the_setting_or_a_key_nobody_asks_and_nobody_looks(
    fleet: Fleet, setting: str, key_id: str | None
) -> None:
    fleet.sets("SCOPES_KEEP_LAST_POLICY", setting)
    fleet.has_keys(key_id)
    fleet.deletes("dev")
    new = fleet.new_server("new")

    await fleet.starts(new)
    async with new.runs():
        await loop_turns()

    assert fleet.redis.sent == []


# --- the servers that are asked ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_server_that_has_the_branches_copies_them_at_once(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More than a day before its next regular check, and with a single list of the branches.

    That list lacks two of three branches, which alone would not be believed for a minute.

    Mutation: without a word that another server misses them too, no copy is there in time.
    """
    old = await fleet.server("old")
    lost = fleet.deletes("dev", "feature/x")
    new = fleet.new_server("new")
    await fleet.starts(new)
    assert await new.reads("s1") is None
    remote = _Remote(monkeypatch)

    async with old.checks():
        await until(lambda: len(fleet.copies()) == 2)
        await until(lambda: not fleet.wanted())

    assert remote.lists == 1
    assert {entry.commit for entry in fleet.entries().values()} == set(lost.values())
    served = await new.reads("s1")
    assert served is not None
    assert served.hash == lost["dev"]


@pytest.mark.asyncio
async def test_a_branch_that_the_repository_still_has_is_taken_off_the_list(fleet: Fleet) -> None:
    """Whatever another server missed: a copy is made for what the server's own list lacks."""
    old = await fleet.server("old")
    await _is_asked(fleet, "dev")

    async with old.checks():
        await until(lambda: not fleet.wanted())

    assert fleet.copies() == {}


@pytest.mark.usefixtures("_no_pace")
@pytest.mark.parametrize("branch", ["dev", "never"])
@pytest.mark.asyncio
async def test_a_server_without_the_branch_checks_nothing_for_it(fleet: Fleet, branch: str) -> None:
    """One that no server ever had is on the list for an hour, and that is all."""
    fleet.puts("s3", "never")
    fleet.deletes("dev")
    server = await fleet.server("new")
    await _is_asked(fleet, branch)

    async with server.runs():
        await _looks(fleet)
    assert server.check.hurried == []
    assert fleet.wanted() == fleet.ids(branch)

    fleet.clock.now += HOUR
    assert fleet.wanted() == set()


@pytest.mark.usefixtures("_no_pace")
@pytest.mark.asyncio
async def test_a_leader_acts_on_what_is_asked_for_once(fleet: Fleet) -> None:
    """And once more when it is asked for again. There may be no room for the copy.

    Mutation: without a note of what was acted on, the repository is checked at each look.
    """
    old = await fleet.server("old")
    fleet.deletes("dev")
    await _is_asked(fleet, "dev")

    async with old.runs():
        await _looks(fleet)
        await _looks(fleet)
        assert old.check.hurried == [(fleet.source_id, True)]

        fleet.clock.now += 60
        await _is_asked(fleet, "dev")
        await _looks(fleet)
        assert old.check.hurried == [(fleet.source_id, True)] * 2


@pytest.mark.asyncio
async def test_a_leader_looks_at_the_list_every_ten_seconds(fleet: Fleet) -> None:
    server = fleet.new_server("new")
    clock = LoopClock()
    async with server.runs():
        await until(lambda: fleet.redis.sent)
        await loop_turns()
        for looks in range(1, 4):
            assert fleet.redis.sent == ["hash"] * looks
            clock.advance(10)
            await until(lambda looks=looks: len(fleet.redis.sent) > looks)
            await loop_turns()


@pytest.mark.usefixtures("_no_pace")
@pytest.mark.asyncio
async def test_a_leader_looks_again_after_redis_failed(fleet: Fleet) -> None:
    """And says so once."""
    old = await fleet.server("old")
    fleet.deletes("dev")
    await _is_asked(fleet, "dev")
    fleet.redis.fails = lambda _: True

    with capture_records() as logs:
        async with old.runs():
            await _looks(fleet)
            fleet.redis.fails = lambda _: False
            await until(lambda: old.check.hurried)

    assert len(starting_with(logs.deployed, "Could not look after the copies")) == 1


# --- the list itself -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_branch_leaves_the_list_an_hour_after_it_was_asked_for(fleet: Fleet) -> None:
    """Also while other ones are asked for, each of which puts off the end of the hash.

    What is no time of this release's leaves it too.
    """
    wanted = WantedCopies(fleet.store.db)
    await wanted.ask_for(["first"])
    fleet.clock.now += HOUR / 2
    await wanted.ask_for(["second"])
    fleet.redis.hashes[wanted_copies._WANTED_KEY][b"third"] = b"a time in another form"
    fleet.clock.now += HOUR / 2

    assert set(await wanted.read()) == {"second"}
    assert fleet.wanted() == {"second"}


@pytest_asyncio.fixture(params=["stand-in", pytest.param("redis", marks=requires_redis)])
async def db(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RedisDB]:
    """The stand-in, and the Redis on 127.0.0.1:6379 with a key of the test's own."""
    if request.param == "stand-in":
        yield CopiesRedis(ManualTime()).db()
        return
    monkeypatch.setattr(wanted_copies, "_WANTED_KEY", f"opal-test:{uuid4().hex}:wanted")
    db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")
    try:
        yield db
    finally:
        await db.delete(wanted_copies._WANTED_KEY)
        await db.close()


@pytest.mark.asyncio
async def test_more_branches_than_one_script_takes_are_all_on_the_list(db: RedisDB) -> None:
    """Which has an end from the first one on, also when a script is sent twice."""
    wanted = WantedCopies(db)
    ids = [f"{n:064x}" for n in range(2 * wanted_copies._LOT + 1)]
    for _ in range(2):
        await wanted.ask_for(ids)

    assert set(await wanted.read()) == set(ids)
    assert 0 < await db.redis_connection.ttl(wanted_copies._WANTED_KEY) <= HOUR

    await wanted.take_off(ids[1:])
    await wanted.take_off([])
    assert set(await wanted.read()) == {ids[0]}
