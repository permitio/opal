import asyncio
from typing import Coroutine

import pytest
from opal_common.synchronization.hierarchical_lock import HierarchicalLock


async def measure_duration(coro: Coroutine) -> float:
    loop = asyncio.get_event_loop()
    start_time = loop.time()
    await coro
    return loop.time() - start_time


@pytest.mark.asyncio
async def test_non_conflicting_paths():
    lock = HierarchicalLock()

    # Acquire a path for /alice and a path for /bob
    # They should not block each other
    async def lock_path(path):
        async with lock.lock(path):
            await asyncio.sleep(0.1)

    t1 = lock_path("/alice")
    t2 = lock_path("/bob")

    # If both tasks complete quickly, the test passes.
    duration = await measure_duration(
        asyncio.wait_for(
            asyncio.gather(t1, t2),
            timeout=10,
        )
    )
    assert duration < 0.2, "Both paths should acquire lock concurrently"


@pytest.mark.asyncio
async def test_siblings_do_not_block():
    lock = HierarchicalLock()

    # Acquire two sibling paths concurrently
    # They should not block each other
    async def lock_sibling(path):
        async with lock.lock(path):
            await asyncio.sleep(0.1)

    t1 = lock_sibling("/alice/age")
    t2 = lock_sibling("/alice/name")

    duration = await measure_duration(
        asyncio.wait_for(
            asyncio.gather(t1, t2),
            timeout=10,
        )
    )
    assert duration < 0.2, "Both siblings should acquire lock concurrently"


@pytest.mark.asyncio
async def test_conflict_do_not_block_unrelated():
    lock = HierarchicalLock()

    # Acquire two sibling paths concurrently
    # They should not block each other
    async def lock_sibling(path: str, delay: float = 0.1):
        async with lock.lock(path):
            await asyncio.sleep(delay)
            return path

    parent = asyncio.create_task(lock_sibling("/parent", 0.2))
    child = lock_sibling("/parent/child", 0.1)
    unrelated = lock_sibling("/unrelated", 0.1)

    # Wait for all tasks to complete, in the order they complete
    order = []
    for coro in asyncio.as_completed([child, parent, unrelated], timeout=10):
        order.append(await coro)
    assert order == [
        "/unrelated",
        "/parent",
        "/parent/child",
    ], "Unrelated paths should not block"


@pytest.mark.asyncio
async def test_parent_blocks_child():
    lock = HierarchicalLock()

    got_lock_child = asyncio.Event()

    async def lock_parent():
        await lock.acquire("/alice")
        # hold lock for some time so child attempts to acquire and is blocked
        await asyncio.sleep(0.2)
        await lock.release("/alice")

    async def lock_child():
        await asyncio.sleep(0.1)  # wait a moment so parent acquires first
        await lock.acquire("/alice/age")
        got_lock_child.set()
        await lock.release("/alice/age")

    parent_task = lock_parent()
    child_task = lock_child()

    # child should not be able to acquire immediately
    # so we expect got_lock_child to not be set before 0.2s
    await asyncio.sleep(0.15)
    assert not got_lock_child.is_set(), "Child should be blocked by parent"

    # let everything finish
    await asyncio.gather(parent_task, child_task)
    assert got_lock_child.is_set(), "Child eventually acquires lock"


@pytest.mark.asyncio
async def test_children_block_parent():
    lock = HierarchicalLock()

    got_lock_parent = asyncio.Event()

    async def lock_child(path, delay=0):
        await asyncio.sleep(delay)
        async with lock.lock(path):
            # hold it for some time
            await asyncio.sleep(0.2)

    async def lock_parent():
        await asyncio.sleep(0.05)  # ensure children get the lock first
        async with lock.lock("/alice"):
            got_lock_parent.set()

    c1 = lock_child("/alice/age", 0)
    c2 = lock_child("/alice/name", 0)
    p = lock_parent()

    # Wait some time so the parent tries to acquire
    # The parent should be blocked while children hold locks
    await asyncio.sleep(0.1)
    # Children have likely acquired their locks by now
    assert not got_lock_parent.is_set(), "Parent should be blocked by child locks"

    await asyncio.gather(c1, c2, p)
    assert got_lock_parent.is_set(), "Parent eventually acquires after children release"


