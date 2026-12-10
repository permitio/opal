import asyncio
import os
import pathlib
import threading
import time
import weakref
from concurrent.futures import thread as cf_thread

import pytest
from opal_server.config import OpalServerConfig
from opal_server.git_fetcher import (
    _DaemonThreadPoolExecutor,
    git_op_in_flight,
    run_in_git_executor,
)


def _first_worker(ex: _DaemonThreadPoolExecutor) -> threading.Thread:
    for _ in range(200):
        if ex._threads:
            break
        time.sleep(0.01)
    assert ex._threads, "no worker thread spawned"
    (worker,) = ex._threads
    return worker


def test_daemon_worker_is_daemon_and_not_joined_at_exit():
    """A worker thread is a daemon thread and is NOT in concurrent.futures'
    _threads_queues.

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
        worker = _first_worker(ex)
        assert worker.daemon
        assert worker not in set(cf_thread._threads_queues), (
            "daemon worker registered in _threads_queues; _python_exit would "
            "join it and block shutdown on a hung git op"
        )
    finally:
        gate.set()
        ex.shutdown(wait=True)


def test_daemon_worker_runs_the_initializer():
    """The worker context carries the executor's initializer, as the stdlib's
    workers do."""
    ran = threading.Event()
    ex = _DaemonThreadPoolExecutor(
        max_workers=1, thread_name_prefix="test-init", initializer=ran.set
    )
    try:
        assert ex.submit(lambda: 7).result(timeout=5) == 7
        assert ran.is_set()
    finally:
        ex.shutdown(wait=True)


def test_git_resilience_config_defaults(monkeypatch):
    # Don't let an ambient OPAL_* env var in CI/dev shadow the declared defaults.
    monkeypatch.delenv("OPAL_SCOPES_GIT_FETCH_TIMEOUT", raising=False)
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_WORKERS", raising=False)
    monkeypatch.delenv("OPAL_SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT", raising=False)
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.SCOPES_GIT_FETCH_TIMEOUT == 120.0
    assert clean.SCOPES_GIT_MAX_WORKERS == 10
    assert clean.SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT == 10.0


@pytest.mark.asyncio
async def test_run_in_git_executor_returns_value():
    result = await run_in_git_executor(lambda: 21 * 2, timeout=5)
    assert result == 42


@pytest.mark.asyncio
async def test_run_in_git_executor_times_out():
    with pytest.raises(TimeoutError):
        await run_in_git_executor(lambda: time.sleep(1), timeout=0.1)


@pytest.mark.asyncio
async def test_zero_timeout_means_no_limit():
    result = await run_in_git_executor(lambda: "ok", timeout=0)
    assert result == "ok"


def test_git_op_in_flight_false_for_unknown_key():
    assert git_op_in_flight("no-such-source") is False


@pytest.mark.asyncio
async def test_busy_key_stays_in_flight_until_call_returns():
    """A timed-out op must remain 'in flight' until its blocking call actually
    returns, so a second op for the same repo is not started concurrently."""
    started = threading.Event()
    release = threading.Event()
    key = "busy-source-id"

    def _block():
        started.set()
        release.wait(5)

    # The op exceeds its timeout but keeps running on the pool thread.
    with pytest.raises(TimeoutError):
        await run_in_git_executor(_block, timeout=0.1, busy_key=key)

    assert started.wait(2)
    # Still lingering on the pool thread -> guarded as in-flight.
    assert git_op_in_flight(key) is True

    # Once the blocking call returns, the marker clears (from the pool thread).
    release.set()
    for _ in range(200):
        if not git_op_in_flight(key):
            break
        await asyncio.sleep(0.01)
    assert git_op_in_flight(key) is False


@pytest.mark.asyncio
async def test_busy_key_cleared_after_success():
    key = "ok-source-id"
    assert await run_in_git_executor(lambda: 1, timeout=5, busy_key=key) == 1
    assert git_op_in_flight(key) is False


@pytest.mark.asyncio
async def test_zombie_does_not_consume_capacity(monkeypatch):
    """A timed-out (lingering) op must not starve the next op — the bed's
    offline-repo gate: N hung > pool size permanently exhausted the old
    fixed pool. With max workers = 1, a zombie plus a healthy op is the
    minimal starvation scenario."""
    from opal_server.config import opal_server_config
    from opal_server.git_fetcher import shutdown_git_executor

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()  # drop any semaphore minted with the old size
    try:
        release = threading.Event()
        with pytest.raises(TimeoutError):
            await run_in_git_executor(release.wait, timeout=0.1)  # zombie now lingers

        start = time.monotonic()
        result = await asyncio.wait_for(
            run_in_git_executor(lambda: "healthy", timeout=5), timeout=2
        )
        elapsed = time.monotonic() - start
        assert result == "healthy"
        assert elapsed < 1.5, f"healthy op starved behind a zombie ({elapsed:.2f}s)"
    finally:
        release.set()  # let the zombie thread finish
        shutdown_git_executor()


@pytest.mark.asyncio
async def test_cancelled_op_releases_its_semaphore_slot(monkeypatch):
    """Cancelling the awaiting task must still release the live-op semaphore
    slot; otherwise every cancellation permanently shrinks concurrency.

    Uses a nonzero timeout so the cancellation lands inside
    ``await asyncio.wait({fut}, timeout=timeout)`` -- the specific await that
    (pre-fix) was not wrapped in the outer try/finally (the no-timeout
    ``await fut`` branch already had its own per-branch finally, so a
    timeout=0 op would not have exercised the gap this test guards).
    """
    from opal_server.config import opal_server_config
    from opal_server.git_fetcher import shutdown_git_executor

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    gate = threading.Event()
    try:
        first = asyncio.ensure_future(run_in_git_executor(gate.wait, timeout=5))
        await asyncio.sleep(0.05)  # first holds the only slot, awaiting asyncio.wait
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        # the slot must be free again
        second = await asyncio.wait_for(
            run_in_git_executor(lambda: "ok", timeout=5), timeout=2
        )
        assert second == "ok"
    finally:
        gate.set()
        shutdown_git_executor()


def test_reset_caches_frees_and_clears_all():
    """The gunicorn master must not fork with populated fetcher caches.

    A forked worker that never syncs (sync is leader-only) can only ever
    populate ``repos``/``repos_last_fetched``/``repo_locks`` by inheriting
    them from the master's preload. A client-less non-leader worker's
    broadcaster reader never runs, so it would never receive the purge
    confirmation and would pin an inherited handle for life. This asserts
    the pre-fork reset actually frees the cached handle (not just drops the
    reference) and clears all three caches.
    """
    from opal_server.git_fetcher import GitPolicyFetcher

    freed = []

    class _Handle:
        def free(self):
            freed.append(True)

    try:
        GitPolicyFetcher.repos["/clones/x"] = _Handle()
        GitPolicyFetcher.repos_last_fetched["sid"] = "ts"
        GitPolicyFetcher.repo_locks["sid"] = object()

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
async def test_semaphore_bounds_live_ops(monkeypatch):
    """Live ops beyond SCOPES_GIT_MAX_WORKERS queue on the semaphore."""
    from opal_server.config import opal_server_config
    from opal_server.git_fetcher import shutdown_git_executor

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    shutdown_git_executor()
    gate = threading.Event()
    try:
        first = asyncio.ensure_future(run_in_git_executor(gate.wait, timeout=0))
        await asyncio.sleep(0.05)  # first op occupies the only live slot
        second = asyncio.ensure_future(run_in_git_executor(lambda: "second", timeout=5))
        await asyncio.sleep(0.05)
        assert not second.done(), "second op ran despite the live-op bound"
        gate.set()
        assert await asyncio.wait_for(second, timeout=2) == "second"
        await asyncio.wait_for(first, timeout=2)
    finally:
        gate.set()
        shutdown_git_executor()


@pytest.mark.parametrize(
    ("workers", "one_host_holds"),
    [(1, 1), (2, 1), (3, 2), (9, 8), (10, 9), (11, 10), (19, 18), (20, 18), (25, 23)],
)
@pytest.mark.asyncio
async def test_one_host_holds_all_but_a_tenth_of_the_workers(
    workers, one_host_holds, monkeypatch
):
    """Once two hosts are seen, one host's live ops hold at most
    max(1, workers - max(1, workers // 10)) slots, and its next op waits for
    one of them to end."""
    from opal_server.config import opal_server_config
    from opal_server.git_fetcher import shutdown_git_executor

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", workers)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 0)
    shutdown_git_executor()
    gate = threading.Event()
    started = []

    def _held(n):
        started.append(n)
        gate.wait(30)

    try:
        await run_in_git_executor(
            lambda: None, timeout=5, hosts=("other.example.test",)
        )
        ops = [
            asyncio.ensure_future(
                run_in_git_executor(_held, n, timeout=0, hosts=("one.example.test",))
            )
            for n in range(workers)
        ]
        for _ in range(500):
            if len(started) >= one_host_holds:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert len(started) == one_host_holds
        gate.set()
        await asyncio.wait_for(asyncio.gather(*ops), timeout=5)
        assert sorted(started) == list(range(workers))
    finally:
        gate.set()
        shutdown_git_executor()


@pytest.mark.asyncio
async def test_an_op_given_a_slot_as_it_is_cancelled_passes_the_slot_on():
    """The slot a waiting op is given in the same step its task is cancelled
    goes back, so the cancellation costs no slot."""
    from opal_server.git_fetcher import HostReserveSemaphore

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
    await asyncio.wait_for(slots.acquire(("b.example.test",)), 1)


def test_scopes_git_max_workers_description_is_wrapped():
    import opal_server.config as cfg_mod

    lines = pathlib.Path(cfg_mod.__file__).read_text().splitlines()
    start = next(
        i for i, l in enumerate(lines) if "SCOPES_GIT_MAX_WORKERS = confi.int(" in l
    )
    block, depth = [], 0
    for line in lines[start:]:
        block.append(line)
        depth += line.count("(") - line.count(")")
        if depth == 0:
            break
    too_long = [l for l in block if len(l) > 100]
    assert not too_long, f"unwrapped lines: {too_long}"
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MAX_WORKERS == 10


from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceeded,
    _mark_git_op_done,
    _mark_git_op_started,
    git_busy_count,
)


def test_max_zombies_default(monkeypatch):
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_ZOMBIES", raising=False)
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_WORKERS", raising=False)
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MAX_ZOMBIES == 40


@pytest.mark.asyncio
async def test_zombie_cap_refuses_new_op(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 2)
    _mark_git_op_started("z1")
    _mark_git_op_started("z2")
    try:
        assert git_busy_count() == 2
        with pytest.raises(GitConcurrencyLimitExceeded):
            await run_in_git_executor(lambda: 1, timeout=5)
    finally:
        _mark_git_op_done("z1")
        _mark_git_op_done("z2")


@pytest.mark.asyncio
async def test_op_admitted_below_zombie_cap(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 2)
    _mark_git_op_started("z1")
    try:
        assert await run_in_git_executor(lambda: 7, timeout=5) == 7
    finally:
        _mark_git_op_done("z1")


@pytest.mark.asyncio
async def test_negative_max_zombies_is_treated_as_no_cap(monkeypatch):
    """0 means "no cap"; a NEGATIVE value must too.

    Unclamped, a negative is truthy and `git_busy_count() >= cap` holds
    with nothing in flight, so the very first git op is refused: every
    clone and fetch raises GitConcurrencyLimitExceeded, no scope ever
    syncs, policy goes stale fleet-wide, and the one error line
    misdirects on-call to "remotes appear stuck" when nothing is stuck.
    Every sibling knob in this subsystem is clamped; this one is now
    too.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", -1)
    assert git_busy_count() == 0
    assert await run_in_git_executor(lambda: 7, timeout=5) == 7

    # ...and it stays uncapped with ops already in flight.
    _mark_git_op_started("neg-1")
    try:
        assert await run_in_git_executor(lambda: 8, timeout=5) == 8
    finally:
        _mark_git_op_done("neg-1")


from concurrent.futures import ThreadPoolExecutor

import opal_server.git_fetcher as git_fetcher_module
from opal_common import logger as opal_common_logger


@pytest.fixture
def stdlib_fallback(monkeypatch):
    """The stdlib's _adjust_thread_count, replaced by a recorder, and the
    WARNING lines logged while the test runs."""
    monkeypatch.setattr(git_fetcher_module, "_non_daemon_workers_logged", False)
    calls = []
    monkeypatch.setattr(
        ThreadPoolExecutor, "_adjust_thread_count", lambda self: calls.append(self)
    )
    warnings = []
    sink = opal_common_logger.logger.add(
        lambda m: warnings.append(m.record["message"]), level="WARNING"
    )
    yield calls, warnings
    opal_common_logger.logger.remove(sink)


def test_adjust_thread_count_falls_back_on_worker_shape_mismatch(
    monkeypatch, stdlib_fallback
):
    calls, warnings = stdlib_fallback
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="shape-test")
    try:
        monkeypatch.setattr(
            cf_thread, "_worker", lambda a, b, c, d: None
        )  # wrong arity (4)
        ex._adjust_thread_count()  # must not raise
        ex._adjust_thread_count()
        assert calls == [ex, ex]
        assert sum("not daemon threads" in m for m in warnings) == 1
    finally:
        ex.shutdown(wait=False)


def test_adjust_thread_count_takes_the_daemon_path_on_this_python(stdlib_fallback):
    """This Python's _worker and executor internals have the shape the daemon
    path mirrors: it starts the worker itself, without the stdlib fallback or
    its warning."""
    calls, warnings = stdlib_fallback
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="shape-ok")
    gate = threading.Event()
    try:
        ex.submit(gate.wait)
        assert calls == [], "the stdlib fallback ran on a matching worker shape"
        assert not any("not daemon threads" in m for m in warnings)
        assert _first_worker(ex).daemon
    finally:
        gate.set()
        ex.shutdown(wait=True)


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
    stdlib_fallback, name
):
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
    monkeypatch, stdlib_fallback
):
    calls, _ = stdlib_fallback
    ex = _DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="queue-test")
    try:
        monkeypatch.delattr(cf_thread, "_threads_queues")
        ex._adjust_thread_count()
        assert calls == [ex]
    finally:
        ex.shutdown(wait=False)


