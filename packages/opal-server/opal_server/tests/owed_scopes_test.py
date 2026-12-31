"""The list of scopes a leader owes a notice: who is tried when, and who leaves it."""

import asyncio
import math
from typing import override

import pytest
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.scopes import owed as owed_module
from opal_server.scopes.owed import FIRST_FOR, RETRY_PACE, OwedScopes

CLONE = "a-0"


class _StoppedClock(LoopClock):
    """A clock that only the test moves, at a whole number, so that sums of seconds are exact."""

    def __init__(self) -> None:
        self._start = float(math.ceil(asyncio.get_running_loop().time()))
        super().__init__()

    @override
    def time(self) -> float:
        return self._start + self._ahead


async def _run(owed: OwedScopes, *, told: bool, source_id: str) -> list[str]:
    assert await owed.next_clone() == source_id
    tried = []
    while (scope_id := owed.next_on(source_id)) is not None:
        tried.append(scope_id)
        number = owed.number(scope_id)
        if told:
            owed.told(scope_id, source_id, number)
        else:
            owed.failed(scope_id, source_id)
        owed.tried(scope_id, source_id)
    owed.run_ended(source_id)
    return tried


async def _started(
    owed: OwedScopes, *, told: bool, source_id: str = CLONE
) -> asyncio.Task[list[str]]:
    """One run over the due scopes of the clone that is next, as far as it gets by itself."""
    run = asyncio.create_task(_run(owed, told=told, source_id=source_id))
    await loop_turns()
    return run


async def _tried(run: asyncio.Task[list[str]]) -> list[str]:
    """The scopes a run tried, once it ended; it must need no more time than has passed."""
    await loop_turns()
    if not run.done():
        run.cancel()
        pytest.fail("nothing was due")
    return run.result()


@pytest.mark.asyncio
async def test_a_scope_that_fails_is_tried_after_5_10_20_40_and_then_every_60_seconds() -> None:
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.failed("s", CLONE)
    for wait in (*RETRY_PACE, RETRY_PACE[-1], RETRY_PACE[-1]):
        run = await _started(owed, told=False)
        clock.advance(wait - 1)
        await loop_turns()
        assert not run.done(), f"tried before {wait} s"
        clock.advance(1)
        assert await _tried(run) == ["s"]
    assert RETRY_PACE == (5.0, 10.0, 20.0, 40.0, 60.0)
    assert len(owed) == 1


@pytest.mark.asyncio
async def test_a_scope_owed_twice_is_tried_once_and_keeps_its_turn() -> None:
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.failed("s", CLONE)
    clock.advance(RETRY_PACE[0] - 1)
    owed.failed("s", CLONE)
    clock.advance(1)
    assert await _tried(await _started(owed, told=True)) == ["s"]
    assert len(owed) == 0


@pytest.mark.asyncio
async def test_a_scope_owed_again_while_it_is_synced_stays_on_the_list() -> None:
    """The sync that began before may have told a commit older than the one it is owed for."""
    owed = OwedScopes()
    owed.failed("s", CLONE)
    number = owed.number("s")
    owed.failed("s", CLONE)
    owed.told("s", CLONE, number)
    assert "s" in owed
    owed.told("s", CLONE, owed.number("s"))
    assert "s" not in owed


@pytest.mark.asyncio
async def test_an_owed_scope_is_due_at_once_those_with_the_lowest_rank_first() -> None:
    """One that waits already, due or after a failed try, keeps its turn."""
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.failed("failed", CLONE)
    for scope_id, rank in (("many-1", 3), ("many-2", 3), ("own", 1), ("failed", 3), ("many-1", 3)):
        owed.owe(scope_id, CLONE, rank=rank)
    assert len(owed) == 4
    assert await _tried(await _started(owed, told=True)) == ["own", "many-1", "many-2"]
    clock.advance(RETRY_PACE[0])
    assert await _tried(await _started(owed, told=True)) == ["failed"]
    assert len(owed) == 0


@pytest.mark.asyncio
async def test_those_that_are_to_come_first_do_whether_due_waiting_or_not_yet_owed() -> None:
    """In the order they were named in. A second time changes nothing: a client may ask again.

    One that waits after a failed try goes on waiting: what kept it from being told may still do.
    """
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.failed("failed", CLONE, rank=3)
    for scope_id, rank in (("own", 1), ("many-1", 3), ("many-2", 3), ("many-3", 3)):
        owed.owe(scope_id, CLONE, rank=rank)

    owed.first(["many-3", "later", "failed"])
    owed.first(["many-2", "many-3"])

    assert "later" not in owed
    owed.owe("later", CLONE, rank=3)
    owed.owe("many-3", CLONE, rank=3)
    assert await _tried(await _started(owed, told=True)) == [
        *("many-3", "many-2", "later"),
        *("own", "many-1"),
    ]
    owed.owe("own", CLONE, rank=1)
    clock.advance(RETRY_PACE[0])
    assert await _tried(await _started(owed, told=True)) == ["failed", "own"]
    assert len(owed) == 0


@pytest.mark.asyncio
async def test_one_that_is_to_come_first_does_so_in_a_run_that_is_under_way() -> None:
    owed = OwedScopes()
    for n in range(4):
        owed.owe(f"s{n}", CLONE, rank=4)
    assert await owed.next_clone() == CLONE
    assert owed.next_on(CLONE) == "s0"

    owed.first(["s3", "s0"])

    assert [owed.next_on(CLONE) for _ in range(4)] == ["s3", "s1", "s2", None]


