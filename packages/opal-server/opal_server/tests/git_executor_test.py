import asyncio
import datetime as dt
import errno
import os
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import thread as cf_thread
from pathlib import Path
from typing import cast

import opal_server.git_fetcher as git_fetcher_module
import pygit2
import pytest
from opal_common import logger as opal_common_logger
from opal_common.tests.loop_clock import LoopClock
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import OnGone
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceededError,
    GitPolicyFetcher,
    HostReserveSemaphore,
    _DaemonThreadPoolExecutor,
    _mark_git_op_done,
    _mark_git_op_started,
    _reset_git_executor_after_fork,
    drain_git_ops,
    git_busy_count,
    git_op_in_flight,
    run_git_cli_op,
    run_in_git_executor,
    shutdown_git_executor,
)
from opal_server.tests.git_clone import ManualClock, TimeWith

# The timeout of an op that must not end by itself: it ends when the test moves
# the loop's clock (LoopClock) on by as much.
_AN_HOUR = 3600.0


async def _until(predicate: Callable[[], object]) -> None:
    """Poll for a condition another thread sets; only a fault takes 30 s."""
    deadline = time.monotonic() + 30
    while not predicate():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.01)


class _Blocking:
    """A blocking git call that runs until ``release`` is set."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> None:
        self.started.set()
        self.release.wait()


async def _time_out(clock: LoopClock, call: _Blocking, busy_key: str | None = None) -> None:
    """Run ``call`` with an hour's timeout, and move the clock past it once the call started.

    Once the call runs on its thread, the op waits for it with that timeout.
    """
    op = asyncio.ensure_future(run_in_git_executor(call, timeout=_AN_HOUR, busy_key=busy_key))
    await _until(call.started.is_set)
    clock.advance(_AN_HOUR)
    async with asyncio.timeout(30):
        await op


def test_daemon_worker_is_daemon_and_not_joined_at_exit() -> None:
    """A worker thread is a daemon thread and is NOT in concurrent.futures' _threads_queues.

    The stdlib's _python_exit atexit handler joins every thread in that
    global regardless of daemon=True, so a registered worker running a
    hung git call would block interpreter shutdown — the "stuck on an
    offline repo" hang this executor exists to prevent, relocated to
    process exit / rolling restart.
    """
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="test-daemon")
    gate = threading.Event()
    try:
        ex.submit(gate.wait)  # forces one worker thread to spawn
        (worker,) = ex._threads  # submit starts it before it returns
        assert worker.daemon
        assert worker not in set(cf_thread._threads_queues), (
            "daemon worker registered in _threads_queues; _python_exit would "
            "join it and block shutdown on a hung git op"
        )
    finally:
        gate.set()
        ex.shutdown(wait=True)


def test_daemon_worker_runs_the_initializer() -> None:
    """The worker context carries the executor's initializer, as the stdlib's workers do."""
    ran = threading.Event()
    ex = _DaemonThreadPoolExecutor(
        max_workers=1, thread_name_prefix="test-init", initializer=ran.set
    )
    try:
        assert ex.submit(lambda: 7).result(timeout=30) == 7
        assert ran.is_set()
    finally:
        ex.shutdown(wait=True)


def test_git_resilience_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    # Don't let an ambient OPAL_* env var in CI/dev shadow the declared defaults.
    monkeypatch.delenv("OPAL_SCOPES_GIT_FETCH_TIMEOUT", raising=False)
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_WORKERS", raising=False)
    monkeypatch.delenv("OPAL_SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT", raising=False)
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.SCOPES_GIT_FETCH_TIMEOUT == 120.0
    assert clean.SCOPES_GIT_MAX_WORKERS == 10
    assert clean.SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT == 10.0


@pytest.mark.asyncio
async def test_run_in_git_executor_times_out() -> None:
    clock = LoopClock()
    call = _Blocking()
    try:
        with pytest.raises(TimeoutError, match=r"git operation exceeded 3600\.0s"):
            await _time_out(clock, call)
    finally:
        call.release.set()


@pytest.mark.asyncio
async def test_zero_timeout_means_no_limit() -> None:
    result = await run_in_git_executor(lambda: "ok", timeout=0)
    assert result == "ok"


@pytest.mark.asyncio
async def test_busy_key_stays_in_flight_until_call_returns() -> None:
    """A timed-out op stays in flight until its blocking call returns.

    A timed-out op must remain 'in flight' until its blocking call actually
    returns, so a second op for the same repo is not started concurrently.
    """
    clock = LoopClock()
    call = _Blocking()
    key = "busy-source-id"

    try:
        # The op exceeds its timeout but keeps running on the pool thread.
        with pytest.raises(TimeoutError, match=r"git operation exceeded 3600\.0s"):
            await _time_out(clock, call, busy_key=key)

        # Still lingering on the pool thread -> guarded as in-flight.
        assert git_op_in_flight(key) is True
    finally:
        call.release.set()

    # Once the blocking call returns, the marker clears (from the pool thread).
    await _until(lambda: not git_op_in_flight(key))


@pytest.mark.asyncio
async def test_busy_key_cleared_after_success() -> None:
    key = "ok-source-id"
    assert await run_in_git_executor(lambda: 1, timeout=60, busy_key=key) == 1
    assert git_op_in_flight(key) is False


@pytest.mark.asyncio
async def test_zombie_does_not_consume_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A timed-out (lingering) op must not starve the next op.

    This is the bed's
    offline-repo gate: N hung > pool size permanently exhausted the old
    fixed pool. With max workers = 1, a zombie plus a healthy op is the
    minimal starvation scenario.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()  # drop any semaphore minted with the old size
    clock = LoopClock()
    zombie = _Blocking()
    try:
        # Not the guard's TimeoutError: that one would also free the slot.
        with pytest.raises(TimeoutError, match=r"git operation exceeded 3600\.0s"):
            await _time_out(clock, zombie)  # zombie now lingers

        # The zombie lingers until the test's end: the healthy op ends before it.
        async with asyncio.timeout(30):
            result = await run_in_git_executor(lambda: "healthy", timeout=0)
        assert result == "healthy"
    finally:
        zombie.release.set()  # let the zombie thread finish
        shutdown_git_executor()


@pytest.mark.asyncio
async def test_cancelled_op_releases_its_semaphore_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the awaiting task must still release the live-op semaphore slot.

    Otherwise every cancellation permanently shrinks concurrency.

    Uses a nonzero timeout so the cancellation lands inside
    ``await asyncio.wait({fut}, timeout=timeout)`` -- the specific await that
    (pre-fix) was not wrapped in the outer try/finally (the no-timeout
    ``await fut`` branch already had its own per-branch finally, so a
    timeout=0 op would not have exercised the gap this test guards).
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    call = _Blocking()
    try:
        first = asyncio.ensure_future(run_in_git_executor(call, timeout=3600))
        # first holds the only slot, awaiting asyncio.wait
        await _until(call.started.is_set)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        # the slot must be free again
        async with asyncio.timeout(30):
            second = await run_in_git_executor(lambda: "ok", timeout=0)
        assert second == "ok"
    finally:
        call.release.set()
        shutdown_git_executor()


def test_reset_caches_frees_and_clears_all() -> None:
    """The gunicorn master must not fork with populated fetcher caches.

    A forked worker that never syncs (sync is leader-only) can only ever
    populate ``repos``/``repos_last_fetched``/``repo_locks`` by inheriting
    them from the master's preload. A client-less non-leader worker's
    broadcaster reader never runs, so it would never receive the purge
    confirmation and would pin an inherited handle for life. This asserts
    the pre-fork reset actually frees the cached handle (not just drops the
    reference) and clears all three caches.
    """
    freed: list[bool] = []

    class _Handle:
        def free(self) -> None:
            freed.append(True)

    try:
        GitPolicyFetcher.repos["/clones/x"] = cast(pygit2.Repository, _Handle())
        GitPolicyFetcher.repos_last_fetched["sid"] = dt.datetime.now(dt.UTC)
        GitPolicyFetcher.repo_locks["sid"] = cast(asyncio.Lock, object())

        GitPolicyFetcher.reset_caches()

        assert not GitPolicyFetcher.repos
        assert not GitPolicyFetcher.repos_last_fetched
        assert not GitPolicyFetcher.repo_locks
        assert freed == [True], "cached pygit2 handle was not free()'d"
    finally:
        GitPolicyFetcher.repos.clear()
        GitPolicyFetcher.repos_last_fetched.clear()
        GitPolicyFetcher.repo_locks.clear()


@pytest.mark.asyncio
async def test_semaphore_bounds_live_ops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live ops beyond SCOPES_GIT_MAX_WORKERS queue on the semaphore."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    call = _Blocking()
    try:
        first = asyncio.ensure_future(run_in_git_executor(call, timeout=0))
        await _until(call.started.is_set)  # first op occupies the only live slot
        second = asyncio.ensure_future(run_in_git_executor(lambda: "second", timeout=0))
        slots = git_fetcher_module._get_live_ops_semaphore()
        await _until(lambda: second.done() or slots._waiting)
        assert not second.done(), "second op ran despite the live-op bound"
        call.release.set()
        async with asyncio.timeout(30):
            assert await second == "second"
            await first
    finally:
        call.release.set()
        shutdown_git_executor()


@pytest.mark.asyncio
async def test_an_op_given_a_slot_as_it_is_cancelled_passes_the_slot_on() -> None:
    """An op given a slot in the step its task is cancelled passes the slot on.

    The slot a waiting op is given in the same step its task is cancelled
    goes back, so the cancellation costs no slot.
    """
    slots = HostReserveSemaphore(1)
    await slots.acquire(("a.example.test",))
    waiting = asyncio.ensure_future(slots.acquire(("b.example.test",)))
    await asyncio.sleep(0)
    assert not waiting.done()

    slots.release(("a.example.test",))
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert not slots.locked()
    async with asyncio.timeout(30):
        await slots.acquire(("b.example.test",))


def test_max_zombies_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_ZOMBIES", raising=False)
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_WORKERS", raising=False)
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MAX_ZOMBIES == 40


@pytest.mark.asyncio
async def test_zombie_cap_refuses_new_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 2)
    _mark_git_op_started("z1")
    _mark_git_op_started("z2")
    try:
        assert git_busy_count() == 2
        with pytest.raises(GitConcurrencyLimitExceededError):
            await run_in_git_executor(lambda: 1, timeout=60)
    finally:
        _mark_git_op_done("z1")
        _mark_git_op_done("z2")


@pytest.mark.asyncio
async def test_op_admitted_below_zombie_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 2)
    _mark_git_op_started("z1")
    try:
        assert await run_in_git_executor(lambda: 7, timeout=60) == 7
    finally:
        _mark_git_op_done("z1")


@pytest.mark.asyncio
async def test_negative_max_zombies_is_treated_as_no_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """0 means "no cap"; a NEGATIVE value must too.

    Unclamped, a negative is truthy and `git_busy_count() >= cap` holds
    with nothing in flight, so the very first git op is refused: every
    clone and fetch raises GitConcurrencyLimitExceededError, no scope ever
    syncs, policy goes stale fleet-wide, and the one error line
    misdirects on-call to "remotes appear stuck" when nothing is stuck.
    Every sibling knob in this subsystem is clamped; this one is now
    too.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", -1)
    assert git_busy_count() == 0
    assert await run_in_git_executor(lambda: 7, timeout=60) == 7

    # ...and it stays uncapped with ops already in flight.
    _mark_git_op_started("neg-1")
    try:
        assert await run_in_git_executor(lambda: 8, timeout=60) == 8
    finally:
        _mark_git_op_done("neg-1")


