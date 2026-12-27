"""A sync that finds a git op still running on its clone, or another op of its scope alive.

A sync that finds a git op of this process still running on its clone,
or another clone or fetch of its scope alive.

A git op counts as running until git has been stopped, which can be
after its timeout. A sync that is not part of a sync pass (a refresh, a
PUT /scopes, the sync a bundle request asks for) and finds such an op
waits for it to end as long as that op may live (cli_op_bound: its own
timeout, SCOPES_GIT_CLONE_TIMEOUT for a clone and SCOPES_GIT_FETCH_TIMEOUT
for a fetch, then git's stop and clean-up), then syncs once more, so the
refresh it carries is not lost. A pass's sync skips the clone as before:
the next pass syncs it.
"""

import asyncio
import datetime as dt
import threading
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pygit2
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_cli, git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliError,
    GitCliTimeoutError,
    OnGone,
    clone_timeout,
    kill_grace_seconds,
)
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    GitScopeOpInFlightError,
    _mark_git_op_done,
    _mark_git_op_started,
    _reset_git_executor_after_fork,
    _SyncAgain,
    cli_op_bound,
    fetch_mark_after,
    git_op_in_flight,
    run_git_cli_op,
    scope_op_bound,
    wait_for_git_op_gone,
    wait_for_scope_op_gone,
)
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import RecordedUpdates as _Updates
from opal_server.tests.git_clone import fresh_fetcher_state, updates_of

# The timeout of an op, or a wait, that must not end by itself: it ends when the
# test moves the loop's clock (LoopClock) on by as much.
_AN_HOUR = 3600.0
# What an op's on_gone is told when the op failed or was stopped (git_cli.OnGone).
_FAILED_OR_STOPPED = False


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(git_fetcher, "_op_gone_waiters", {})
    monkeypatch.setattr(git_fetcher, "_git_op_bounds", {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)


async def _until(predicate: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.02)


async def _waits_for_the_op_of(
    waiters: Mapping[str, object], key: str, sync: asyncio.Task[object]
) -> None:
    """Return once ``sync`` waits for the op of ``key``.

    Once ``sync`` waits for the op of ``key``: a source's in
    git_fetcher._op_gone_waiters, a scope's in _scope_op_gone_waiters.
    """
    await _until(lambda: sync.done() or waiters.get(key))
    assert not sync.done(), "the sync did not wait for the op"


async def _still_waits_after(
    clock: LoopClock, seconds: float, waiters: Mapping[str, object], key: str
) -> None:
    """Let ``seconds`` go by: the sync's wait for the op of ``key`` is still there."""
    clock.advance(seconds)
    await loop_turns()  # a wait whose timer ran out by now has taken its waiter out
    assert waiters.get(key), f"the sync waited less than {seconds:g}s"


def _stopped_with_sigkill() -> float:
    """How long git_cli takes to stop a git that ignores SIGTERM.

    How long git_cli takes to stop a git that ignores SIGTERM: the kill
    grace, then part of the wait for its group after SIGKILL.
    """
    return kill_grace_seconds() + git_cli.KILL_WAIT_SECONDS / 2


def _fetcher(
    tmp_path: Path, url: str = "https://git/retry.git", branch: str = "main"
) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch=branch,
        auth=NoAuthData(auth_type="none"),
    )
    return GitPolicyFetcher(tmp_path, "s1", source, callbacks=_Updates())


def _record_sync_once(fetcher: GitPolicyFetcher, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Replace _sync_once with a recorder that skips when an op is in flight on the clone.

    Replace _sync_once with a recorder that skips exactly when an op of this
    process is in flight on the clone, as the real one does.
    """
    calls: list[bool] = []

    async def _sync_once(*_args: object, **_kwargs: object) -> bool:
        skipped = git_op_in_flight(fetcher.clone_source_id)
        calls.append(skipped)
        return skipped

    monkeypatch.setattr(fetcher, "_sync_once", _sync_once)
    return calls


@pytest.mark.asyncio
async def test_a_pass_sync_skipped_behind_a_running_op_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    _mark_git_op_started(sid)
    try:
        async with asyncio.timeout(30):  # the op runs on until the test's end
            with GitPolicyFetcher.sync_pass():
                await fetcher.fetch_and_notify_on_changes(force_fetch=True)
        assert calls == [True]
    finally:
        _mark_git_op_done(sid)


@pytest.mark.asyncio
async def test_no_retry_when_the_op_outlives_a_fetch_s_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An op with no bound recorded is waited for as long as a fetch may live."""
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    clock = LoopClock()
    _mark_git_op_started(sid)
    try:
        sync = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
        await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, sync)
        await _still_waits_after(
            clock, cli_op_bound(_AN_HOUR) - 60, git_fetcher._op_gone_waiters, sid
        )
        clock.advance(60)
        async with asyncio.timeout(30):
            await sync
    finally:
        _mark_git_op_done(sid)
    assert calls == [True]
    assert git_fetcher._op_gone_waiters == {}, "the timed-out wait left its waiter"


