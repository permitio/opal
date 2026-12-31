"""The token cutoffs of scopes: which tokens they refuse, and how a worker knows them.

A scope's cutoff refuses every token whose ``allowed_scopes`` lists the scope and whose
``iat`` is earlier. They are stored in one Redis hash; each worker holds a copy, looks every
few seconds whether the stored ones changed, and keeps its copy while Redis cannot be read.

The tests of the scripts that change the hash run on a stand-in and on the Redis on
127.0.0.1:6379, the unit job's service; the latter skip where no Redis answers there.
"""

import asyncio
from collections.abc import AsyncIterator, Mapping
from functools import partial
from typing import Any, cast, override
from uuid import uuid4

import pytest
import pytest_asyncio
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.redis_utils import RedisDB
from opal_server.scopes import token_cutoffs
from opal_server.scopes.token_cutoffs import TokenCutoffs, token_cutoff_refusal
from opal_server.tests.redis_db_reconnect_test import REDIS_HOST, REDIS_PORT, requires_redis
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.token_cutoff_fakes import NOW, CutoffHash, ManualTime, cutoffs_of

CUTOFF = NOW - 1000


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualTime:
    clock = ManualTime()
    monkeypatch.setattr(token_cutoffs, "time", clock)
    return clock


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    """The metrics the test increments."""
    calls: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(metrics, "increment", lambda name, tags=None: calls.append((name, tags)))
    return calls


def _claims(iat: object, *scope_ids: object) -> dict[str, Any]:
    return {"iat": iat, "sub": "the-token-s-subject", "allowed_scopes": list(scope_ids)}


OLD = _claims(CUTOFF - 1, "a")


async def _holding(store: CutoffHash, cutoffs: Mapping[str, object]) -> TokenCutoffs:
    """A worker that read ``cutoffs`` from ``store``."""
    store.write(cutoffs)
    worker = cutoffs_of(store)
    await worker.refresh()
    return worker


def _lines(logs: CapturedRecords, level: str) -> list[str]:
    return [r["message"] for r in logs.emitted if r["level"].name == level]


# --- which tokens are refused ---------------------------------------------------


@pytest.mark.parametrize(
    ("claims", "refused"),
    [
        pytest.param(_claims(CUTOFF - 1, "a"), True, id="older"),
        pytest.param(_claims(CUTOFF, "a"), False, id="issued at the cutoff"),
        pytest.param(_claims(CUTOFF + 1, "a"), False, id="newer"),
        pytest.param(_claims(CUTOFF - 0.5, "a"), True, id="older by a fraction"),
        pytest.param(_claims(CUTOFF + 0.5, "a"), False, id="newer by a fraction"),
        pytest.param(_claims(str(CUTOFF - 1), "a"), True, id="older, as text"),
        pytest.param(_claims(str(CUTOFF), "a"), False, id="at the cutoff, as text"),
        pytest.param({"allowed_scopes": ["a"]}, True, id="no iat"),
        pytest.param(_claims(None, "a"), True, id="iat is null"),
        pytest.param(_claims("soon", "a"), True, id="iat is no number"),
        pytest.param(_claims(float("inf"), "a"), True, id="iat is infinite"),
        pytest.param(_claims(CUTOFF - 1, "b"), False, id="another scope"),
        pytest.param(_claims(CUTOFF - 1, "a:b"), False, id="a scope whose id starts alike"),
        pytest.param(_claims(CUTOFF - 1, "b", "a"), True, id="the second scope has the cutoff"),
        pytest.param(_claims(CUTOFF - 1), False, id="no scope"),
        pytest.param({"iat": CUTOFF - 1}, False, id="no allowed_scopes"),
        pytest.param({"iat": CUTOFF - 1, "allowed_scopes": "a"}, False, id="not a list"),
        pytest.param({"iat": CUTOFF - 1, "allowed_scopes": {"a": 1}}, False, id="an object"),
        pytest.param(_claims(CUTOFF - 1, 1, None, ["a"], {"a": 1}), False, id="items not text"),
        pytest.param(_claims(CUTOFF - 1, ["b"], "a"), True, id="an item not text, then the scope"),
    ],
)
@pytest.mark.asyncio
async def test_a_token_issued_before_the_cutoff_of_a_scope_it_names_is_refused(
    claims: dict[str, Any], *, refused: bool
) -> None:
    """Mutation: with ``<=`` for ``<``, the token issued at the cutoff is refused too."""
    worker = await _holding(CutoffHash(), {"a": CUTOFF, "c": NOW})
    assert worker.refuses(claims) is refused