class _LoopKey:
    """A weakly referenceable key, as the event loops keying
    _live_ops_semaphores are."""


class _ForkHandlerStandIns:
    """A stand-in for every global ``_reset_git_executor_after_fork`` resets,
    each holding something for it to reset.

    The tests below run the handler in the pytest process, where the
    real globals belong to the rest of the session: the busy markers and
    single-flight lock of whatever else runs, and the repack lock's fds.
    Installed through ``monkeypatch.context()``, so the real ones come
    back when the context exits.
    """

    def __init__(self, m: pytest.MonkeyPatch, tmp_path: pathlib.Path):
        import opal_server.git_fetcher as gf

        self.busy_lock = threading.Lock()
        self.loop = _LoopKey()  # held here, so its entry outlives the setup
        self.semaphores: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary(
            {self.loop: object()}
        )
        self.busy: set = set()
        self.lock_fd = os.open(tmp_path, os.O_RDONLY)
        self.lock_fds = {self.lock_fd}
        self.repack_lock = threading.Lock()
        assert self.repack_lock.acquire(blocking=False)  # a repack ran at fork
        m.setattr(gf, "_git_busy_lock", self.busy_lock)
        m.setattr(gf, "_live_ops_semaphores", self.semaphores)
        m.setattr(gf, "_git_busy", self.busy)
        m.setattr(gf, "_repack_lock_fds", self.lock_fds)
        m.setattr(gf, "_repack_lock", self.repack_lock)

    def assert_reset(self) -> None:
        import opal_server.git_fetcher as gf

        assert not self.busy_lock.locked()
        assert len(self.semaphores) == 0, "the live-op semaphores were kept"
        assert self.busy == set()
        assert self.lock_fds == set()
        with pytest.raises(OSError):
            os.fstat(self.lock_fd)
        assert gf._repack_lock is not self.repack_lock
        assert not gf._repack_lock.locked()

    def close(self) -> None:
        """Close the fd the handler did not; never one it closed, whose number
        may since belong to another open file."""
        if self.lock_fd in self.lock_fds:
            os.close(self.lock_fd)


