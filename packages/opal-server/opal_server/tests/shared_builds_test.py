"""SharedBuilds: one build a key at a time, shared by the callers that ask while it runs.

A build that ends is forgotten, however it ends: a failed or cancelled one is
not what a later caller gets. A caller that is cancelled leaves the build to
the others. Each caller of a failed build gets an error of its own.
"""

import asyncio
import gc
import weakref
from collections.abc import Awaitable, Callable
from functools import partial

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import loop_turns
from opal_server.shared_builds import SharedBuilds

type _Build = Callable[[], Awaitable[object]]


class _Builds:
    """Builds that each wait for ``go``, then return their number or raise ``error``."""

    def __init__(self) -> None:
        self.started = 0
        self.go = asyncio.Event()
        self.error: Exception | None = None

    async def build(self) -> int:
        self.started += 1
        number = self.started
        await self.go.wait()
        if self.error is not None:
            raise self.error
        return number


class _KeywordOnlyError(Exception):
    """An error whose class does not take back the arguments it holds."""

    def __init__(self, *, code: int) -> None:
        super().__init__(f"code {code}")
        self.code = code


class _MessageMakingError(Exception):
    """An error whose class makes its message from the argument it is given."""

    def __init__(self, code: int) -> None:
        super().__init__(f"code {code}")
        self.code = code


class _Made:
    """What a build makes: an object a weak reference can follow."""


class _BuildFailedError(Exception):
    pass


def _callers(
    shared: SharedBuilds[str, object], key: str, build: _Build, count: int
) -> list[asyncio.Task[object]]:
    return [asyncio.ensure_future(shared.run(key, build)) for _ in range(count)]


@pytest.mark.asyncio
async def test_callers_of_one_key_at_once_share_one_build() -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    callers = _callers(shared, "a", builds.build, 5)
    await loop_turns()

    builds.go.set()
    results = await asyncio.gather(*callers)

    assert builds.started == 1
    assert results == [1] * 5


@pytest.mark.asyncio
async def test_callers_of_different_keys_get_each_its_own_build() -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    first = asyncio.ensure_future(shared.run("a", builds.build))
    await loop_turns()
    second = asyncio.ensure_future(shared.run("b", builds.build))
    await loop_turns()

    builds.go.set()

    assert (await first, await second) == (1, 2)


@pytest.mark.asyncio
async def test_a_caller_after_a_build_ended_starts_another() -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    builds.go.set()

    assert await shared.run("a", builds.build) == 1
    assert await shared.run("a", builds.build) == 2


@pytest.mark.asyncio
async def test_nothing_is_kept_once_builds_end() -> None:
    """A build, and what it made or failed with, is let go once it ends, however it ends."""
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    go = asyncio.Event()
    left: list[weakref.ref[object]] = []

    async def build(ending: str) -> _Made:
        task = asyncio.current_task()
        assert task is not None
        left.append(weakref.ref(task))
        await go.wait()
        if ending == "cancelled":
            raise asyncio.CancelledError
        if ending == "failed":
            error = _BuildFailedError(ending)
            left.append(weakref.ref(error))
            raise error
        made = _Made()
        left.append(weakref.ref(made))
        return made

    endings = ["made", "failed", "cancelled"] * 3
    callers = [
        asyncio.ensure_future(shared.run(f"key {number}", partial(build, ending)))
        for number, ending in enumerate(endings)
    ]
    await loop_turns()
    go.set()
    ended = await asyncio.gather(*callers, return_exceptions=True)
    assert [type(end) for end in ended] == [
        _Made,
        _BuildFailedError,
        asyncio.CancelledError,
    ] * 3
    del callers, ended
    await loop_turns()
    gc.collect()

    # Each build's task, and what each made or failed with.
    assert len(left) == 9 + 6
    assert [ref() for ref in left] == [None] * len(left)