@pytest.mark.asyncio
async def test_without_a_cutoff_no_token_is_refused_and_nothing_is_logged() -> None:
    """Neither before the first read nor after it, also a token without an ``iat``."""
    worker = cutoffs_of(CutoffHash())
    with capture_records() as logs:
        before = [worker.refuses(OLD), worker.refuses({"allowed_scopes": ["a"]})]
        await worker.refresh()
        after = [worker.refuses(OLD), worker.refuses({"allowed_scopes": ["a"]})]
    assert before == after == [False, False]
    assert logs.emitted == []


@pytest.mark.asyncio
async def test_a_check_reads_nothing_from_redis() -> None:
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    store.calls.clear()
    for _ in range(10):
        worker.refuses(OLD)
    assert store.calls == []


@pytest.mark.asyncio
async def test_a_scopes_refusals_log_at_info_once_a_minute(clock: ManualTime) -> None:
    worker = await _holding(CutoffHash(), {"a": CUTOFF, "b": CUTOFF})
    with capture_records() as logs:
        for _ in range(3):
            worker.refuses(OLD)
        worker.refuses(_claims(CUTOFF - 1, "b"))
        clock.now += 60
        worker.refuses(OLD)
    levels = [("scope a:" in r["message"], r["level"].name) for r in logs.emitted]
    assert levels == [
        (True, "INFO"),
        (True, "DEBUG"),
        (True, "DEBUG"),
        (False, "INFO"),
        (True, "INFO"),
    ]
    assert all(str(CUTOFF) in r["message"] for r in logs.emitted)
    assert not any("the-token-s-subject" in r["message"] for r in logs.emitted)


# --- which cutoffs are taken ----------------------------------------------------


@pytest.mark.parametrize("ahead", [-NOW + 1, 0, 60])
def test_a_cutoff_up_to_a_minute_ahead_of_the_clock_is_taken(ahead: int) -> None:
    assert token_cutoff_refusal(NOW + ahead) is None


@pytest.mark.parametrize("ahead", [61, 10**6, NOW * 999])
def test_a_later_cutoff_is_refused(ahead: int) -> None:
    """Mutation: with a longer allowance, the cutoff 61 seconds ahead is taken."""
    refusal = token_cutoff_refusal(NOW + ahead)
    assert refusal is not None
    assert "60 seconds" in refusal


# --- the scripts, on the stand-in and on a real Redis ---------------------------


class _StandIn:
    def __init__(self) -> None:
        self._hash = CutoffHash()
        self.db = cast(RedisDB, self._hash)

    async def fields(self) -> dict[bytes, bytes]:
        return dict(self._hash.fields)

    async def write(self, field: str, value: str) -> None:
        self._hash.fields[field.encode()] = value.encode()


class _RealRedis:
    def __init__(self, key: str) -> None:
        self._key = key
        self.db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")

    async def fields(self) -> dict[bytes, bytes]:
        return {
            field: value
            async for page in self.db.hash_pages(self._key)
            for field, value in page.items()
        }

    async def write(self, field: str, value: str) -> None:
        script = "return redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])"
        await self.db.run_script(script, self._key, field, value)

    async def close(self) -> None:
        await self.db.delete(self._key)
        await self.db.close()


type _Stored = _StandIn | _RealRedis


@pytest_asyncio.fixture(params=["stand-in", pytest.param("redis", marks=requires_redis)])
async def stored(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Stored]:
    """The hash of the cutoffs, under a key of the test's own, deleted at the end."""
    key = f"opal-test:{uuid4().hex}"
    monkeypatch.setattr(token_cutoffs, "_KEY", key)
    if request.param == "stand-in":
        yield _StandIn()
        return
    real = _RealRedis(key)
    try:
        yield real
    finally:
        await real.close()


