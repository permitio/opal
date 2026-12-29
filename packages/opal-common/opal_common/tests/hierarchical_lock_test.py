import asyncio

import pytest
from opal_common.synchronization.hierarchical_lock import HierarchicalLock


@pytest.mark.asyncio
async def test_conflict_do_not_block_unrelated() -> None:
    """/parent is held and /parent/child waits for it.

    /unrelated is granted meanwhile, and /parent/child only once /parent is released.
    """
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(path: str) -> None:
        async with lock.lock(path):
            granted.append(path)

    await lock.acquire("/parent")
    child = asyncio.create_task(waiter("/parent/child"))
    await _let_tasks_run()
    unrelated = asyncio.create_task(waiter("/unrelated"))
    await _let_tasks_run()
    assert granted == ["/unrelated"], "Unrelated paths should not block"

    await lock.release("/parent")
    await asyncio.wait_for(asyncio.gather(child, unrelated), timeout=30)
    assert granted == ["/unrelated", "/parent/child"]


# test same key block each other


@pytest.mark.asyncio
async def test_same_key_blocks() -> None:
    lock = HierarchicalLock()

    await lock.acquire("/alice")
    second = asyncio.create_task(lock.acquire("/alice"))
    await _let_tasks_run()
    assert not second.done(), "Both tasks should not acquire lock concurrently"

    await lock.release("/alice")
    await asyncio.wait_for(second, timeout=30)


@pytest.mark.asyncio
async def test_release_on_non_locked_path() -> None:
    lock = HierarchicalLock()

    with pytest.raises(RuntimeError):
        await lock.release("non-locked-path")


@pytest.mark.asyncio
async def test_same_task_reacquire_same_key_deadlock() -> None:
    # Test whether the same coroutine can re-acquire a path it already holds.
    # By default, a non-reentrant lock should deadlock or raise an error.

    lock = HierarchicalLock()

    async def same_task() -> None:
        # Acquire once
        await lock.acquire("/alice")
        # This should either block forever or raise an error if not re-entrant
        with pytest.raises(RuntimeError):
            await lock.acquire("/alice")
        # Release after the test above
        await lock.release("/alice")

    await asyncio.wait_for(
        same_task(),
        timeout=30,
    )