@pytest.fixture
def stdlib_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[list[ThreadPoolExecutor], list[str]]]:
    """The stdlib's _adjust_thread_count, replaced by a recorder, and the WARNING lines logged.

    The lines are those logged while the test runs.
    """
    monkeypatch.setattr(git_fetcher_module, "_non_daemon_workers_logged", False)
    calls: list[ThreadPoolExecutor] = []

    def _record(self: ThreadPoolExecutor) -> None:
        calls.append(self)

    monkeypatch.setattr(ThreadPoolExecutor, "_adjust_thread_count", _record)
    warnings: list[str] = []
    sink = opal_common_logger.logger.add(
        lambda m: warnings.append(m.record["message"]), level="WARNING"
    )
    yield calls, warnings
    opal_common_logger.logger.remove(sink)


def test_adjust_thread_count_falls_back_on_worker_shape_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    stdlib_fallback: tuple[list[ThreadPoolExecutor], list[str]],
) -> None:
    calls, warnings = stdlib_fallback
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="shape-test")
    try:
        monkeypatch.setattr(cf_thread, "_worker", lambda _a, _b, _c, _d: None)  # wrong arity (4)
        ex._adjust_thread_count()  # must not raise
        ex._adjust_thread_count()
        assert calls == [ex, ex]
        assert sum("not daemon threads" in m for m in warnings) == 1
    finally:
        ex.shutdown(wait=False)