@pytest.mark.parametrize("order", [(CUTOFF, CUTOFF + 5), (CUTOFF + 5, CUTOFF)])
@pytest.mark.asyncio
async def test_the_later_cutoff_stays_whichever_is_set_first(
    stored: _Stored, order: tuple[int, int]
) -> None:
    worker = TokenCutoffs(stored.db)
    first, second = order

    assert await worker.put("a", first) == first
    assert await worker.put("a", second) == CUTOFF + 5

    fields = await stored.fields()
    assert fields.pop(b"version")
    assert fields == {b"scope:a": str(CUTOFF + 5).encode()}
    assert worker.refuses(_claims(CUTOFF + 4, "a"))
    assert not worker.refuses(_claims(CUTOFF + 5, "a"))


@pytest.mark.asyncio
async def test_each_scope_has_a_cutoff_of_its_own(stored: _Stored) -> None:
    worker = TokenCutoffs(stored.db)
    scope_ids = ["a", "a:b", "version", "scope:a", "é with a space", "*"]
    for number, scope_id in enumerate(scope_ids):
        await worker.put(scope_id, CUTOFF + number)

    for number, scope_id in enumerate(scope_ids):
        assert worker.refuses(_claims(CUTOFF + number - 1, scope_id)), scope_id
        assert not worker.refuses(_claims(CUTOFF + number, scope_id)), scope_id


@pytest.mark.asyncio
async def test_a_script_sent_twice_stores_what_it_stored_once(stored: _Stored) -> None:
    """The client sends a command again when its connection closed before the answer."""
    db, key = stored.db, token_cutoffs._KEY
    setting = ("scope:a", CUTOFF, NOW + 60, "version-1")
    removing = ("scope:a", "version-2")

    answers = [await db.run_script(token_cutoffs._PUT_SCRIPT, key, *setting) for _ in range(2)]
    assert answers == [CUTOFF, CUTOFF]
    assert await stored.fields() == {b"scope:a": str(CUTOFF).encode(), b"version": b"version-1"}

    for _ in range(2):
        await db.run_script(token_cutoffs._DELETE_SCRIPT, key, *removing)
    assert await stored.fields() == {b"version": b"version-2"}


@pytest.mark.asyncio
async def test_a_removed_cutoff_can_be_set_again_to_an_earlier_time(stored: _Stored) -> None:
    worker = TokenCutoffs(stored.db)
    await worker.put("a", CUTOFF)
    await worker.delete("a")
    assert not worker.refuses(OLD)

    assert await worker.put("a", CUTOFF - 100) == CUTOFF - 100
    assert not worker.refuses(OLD)
    assert worker.refuses(_claims(CUTOFF - 101, "a"))


@pytest.mark.parametrize("junk", ["", "soon", "-5", "1e9", "1.5", "9" * 400, str(NOW + 61)])
@pytest.mark.asyncio
async def test_a_stored_value_no_worker_uses_is_replaced(stored: _Stored, junk: str) -> None:
    """One that stayed as the later one would keep the scope from ever having a cutoff."""
    await stored.write("scope:a", junk)
    worker = TokenCutoffs(stored.db)

    assert await worker.put("a", CUTOFF) == CUTOFF

    assert (await stored.fields())[b"scope:a"] == str(CUTOFF).encode()
    assert worker.refuses(OLD)


@pytest.mark.asyncio
async def test_a_stored_cutoff_of_a_server_whose_clock_is_a_little_ahead_stays(
    stored: _Stored,
) -> None:
    await stored.write("scope:a", str(NOW + 60))
    assert await TokenCutoffs(stored.db).put("a", CUTOFF) == NOW + 60


@pytest.mark.asyncio
async def test_every_change_gives_the_hash_a_new_version(stored: _Stored) -> None:
    """Removing a cutoff the scope does not have too: a worker may still hold one."""
    worker = TokenCutoffs(stored.db)
    setting = partial(worker.put, "a", CUTOFF)
    versions = []
    for change in (setting, setting, partial(worker.delete, "no-such")):
        await change()
        versions.append((await stored.fields())[b"version"])
    assert len(set(versions)) == 3


@pytest.mark.asyncio
async def test_another_worker_applies_a_change_at_its_next_look(stored: _Stored) -> None:
    here, there = TokenCutoffs(stored.db), TokenCutoffs(stored.db)
    await there.refresh()

    await here.put("a", CUTOFF)
    assert not there.refuses(OLD)
    await there.refresh()
    assert there.refuses(OLD)

    await here.delete("a")
    assert there.refuses(OLD)
    await there.refresh()
    assert not there.refuses(OLD)


# --- a look at the stored cutoffs -----------------------------------------------


