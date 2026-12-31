"""The list of clones a leader is to fetch again: which one is tried when, and for what."""

import asyncio

import pytest
from opal_common.tests.loop_clock import loop_turns
from opal_server.scopes.owed import RETRY_PACE
from opal_server.scopes.owed_fetches import (
    _MOST_WANTED,
    RETRY_TIME,
    SEARCH_PACE,
    SEARCH_TIME,
    OwedFetches,
    WantedCommit,
)
from opal_server.tests.owed_scopes_test import _StoppedClock

HOST = "git.example.com"
WANTED = WantedCommit("main", "c1", "c0")


async def _due(fetches: OwedFetches) -> str | None:
    """The clone that is due now, whose run starts; None when none is."""
    waiting = asyncio.create_task(fetches.next_clone())
    await loop_turns()
    if waiting.done():
        return waiting.result()
    waiting.cancel()
    return None


@pytest.mark.asyncio
async def test_a_clone_is_tried_after_5_10_20_40_and_then_every_60_seconds() -> None:
    clock = _StoppedClock()
    fetches = OwedFetches()
    assert fetches.failed("a", HOST, ["main"], refreshed=True)
    for wait in (*RETRY_PACE, RETRY_PACE[-1]):
        clock.advance(wait - 1)
        assert await _due(fetches) is None, f"tried before {wait} s"
        clock.advance(1)
        assert await _due(fetches) == "a"
        assert await _due(fetches) is None, "two fetches of one clone at once"
        assert not fetches.failed("a", HOST, ["main"], refreshed=False)
        fetches.run_ended("a")


@pytest.mark.asyncio
async def test_a_refresh_that_fails_meanwhile_does_not_put_off_the_next_try() -> None:
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0] - 1)
    fetches.failed("a", HOST, ["dev"], refreshed=True)
    clock.advance(1)

    assert await _due(fetches) == "a"
    assert fetches.asks("a", {"main", "dev"}) == ["main", "dev"]


@pytest.mark.asyncio
async def test_of_a_silent_host_one_clone_is_tried_at_a_time_in_turn() -> None:
    """Each try waits for its whole timeout; those of another host do not wait for it."""
    clock = _StoppedClock()
    fetches = OwedFetches()
    for clone in ("a", "b", "c"):
        fetches.failed(clone, HOST, ["main"], refreshed=True)
        clock.advance(1)
    fetches.failed("other", "other.example.com", ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0])

    assert await _due(fetches) == "a"
    assert await _due(fetches) == "other"
    assert await _due(fetches) is None, "a second git waits for the silent host"
    tried = ["a"]
    for wait in RETRY_PACE[1:4]:
        fetches.run_ended(tried[-1])
        clock.advance(wait)
        clone = await _due(fetches)
        assert clone is not None
        tried.append(clone)
    assert tried == ["a", "b", "c", "a"]


@pytest.mark.asyncio
async def test_once_the_host_answers_its_other_clones_are_tried_at_once() -> None:
    clock = _StoppedClock()
    fetches = OwedFetches()
    for clone in ("a", "b", "c"):
        fetches.failed(clone, HOST, ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0])
    assert await _due(fetches) == "a"
    assert await _due(fetches) is None

    assert fetches.brought("a", HOST, {"main"}) == {"main"}
    fetches.run_ended("a")

    assert {await _due(fetches), await _due(fetches)} == {"b", "c"}
    assert "a" not in fetches


@pytest.mark.asyncio
async def test_a_clone_that_is_behind_is_fetched_at_once_beside_another_of_its_host() -> None:
    """The host just listed its branches, so it is not silent, whatever failed there before."""
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0])
    assert await _due(fetches) == "a"

    assert fetches.behind("b", HOST, {"dev": False, "env": False})

    assert await _due(fetches) == "b"
    assert fetches.asks("b", {"dev", "env"}) == ["dev", "env"]
    assert fetches.only_a_pass_asked("b", "dev"), "every server checks for itself: not announced"