@pytest.fixture
def real_fork_handler_state():
    """What the rest of the session holds across these tests: a busy marker,
    and the real globals themselves. Checked untouched afterwards."""
    import opal_server.git_fetcher as gf

    real = {
        name: getattr(gf, name)
        for name in (
            "_git_busy_lock",
            "_live_ops_semaphores",
            "_git_busy",
            "_repack_lock_fds",
            "_repack_lock",
        )
    }
    gf._git_busy.add("held-across-the-handler")
    try:
        yield
        for name, value in real.items():
            assert getattr(gf, name) is value, f"{name} was rebound"
        assert "held-across-the-handler" in gf._git_busy
    finally:
        gf._git_busy.discard("held-across-the-handler")


def test_after_fork_child_reset_reinits_held_lock_without_deadlock(
    tmp_path, monkeypatch, real_fork_handler_state
):
    import opal_server.git_fetcher as gf
    from opal_server.git_fetcher import (
        _mark_git_op_done,
        _mark_git_op_started,
        _reset_git_executor_after_fork,
        git_op_in_flight,
    )

    with monkeypatch.context() as m:
        stand_ins = _ForkHandlerStandIns(m, tmp_path)
        try:
            _mark_git_op_started("stale-child-sid")
            done = threading.Event()

            def _run_child_handler():
                _reset_git_executor_after_fork()
                done.set()

            worker = threading.Thread(target=_run_child_handler, daemon=True)
            # Emulate the 'before' handler holding it at fork.
            gf._git_busy_lock.acquire()
            try:
                worker.start()
                assert done.wait(2), "child reset deadlocked on the inherited-held lock"
                assert gf._git_busy_lock.acquire(timeout=1), (
                    "lock still held after child reset"
                )
                gf._git_busy_lock.release()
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