@pytest.mark.asyncio
async def test_the_fields_are_read_again_only_after_a_change() -> None:
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    await worker.refresh()
    assert store.calls == ["version", "fields", "version"]

    store.write({"b": CUTOFF})
    await worker.refresh()
    assert store.calls[3:] == ["version", "fields"]
    assert worker.refuses(_claims(CUTOFF - 1, "b"))


@pytest.mark.asyncio
async def test_a_change_during_a_read_is_taken_over_at_the_next_look() -> None:
    """The version is read before the fields, so the one held is older than the change.

    Mutation: with the version read after the fields, the next look sees nothing new and the
    change is never taken over.
    """
    store = CutoffHash()
    store.write({"a": CUTOFF - 100, "b": CUTOFF, "c": CUTOFF})
    store.after_first_page = lambda: store.write({"a": CUTOFF})
    worker = cutoffs_of(store)

    await worker.refresh()
    assert not worker.refuses(OLD)
    await worker.refresh()
    assert worker.refuses(OLD)


@pytest.mark.asyncio
async def test_a_read_that_began_earlier_never_replaces_a_newer_one() -> None:
    """A look under way when a cutoff is set ends before the cutoffs are read for the setting.

    Mutation: without the lock, the look ends last and puts back what it read before.
    """
    store = CutoffHash()
    store.write({"b": CUTOFF, "c": CUTOFF, "d": CUTOFF})
    store.gate = gate = asyncio.Event()
    worker = cutoffs_of(store)
    look = asyncio.create_task(worker.refresh())
    await store.paused.wait()

    setting = asyncio.create_task(worker.put("a", CUTOFF))
    await loop_turns()
    gate.set()
    await asyncio.gather(look, setting)

    assert worker.refuses(OLD)


@pytest.mark.asyncio
async def test_an_unusable_stored_value_hides_no_other() -> None:
    store = CutoffHash()
    store.fields[b"of a later version"] = b"text"
    store.fields[b"scope:\xff"] = b"text"
    with capture_records() as logs:
        worker = await _holding(store, {"bad": "soon", "long": "9" * 5000, "a": CUTOFF})
        await worker.refresh()

    assert worker.refuses(OLD)
    assert not worker.refuses(_claims(CUTOFF - 1, "bad", "long"))
    [error] = _lines(logs, "ERROR")
    assert "3 scope(s)" in error
    assert "'bad', 'long'" in error
    assert "9999" not in error


@pytest.mark.asyncio
async def test_a_line_of_unusable_values_names_five_scopes_and_counts_the_rest() -> None:
    with capture_records() as logs:
        await _holding(CutoffHash(), {f"bad-{number}": "soon" for number in range(7)})
    [error] = _lines(logs, "ERROR")
    assert "7 scope(s)" in error
    assert "'bad-4' and 2 more" in error
    assert "bad-5" not in error


@pytest.mark.asyncio
async def test_a_cutoff_ahead_of_this_clock_comes_into_force_when_the_clock_gets_there(
    clock: ManualTime,
) -> None:
    """Set by a server whose clock is ahead. In force at once, it would refuse new tokens."""
    store = CutoffHash()
    with capture_records() as logs:
        worker = await _holding(store, {"a": NOW + 61, "b": NOW + 60})
        await worker.refresh()
    assert worker.refuses(_claims(NOW, "b"))
    assert not worker.refuses(_claims(NOW, "a"))
    [error] = _lines(logs, "ERROR")
    assert "'a'" in error
    assert "'b'" not in error

    clock.now += 1
    await worker.refresh()
    assert worker.refuses(_claims(NOW, "a"))
    assert worker.refuses(_claims(NOW, "b"))
    assert store.calls.count("fields") == 1


@pytest.mark.parametrize("unusable", [NOW + 61, "soon"], ids=["too far ahead", "no number"])
@pytest.mark.asyncio
async def test_a_stored_cutoff_a_worker_cannot_use_leaves_the_one_in_force(
    clock: ManualTime, unusable: object
) -> None:
    """Without it the scope would have no cutoff until a usable one is stored."""
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF, "b": CUTOFF})
    with capture_records() as logs:
        for cutoff_of_b in (CUTOFF + 1, CUTOFF + 2):
            store.write({"a": unusable, "b": cutoff_of_b})
            await worker.refresh()
            assert worker.refuses(OLD)
            assert not worker.refuses(_claims(CUTOFF, "a"))
            assert worker.refuses(_claims(cutoff_of_b - 1, "b"))
    errors = _lines(logs, "ERROR")
    assert len(errors) == 2
    assert all("keeps the one it had" in error for error in errors)

    clock.now += 1
    await worker.refresh()
    assert worker.refuses(_claims(NOW, "a")) is (unusable != "soon")
    await worker.delete("a")
    assert not worker.refuses(OLD)