# test same key block each other


@pytest.mark.asyncio
async def test_same_key_blocks():
    lock = HierarchicalLock()

    async def lock_task():
        async with lock.lock("/alice"):
            await asyncio.sleep(0.2)

    t1 = lock_task()
    t2 = lock_task()

    duration = await measure_duration(
        asyncio.wait_for(
            asyncio.gather(t1, t2),
            timeout=10,
        )
    )
    assert duration >= 0.4, "Both tasks should not acquire lock concurrently"


@pytest.mark.asyncio
async def test_parent_waits_for_new_child():
    lock = HierarchicalLock()

    # We'll do a scenario:
    # 1) Acquire /alice/age, /alice/name concurrently
    # 2) Acquire /alice -> must wait for both to release
    # 3) While /alice is waiting, /alice/height asks: it waits behind /alice,
    #    which asked first, though no held path conflicts with it
    # 4) Release the first children: /alice gets the lock, then /alice/height
    acquired: list[str] = []

    async def child_locker(path: str, hold: float = 0.1, delay: float = 0.0):
        await asyncio.sleep(delay)
        async with lock.lock(path):
            acquired.append(path)
            await asyncio.sleep(hold)

    async def parent_locker():
        # start after children are running
        await asyncio.sleep(0.05)
        async with lock.lock("/alice"):
            acquired.append("/alice")

    c1 = child_locker("/alice/age", hold=0.2, delay=0.0)
    c2 = child_locker("/alice/name", hold=0.2, delay=0.0)
    p = parent_locker()

    # after a short moment, start new child '/alice/height'
    c3 = child_locker("/alice/height", hold=0.2, delay=0.1)

    await asyncio.gather(c1, c2, c3, p)

    assert acquired == ["/alice/age", "/alice/name", "/alice", "/alice/height"], (
        "a child that asked after the parent should get the lock after it"
    )


@pytest.mark.asyncio
async def test_release_on_non_locked_path():
    lock = HierarchicalLock()

    with pytest.raises(RuntimeError):
        await lock.release("non-locked-path")


@pytest.mark.asyncio
async def test_same_task_reacquire_same_key_deadlock():
    # Test whether the same coroutine can re-acquire a path it already holds.
    # By default, a non-reentrant lock should deadlock or raise an error.

    lock = HierarchicalLock()

    async def same_task():
        # Acquire once
        await lock.acquire("/alice")
        # This should either block forever or raise an error if not re-entrant
        with pytest.raises(RuntimeError):
            await lock.acquire("/alice")
        # Release after the test above
        await lock.release("/alice")

    await asyncio.wait_for(
        same_task(),
        timeout=10,
    )