def test_reset_caches_skips_free_for_in_flight_source():
    from opal_server.git_fetcher import (
        GitPolicyFetcher,
        _mark_git_op_done,
        _mark_git_op_started,
    )

    freed = []

    class _Handle:
        def __init__(self, name):
            self.name = name

        def free(self):
            freed.append(self.name)

    busy_path = "/base/git_sources/busysha-0"
    free_path = "/base/git_sources/freesha-1"
    try:
        GitPolicyFetcher.repos[busy_path] = _Handle("busy")
        GitPolicyFetcher.repos[free_path] = _Handle("free")
        _mark_git_op_started("busysha-0")  # basename(busy_path) == source_id
        GitPolicyFetcher.reset_caches()
        assert freed == ["free"], f"in-flight handle was freed: {freed}"
        assert not GitPolicyFetcher.repos
    finally:
        _mark_git_op_done("busysha-0")
        GitPolicyFetcher.repos.clear()
        GitPolicyFetcher.repos_last_fetched.clear()
        GitPolicyFetcher.repo_locks.clear()


def test_pre_fork_shutdown_keeps_busy_marker_child_reset_clears_it(
    tmp_path, monkeypatch, real_fork_handler_state
):
    from opal_server.git_fetcher import (
        _mark_git_op_done,
        _mark_git_op_started,
        _reset_git_executor_after_fork,
        git_op_in_flight,
        shutdown_git_executor,
    )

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