class _GivesAFieldTwice(CutoffHash):
    """A hash that changes while it is read: HSCAN can give a field again, as it is by then."""

    @override
    async def hash_pages(self, _key: str) -> AsyncIterator[dict[bytes, bytes]]:
        for cutoff in (NOW + 61, CUTOFF + 5):
            yield {b"scope:a": str(cutoff).encode()}


@pytest.mark.asyncio
async def test_a_usable_cutoff_counts_before_the_one_a_worker_had() -> None:
    store = _GivesAFieldTwice()
    store.write({"a": CUTOFF + 5})
    worker = cutoffs_of(store)
    worker._cutoffs = {"a": CUTOFF}
    await worker.refresh()
    assert worker.refuses(_claims(CUTOFF + 4, "a"))


@pytest.mark.asyncio
async def test_each_change_of_the_cutoffs_in_force_is_told_once_it_applies(
    clock: ManualTime,
) -> None:
    """What is told of it, the worker's open connections, asks which tokens are refused now."""
    store = CutoffHash()
    told: list[bool] = []
    worker = cutoffs_of(store, on_change=lambda: told.append(worker.refuses(OLD)))
    await worker.refresh()
    assert told == []

    await worker.put("a", CUTOFF)
    await worker.refresh()
    assert told == [True]

    await worker.delete("a")
    assert told == [True, False]

    store.write({"a": NOW + 61})
    await worker.refresh()
    clock.now += 1
    await worker.refresh()
    assert told[2:] == [False, True]

    store.fields.clear()
    await worker.refresh()
    assert len(told) == 4


# --- Redis that cannot be read, or that lost its data ---------------------------