@pytest.mark.parametrize("fetch_timeout", [0.0, -1.0, float("nan"), float("inf")])
@pytest.mark.asyncio
async def test_no_wait_without_a_finite_fetch_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fetch_timeout: float
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch_timeout)
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    _mark_git_op_started(sid)
    try:
        async with asyncio.timeout(30):  # the op runs on until the test's end
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        _mark_git_op_done(sid)
    assert calls == [True]


@pytest.mark.asyncio
async def test_a_sync_that_was_not_skipped_does_not_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    async with asyncio.timeout(30):
        await fetcher.fetch_and_notify_on_changes()
    assert calls == [False]


def _gave_up(captured: CapturedRecords, scope: str = "s1") -> list[str]:
    return [
        str(r["message"])
        for r in captured.deployed
        if r["level"].name == "WARNING"
        and r["message"].startswith("Not syncing")
        and f"scope {scope}" in r["message"]
    ]


@pytest.mark.asyncio
async def test_a_sync_that_finds_another_op_once_the_first_ended_says_it_gave_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync that finds another op once the first ended says it gave up.

    Syncs that waited for the same op wake together, and one of them starts
    a fetch of its own before this one syncs once more: this one is not
    synced, says so in a WARNING, writes the clone's FAILED mark and does not
    wait a second time.
    """
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    (fetcher._repo_path / ".git").mkdir(parents=True)
    sid = fetcher.clone_source_id
    before = time.time() - 0.001
    _mark_git_op_started(sid)
    try:
        with capture_records() as captured:
            task = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
            await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, task)
            assert calls == [True]
            _mark_git_op_done(sid)
            _mark_git_op_started(sid)
            async with asyncio.timeout(30):  # the second op runs on until the end
                await task
    finally:
        _mark_git_op_done(sid)

    assert calls == [True, True]
    assert _gave_up(captured)
    assert fetch_mark_after(fetcher._repo_path, "main", before) is False


@pytest.mark.asyncio
async def test_a_sync_after_a_failed_stand_in_that_finds_an_op_says_it_gave_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync after a failed stand-in that finds an op running says it gave up.

    The fetch that stood in for this sync's own failed at the remote, and
    when the sync fetches once more a git op is running on the clone: not
    synced, a WARNING, and the clone's FAILED mark.
    """
    fetcher = _fetcher(tmp_path)
    (fetcher._repo_path / ".git").mkdir(parents=True)

    async def _rode_a_failed_fetch(*_args: object, **_kwargs: object) -> _SyncAgain:
        fetcher._failed_stand_in_at = dt.datetime.now(dt.UTC)
        return _SyncAgain.AFTER_FAILED_STAND_IN

    monkeypatch.setattr(fetcher, "_sync_once", _rode_a_failed_fetch)
    sid = fetcher.clone_source_id
    before = time.time() - 0.001
    _mark_git_op_started(sid)
    try:
        with capture_records() as captured:
            async with asyncio.timeout(30):  # the op runs on until the test's end
                await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        _mark_git_op_done(sid)

    assert _gave_up(captured)
    assert fetch_mark_after(fetcher._repo_path, "main", before) is False


@pytest.mark.asyncio
async def test_wait_for_git_op_gone() -> None:
    assert await wait_for_git_op_gone("idle", 0.01) is True

    _mark_git_op_started("busy")
    try:
        assert await wait_for_git_op_gone("busy", 0.05) is False
        assert git_fetcher._op_gone_waiters == {}
        waiter = asyncio.create_task(wait_for_git_op_gone("busy", _AN_HOUR))
        await _waits_for_the_op_of(git_fetcher._op_gone_waiters, "busy", waiter)
        assert len(git_fetcher._op_gone_waiters["busy"]) == 1
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert git_fetcher._op_gone_waiters == {}, "a cancelled wait left its waiter"
    finally:
        _mark_git_op_done("busy")


def test_op_done_after_its_waiters_loop_closed_raises_nothing() -> None:
    """A waiter whose event loop has closed must not fail the op's thread when the op ends.

    A waiter whose event loop has closed (its worker shut down while it
    waited) must not fail the op's thread when the op ends.
    """
    loop = asyncio.new_event_loop()
    gone = loop.create_future()
    loop.close()
    _mark_git_op_started("closed-loop")
    git_fetcher._op_gone_waiters["closed-loop"] = [(loop, gone)]
    _mark_git_op_done("closed-loop")
    assert git_fetcher._op_gone_waiters == {}