async def _let_tasks_run() -> None:
    """Give every task that is ready a turn on the event loop."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_waiters_get_a_path_in_the_order_they_asked() -> None:
    """Ten tasks wait for a held path.

    The first five ask while it is held and need a loop turn to wake when it is
    released; the last five ask in that same turn. Each gets the path in the
    order it asked.
    """
    lock = HierarchicalLock()
    asked: list[int] = []
    granted: list[int] = []

    async def waiter(number: int) -> None:
        asked.append(number)
        async with lock.lock("/alice"):
            granted.append(number)

    await lock.acquire("/alice")
    early = [asyncio.create_task(waiter(number)) for number in range(5)]
    await _let_tasks_run()
    late = [asyncio.create_task(waiter(number)) for number in range(5, 10)]
    await lock.release("/alice")
    await asyncio.wait_for(asyncio.gather(*early, *late), timeout=30)

    assert asked == list(range(10))
    assert granted == asked


@pytest.mark.asyncio
async def test_a_parent_waiter_that_asked_first_gets_the_lock_before_a_child() -> None:
    """A waiter on /alice asks while /alice/name is held, then a waiter on /alice/age asks.

    /alice/age is free, but the earlier waiter on /alice wants it too, so it
    goes first.
    """
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(path: str) -> None:
        async with lock.lock(path):
            granted.append(path)

    await lock.acquire("/alice/name")
    parent = asyncio.create_task(waiter("/alice"))
    await _let_tasks_run()
    child = asyncio.create_task(waiter("/alice/age"))
    await _let_tasks_run()
    assert granted == [], "the child took /alice/age past the parent that asked first"

    await lock.release("/alice/name")
    await asyncio.wait_for(asyncio.gather(parent, child), timeout=30)
    assert granted == ["/alice", "/alice/age"]


@pytest.mark.asyncio
async def test_a_cancelled_waiter_does_not_hold_back_the_next() -> None:
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(name: str) -> None:
        async with lock.lock("/alice"):
            granted.append(name)

    await lock.acquire("/alice")
    first = asyncio.create_task(waiter("first"))
    second = asyncio.create_task(waiter("second"))
    await _let_tasks_run()
    first.cancel()
    await _let_tasks_run()
    await lock.release("/alice")
    await asyncio.wait_for(second, timeout=30)

    assert first.cancelled()
    assert granted == ["second"]


@pytest.mark.asyncio
async def test_a_waiter_cancelled_after_the_release_hands_the_path_on() -> None:
    """The holder releases and the first waiter is cancelled in the same loop turn.

    That happens before the waiter wakes: the path goes on to the second waiter.
    """
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(name: str) -> None:
        async with lock.lock("/alice"):
            granted.append(name)

    await lock.acquire("/alice")
    first = asyncio.create_task(waiter("first"))
    second = asyncio.create_task(waiter("second"))
    await _let_tasks_run()
    await lock.release("/alice")
    first.cancel()
    await asyncio.wait_for(second, timeout=30)

    assert first.cancelled()
    assert granted == ["second"]


@pytest.mark.asyncio
async def test_a_task_holding_a_path_takes_another_past_an_earlier_waiter() -> None:
    """A task holds /alice/name; a waiter on /alice asks and waits for it.

    The task then asks /alice/age, which the waiter also wants: the task gets
    it, since the waiter waits for the task and neither could go on otherwise.
    """
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(path: str) -> None:
        async with lock.lock(path):
            granted.append(path)

    await lock.acquire("/alice/name")
    parent = asyncio.create_task(waiter("/alice"))
    await _let_tasks_run()

    await asyncio.wait_for(lock.acquire("/alice/age"), timeout=30)
    await lock.release("/alice/age")
    await lock.release("/alice/name")
    await asyncio.wait_for(parent, timeout=30)

    assert granted == ["/alice"]


@pytest.mark.asyncio
async def test_a_cancelled_parent_waiter_lets_a_child_behind_it_take_a_free_path() -> None:
    """A waiter on /alice waits for /alice/name; a waiter on /alice/age waits behind it.

    When the waiter on /alice is cancelled, /alice/age is free and nothing
    asked before it, so it is granted at once.
    """
    lock = HierarchicalLock()
    child_granted = asyncio.Event()

    async def child() -> None:
        async with lock.lock("/alice/age"):
            child_granted.set()

    await lock.acquire("/alice/name")
    parent = asyncio.create_task(lock.acquire("/alice"))
    await _let_tasks_run()
    child_task = asyncio.create_task(child())
    await _let_tasks_run()
    assert not child_granted.is_set()

    parent.cancel()
    await asyncio.wait_for(child_granted.wait(), timeout=30)
    await child_task
    await lock.release("/alice/name")
    assert parent.cancelled()


@pytest.mark.asyncio
async def test_cancelling_the_head_of_a_mixed_queue_keeps_the_order_of_the_rest() -> None:
    """/alice/name is held. Waiters ask for /alice, /alice again, then /alice/age.

    When the first is cancelled, the second waiter on /alice heads the queue:
    /alice/age, though free, still waits behind it.
    """
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(name: str, path: str) -> None:
        async with lock.lock(path):
            granted.append(name)

    await lock.acquire("/alice/name")
    head = asyncio.create_task(waiter("head", "/alice"))
    await _let_tasks_run()
    parent = asyncio.create_task(waiter("parent", "/alice"))
    await _let_tasks_run()
    child = asyncio.create_task(waiter("child", "/alice/age"))
    await _let_tasks_run()

    head.cancel()
    await _let_tasks_run()
    assert granted == [], "a waiter took a path past the parent that asked before it"

    await lock.release("/alice/name")
    await asyncio.wait_for(asyncio.gather(parent, child), timeout=30)
    assert head.cancelled()
    assert granted == ["parent", "child"]


async def _acquire_with_deadline(
    lock: HierarchicalLock, path: str, deadlines: list[asyncio.Timeout]
) -> None:
    """Acquire `path` under an asyncio.timeout the test makes pass when it wants.

    The test does so by rescheduling the deadline appended to `deadlines`.
    """
    async with asyncio.timeout(None) as deadline:
        deadlines.append(deadline)
        await lock.acquire(path)


def _pass_deadline(deadline: asyncio.Timeout) -> None:
    deadline.reschedule(asyncio.get_running_loop().time())


async def _error_of(task: asyncio.Task[None]) -> BaseException | None:
    """Wait for `task` to finish and return the error it raised, if any."""
    await asyncio.wait({task}, timeout=30)
    assert task.done(), "the task did not finish"
    return task.exception()


@pytest.mark.asyncio
async def test_an_acquire_that_times_out_while_waiting_raises_and_leaves_the_queue() -> None:
    """A waiter on /alice times out while /alice/name is held.

    Its caller gets TimeoutError and holds nothing, and the waiter on
    /alice/age behind it, which waited only for it, gets the free path at once.
    """
    lock = HierarchicalLock()
    deadlines: list[asyncio.Timeout] = []
    child_granted = asyncio.Event()

    async def child() -> None:
        async with lock.lock("/alice/age"):
            child_granted.set()

    await lock.acquire("/alice/name")
    timed = asyncio.create_task(_acquire_with_deadline(lock, "/alice", deadlines))
    await _let_tasks_run()
    child_task = asyncio.create_task(child())
    await _let_tasks_run()
    assert not child_granted.is_set()

    _pass_deadline(deadlines[0])
    assert isinstance(await _error_of(timed), TimeoutError)
    await asyncio.wait_for(child_granted.wait(), timeout=30)
    await child_task

    await lock.release("/alice/name")
    await asyncio.wait_for(lock.acquire("/alice"), timeout=30)
    await lock.release("/alice")


@pytest.mark.asyncio
async def test_an_acquire_that_times_out_as_the_path_is_granted_passes_it_on() -> None:
    """A waiter's deadline passes in the loop turn the holder releases /alice.

    That is before the waiter wakes with it: its caller gets TimeoutError and
    holds nothing, and the next waiter gets /alice.
    """
    lock = HierarchicalLock()
    deadlines: list[asyncio.Timeout] = []
    granted: list[str] = []

    async def next_waiter() -> None:
        async with lock.lock("/alice"):
            granted.append("next")

    await lock.acquire("/alice")
    timed = asyncio.create_task(_acquire_with_deadline(lock, "/alice", deadlines))
    await _let_tasks_run()
    following = asyncio.create_task(next_waiter())
    await _let_tasks_run()

    _pass_deadline(deadlines[0])
    await lock.release("/alice")
    assert isinstance(await _error_of(timed), TimeoutError)
    await asyncio.wait_for(following, timeout=30)

    assert granted == ["next"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "asked"),
    [("/user", "/users"), ("/users", "/user"), ("/p1", "/p10"), ("/a/b", "/a/bc")],
)
async def test_paths_that_share_a_prefix_but_no_segment_do_not_conflict(
    held: str, asked: str
) -> None:
    """/user and /users are siblings: one held does not hold back the other."""
    lock = HierarchicalLock()

    await lock.acquire(held)
    try:
        await asyncio.wait_for(lock.acquire(asked), timeout=30)
    except TimeoutError:
        pytest.fail(f"{asked} waited while {held} was held")
    await lock.release(asked)
    await lock.release(held)


@pytest.mark.asyncio
async def test_a_waiter_on_a_path_does_not_hold_back_a_sibling_that_shares_its_prefix() -> None:
    """/user/alice is held and a waiter on /user waits for it.

    A later /users, a sibling of both, is granted at once.
    """
    lock = HierarchicalLock()

    await lock.acquire("/user/alice")
    queued = asyncio.create_task(lock.acquire("/user"))
    await _let_tasks_run()
    sibling = asyncio.create_task(lock.acquire("/users"))
    await _let_tasks_run()
    assert sibling.done(), "/users waited behind a waiter on /user"
    await lock.release("/user/alice")
    await asyncio.wait_for(queued, timeout=30)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "asked"),
    [
        ("/", "/users"),
        ("", "/users"),
        ("/", ""),
        ("/users", "/users/"),
        ("/users/", "/users/alice"),
    ],
)
async def test_the_data_root_and_a_trailing_slash_still_conflict(held: str, asked: str) -> None:
    """The data root, "/" or "", holds back every path, and a trailing slash names the same path."""
    lock = HierarchicalLock()

    await lock.acquire(held)
    blocked = asyncio.create_task(lock.acquire(asked))
    await _let_tasks_run()
    assert not blocked.done(), f"{asked} was granted while {held} was held"
    await lock.release(held)
    await asyncio.wait_for(blocked, timeout=30)