@pytest.mark.asyncio
async def test_while_redis_cannot_be_read_the_cutoffs_read_before_stay_in_force(
    counted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """One WARNING for each outage, an INFO at its end, and a count of every failed look."""
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    with capture_records() as logs:
        for failing in ({"version"}, {"version"}, set[str](), {"version"}):
            store.failing = failing
            await worker._look()
            assert worker.refuses(OLD)

    lines = [
        (r["level"].name, r["message"]) for r in logs.deployed if "Refused" not in r["message"]
    ]
    assert [level for level, _ in lines] == ["WARNING", "INFO", "WARNING"]
    assert "Redis is away" in lines[0][1]
    assert "those it read before stay in force" in lines[0][1]
    assert counted == [("opal_server.scopes.token_cutoff_read_errors", None)] * 3


@pytest.mark.asyncio
async def test_a_read_that_fails_half_way_changes_nothing_and_is_made_again() -> None:
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    store.write({"b": CUTOFF})
    store.failing = {"fields"}
    await worker._look()
    assert worker.refuses(OLD)
    assert not worker.refuses(_claims(CUTOFF - 1, "b"))

    store.failing = set()
    await worker._look()
    assert worker.refuses(_claims(CUTOFF - 1, "b"))


@pytest.mark.asyncio
async def test_a_worker_tries_soon_until_its_first_read_and_then_looks_less_often(
    monkeypatch: pytest.MonkeyPatch, counted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """Until its first read it refuses no token for a cutoff, and says so."""
    monkeypatch.setattr(token_cutoffs, "_FIRST_LOOK_SECONDS", 3600.0)
    monkeypatch.setattr(token_cutoffs, "_LOOK_SECONDS", 36000.0)
    loop_clock = LoopClock()
    store = CutoffHash()
    store.write({"a": CUTOFF})
    store.failing = {"version"}
    worker = cutoffs_of(store)

    with capture_records() as logs:
        await worker.first_look()
        assert not worker.refuses(OLD)
        running = asyncio.create_task(worker.run())
        try:
            await loop_turns()
            assert store.calls.count("version") == 1
            loop_clock.advance(3601)
            await until(lambda: store.calls.count("version") == 2)

            store.failing = set()
            loop_clock.advance(3601)
            await until(lambda: worker.refuses(OLD))
            assert store.calls.count("version") == 3

            loop_clock.advance(3601)
            await loop_turns()
            assert store.calls.count("version") == 3
            loop_clock.advance(36001)
            await until(lambda: store.calls.count("version") == 4)
        finally:
            running.cancel()
            await asyncio.wait({running})

    [warning] = _lines(logs, "WARNING")
    assert "it refuses no token for a cutoff" in warning
    assert len(counted) == 2


@pytest.mark.asyncio
async def test_a_first_read_that_does_not_end_is_given_up_and_made_again(
    monkeypatch: pytest.MonkeyPatch, counted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """Mutation: without the limit, the first look never returns, and the worker never serves."""
    monkeypatch.setattr(token_cutoffs, "_START_LOOK_SECONDS", 3600.0)
    loop_clock = LoopClock()
    store = CutoffHash()
    store.write({"a": CUTOFF})
    store.gate = asyncio.Event()
    worker = cutoffs_of(store)

    with capture_records() as logs:
        looking = asyncio.create_task(worker.first_look())
        await store.paused.wait()
        await loop_turns()
        assert not looking.done()
        loop_clock.advance(3601)
        await until(looking.done)
        await looking
        assert not worker.refuses(OLD)

        await worker._look()
        assert worker.refuses(OLD)

    [warning] = _lines(logs, "WARNING")
    assert "TimeoutError" in warning
    assert "it refuses no token for a cutoff" in warning
    assert counted == [("opal_server.scopes.token_cutoff_read_errors", None)]


@pytest.mark.asyncio
async def test_a_redis_that_lost_its_data_leaves_the_cutoffs_until_the_next_change() -> None:
    """The version goes with the data, and removing the last cutoff leaves one."""
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF, "b": CUTOFF})
    store.fields.clear()
    with capture_records() as logs:
        await worker.refresh()
        await worker.refresh()
    assert worker.refuses(OLD)
    [error] = _lines(logs, "ERROR")
    assert "lost the token cutoffs" in error
    assert "keeps the 2 it read" in error

    await worker.put("a", CUTOFF)
    assert worker.refuses(OLD)
    assert not worker.refuses(_claims(CUTOFF - 1, "b"))


@pytest.mark.asyncio
async def test_a_loss_counts_a_scope_with_a_later_cutoff_to_come_once() -> None:
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    store.write({"a": NOW + 61})
    await worker.refresh()
    store.fields.clear()
    with capture_records() as logs:
        await worker.refresh()
    [error] = _lines(logs, "ERROR")
    assert "keeps the 1 it read" in error


@pytest.mark.asyncio
async def test_removing_a_cutoff_removes_one_kept_from_a_redis_that_lost_its_data() -> None:
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    store.fields.clear()
    await worker.refresh()

    await worker.delete("a")
    assert not worker.refuses(OLD)


@pytest.mark.asyncio
async def test_removing_the_last_cutoff_is_no_loss_of_data() -> None:
    store = CutoffHash()
    worker = await _holding(store, {"a": CUTOFF})
    other = cutoffs_of(store)
    await other.refresh()
    with capture_records() as logs:
        await worker.delete("a")
        await other.refresh()
        await other.refresh()
    assert not other.refuses(OLD)
    assert _lines(logs, "ERROR") == []


@pytest.mark.asyncio
async def test_a_change_that_cannot_be_read_back_fails_and_can_be_made_again() -> None:
    """The caller must not take it for in force; the worker takes it over at its next look."""
    store = CutoffHash()
    worker = cutoffs_of(store)
    store.failing = {"version"}
    with pytest.raises(ConnectionError):
        await worker.put("a", CUTOFF)

    store.failing = set()
    assert await worker.put("a", CUTOFF) == CUTOFF
    assert worker.refuses(OLD)


@pytest.mark.asyncio
async def test_each_change_is_logged() -> None:
    worker = cutoffs_of(CutoffHash())
    with capture_records() as logs:
        await worker.put("a", CUTOFF)
        await worker.put("a", CUTOFF - 7)
        await worker.delete("a")
    lines = _lines(logs, "INFO")
    assert len(lines) == 3
    assert all("scope a " in line.lower() for line in lines)
    assert f"is {CUTOFF} (asked for: {CUTOFF - 7})" in lines[1]