async def _let_tasks_run():
    """Give every task that is ready a turn on the event loop."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_waiters_get_a_path_in_the_order_they_asked():
    """Ten tasks wait for a held path. The first five ask while it is held and
    need a loop turn to wake when it is released; the last five ask in that
    same turn. Each gets the path in the order it asked."""
    lock = HierarchicalLock()
    asked: list[int] = []
    granted: list[int] = []

    async def waiter(number: int):
        asked.append(number)
        async with lock.lock("/alice"):
            granted.append(number)

    await lock.acquire("/alice")
    early = [asyncio.create_task(waiter(number)) for number in range(5)]
    await _let_tasks_run()
    late = [asyncio.create_task(waiter(number)) for number in range(5, 10)]
    await lock.release("/alice")
    await asyncio.wait_for(asyncio.gather(*early, *late), timeout=10)

    assert asked == list(range(10))
    assert granted == asked


@pytest.mark.asyncio
async def test_a_parent_waiter_that_asked_first_gets_the_lock_before_a_child():
    """A waiter on /alice asks while /alice/name is held, then a waiter on
    /alice/age asks: /alice/age is free, but the earlier waiter on /alice wants
    it too, so it goes first."""
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(path: str):
        async with lock.lock(path):
            granted.append(path)

    await lock.acquire("/alice/name")
    parent = asyncio.create_task(waiter("/alice"))
    await _let_tasks_run()
    child = asyncio.create_task(waiter("/alice/age"))
    await _let_tasks_run()
    assert granted == [], "the child took /alice/age past the parent that asked first"

    await lock.release("/alice/name")
    await asyncio.wait_for(asyncio.gather(parent, child), timeout=10)
    assert granted == ["/alice", "/alice/age"]


@pytest.mark.asyncio
async def test_a_cancelled_waiter_does_not_hold_back_the_next():
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(name: str):
        async with lock.lock("/alice"):
            granted.append(name)

    await lock.acquire("/alice")
    first = asyncio.create_task(waiter("first"))
    second = asyncio.create_task(waiter("second"))
    await _let_tasks_run()
    first.cancel()
    await _let_tasks_run()
    await lock.release("/alice")
    await asyncio.wait_for(second, timeout=10)

    assert first.cancelled()
    assert granted == ["second"]


@pytest.mark.asyncio
async def test_a_waiter_cancelled_after_the_release_hands_the_path_on():
    """The holder releases and the first waiter is cancelled in the same loop
    turn, before it wakes: the path goes on to the second waiter."""
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(name: str):
        async with lock.lock("/alice"):
            granted.append(name)

    await lock.acquire("/alice")
    first = asyncio.create_task(waiter("first"))
    second = asyncio.create_task(waiter("second"))
    await _let_tasks_run()
    await lock.release("/alice")
    first.cancel()
    await asyncio.wait_for(second, timeout=10)

    assert first.cancelled()
    assert granted == ["second"]


@pytest.mark.asyncio
async def test_a_task_holding_a_path_takes_another_past_an_earlier_waiter():
    """A task holds /alice/name; a waiter on /alice asks and waits for it. The
    task then asks /alice/age, which the waiter also wants: the task gets it,
    since the waiter waits for the task and neither could go on otherwise."""
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(path: str):
        async with lock.lock(path):
            granted.append(path)

    await lock.acquire("/alice/name")
    parent = asyncio.create_task(waiter("/alice"))
    await _let_tasks_run()

    await asyncio.wait_for(lock.acquire("/alice/age"), timeout=10)
    await lock.release("/alice/age")
    await lock.release("/alice/name")
    await asyncio.wait_for(parent, timeout=10)

    assert granted == ["/alice"]


@pytest.mark.asyncio
async def test_a_cancelled_parent_waiter_lets_a_child_behind_it_take_a_free_path():
    """A waiter on /alice waits for /alice/name; a waiter on /alice/age waits
    behind it. When the waiter on /alice is cancelled, /alice/age is free and
    nothing asked before it, so it is granted at once."""
    lock = HierarchicalLock()
    child_granted = asyncio.Event()

    async def child():
        async with lock.lock("/alice/age"):
            child_granted.set()

    await lock.acquire("/alice/name")
    parent = asyncio.create_task(lock.acquire("/alice"))
    await _let_tasks_run()
    child_task = asyncio.create_task(child())
    await _let_tasks_run()
    assert not child_granted.is_set()

    parent.cancel()
    await asyncio.wait_for(child_granted.wait(), timeout=10)
    await child_task
    await lock.release("/alice/name")
    assert parent.cancelled()


@pytest.mark.asyncio
async def test_cancelling_the_head_of_a_mixed_queue_keeps_the_order_of_the_rest():
    """/alice/name is held. Waiters ask for /alice, /alice again, then /alice/age.
    When the first is cancelled, the second waiter on /alice heads the queue:
    /alice/age, though free, still waits behind it."""
    lock = HierarchicalLock()
    granted: list[str] = []

    async def waiter(name: str, path: str):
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
    await asyncio.wait_for(asyncio.gather(parent, child), timeout=10)
    assert head.cancelled()
    assert granted == ["parent", "child"]


async def _acquire_with_deadline(
    lock: HierarchicalLock, path: str, deadlines: list[asyncio.Timeout]
):
    """Acquire `path` under an asyncio.timeout the test makes pass when it
    wants, by rescheduling the deadline appended to `deadlines`."""
    async with asyncio.timeout(None) as deadline:
        deadlines.append(deadline)
        await lock.acquire(path)


def _pass_deadline(deadline: asyncio.Timeout):
    deadline.reschedule(asyncio.get_running_loop().time())


async def _error_of(task: asyncio.Task) -> BaseException | None:
    """Wait for `task` to finish and return the error it raised, if any."""
    await asyncio.wait({task}, timeout=10)
    assert task.done(), "the task did not finish"
    return task.exception()


@pytest.mark.asyncio
async def test_an_acquire_that_times_out_while_waiting_raises_and_leaves_the_queue():
    """A waiter on /alice times out while /alice/name is held. Its caller gets
    TimeoutError and holds nothing, and the waiter on /alice/age behind it,
    which waited only for it, gets the free path at once."""
    lock = HierarchicalLock()
    deadlines: list[asyncio.Timeout] = []
    child_granted = asyncio.Event()

    async def child():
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
    await asyncio.wait_for(child_granted.wait(), timeout=10)
    await child_task

    await lock.release("/alice/name")
    await asyncio.wait_for(lock.acquire("/alice"), timeout=10)
    await lock.release("/alice")


@pytest.mark.asyncio
async def test_an_acquire_that_times_out_as_the_path_is_granted_passes_it_on():
    """A waiter's deadline passes in the loop turn the holder releases /alice,
    before the waiter wakes with it: its caller gets TimeoutError and holds
    nothing, and the next waiter gets /alice."""
    lock = HierarchicalLock()
    deadlines: list[asyncio.Timeout] = []
    granted: list[str] = []

    async def next_waiter():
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
    await asyncio.wait_for(following, timeout=10)

    assert granted == ["next"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "asked"),
    [("/user", "/users"), ("/users", "/user"), ("/p1", "/p10"), ("/a/b", "/a/bc")],
)
async def test_paths_that_share_a_prefix_but_no_segment_do_not_conflict(held, asked):
    """/user and /users are siblings: one held does not hold back the other."""
    lock = HierarchicalLock()

    await lock.acquire(held)
    try:
        await asyncio.wait_for(lock.acquire(asked), timeout=1)
    except TimeoutError:
        pytest.fail(f"{asked} waited while {held} was held")
    await lock.release(asked)
    await lock.release(held)


@pytest.mark.asyncio
async def test_a_waiter_on_a_path_does_not_hold_back_a_sibling_that_shares_its_prefix():
    """/user/alice is held and a waiter on /user waits for it: a later
    /users, a sibling of both, is granted at once."""
    lock = HierarchicalLock()

    await lock.acquire("/user/alice")
    queued = asyncio.create_task(lock.acquire("/user"))
    await _let_tasks_run()
    sibling = asyncio.create_task(lock.acquire("/users"))
    await _let_tasks_run()
    assert sibling.done(), "/users waited behind a waiter on /user"
    await lock.release("/user/alice")
    await asyncio.wait_for(queued, timeout=10)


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
async def test_the_data_root_and_a_trailing_slash_still_conflict(held, asked):
    """The data root, "/" or "", holds back every path, and a trailing slash
    names the same path."""
    lock = HierarchicalLock()

    await lock.acquire(held)
    blocked = asyncio.create_task(lock.acquire(asked))
    await _let_tasks_run()
    assert not blocked.done(), f"{asked} was granted while {held} was held"
    await lock.release(held)
    await asyncio.wait_for(blocked, timeout=10)