def test_fork_handler_drops_op_gone_waiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fork handler drops the op-gone waiters and op bounds it inherited.

    The fork handler runs here, in the test process, so every global it
    resets is swapped for a stand-in first (see git_repack_test).
    """
    busy_lock = threading.Lock()
    busy_lock.acquire()  # the 'before' fork handler holds it across fork
    monkeypatch.setattr(git_fetcher, "_git_busy_lock", busy_lock)
    monkeypatch.setattr(git_fetcher, "_git_busy", set())
    monkeypatch.setattr(git_fetcher, "_repack_lock", threading.Lock())
    monkeypatch.setattr(git_fetcher, "_repack_lock_fds", set())
    monkeypatch.setattr(git_fetcher, "_live_ops_semaphores", weakref.WeakKeyDictionary())
    # A waiter of the parent's: its loop is not this process's.
    parents_loop = asyncio.new_event_loop()
    parents_waiter = parents_loop.create_future()
    parents_loop.close()
    git_fetcher._op_gone_waiters["inherited"] = [(parents_loop, parents_waiter)]
    git_fetcher._git_op_bounds["inherited"] = 120.0
    git_fetcher._scope_op_gone_waiters["inherited"] = [(parents_loop, parents_waiter)]
    git_fetcher._scope_op_bounds["inherited"] = 120.0

    _reset_git_executor_after_fork()

    assert git_fetcher._op_gone_waiters == {}
    assert git_fetcher._git_op_bounds == {}
    assert git_fetcher._scope_op_gone_waiters == {}
    assert git_fetcher._scope_op_bounds == {}


def _commit(origin: pygit2.Repository, branch: str, text: str) -> str:
    sig = pygit2.Signature("opal-test", "opal-test@example.com")
    blob = origin.create_blob(text.encode())
    builder = origin.TreeBuilder()
    builder.insert("policy.rego", blob, pygit2.GIT_FILEMODE_BLOB)
    ref = f"refs/heads/{branch}"
    parents = [origin.references[ref].target] if ref in origin.references else []
    return str(origin.create_commit(ref, sig, sig, text, builder.write(), parents))


def _remote_ref(fetcher: GitPolicyFetcher, branch: str) -> str:
    repo = pygit2.Repository(str(fetcher._repo_path))
    try:
        return str(repo.references[f"refs/remotes/origin/{branch}"].target)
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_refresh_behind_a_lingering_op_fetches_after_it(tmp_path: Path) -> None:
    """A refresh behind a lingering op fetches once the op ends.

    Real clone of a local origin; the lingering op is a marker set by hand
    and cleared from another thread (a repack's ends on its own thread).
    """
    origin = pygit2.init_repository(str(tmp_path / "origin"), bare=True)
    _commit(origin, "main", "package p\n")
    fetcher = _fetcher(tmp_path / "base", url=str(tmp_path / "origin"))
    await fetcher.fetch_and_notify_on_changes()
    new_head = _commit(origin, "main", "package p\n# two\n")

    sid = fetcher.clone_source_id
    _mark_git_op_started(sid)
    refresh = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, refresh)
    assert _remote_ref(fetcher, "main") != new_head, "fetched beside the running op"

    threading.Thread(target=_mark_git_op_done, args=(sid,)).start()
    async with asyncio.timeout(30):
        await refresh
    assert _remote_ref(fetcher, "main") == new_head
    assert updates_of(fetcher)[-1][1] == new_head


@pytest.mark.asyncio
async def test_a_cli_sync_behind_a_stopping_op_does_not_wait_past_its_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync behind a stopping git command-line op waits no longer than its stop.

    A git command-line op counts as running until git has been stopped (its
    on_gone), which can be after the op returned.

    The wait ends when that stop does, not at SCOPES_GIT_FETCH_TIMEOUT, an
    hour here.
    """
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    gone: dict[str, OnGone] = {}

    async def _stopping_op(on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        # Returned at its timeout; git's process group is still being stopped.
        gone["call"] = on_gone

    await run_git_cli_op(_stopping_op, timeout=_AN_HOUR, busy_key=sid)
    assert git_op_in_flight(sid)

    sync = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, sync)
    gone["call"](_FAILED_OR_STOPPED)
    async with asyncio.timeout(30):
        await sync

    assert calls == [True, False]


async def _start_cli_op(
    sid: str, op_timeout: float, error: Exception | None = None
) -> tuple[asyncio.Task[None], asyncio.Event]:
    """Start a git command-line op on ``sid``'s clone; return once it is in flight.

    A git command-line op on ``sid``'s clone, started with ``op_timeout``, once
    it is in flight: its task, and the event that ends it, with ``error`` if
    there is one. Nothing else ends it.
    """
    ends = asyncio.Event()

    async def _op(on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        await ends.wait()
        on_gone(error is None)
        if error is not None:
            raise error

    task = asyncio.create_task(run_git_cli_op(_op, timeout=op_timeout, busy_key=sid))
    await _until(lambda: git_op_in_flight(sid))
    return task, ends


@pytest.mark.asyncio
async def test_a_refresh_right_after_a_fetch_started_syncs_once_git_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh right after a fetch started syncs once git is killed.

    The fetch on the clone hangs past its timeout and git needs SIGKILL, so
    it is gone a kill grace and more after its timeout. A refresh that started
    right after the fetch waits that long, and syncs then.
    """
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    clock = LoopClock()
    fetch, killed = await _start_cli_op(
        sid, _AN_HOUR, GitCliTimeoutError("git ran past its timeout")
    )

    with capture_records() as captured:
        refresh = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
        await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, refresh)
        await _still_waits_after(
            clock, _AN_HOUR + _stopped_with_sigkill(), git_fetcher._op_gone_waiters, sid
        )
        killed.set()
        async with asyncio.timeout(30):
            await refresh
    with pytest.raises(GitCliTimeoutError):
        await fetch

    assert calls == [True, False]
    assert not [r for r in captured.emitted if "still running" in r["message"]]


@pytest.mark.asyncio
async def test_a_refresh_behind_a_clone_waits_up_to_the_clone_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh behind a clone waits as long as the clone's timeout.

    A git command-line clone has SCOPES_GIT_CLONE_TIMEOUT, longer than a
    fetch's: a refresh skipped behind one still syncs once the clone ends,
    after SCOPES_GIT_FETCH_TIMEOUT has passed.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 5 * _AN_HOUR)
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    clock = LoopClock()
    clone, ended = await _start_cli_op(sid, clone_timeout())

    refresh = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, refresh)
    await _still_waits_after(clock, 2 * _AN_HOUR, git_fetcher._op_gone_waiters, sid)
    ended.set()
    async with asyncio.timeout(30):
        await refresh
    await clone

    assert calls == [True, False]


@pytest.mark.asyncio
async def test_a_refresh_behind_a_fetch_waits_up_to_the_fetch_s_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh behind a fetch gives up once the fetch's bound is over.

    A fetch in flight past its bound (stuck where no signal reaches): the
    refresh gives up once the bound is over.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 5 * _AN_HOUR)
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    sid = fetcher.clone_source_id
    clock = LoopClock()
    fetch, unstuck = await _start_cli_op(sid, _AN_HOUR)
    try:
        refresh = asyncio.create_task(fetcher.fetch_and_notify_on_changes(force_fetch=True))
        await _waits_for_the_op_of(git_fetcher._op_gone_waiters, sid, refresh)
        await _still_waits_after(
            clock, cli_op_bound(_AN_HOUR) - 60, git_fetcher._op_gone_waiters, sid
        )
        clock.advance(60)
        async with asyncio.timeout(30):
            await refresh
    finally:
        unstuck.set()
        await fetch

    assert calls == [True]


@pytest.mark.asyncio
async def test_no_wait_behind_a_clone_with_no_clone_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 0.0)
    fetcher = _fetcher(tmp_path)
    calls = _record_sync_once(fetcher, monkeypatch)
    clone, ended = await _start_cli_op(fetcher.clone_source_id, clone_timeout())
    try:
        async with asyncio.timeout(30):  # the clone runs on until the test's end
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        ended.set()
        await clone

    assert calls == [True]


_IN_FLIGHT = "a previous git operation is still running after its timeout"


@pytest.fixture
def skips_counted(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The git_op_skipped increments of the test, by reason."""
    counted: list[str | None] = []

    def _increment(name: str, tags: dict[str, str] | None = None) -> None:
        if name == "opal_server.scopes.git_op_skipped":
            counted.append((tags or {}).get("reason"))

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


def _lines(captured: CapturedRecords, level: str) -> list[str]:
    return [
        str(r["message"])
        for r in captured.emitted
        if r["level"].name == level and _IN_FLIGHT in r["message"]
    ]


@pytest.mark.asyncio
async def test_a_pass_logs_its_in_flight_skips_in_one_warning(
    tmp_path: Path, skips_counted: list[str | None]
) -> None:
    """A pass logs its in-flight skips in one WARNING at its end.

    Five scopes on two clones, each with a git op of this process still
    running: one DEBUG line and one count per scope, one WARNING for the
    pass, at its end, naming each clone once.
    """
    urls = ["https://git/a.git", "https://git/b.git"]
    fetchers = [
        GitPolicyFetcher(
            tmp_path,
            f"s{i}",
            GitPolicyScopeSource(
                source_type="git",
                url=urls[i % 2],
                branch="main",
                auth=NoAuthData(auth_type="none"),
            ),
            callbacks=_Updates(),
        )
        for i in range(5)
    ]
    source_ids = {f.clone_source_id for f in fetchers}
    assert len(source_ids) == 2
    for sid in source_ids:
        _mark_git_op_started(sid)
    try:
        with capture_records() as captured, GitPolicyFetcher.sync_pass():
            async with asyncio.timeout(30):  # the ops run on until the end
                for fetcher in fetchers:
                    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
            assert _lines(captured, "WARNING") == []
    finally:
        for sid in source_ids:
            _mark_git_op_done(sid)

    assert len(_lines(captured, "DEBUG")) == 5
    [warning] = _lines(captured, "WARNING")
    assert warning == (
        "Skipping sync for https://git/a.git, https://git/b.git in this sync "
        f"pass (5 scopes): {_IN_FLIGHT}."
    )
    assert skips_counted == ["in_flight_after_timeout"] * 5


def test_a_pass_with_no_in_flight_skip_logs_none(skips_counted: list[str | None]) -> None:
    with capture_records() as captured, GitPolicyFetcher.sync_pass():
        pass

    assert _lines(captured, "WARNING") == []
    assert skips_counted == []


@pytest.mark.asyncio
async def test_a_sync_outside_a_pass_counts_its_skip_and_logs_it_at_debug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skips_counted: list[str | None]
) -> None:
    """A sync outside a pass counts its skip and logs it at DEBUG.

    Outside a pass the sync waits for the op; the line it logs when the op
    outlives the wait says why it did not sync.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.2)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(git_fetcher, "_CLI_OP_BOUND_SLACK_SECONDS", 0.0)
    fetcher = _fetcher(tmp_path)
    sid = fetcher.clone_source_id
    _mark_git_op_started(sid)
    try:
        with capture_records() as captured:
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        _mark_git_op_done(sid)

    assert len(_lines(captured, "DEBUG")) == 1
    assert _lines(captured, "WARNING") == []
    assert [
        r["message"]
        for r in captured.deployed
        if r["level"].name == "WARNING" and "still running 0s later" in r["message"]
    ]
    assert skips_counted == ["in_flight_after_timeout"]


# --- a scope repointed while a git op of its old source is alive ---------------
#
# A scope has one clone or fetch alive at a time, whatever its source: a PUT that
# moves it to another repository while an op of the old one runs has its sync
# refused (GitScopeOpInFlightError). Outside a pass nothing else syncs the scope for
# that PUT, so the sync waits for the old op to end, as long as that op may
# live (git's stop past its timeout included), and then syncs the new source
# once.


def _scope_fetcher(base: Path, scope_id: str, url: str, branch: str = "master") -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch=branch,
        auth=NoAuthData(auth_type="none"),
    )
    return GitPolicyFetcher(base, scope_id, source, callbacks=_Updates())


def _head(origin: GitOrigin, branch: str = "master") -> str:
    return str(origin.repo.references[f"refs/heads/{branch}"].target)


class _HeldClones:
    """Stands in for git_cli.cli_clone, holding a clone of a held URL until the test lets it go.

    Stands in for git_cli.cli_clone: a clone of a URL under
    https://held.example.test/ is a git that runs until the test lets it go,
    then fails as a remote that went away does. One that reaches its timeout
    first is stopped, and its processes outlive the stop until then; with
    ``needs_kill``, the stop itself lasts until then. Every other clone is a
    real one. ``started`` is set once the held git runs, its timeout with
    it.
    """

    def __init__(self, real: Callable[..., Awaitable[None]], *, needs_kill: bool = False) -> None:
        self._real = real
        self._needs_kill = needs_kill
        self._released = asyncio.Event()
        self._outliving: list[OnGone] = []
        self.started = asyncio.Event()

    async def __call__(
        self,
        url: str,
        path: Path,
        source: GitPolicyScopeSource,
        *,
        timeout: float,  # noqa: ASYNC109  # cli_clone's own keyword, which this stands in for
        on_gone: OnGone,
        on_started: Callable[[], None],
        **kwargs: Any,
    ) -> None:
        if not url.startswith("https://held.example.test/"):
            return await self._real(
                url,
                path,
                source,
                timeout=timeout,
                on_gone=on_gone,
                on_started=on_started,
                **kwargs,
            )
        on_started()
        self.started.set()
        try:
            await asyncio.wait_for(self._released.wait(), timeout)
        except TimeoutError:
            if self._needs_kill:
                await self._released.wait()
                on_gone(_FAILED_OR_STOPPED)
            else:
                self._outliving.append(on_gone)
            msg = f"git ran past its {timeout:g}s timeout"
            raise GitCliTimeoutError(msg) from None
        on_gone(_FAILED_OR_STOPPED)
        raise GitCliError(128, "fatal: the remote went away")

    def let_go(self) -> None:
        self._released.set()
        while self._outliving:
            self._outliving.pop()(_FAILED_OR_STOPPED)


@pytest.fixture
def held_clones(monkeypatch: pytest.MonkeyPatch) -> Iterator[_HeldClones]:
    clones = _HeldClones(git_fetcher.cli_clone)
    monkeypatch.setattr(git_fetcher, "cli_clone", clones)
    yield clones
    clones.let_go()


async def _lingering_clone(clones: _HeldClones, base: Path, clock: LoopClock) -> GitPolicyFetcher:
    """The fetcher of scope ``rp``'s old source, whose clone ran past its timeout.

    The fetcher of scope ``rp``'s old source, whose clone ran past its
    timeout, git not stopped yet.
    """
    old = _scope_fetcher(base, "rp", "https://held.example.test/old.git")
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(clones.started.is_set)
    clock.advance(_AN_HOUR)
    async with asyncio.timeout(30):
        await old_sync
    assert git_op_in_flight(old.clone_source_id), "the old clone did not linger"
    return old


@pytest.mark.asyncio
async def test_a_scope_repointed_during_its_hung_clone_clones_the_new_source_after_it(
    blackhole: int,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A scope repointed during its hung clone clones the new source once git is stopped.

    The scope bed's repoint: the old source's clone never gets an answer,
    the PUT moves the scope to a healthy repository, no pass runs and nothing
    asks again. The new source is cloned once git has been stopped on the old
    one (its SCOPES_GIT_CLONE_TIMEOUT).
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    base = tmp_path / "base"
    old_url = f"http://127.0.0.1:{blackhole}/old-{uuid.uuid4().hex}.git"
    old = _scope_fetcher(base, "rp", old_url)
    clock = LoopClock()
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(lambda: processes_with(old_url))

    new = _scope_fetcher(base, "rp", git_origin.url)
    repoint = asyncio.create_task(new.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "rp", repoint)
    clock.advance(_AN_HOUR)
    async with asyncio.timeout(30):
        await repoint

    assert updates_of(new) == [(None, _head(git_origin))]
    assert not git_op_in_flight(old.clone_source_id)
    await old_sync
    assert updates_of(old) == []


@pytest.mark.asyncio
async def test_a_scope_repointed_during_an_ordinary_clone_clones_the_new_source_after_it(
    held_clones: _HeldClones, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """The old source's clone is within its timeout when the repoint comes."""
    base = tmp_path / "base"
    old = _scope_fetcher(base, "rp", "https://held.example.test/old.git")
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(lambda: git_op_in_flight(old.clone_source_id))

    new = _scope_fetcher(base, "rp", git_origin.url)
    repoint = asyncio.create_task(new.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "rp", repoint)
    assert updates_of(new) == []

    held_clones.let_go()
    async with asyncio.timeout(30):
        await repoint
    await old_sync

    assert updates_of(new) == [(None, _head(git_origin))]


@pytest.mark.asyncio
async def test_a_scope_repointed_during_a_lingering_clone_clones_the_new_source_after_it(
    held_clones: _HeldClones,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The repoint's sync waits for the old source's clone that lingers past its timeout.

    The old source's clone is past its timeout, git not stopped yet: the
    repoint's sync waits for it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    base = tmp_path / "base"
    await _lingering_clone(held_clones, base, LoopClock())

    new = _scope_fetcher(base, "rp", git_origin.url)
    repoint = asyncio.create_task(new.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "rp", repoint)

    held_clones.let_go()
    async with asyncio.timeout(30):
        await repoint

    assert updates_of(new) == [(None, _head(git_origin))]


@pytest.mark.asyncio
async def test_a_repoint_right_after_the_old_clone_started_syncs_once_git_is_killed(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repoint right after the old clone started syncs once git is killed.

    The old source's clone hangs past its timeout and git needs SIGKILL, so
    it is gone a kill grace and more after its timeout. The repoint's sync,
    which started right after that clone, waits that long and clones the new
    source then.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    clones = _HeldClones(git_fetcher.cli_clone, needs_kill=True)
    monkeypatch.setattr(git_fetcher, "cli_clone", clones)
    base = tmp_path / "base"
    old = _scope_fetcher(base, "rp", "https://held.example.test/old.git")
    clock = LoopClock()
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(clones.started.is_set)

    new = _scope_fetcher(base, "rp", git_origin.url)
    with capture_records() as captured:
        repoint = asyncio.create_task(new.fetch_and_notify_on_changes(force_fetch=True))
        await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "rp", repoint)
        await _still_waits_after(
            clock, _AN_HOUR + _stopped_with_sigkill(), git_fetcher._scope_op_gone_waiters, "rp"
        )
        clones.let_go()
        async with asyncio.timeout(30):
            await repoint
    await old_sync

    assert updates_of(new) == [(None, _head(git_origin))]
    assert not [r for r in captured.emitted if "still running" in r["message"]]


@pytest.mark.asyncio
async def test_a_repoint_gives_up_once_the_old_op_outlives_its_bound(
    held_clones: _HeldClones,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repoint gives up, with a WARNING, once the old op outlives its bound.

    Waited as long as the old op may live, then not synced, with a WARNING
    that says why; nothing waits on after it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 2 * _AN_HOUR)
    base = tmp_path / "base"
    clock = LoopClock()
    old = _scope_fetcher(base, "rp", "https://held.example.test/old.git")
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(held_clones.started.is_set)
    # What the check of the source's URL left of SCOPES_GIT_CLONE_TIMEOUT.
    bound = scope_op_bound("rp")
    assert bound is not None
    assert cli_op_bound(2 * _AN_HOUR - 60) < bound <= cli_op_bound(2 * _AN_HOUR)

    new = _scope_fetcher(base, "rp", git_origin.url)
    with capture_records() as captured:
        repoint = asyncio.create_task(new.fetch_and_notify_on_changes(force_fetch=True))
        await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "rp", repoint)
        await _still_waits_after(clock, bound - 60, git_fetcher._scope_op_gone_waiters, "rp")
        clock.advance(60)
        async with asyncio.timeout(30):
            await repoint
    await old_sync

    assert updates_of(new) == []
    assert not (base / new.clone_source_id).exists()
    assert git_fetcher._scope_op_gone_waiters == {}, "the wait left its waiter"
    assert [
        r["message"]
        for r in captured.deployed
        if r["level"].name == "WARNING"
        and "scope rp" in r["message"]
        and f"still running {bound:.0f}s later" in r["message"]
    ]


async def _repointed_onto_a_shared_clone(
    base: Path, git_origin: GitOrigin, clones: _HeldClones, clock: LoopClock
) -> GitPolicyFetcher:
    """Scope ``rp``, whose old clone lingers, moved onto a clone scope ``b`` shares.

    Scope ``b`` tracks ``dev`` in the clone of ``git_origin``; scope ``rp``,
    whose clone of another source lingers past its timeout, is moved onto
    ``master`` of the same clone. The fetcher of its new source.
    """
    shared = _scope_fetcher(base, "b", git_origin.url, branch="dev")
    await shared.fetch_and_notify_on_changes(force_fetch=True)
    await _lingering_clone(clones, base, clock)
    new = _scope_fetcher(base, "rp", git_origin.url)
    assert new.clone_source_id == shared.clone_source_id
    return new


@pytest.mark.asyncio
async def test_a_repoint_that_gives_up_on_a_shared_clone_writes_no_fetch_mark(
    held_clones: _HeldClones,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repoint that gives up on a shared clone writes no fetch mark.

    The scope's own op, not the clone's, kept it from fetching, and every
    scope on the clone reads its fetch marks: other scopes fetch the clone
    as before, so a bundle request of theirs keeps waiting for their fetch,
    and one that comes later still asks for it, on their branch or on the
    repointed scope's.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    base = tmp_path / "base"
    clock = LoopClock()
    new = await _repointed_onto_a_shared_clone(base, git_origin, held_clones, clock)
    clone = new._repo_path
    before = time.time() - 0.001

    repoint = asyncio.create_task(new.fetch_and_notify_on_changes(force_fetch=True))
    await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "rp", repoint)
    clock.advance(cli_op_bound(_AN_HOUR))
    async with asyncio.timeout(30):
        await repoint

    assert updates_of(new) == []
    assert fetch_mark_after(clone, "dev", before) is None
    assert fetch_mark_after(clone, "master", before) is None


@pytest.mark.asyncio
async def test_a_repoint_refused_on_a_shared_clone_writes_no_fetch_mark(
    held_clones: _HeldClones,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same when the scope's op has no timeout to wait for: the sync is refused at once."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 0)
    base = tmp_path / "base"
    clock = LoopClock()
    new = await _repointed_onto_a_shared_clone(base, git_origin, held_clones, clock)
    clone = new._repo_path
    before = time.time() - 0.001

    with pytest.raises(GitScopeOpInFlightError, match="scope rp"):
        async with asyncio.timeout(30):  # the old op lingers until the test's end
            await new.fetch_and_notify_on_changes(force_fetch=True)

    assert fetch_mark_after(clone, "dev", before) is None
    assert fetch_mark_after(clone, "master", before) is None


@pytest.mark.asyncio
async def test_a_pass_sync_refused_for_the_scope_s_other_op_does_not_wait(
    held_clones: _HeldClones, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A pass's sync is refused at once, as before: the next pass syncs it."""
    base = tmp_path / "base"
    old = _scope_fetcher(base, "rp", "https://held.example.test/old.git")
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(lambda: git_op_in_flight(old.clone_source_id))

    new = _scope_fetcher(base, "rp", git_origin.url)
    with GitPolicyFetcher.sync_pass(), pytest.raises(GitScopeOpInFlightError, match="scope rp"):
        async with asyncio.timeout(30):  # the old clone runs on until let go
            await new.fetch_and_notify_on_changes(force_fetch=True)

    held_clones.let_go()
    await old_sync


@pytest.mark.asyncio
async def test_wait_for_scope_op_gone(
    held_clones: _HeldClones, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    assert await wait_for_scope_op_gone("idle", 0.01) is True

    old = _scope_fetcher(tmp_path, "busy", "https://held.example.test/old.git")
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    await _until(lambda: git_op_in_flight(old.clone_source_id))
    # What the check of the source's URL left of SCOPES_GIT_CLONE_TIMEOUT.
    bound = scope_op_bound("busy")
    assert bound is not None
    assert cli_op_bound(_AN_HOUR - 60) < bound <= cli_op_bound(_AN_HOUR)
    assert await wait_for_scope_op_gone("busy", 0.05) is False
    assert git_fetcher._scope_op_gone_waiters == {}
    waiter = asyncio.create_task(wait_for_scope_op_gone("busy", _AN_HOUR))
    await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "busy", waiter)
    assert len(git_fetcher._scope_op_gone_waiters["busy"]) == 1
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert git_fetcher._scope_op_gone_waiters == {}, "a cancelled wait left its waiter"

    gone = asyncio.create_task(wait_for_scope_op_gone("busy", _AN_HOUR))
    await _waits_for_the_op_of(git_fetcher._scope_op_gone_waiters, "busy", gone)
    held_clones.let_go()
    async with asyncio.timeout(30):
        assert await gone is True
    await old_sync
    assert scope_op_bound("busy") is None


# --- a sync refused at the cap or at a host's share ----------------------------
#
# Neither lasts for a bound: the SCOPES_GIT_MAX_ZOMBIES cap until enough ops are
# gone, a host's SCOPES_GIT_HOST_SHARE until one of its ops finishes within its
# timeout, both until a remote answers again. So no sync waits for them. A
# pass's refused sync is left to the next pass; one outside a pass (a PUT, a
# refresh, a webhook, the sync a policy bundle request asks for) to the scope's
# next sync, and its WARNING says so.


class _OneScope:
    def __init__(self, scope: Scope) -> None:
        self._scope = scope

    async def get(self, _scope_id: str) -> Scope:
        return self._scope


def _service(base: Path, url: str) -> ScopesService:
    scope = Scope(
        scope_id="capped",
        policy=GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData()),
    )
    # A sync refused at the cap notifies no one: the endpoint is not used.
    return ScopesService(
        base_dir=base,
        scopes=cast(ScopeRepository, _OneScope(scope)),
        pubsub_endpoint=PubSubEndpoint(),
    )


@pytest.fixture
def at_the_cap(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """SCOPES_GIT_MAX_ZOMBIES reached by a git op of another source."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 1)
    _mark_git_op_started("a-source-whose-remote-hangs")
    yield
    _mark_git_op_done("a-source-whose-remote-hangs")


def _refusals(captured: CapturedRecords) -> list[str]:
    return [
        str(r["message"])
        for r in captured.deployed
        if r["level"].name == "WARNING" and "scope capped" in r["message"]
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("at_the_cap")
async def test_a_pass_s_sync_refused_at_the_cap_is_left_to_the_pass(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    service = _service(tmp_path / "base", git_origin.url)

    with capture_records() as captured, GitPolicyFetcher.sync_pass():
        await service.sync_scope(scope_id="capped")

    assert _refusals(captured) == [
        "Skipping scope capped this pass: in-flight git ops (1) reached SCOPES_GIT_MAX_ZOMBIES (1)"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("at_the_cap")
async def test_a_sync_refused_at_the_cap_outside_a_pass_is_left_to_the_next_sync(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    service = _service(tmp_path / "base", git_origin.url)

    with capture_records() as captured:
        async with asyncio.timeout(30):  # the cap is reached until the test's end
            await service.sync_scope(scope_id="capped", force_fetch=True)

    assert _refusals(captured) == [
        (
            "Did not sync scope capped: in-flight git ops (1) reached "
            "SCOPES_GIT_MAX_ZOMBIES (1); the scope's next sync does it"
        )
    ]