@pytest.mark.parametrize(
    ("seconds", "order"),
    [(FIRST_FOR - 1, ["asked", "s"]), (FIRST_FOR, ["s", "asked"])],
    ids=["before", "after"],
)
@pytest.mark.asyncio
async def test_a_scope_comes_first_for_five_minutes(seconds: float, order: list[str]) -> None:
    """The fetch its client waits for is long over then, and the next commit is like any other."""
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.first(["asked"])
    clock.advance(seconds)
    assert owed.coming_first() == (["asked"] if order[0] == "asked" else [])
    for scope_id in ("s", "asked"):
        owed.owe(scope_id, CLONE, rank=2)
    assert await _tried(await _started(owed, told=True)) == order
    assert FIRST_FOR == 300.0


@pytest.mark.asyncio
async def test_when_too_many_are_to_come_first_all_are_tried_and_the_last_ones_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every client of a branch may come back at once. What is kept of them has a bound."""
    monkeypatch.setattr(owed_module, "MOST_FIRST", 2)
    owed = OwedScopes()
    owed.first(["s1", "s2"])
    owed.first(["s3", "s1"])
    assert owed.coming_first() == ["s3", "s1"]
    for n in range(4):
        owed.owe(f"s{n}", CLONE, rank=4)
    assert await _tried(await _started(owed, told=True)) == ["s1", "s3", "s0", "s2"]


@pytest.mark.asyncio
async def test_everything_is_due_after_a_gap_and_the_order_stays() -> None:
    owed = OwedScopes()
    for scope_id in ("s1", "s2", "s3"):
        owed.failed(scope_id, CLONE)
    owed.drop("s2")
    owed.all_due_now()
    assert await _tried(await _started(owed, told=True)) == ["s1", "s3"]


@pytest.mark.asyncio
async def test_a_clone_none_of_whose_scopes_can_be_told_is_left_alone_for_a_while(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A few failures speak for all its scopes: without that each of them is tried in each round."""
    monkeypatch.setattr(owed_module, "_FAILURES_THAT_END_A_RUN", 3)
    clock = _StoppedClock()
    owed = OwedScopes()
    scope_ids = [f"s{n}" for n in range(10)]
    for scope_id in scope_ids:
        owed.failed(scope_id, CLONE)
    owed.failed("other", "b-0")
    clock.advance(RETRY_PACE[0])

    assert await _tried(await _started(owed, told=False)) == scope_ids[:3]
    assert await _tried(await _started(owed, told=True, source_id="b-0")) == ["other"], (
        "another clone waited too"
    )

    next_run = await _started(owed, told=True)
    assert not next_run.done()
    clock.advance(RETRY_PACE[0])
    assert await _tried(next_run) == scope_ids[3:]
    clock.advance(RETRY_PACE[1])
    assert await _tried(await _started(owed, told=True)) == scope_ids[:3]
    assert len(owed) == 0


@pytest.mark.asyncio
async def test_scopes_that_always_fail_do_not_take_every_try_from_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They have the lowest rank, and are due again whenever the clone is."""
    monkeypatch.setattr(owed_module, "_FAILURES_THAT_END_A_RUN", 3)
    clock = _StoppedClock()
    owed = OwedScopes()
    failing = ["own-1", "own-2", "own-3"]
    for scope_id in failing:
        owed.owe(scope_id, CLONE, rank=1)
    for scope_id in ("many-1", "many-2"):
        owed.owe(scope_id, CLONE, rank=2)
    assert await _tried(await _started(owed, told=False)) == failing

    clock.advance(RETRY_PACE[0])
    assert await owed.next_clone() == CLONE
    assert owed.next_on(CLONE) == "many-1"
    owed.told("many-1", CLONE, owed.number("many-1"))
    owed.tried("many-1", CLONE)
    assert owed.next_on(CLONE) == "own-1", "the lowest rank comes first again once one was told"


@pytest.mark.asyncio
async def test_a_clone_left_alone_is_tried_at_once_when_one_of_its_scopes_was_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another sync got through, so nothing keeps the clone's notices any more."""
    monkeypatch.setattr(owed_module, "_FAILURES_THAT_END_A_RUN", 1)
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.failed("s1", CLONE)
    owed.failed("s2", CLONE)
    clock.advance(RETRY_PACE[0])
    assert await _tried(await _started(owed, told=False)) == ["s1"]

    owed.told("s3", CLONE, None)
    assert await _tried(await _started(owed, told=True)) == ["s2"]


@pytest.mark.asyncio
async def test_a_sync_that_neither_told_nor_failed_puts_the_scope_off() -> None:
    """A sync the clone was too busy for, say: without this the scope would never be tried again."""
    clock = _StoppedClock()
    owed = OwedScopes()
    owed.failed("s", CLONE)
    clock.advance(RETRY_PACE[0])
    assert await owed.next_clone() == CLONE
    assert owed.next_on(CLONE) == "s"
    assert owed.tried("s", CLONE) is False
    owed.run_ended(CLONE)

    clock.advance(RETRY_PACE[1])
    assert await _tried(await _started(owed, told=True)) == ["s"]


@pytest.mark.asyncio
async def test_many_due_scopes_leave_the_loop_its_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another task runs between the parts of a long list that comes due at once."""
    monkeypatch.setattr(owed_module, "_HANDED_OVER_AT_ONCE", 10)
    owed = OwedScopes()
    for n in range(100):
        owed.failed(f"s{n}", CLONE)
    owed.all_due_now()
    turns = 0

    async def count() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    counting = asyncio.create_task(count())
    assert len(await _tried(await _started(owed, told=True))) == 100
    counting.cancel()
    assert turns > 5