@pytest.mark.parametrize(
    "name",
    [
        "_create_worker_context",
        "_idle_semaphore",
        "_max_workers",
        "_thread_name_prefix",
        "_threads",
        "_work_queue",
    ],
)
def test_adjust_thread_count_falls_back_without_an_internal_it_uses(
    stdlib_fallback: tuple[list[ThreadPoolExecutor], list[str]], name: str
) -> None:
    calls, warnings = stdlib_fallback
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="gone-test")
    kept = getattr(ex, name)
    try:
        delattr(ex, name)
        ex._adjust_thread_count()  # must not raise
        assert calls == [ex]
        assert any("not daemon threads" in m for m in warnings)
    finally:
        setattr(ex, name, kept)
        ex.shutdown(wait=False)


def test_adjust_thread_count_falls_back_without_the_global_join_queue(
    monkeypatch: pytest.MonkeyPatch,
    stdlib_fallback: tuple[list[ThreadPoolExecutor], list[str]],
) -> None:
    calls, _ = stdlib_fallback
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="queue-test")
    try:
        monkeypatch.delattr(cf_thread, "_threads_queues")
        ex._adjust_thread_count()
        assert calls == [ex]
    finally:
        ex.shutdown(wait=False)


class _LoopKey:
    """A weakly referenceable key, as the event loops keying _live_ops_semaphores are."""