@pytest.mark.asyncio
async def test_each_caller_of_a_failed_build_gets_its_own_copy_of_the_error() -> None:
    """A copy of the error each: what one caller's handler sets on it, another's does not see."""
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    cause = KeyError("no such ref")
    original = ValueError("bad clone")
    original.__cause__ = cause
    vars(original).update(waited_seconds=0.0)  # as the scope route sets it
    original.add_note("while building")
    builds.error = original
    callers = _callers(shared, "a", builds.build, 3)
    await loop_turns()

    builds.go.set()
    results = await asyncio.gather(*callers, return_exceptions=True)

    errors = [error for error in results if isinstance(error, ValueError)]
    assert len(errors) == 3
    assert builds.started == 1
    assert len({id(error) for error in errors}) == 3
    assert all(error is not original for error in errors)
    for error in errors:
        assert type(error) is ValueError
        assert error.args == ("bad clone",)
        assert error.__cause__ is cause
        assert error.__notes__ == ["while building"]
        assert error.__traceback__ is not None
    first, second, _ = errors
    vars(first).update(waited_seconds=5.0)
    first.add_note("first only")
    assert vars(second)["waited_seconds"] == 0.0
    assert vars(original)["waited_seconds"] == 0.0
    assert second.__notes__ == ["while building"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "original",
    [_KeywordOnlyError(code=503), _MessageMakingError(503)],
    ids=["made with keyword arguments", "makes its message from its argument"],
)
async def test_an_error_is_copied_with_its_message_and_attributes(
    original: _KeywordOnlyError | _MessageMakingError,
) -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    builds.error = original
    callers = _callers(shared, "a", builds.build, 2)
    await loop_turns()

    builds.go.set()
    results = await asyncio.gather(*callers, return_exceptions=True)

    errors = [error for error in results if isinstance(error, type(original))]
    assert len(errors) == 2
    assert errors[0] is not errors[1]
    for error in errors:
        assert error.code == 503
        assert error.args == ("code 503",)
        assert str(error) == "code 503"


@pytest.mark.asyncio
async def test_a_failed_build_is_not_what_a_later_caller_gets() -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    builds.error = OSError(5, "I/O error")
    builds.go.set()

    with pytest.raises(OSError, match="I/O error"):
        await shared.run("a", builds.build)
    builds.error = None

    assert await shared.run("a", builds.build) == 2


@pytest.mark.asyncio
async def test_a_cancelled_build_is_not_what_a_later_caller_gets() -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()

    async def cancelled() -> int:
        raise asyncio.CancelledError

    waiting = asyncio.ensure_future(shared.run("a", cancelled))
    with pytest.raises(asyncio.CancelledError):
        await waiting
    builds.go.set()

    assert await shared.run("a", builds.build) == 1


@pytest.mark.asyncio
async def test_a_cancelled_caller_leaves_the_build_to_the_others() -> None:
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    builds = _Builds()
    first, second = _callers(shared, "a", builds.build, 2)
    await loop_turns()

    first.cancel()
    await loop_turns()
    builds.go.set()

    assert await second == 1
    assert first.cancelled()
    assert builds.started == 1


@pytest.mark.asyncio
async def test_a_build_no_caller_waits_for_any_more_runs_to_its_end() -> None:
    """Its failure is logged, as no caller is left to report it."""
    shared: SharedBuilds[str, object] = SharedBuilds("thing")
    ended = asyncio.Event()
    go = asyncio.Event()

    async def fails() -> int:
        try:
            await go.wait()
            msg = "the clone is gone"
            raise FileNotFoundError(msg)
        finally:
            ended.set()

    caller = asyncio.ensure_future(shared.run("a", fails))
    await loop_turns()
    caller.cancel()
    await loop_turns()

    with capture_records() as logs:
        go.set()
        await ended.wait()
        await loop_turns()

    [line] = starting_with(logs.deployed, "A build of a thing ended with")
    assert "the clone is gone" in line["message"]
    assert line["level"].name == "INFO"