def test_drain_git_ops_returns_true_when_no_ops():
    from opal_server.git_fetcher import drain_git_ops

    assert drain_git_ops(1.0) is True


def test_drain_git_ops_times_out_while_op_in_flight():
    from opal_server.git_fetcher import (
        _mark_git_op_done,
        _mark_git_op_started,
        drain_git_ops,
    )

    _mark_git_op_started("stuck-sid")
    try:
        start = time.monotonic()
        assert drain_git_ops(0.3) is False
        assert 0.3 <= time.monotonic() - start < 1.5
    finally:
        _mark_git_op_done("stuck-sid")


def test_drain_git_ops_returns_as_soon_as_last_op_clears():
    from opal_server.git_fetcher import (
        _mark_git_op_done,
        _mark_git_op_started,
        drain_git_ops,
    )

    _mark_git_op_started("clears-sid")

    def _clear():
        time.sleep(0.1)
        _mark_git_op_done("clears-sid")

    t = threading.Thread(target=_clear, daemon=True)
    t.start()
    try:
        start = time.monotonic()
        assert drain_git_ops(5.0) is True
        assert time.monotonic() - start < 2.0
    finally:
        t.join(2)


# --- Sync-path single-flight guard (fetch_and_notify_on_changes): while a
# prior timed-out git op is still marked in-flight for a source, the next sync
# must SKIP the whole pass rather than touch the non-thread-safe Repository
# concurrently. Deleting the guard makes both mutations ship green (it also caps
# the phase-2 duplicate re-fetch storm), so it needs its own coverage. ---
from opal_common.schemas.policy_source import (  # noqa: E402
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_server.git_fetcher import (  # noqa: E402
    GitPolicyFetcher,
    _mark_git_op_done,
    _mark_git_op_started,
)


class _ReachedDiscover(Exception):
    """Raised from a stubbed _discover_repository to prove execution passed the
    in-flight guard (the first real op after it)."""


def _guard_fetcher(tmp_path, monkeypatch):
    src = GitPolicyScopeSource(
        source_type="git",
        url="https://git/guard.git",
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    fetcher = GitPolicyFetcher(tmp_path, "s1", src)

    def _boom(_path):
        raise _ReachedDiscover

    # _discover_repository is the first thing the method does after the guard;
    # raising here stops before any real git work while signalling "reached".
    monkeypatch.setattr(fetcher, "_discover_repository", _boom)
    return fetcher


@pytest.mark.asyncio
async def test_fetch_and_notify_skips_when_git_op_in_flight(tmp_path, monkeypatch):
    from opal_server import git_cli
    from opal_server.config import opal_server_config

    # A sync outside a pass waits as long as a fetch may live for the op to end
    # (skipped_sync_retry_test); this one never ends. That bound is the fetch
    # timeout here: no kill grace, kill wait or slack (git_fetcher.cli_op_bound).
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.05)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(git_fetcher_module, "_CLI_OP_BOUND_SLACK_SECONDS", 0.0)
    fetcher = _guard_fetcher(tmp_path, monkeypatch)
    _mark_git_op_started(fetcher._source_id)
    try:
        # Guard must fire -> return before _discover_repository -> no _ReachedDiscover.
        await fetcher.fetch_and_notify_on_changes()
    finally:
        _mark_git_op_done(fetcher._source_id)


@pytest.mark.asyncio
async def test_fetch_and_notify_proceeds_when_nothing_in_flight(tmp_path, monkeypatch):
    # Inverse: with no in-flight marker the guard must NOT fire, so work reaches
    # _discover_repository — otherwise the guard would be a no-op that always skips.
    fetcher = _guard_fetcher(tmp_path, monkeypatch)
    with pytest.raises(_ReachedDiscover):
        await fetcher.fetch_and_notify_on_changes()