class _ForkHandlerStandIns:
    """A stand-in for every global ``_reset_git_executor_after_fork`` resets.

    Each holds something for it to reset. The tests below run the handler
    in the pytest process, where the real globals belong to the rest of the
    session: the busy markers and single-flight lock of whatever else runs,
    and the repack lock's fds. Installed through ``monkeypatch.context()``,
    so the real ones come back when the context exits.
    """

    def __init__(self, m: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.busy_lock = threading.Lock()
        self.loop = _LoopKey()  # held here, so its entry outlives the setup
        self.semaphores: weakref.WeakKeyDictionary[_LoopKey, object] = weakref.WeakKeyDictionary(
            {self.loop: object()}
        )
        self.busy: set[str] = set()
        self.lock_fd = os.open(tmp_path, os.O_RDONLY)
        self.lock_fds = {self.lock_fd}
        self.repack_lock = threading.Lock()
        assert self.repack_lock.acquire(blocking=False)  # a repack ran at fork
        m.setattr(git_fetcher_module, "_git_busy_lock", self.busy_lock)
        m.setattr(git_fetcher_module, "_live_ops_semaphores", self.semaphores)
        m.setattr(git_fetcher_module, "_git_busy", self.busy)
        m.setattr(git_fetcher_module, "_repack_lock_fds", self.lock_fds)
        m.setattr(git_fetcher_module, "_repack_lock", self.repack_lock)

    def assert_reset(self) -> None:
        assert not self.busy_lock.locked()
        assert len(self.semaphores) == 0, "the live-op semaphores were kept"
        assert self.busy == set()
        assert self.lock_fds == set()
        with pytest.raises(OSError, match=re.escape(os.strerror(errno.EBADF))):
            os.fstat(self.lock_fd)
        assert git_fetcher_module._repack_lock is not self.repack_lock
        assert not git_fetcher_module._repack_lock.locked()

    def close(self) -> None:
        """Close the fd the handler did not close.

        Never one it closed, whose number may since belong to another open file.
        """
        if self.lock_fd in self.lock_fds:
            os.close(self.lock_fd)


@pytest.fixture
def real_fork_handler_state() -> Iterator[None]:
    """What the rest of the session holds across these tests, checked untouched afterwards.

    That is a busy marker, and the real globals themselves.
    """
    real = {
        name: getattr(git_fetcher_module, name)
        for name in (
            "_git_busy_lock",
            "_live_ops_semaphores",
            "_git_busy",
            "_repack_lock_fds",
            "_repack_lock",
        )
    }
    git_fetcher_module._git_busy.add("held-across-the-handler")
    try:
        yield
        for name, value in real.items():
            assert getattr(git_fetcher_module, name) is value, f"{name} was rebound"
        assert "held-across-the-handler" in git_fetcher_module._git_busy
    finally:
        git_fetcher_module._git_busy.discard("held-across-the-handler")


@pytest.mark.usefixtures("real_fork_handler_state")
def test_after_fork_child_reset_reinits_held_lock_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        stand_ins = _ForkHandlerStandIns(m, tmp_path)
        try:
            _mark_git_op_started("stale-child-sid")
            done = threading.Event()

            def _run_child_handler() -> None:
                _reset_git_executor_after_fork()
                done.set()

            worker = threading.Thread(target=_run_child_handler, daemon=True)
            # Emulate the 'before' handler holding it at fork.
            git_fetcher_module._git_busy_lock.acquire()
            try:
                worker.start()
                assert done.wait(30), "child reset deadlocked on the inherited-held lock"
                assert git_fetcher_module._git_busy_lock.acquire(timeout=30), (
                    "lock still held after child reset"
                )
                git_fetcher_module._git_busy_lock.release()
                assert git_op_in_flight("stale-child-sid") is False
                stand_ins.assert_reset()
            finally:
                if stand_ins.busy_lock.locked():
                    # Still held as the 'before' handler left it: the handler
                    # never reinitialised it. Released, so that the cleanup
                    # below fails the test instead of hanging on it.
                    stand_ins.busy_lock.release()
                _mark_git_op_done("stale-child-sid")
        finally:
            stand_ins.close()


def test_reset_caches_skips_free_for_in_flight_source() -> None:
    freed: list[str] = []

    class _Handle:
        def __init__(self, name: str) -> None:
            self.name = name

        def free(self) -> None:
            freed.append(self.name)

    busy_path = "/base/git_sources/busysha-0"
    free_path = "/base/git_sources/freesha-1"
    try:
        GitPolicyFetcher.repos[busy_path] = cast(pygit2.Repository, _Handle("busy"))
        GitPolicyFetcher.repos[free_path] = cast(pygit2.Repository, _Handle("free"))
        _mark_git_op_started("busysha-0")  # basename(busy_path) == source_id
        GitPolicyFetcher.reset_caches()
        assert freed == ["free"], f"in-flight handle was freed: {freed}"
        assert not GitPolicyFetcher.repos
    finally:
        _mark_git_op_done("busysha-0")
        GitPolicyFetcher.repos.clear()
        GitPolicyFetcher.repos_last_fetched.clear()
        GitPolicyFetcher.repo_locks.clear()


@pytest.mark.usefixtures("real_fork_handler_state")
def test_pre_fork_shutdown_keeps_busy_marker_child_reset_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        stand_ins = _ForkHandlerStandIns(m, tmp_path)
        try:
            _mark_git_op_started("survive-sid")
            try:
                shutdown_git_executor()
                # Survives the pre-fork teardown.
                assert git_op_in_flight("survive-sid") is True
                stand_ins.semaphores[stand_ins.loop] = object()  # refilled
                _reset_git_executor_after_fork()
                assert git_op_in_flight("survive-sid") is False
                stand_ins.assert_reset()
            finally:
                _mark_git_op_done("survive-sid")
        finally:
            stand_ins.close()


def test_drain_git_ops_returns_true_when_no_ops() -> None:
    assert drain_git_ops(1.0) is True


def test_drain_git_ops_times_out_while_op_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = ManualClock()
    start = clock.now

    def _move_on(seconds: float) -> None:
        clock.now += seconds

    waits = TimeWith(clock)
    monkeypatch.setattr(waits, "sleep", _move_on)
    monkeypatch.setattr(git_fetcher_module, "time", waits)
    _mark_git_op_started("stuck-sid")
    try:
        assert drain_git_ops(0.3) is False  # the op is in flight for good
        assert clock.now >= start + 0.3
    finally:
        _mark_git_op_done("stuck-sid")


def test_drain_git_ops_returns_as_soon_as_last_op_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    """The op ends while the drain sleeps between two looks: the next look ends the drain.

    That is long before its timeout, and the sleeps are short.
    """
    _mark_git_op_started("clears-sid")
    slept: list[float] = []

    def _clear(seconds: float) -> None:
        slept.append(seconds)
        _mark_git_op_done("clears-sid")

    waits = TimeWith(time.monotonic)
    monkeypatch.setattr(waits, "sleep", _clear)
    monkeypatch.setattr(git_fetcher_module, "time", waits)
    try:
        assert drain_git_ops(3600.0) is True
    finally:
        _mark_git_op_done("clears-sid")
    assert len(slept) == 1
    assert slept[0] <= 0.1


@pytest.mark.asyncio
async def test_a_good_op_clears_stale_hung_markers_on_one_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A good op clears stale hung-op markers on the one housekeeping thread it starts.

    An op that succeeds within its timeout clears the hung-op markers an
    earlier hang left on the one housekeeping thread it starts: at the
    process's thread limit, a second start would leave them in place.
    """
    real_start = threading.Thread.start
    housekeeping: list[threading.Thread] = []

    def _start(self: threading.Thread) -> None:
        if self.name == "opal-git-hung-marker":
            housekeeping.append(self)
            if len(housekeeping) > 1:
                msg = "can't start new thread"
                raise RuntimeError(msg)
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    markers = tmp_path / "clone.hung"
    markers.mkdir()
    (markers / "other-1-0").write_text("")

    async def _answers(*, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        succeeded = True
        on_gone(succeeded)

    await run_git_cli_op(_answers, timeout=60, busy_key="good-op-markers", marker_dir=markers)
    housekeeping[0].join(30)

    assert not markers.exists()
    assert len(housekeeping) == 1