@pytest.mark.asyncio
async def test_a_clone_whose_fetches_fail_keeps_its_pace_until_its_remote_answers_again() -> None:
    """A fetch can fail although the remote lists its branches, again and again."""
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0])
    assert await _due(fetches) == "a"
    fetches.run_ended("a")

    assert not fetches.behind("a", HOST, {"main": False})
    assert await _due(fetches) is None
    assert fetches.behind("a", HOST, {"main": False, "dev": False})
    assert await _due(fetches) is None

    assert not fetches.behind("a", HOST, {}, due_now=True)
    assert await _due(fetches) == "a"
    assert fetches.brought("a", HOST, None) == {"main"}


@pytest.mark.asyncio
async def test_a_clone_a_commit_is_looked_for_in_is_fetched_at_once_when_it_is_behind() -> None:
    fetches = OwedFetches()
    fetches.want("a", HOST, WANTED)
    assert await _due(fetches) is None

    fetches.behind("a", HOST, {"dev": True})

    assert await _due(fetches) == "a"
    assert fetches.brought("a", HOST, {"dev"}) == {"dev"}


@pytest.mark.asyncio
async def test_a_commit_found_while_a_fetch_runs_gets_a_fetch_of_its_own() -> None:
    """The one under way may have read the remote before the commit was pushed."""
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main", "dev"], refreshed=True)
    for wait in RETRY_PACE[:3]:
        clock.advance(wait)
        assert await _due(fetches) == "a"
        fetches.run_ended("a")
    clock.advance(RETRY_PACE[3])
    assert await _due(fetches) == "a"

    fetches.behind("a", HOST, {"main": False})
    assert fetches.brought("a", HOST, {"main", "dev"}) == {"main", "dev"}
    fetches.run_ended("a")

    clock.advance(RETRY_PACE[0])
    assert await _due(fetches) == "a", "it waits as if the fetch had failed"
    assert fetches.asks("a", {"main", "dev"}) == ["main"]
    assert fetches.brought("a", HOST, {"main"}) == frozenset(), "a refresh is answered once"
    fetches.run_ended("a")
    assert "a" not in fetches


@pytest.mark.asyncio
async def test_a_remote_that_answers_puts_no_clone_on_the_list_that_lacks_nothing() -> None:
    fetches = OwedFetches()
    assert not fetches.behind("a", HOST, {}, due_now=True)
    assert len(fetches) == 0


@pytest.mark.asyncio
async def test_a_fetch_settles_the_branches_it_asked_for_and_their_longer_names() -> None:
    """As the fetch does: it asks for ``release*``."""
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["release", "release-2"], refreshed=True)
    fetches.failed("a", HOST, ["dev", "release-3"], refreshed=False)

    assert fetches.only_a_pass_asked("a", "dev")
    assert not fetches.only_a_pass_asked("a", "release")
    assert not fetches.only_a_pass_asked("a", "unknown")
    assert fetches.brought("a", HOST, {"release"}) == {"release", "release-2"}
    assert fetches.asks("a", {"dev", "release", "release-2", "release-3"}) == ["dev"]
    assert fetches.brought("a", HOST, None) == frozenset()
    assert len(fetches) == 0


@pytest.mark.asyncio
async def test_what_a_refresh_asked_for_comes_first_and_a_branch_without_scopes_goes() -> None:
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["passed", "both", "gone"], refreshed=False)
    fetches.failed("a", HOST, ["both", "asked"], refreshed=True)
    fetches.want("a", HOST, WANTED)
    fetches.want("a", HOST, WANTED._replace(branch="gone"))

    assert fetches.asks("a", {"passed", "both", "asked", "main"}) == [
        "both",
        "asked",
        "passed",
        "main",
    ]
    assert fetches.wanted("a") == [WANTED]
    assert fetches.asks("unknown", {"main"}) == []


@pytest.mark.asyncio
async def test_a_branch_that_is_needed_is_fetched_in_5_seconds_unless_a_fetch_comes_first() -> None:
    """The fetch the refused request asked for itself mostly does."""
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.need("a", HOST, "new")
    fetches.need("b", "other.example.com", "new")
    clock.advance(RETRY_PACE[0] - 1)
    assert await _due(fetches) is None
    fetches.need("a", HOST, "newer")
    assert fetches.brought("b", "other.example.com", {"new"}) == {"new"}
    clock.advance(1)

    assert await _due(fetches) == "a"
    assert fetches.asks("a", {"new", "newer"}) == ["new", "newer"]
    assert await _due(fetches) is None
    assert "b" not in fetches


@pytest.mark.asyncio
async def test_a_branch_that_is_needed_does_not_change_the_pace_of_a_clone_that_fails() -> None:
    """Clients that ask in a loop would have a host that is down asked every 5 seconds."""
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0])
    assert await _due(fetches) == "a"
    fetches.run_ended("a")

    fetches.need("a", HOST, "new")

    clock.advance(RETRY_PACE[1] - 1)
    assert await _due(fetches) is None
    clock.advance(1)
    assert await _due(fetches) == "a"
    assert fetches.asks("a", {"main", "new"}) == ["main", "new"]


@pytest.mark.asyncio
async def test_a_commit_is_looked_for_every_30_seconds_for_10_minutes() -> None:
    clock = _StoppedClock()
    fetches = OwedFetches()
    assert fetches.want("a", HOST, WANTED)
    assert not fetches.want("a", HOST, WANTED)
    tries = 0
    given_up: list[WantedCommit] = []
    while "a" in fetches:
        clock.advance(SEARCH_PACE - 1)
        assert await _due(fetches) is None
        clock.advance(1)
        assert await _due(fetches) == "a"
        tries += 1
        given_up += fetches.run_ended("a")

    assert tries == SEARCH_TIME / SEARCH_PACE
    assert given_up == [WANTED]


@pytest.mark.asyncio
async def test_a_commit_that_was_found_is_not_looked_for_any_more() -> None:
    fetches = OwedFetches()
    fetches.want("a", HOST, WANTED)
    fetches.found("a", WANTED)
    fetches.found("a", WANTED)

    assert "a" not in fetches
    assert fetches.wanted("a") == []


@pytest.mark.asyncio
async def test_no_more_than_20_commits_are_looked_for_in_a_clone() -> None:
    """The oldest goes first: whoever may ask for a refresh names them."""
    fetches = OwedFetches()
    wanted = [WANTED._replace(commit=f"c{n}") for n in range(_MOST_WANTED + 2)]
    for commit in wanted:
        fetches.want("a", HOST, commit)

    assert fetches.wanted("a") == wanted[2:]


@pytest.mark.asyncio
async def test_after_24_hours_a_clone_waits_as_long_as_it_is_told() -> None:
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main"], refreshed=True)
    clock.advance(RETRY_TIME)
    assert not fetches.past_retry_time("a")
    clock.advance(1)
    assert fetches.past_retry_time("a")

    assert await _due(fetches) == "a"
    fetches.run_ended("a", wait=600.0)
    clock.advance(599)
    assert await _due(fetches) is None
    clock.advance(1)
    assert await _due(fetches) == "a"


@pytest.mark.asyncio
async def test_a_clone_dropped_while_it_is_tried_stays_off_the_list() -> None:
    clock = _StoppedClock()
    fetches = OwedFetches()
    fetches.failed("a", HOST, ["main"], refreshed=True)
    clock.advance(RETRY_PACE[0])
    assert await _due(fetches) == "a"

    fetches.drop("a")
    fetches.drop("a")

    assert fetches.run_ended("a") == []
    assert len(fetches) == 0
    assert not fetches.past_retry_time("a")
