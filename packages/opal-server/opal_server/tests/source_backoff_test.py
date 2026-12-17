"""Per-source failure backoff for repos that keep failing.

Per-source failure backoff: a repo that keeps failing must stop being
retried on every periodic pass, while an operator's explicit refresh still gets
through immediately.

The production shape this encodes: 19 fast-failing sources produced 4,579 clone
attempts in three hours on prod-us, because nothing recorded a failure — every
pass re-attempted every dead source, and every duplicate scope sharing that
source re-attempted it too (one repo with ~56 scopes accounted for 2,410 of
them). Each test below names, in its docstring, the single-line mutation it
catches; every one of them was run against the implementation.
"""

import asyncio
import datetime as dt
import math
import os
import time
from typing import TYPE_CHECKING, ClassVar, Never, TypedDict, cast

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_fetcher as gf
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceeded,
    GitPolicyFetcher,
    SourceBackoff,
    git_op_in_flight,
)
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.scopes.purge import purge_local_memory
from opal_server.scopes.service import ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask, _SyncPassQueue
from opal_server.tests.git_clone import (
    ManualClock,
    TimeWith,
    empty_scope_clone,
    land_git_op,
)
from opal_server.tests.scope_fakes import YieldingScopeStore as _FakeScopeRepository
from opal_server.tests.scope_policy_clone_wait_test import until

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator
    from functools import partial
    from pathlib import Path

    from opal_server.scopes.orphans import OrphanCloneSweeper
    from opal_server.scopes.purge import LeaderScopePurger
    from opal_server.scopes.scope_repository import ScopeRepository

# The shipped base is 10s; the suite pins a round 60s so the doubling and the
# per-pass arithmetic read cleanly. Nothing here depends on the real default.
_BASE = 60.0

# A limit that runs out only when the test moves the clock on.
_AN_HOUR = 3600.0

type _Tags = dict[str, str] | None


class _Emitted(TypedDict):
    """The calls of a test through the metrics facade, by kind."""

    gauge: list[tuple[str, float, _Tags]]
    increment: list[tuple[str, _Tags]]


class _NoSweep:
    """The watcher task's orphan sweep, for a task built without __init__."""

    async def run(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_class_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clear the fetcher's class state around each test, and pin the backoff keys.

    source_backoff is process-global class state — leaking an entry between
    tests would make a later test pass for the wrong reason.
    """
    for d in (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
        GitPolicyFetcher.source_backoff,
    ):
        d.clear()
    # Pin the schedule inputs: the suite must not depend on the ambient
    # OPAL_* of whatever shell runs it. Base = _BASE, no cap (the default).
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", _BASE)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_MAX_SECONDS", 0.0)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 60)
    yield
    for d in (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
        GitPolicyFetcher.source_backoff,
    ):
        d.clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The monotonic clock the fetcher reads.

    It stands still, so a delay is exactly what was armed, however long the test takes.
    """
    clock = ManualClock()
    monkeypatch.setattr("opal_server.git_fetcher.time", TimeWith(clock))
    return clock


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> _Emitted:
    """Capture calls through the metrics facade (same pattern as metrics_emission_test)."""
    calls: _Emitted = {"gauge": [], "increment": []}
    monkeypatch.setattr(
        metrics,
        "gauge",
        lambda metric, value, tags=None: calls["gauge"].append((metric, value, tags)),
    )
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: calls["increment"].append((metric, tags)),
    )
    return calls


def _gauges(calls: _Emitted, name: str) -> list[tuple[float, _Tags]]:
    return [(value, tags) for metric, value, tags in calls["gauge"] if metric == name]


def _counts(calls: _Emitted, name: str) -> list[_Tags]:
    return [tags for metric, tags in calls["increment"] if metric == name]


def _source(url: str, branch: str = "main") -> GitPolicyScopeSource:
    # poll_updates=True so sync_scopes(only_poll_updates=True) — the periodic
    # pass, the caller this whole feature is about — actually sees the scope.
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch=branch,
        auth=NoAuthData(auth_type="none"),
        poll_updates=True,
    )


def _fetcher(
    tmp_path: Path, scope_id: str = "s1", url: str = "https://git/backoff.git"
) -> GitPolicyFetcher:
    return GitPolicyFetcher(base_dir=tmp_path, scope_id=scope_id, source=_source(url))


class _ReachedGitWorkError(Exception):
    """Raised from a stubbed _discover_repository once execution got past the backoff check.

    Raised from a stubbed _discover_repository to prove execution got past
    the backoff check (it is the first thing the method does after it).
    """


def _tripwire(fetcher: GitPolicyFetcher, monkeypatch: pytest.MonkeyPatch) -> GitPolicyFetcher:
    """Make any attempt to do real work for this source raise, loudly."""

    def _boom(_path: Path) -> Never:
        raise _ReachedGitWorkError

    monkeypatch.setattr(fetcher, "_discover_repository", _boom)
    return fetcher


def _fail_git_ops_with(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> list[str | None]:
    """Replace the one git op (a clone or a fetch) with a failing stand-in.

    Everything above it — fetch_and_notify_on_changes, the lock, the
    liveness check, _clone's except clause — is the real code path.
    """
    calls: list[str | None] = []

    async def _fake(_op: object, *, busy_key: str | None = None, **_kwargs: object) -> Never:
        calls.append(busy_key)
        raise exc

    monkeypatch.setattr("opal_server.git_fetcher.run_git_cli_op", _fake)
    return calls


def _hang_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a ``git`` that never ends on its own first on PATH; return the file it creates.

    Put a ``git`` that never ends on its own first on PATH; the file it
    creates first thing, to tell that it ran.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    started = bin_dir / "git.started"
    (bin_dir / "git").write_text(f"#!/bin/sh\n: > '{started}'\nexec sleep 3600\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    return started


async def _sync_past_the_timeout(sync: Awaitable[object], started: Path) -> None:
    """Run ``sync``, whose git hangs and has an hour: the hour goes by once git has started."""
    clock = LoopClock()
    task = asyncio.ensure_future(sync)
    await until(lambda: started.exists() or task.done())
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit
    clock.advance(_AN_HOUR)
    async with asyncio.timeout(30):
        await task


def _succeed_git_ops(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    calls: list[str | None] = []

    async def _fake(op: partial[object], *, busy_key: str | None = None, **_kwargs: object) -> None:
        calls.append(busy_key)
        land_git_op(op)

    monkeypatch.setattr("opal_server.git_fetcher.run_git_cli_op", _fake)

    async def _no_notify(_self: GitPolicyFetcher, _repo: object) -> None:
        return None

    monkeypatch.setattr(GitPolicyFetcher, "_notify_on_changes", _no_notify)
    return calls


def _capture_logs(level: str) -> tuple[list[str], int]:
    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level=level)
    return records, sink


# --------------------------------------------------------------------------
# The schedule
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_clone_records_one_base_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed clone records one base interval of backoff.

    Mutation: delete the ``_record_source_failure`` call from ``_clone``'s
    ``except (pygit2.GitError, GitCliError, TimeoutError)`` — nothing is ever
    recorded, so nothing is ever skipped and the whole feature is inert while
    every other test that seeds an entry by hand still passes.
    """
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    before = time.monotonic()
    await fetcher.fetch_and_notify_on_changes()
    after = time.monotonic()

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.consecutive_failures == 1
    assert before + _BASE <= entry.next_attempt_at <= after + _BASE
    assert "unauthorized" in entry.last_error


@pytest.mark.asyncio
async def test_consecutive_failures_double_the_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """Mutation: ``base * 2 ** (n - 1)`` -> ``base`` (or ``base * n``).

    A flat or linear schedule keeps hammering a repo that has been dead for hours, which is the cost
    this key exists to bound — and the first-failure test above passes either way, because n=1 is
    identical in all three.
    """
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    delays = []
    for _ in range(4):
        await fetcher.fetch_and_notify_on_changes()
        entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
        delays.append(entry.next_attempt_at - clock.now)

    assert GitPolicyFetcher.source_backoff[fetcher._source_id].consecutive_failures == 4
    assert delays == [_BASE, 2 * _BASE, 4 * _BASE, 8 * _BASE]


@pytest.mark.asyncio
async def test_a_configured_cap_bounds_the_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """Mutation: ignore SCOPES_GIT_BACKOFF_MAX_SECONDS when it is positive.

    Uncapped is the default and the intended production behaviour (a repo dead for a day is checked
    in two, then four ...), but an operator who sets a cap wants the staleness of a repo that comes
    back on its own to be bounded, and would get unbounded doubling instead.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_MAX_SECONDS", 300.0)
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    for _ in range(12):
        await fetcher.fetch_and_notify_on_changes()

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.next_attempt_at - clock.now == 300.0


@pytest.mark.asyncio
async def test_without_a_cap_the_delay_keeps_doubling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: apply some hidden ceiling when no cap is configured.

    The default is deliberately unbounded: after a day of failures the next check is in two days,
    then four — "probably dead, look again at the next restart or explicit refresh".
    """
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    for _ in range(20):
        before = time.monotonic()
        await fetcher.fetch_and_notify_on_changes()
    delay = GitPolicyFetcher.source_backoff[fetcher._source_id].next_attempt_at - before

    assert delay == pytest.approx(_BASE * 2**19, rel=1e-6)  # ~364 days at 60s


@pytest.mark.asyncio
async def test_a_source_failing_for_days_does_not_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: compute the doubling as ``base * 2 ** (n - 1)`` with an unclamped integer exponent.

    A source failing once a minute reaches n>1000 in under a day, and ``60.0 * 2**1024`` raises
    OverflowError from inside the except clause that is handling the git failure — turning a
    backed-off repo into an unhandled exception on the sync pass.
    """
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    # Seed a pathological failure count directly: driving 2,000 real passes
    # would take minutes and prove the same arithmetic.
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=2000,
        next_attempt_at=time.monotonic() - 1,
        last_error="seeded",
    )

    before = time.monotonic()
    await fetcher.fetch_and_notify_on_changes()  # must not raise

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.consecutive_failures == 2001
    delay = entry.next_attempt_at - before
    assert math.isfinite(delay)
    assert delay == pytest.approx(_BASE * 2.0**64, rel=1e-6)  # clamped, not overflowed


@pytest.mark.asyncio
async def test_the_base_is_the_configured_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """Mutation: hardcode the base (or read POLICY_REFRESH_INTERVAL for it).

    The first delay is SCOPES_GIT_BACKOFF_BASE_SECONDS, nothing else — short on purpose, so the
    schedule bites within a few failures rather than waiting out a whole refresh interval per step.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 10.0)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 3600)
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    await fetcher.fetch_and_notify_on_changes()

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.next_attempt_at - clock.now == 10.0


# --------------------------------------------------------------------------
# The decision point
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pass_originated_sync_skips_a_backed_off_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """A pass-originated sync skips a source in backoff.

    Mutation: ``if honor_backoff and self._backoff_entry() is not None`` ->
    ``if False`` (or dropping the early return). The state is still recorded
    and the gauge still moves, so every schedule test above passes, while the
    pass keeps attempting the dead repo exactly as often as before.
    """
    fetcher = _tripwire(_fetcher(tmp_path), monkeypatch)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=3,
        next_attempt_at=time.monotonic() + 300,
        last_error="boom",
    )
    records, sink = _capture_logs("DEBUG")
    try:
        await fetcher.fetch_and_notify_on_changes(honor_backoff=True)
    finally:
        logger.remove(sink)

    assert _counts(emitted, "opal_server.scopes.git_op_skipped") == [{"reason": "backoff"}]
    assert any("backing off" in r.lower() or "backoff" in r.lower() for r in records)


@pytest.mark.asyncio
async def test_the_skip_happens_before_the_source_lock_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: move the backoff check inside ``async with lock_source(...)``.

    A skipped source would then queue behind the very clone that is hung on that source's lock — the
    phase-2 duplicate storm this change exists to collapse would serialise instead of vanishing, and
    the pass would still take the full SCOPES_GIT_FETCH_TIMEOUT per dead repo.
    """
    fetcher = _tripwire(_fetcher(tmp_path), monkeypatch)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=1,
        next_attempt_at=time.monotonic() + 300,
        last_error="boom",
    )

    await fetcher.fetch_and_notify_on_changes(honor_backoff=True)

    assert GitPolicyFetcher.repo_locks == {}, (
        "lock_source was entered for a source that is in backoff"
    )


@pytest.mark.asyncio
async def test_the_skip_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: ``time.monotonic() < entry.next_attempt_at`` -> ``True``.

    A source that fails once is then never retried for the life of the process, which is strictly
    worse than the bug being fixed.
    """
    fetcher = _tripwire(_fetcher(tmp_path), monkeypatch)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=1,
        next_attempt_at=time.monotonic() - 0.01,
        last_error="boom",
    )

    with pytest.raises(_ReachedGitWorkError):
        await fetcher.fetch_and_notify_on_changes(honor_backoff=True)


@pytest.mark.asyncio
async def test_an_explicit_sync_ignores_the_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """Mutation: default ``honor_backoff`` to True on ``fetch_and_notify_on_changes``.

    A customer who has just fixed revoked credentials and hits POST /scopes/{id}/refresh would be
    told 200 OK and then wait up to an hour for anything to happen.
    """
    fetcher = _tripwire(_fetcher(tmp_path), monkeypatch)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=9,
        next_attempt_at=time.monotonic() + 3600,
        last_error="boom",
    )

    with pytest.raises(_ReachedGitWorkError):
        await fetcher.fetch_and_notify_on_changes()

    assert _counts(emitted, "opal_server.scopes.git_op_skipped") == []


# --------------------------------------------------------------------------
# Recovery
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_successful_clone_clears_the_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """Mutation: delete the ``_clear_source_backoff()`` call from ``_clone``'s success branch.

    A source that recovers keeps its escalating delay forever: the next failure resumes from n=9
    rather than n=1, and the recovered source is still counted in the sources_in_backoff gauge.
    """
    fetcher = _fetcher(tmp_path)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=9,
        next_attempt_at=time.monotonic() + 3600,
        last_error="boom",
    )
    _succeed_git_ops(monkeypatch)
    records, sink = _capture_logs("INFO")
    try:
        await fetcher.fetch_and_notify_on_changes()
    finally:
        logger.remove(sink)

    assert fetcher._source_id not in GitPolicyFetcher.source_backoff
    assert any("recovered after 9" in r for r in records), records
    assert _gauges(emitted, "opal_server.scopes.sources_in_backoff")[-1][0] == 0


@pytest.mark.asyncio
async def test_a_successful_fetch_clears_the_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: clear only on the clone path, not on the fetch path.

    An already-cloned repo whose creds were fixed keeps its backoff for the life of the process —
    the fetch path is the one that recovers in production, since the clone dir survives the outage.
    """
    fetcher = _fetcher(tmp_path)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=4,
        next_attempt_at=time.monotonic() + 3600,
        last_error="boom",
    )

    empty_scope_clone(fetcher)
    _succeed_git_ops(monkeypatch)

    async def _no_notify(_repo: object) -> None:
        return None

    monkeypatch.setattr(fetcher, "_notify_on_changes", _no_notify)

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetcher._source_id not in GitPolicyFetcher.source_backoff


@pytest.mark.asyncio
async def test_a_failing_fetch_is_recorded_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """Mutation: record on the clone path only.

    Revoked credentials on a repo that is ALREADY cloned fail in ``remote.fetch`` with a GitError,
    never reaching ``_clone`` — which is most of the fast-fail population in prod, since the clone
    dir outlives the outage. Also pins that the GitCliError keeps propagating (sync_scope logs it),
    rather than being swallowed here.
    """
    fetcher = _fetcher(tmp_path)
    empty_scope_clone(fetcher)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: authentication required"))

    with pytest.raises(GitCliError):
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert GitPolicyFetcher.source_backoff[fetcher._source_id].consecutive_failures == 1
    assert {"op": "fetch", "reason": "git_error"} in _counts(
        emitted, "opal_server.scopes.git_op_failures"
    )


@pytest.mark.asyncio
async def test_a_timed_out_git_op_is_recorded_as_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: drop TimeoutError from the recorded set (record only GitError).

    The firewalled hosts are exactly the TimeoutError population — 132s of SYN-drop per attempt — so
    the expensive half of the prod problem would keep being retried every pass.

    Drives a real git that hangs through the git op rather than raising
    TimeoutError directly, so the timeout wiring is part of what is asserted.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    fetcher = _fetcher(tmp_path, url="https://git/hangs.git")
    started = _hang_git(tmp_path, monkeypatch)

    await _sync_past_the_timeout(fetcher.fetch_and_notify_on_changes(), started)

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.consecutive_failures == 1
    assert "TimeoutError" in entry.last_error
    assert not git_op_in_flight(fetcher._source_id)


@pytest.mark.asyncio
async def test_a_timed_out_fetch_is_recorded_as_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timed-out fetch is recorded as a source failure.

    Mutation: drop ``self._record_source_failure(exc)`` from the fetch
    TimeoutError handler (keep the clone one). A repo that WAS cloned once and
    whose host then went dark — the exact shape of the two prod SYN-drop hosts,
    which have clone dirs from before the outage — would then be re-attempted
    every pass, holding a slot for the whole SCOPES_GIT_FETCH_TIMEOUT each time.

    Drives a real git fetch that hangs, like the clone-side test, so the
    timeout wiring on the fetch path is what is asserted.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    fetcher = _fetcher(tmp_path, url="https://git/fetch-hangs.git")
    empty_scope_clone(fetcher)
    started = _hang_git(tmp_path, monkeypatch)

    await _sync_past_the_timeout(fetcher.fetch_and_notify_on_changes(force_fetch=True), started)

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.consecutive_failures == 1
    assert "TimeoutError" in entry.last_error
    assert not git_op_in_flight(fetcher._source_id)


@pytest.mark.asyncio
async def test_backpressure_is_not_a_source_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: record on a bare ``except Exception`` around the git call.

    GitConcurrencyLimitExceeded means the GLOBAL zombie cap refused this op — every scope is refused
    at that ceiling, healthy ones included — so recording it would put the whole fleet into backoff
    during one bad repo's outage, exactly inverting the intent.
    """
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitConcurrencyLimitExceeded("cap reached"))

    with pytest.raises(GitConcurrencyLimitExceeded):
        await fetcher.fetch_and_notify_on_changes()

    assert GitPolicyFetcher.source_backoff == {}


# --------------------------------------------------------------------------
# The kill switch
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [0.0, -1.0, float("nan"), float("inf")])
async def test_the_key_disables_the_feature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted, disabled: float
) -> None:
    """A base of 0, below 0, nan or inf disables the backoff.

    Mutation: ``if base <= 0`` -> ``if base < 0`` (0 stops disabling), or
    drop the ``math.isfinite`` guard (inf means "wait forever", nan makes every
    comparison False). SCOPES_GIT_BACKOFF_BASE_SECONDS is the operator's only
    way out if the backoff ever suppresses a source it should not have.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", disabled)
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    await fetcher.fetch_and_notify_on_changes()
    assert GitPolicyFetcher.source_backoff == {}, "recorded while disabled"

    # ...and a pre-existing entry (set before the key was flipped to 0) must
    # not suppress anything either.
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=5,
        next_attempt_at=time.monotonic() + 3600,
        last_error="boom",
    )
    await fetcher.fetch_and_notify_on_changes(honor_backoff=True)
    assert _counts(emitted, "opal_server.scopes.git_op_skipped") == []


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_gauge_is_tagged_by_pid_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """Mutation: tag the gauge by source_id or scope_id.

    Every worker in the gunicorn pool emits this same series, so an untagged gauge reads as one
    arbitrary worker's count (the reason for the pid tag) — while a per-source tag makes the
    cardinality of a Datadog metric proportional to the customer count, which is the failure the
    existing _emit_git_ops_in_flight comment already calls out.
    """
    a = _fetcher(tmp_path, scope_id="a", url="https://git/a.git")
    b = _fetcher(tmp_path, scope_id="b", url="https://git/b.git")
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: remote unauthorized"))

    await a.fetch_and_notify_on_changes()
    await b.fetch_and_notify_on_changes()

    readings = _gauges(emitted, "opal_server.scopes.sources_in_backoff")
    assert [v for v, _ in readings] == [1, 2]
    assert all(tags == {"pid": str(os.getpid())} for _, tags in readings), readings


# --------------------------------------------------------------------------
# Process lifecycle: fork, reset, purge
# --------------------------------------------------------------------------


def test_reset_caches_keeps_the_backoff() -> None:
    """Mutation: add ``source_backoff.clear()`` to ``reset_caches``.

    The gunicorn master's pre-fork preload is where the boot-time clone failures are discovered;
    clearing them means every forked leader starts by re-hammering the same dead repos, which is
    precisely the boot storm this change is meant to collapse.
    """
    GitPolicyFetcher.source_backoff["src"] = SourceBackoff(1, time.monotonic(), "x")
    # Naive local time, as the fetcher stamps its fetches.
    GitPolicyFetcher.repos_last_fetched["src"] = (
        dt.datetime.now(dt.UTC).astimezone().replace(tzinfo=None)
    )

    GitPolicyFetcher.reset_caches()

    assert "src" in GitPolicyFetcher.source_backoff
    assert GitPolicyFetcher.repos_last_fetched == {}, "the other caches must still clear"


@pytest.mark.asyncio
async def test_the_delete_floor_forgets_the_backoff(tmp_path: Path) -> None:
    """Mutation: drop ``forget_source_backoff`` from ``_purge_local_clone_best_effort``.

    A deleted or repointed source's entry would sit in the dict for the life of the process, counted
    in the gauge forever, on the path that does NOT go through the broadcaster — the floor that
    exists precisely because the purge broadcast is droppable.
    """
    scope = Scope(scope_id="gone", policy=_source("https://git/gone.git"), data={})
    source_id = GitPolicyFetcher.source_id(scope.policy)

    class _EmptyRepo:
        async def all(self) -> list[Scope]:
            return []

    # A purge of the local clone notifies no one: the endpoint is not used.
    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast("ScopeRepository", _EmptyRepo()),
        pubsub_endpoint=PubSubEndpoint(),
    )
    GitPolicyFetcher.source_backoff[source_id] = SourceBackoff(2, time.monotonic(), "x")

    await svc._purge_local_clone_best_effort(
        source_id,
        GitPolicyFetcher.repo_clone_path(tmp_path, scope.policy),
        "gone",
    )

    assert GitPolicyFetcher.source_backoff == {}


# --------------------------------------------------------------------------
# End to end through sync_scopes
# --------------------------------------------------------------------------


def _scope(scope_id: str, url: str) -> Scope:
    return Scope(scope_id=scope_id, policy=_source(url), data={"entries": []})


@pytest.mark.asyncio
async def test_one_pass_attempts_a_dead_source_once_not_once_per_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass attempts a dead source once, not once per scope.

    Mutation: drop ``honor_backoff=honor_backoff`` from ``_sync_one``'s
    ``sync_scope`` call (or default ``sync_scopes``' parameter to False). This
    is the 2,410-attempts-per-3-hours case: one repo with many scopes, where
    phase 1 clones once and phase 2 re-attempts the clone for every duplicate
    because no local copy exists. Without the flag reaching the fetcher, the
    dead source is attempted once per scope, every pass, forever.
    """
    dead = [_scope(f"dead{i}", "https://git/dead.git") for i in range(5)]
    live = [_scope(f"live{i}", "https://git/live.git") for i in range(3)]
    # The pass does not notify: the endpoint is not used.
    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast("ScopeRepository", _FakeScopeRepository(dead + live)),
        pubsub_endpoint=PubSubEndpoint(),
    )
    dead_id = GitPolicyFetcher.source_id(dead[0].policy)
    live_id = GitPolicyFetcher.source_id(live[0].policy)

    attempts: list[str | None] = []

    async def _fake(op: partial[object], *, busy_key: str | None = None, **_kwargs: object) -> None:
        attempts.append(busy_key)
        if busy_key == dead_id:
            raise GitCliError(128, "fatal: remote unauthorized")
        land_git_op(op)

    monkeypatch.setattr("opal_server.git_fetcher.run_git_cli_op", _fake)

    async def _no_notify(_self: GitPolicyFetcher, _repo: object) -> None:
        return None

    monkeypatch.setattr(GitPolicyFetcher, "_notify_on_changes", _no_notify)

    await svc.sync_scopes(only_poll_updates=True, notify_on_changes=False)

    assert attempts.count(dead_id) == 1, (
        f"the dead source was attempted {attempts.count(dead_id)} times in one "
        f"pass; phase-2 duplicates are not honouring the backoff"
    )
    assert attempts.count(live_id) >= 1, "a healthy source must be unaffected"

    # A second pass, immediately after, must not touch the dead source at all.
    attempts.clear()
    await svc.sync_scopes(only_poll_updates=True, notify_on_changes=False)
    assert attempts.count(dead_id) == 0, attempts


@pytest.mark.asyncio
async def test_an_explicit_single_scope_sync_bypasses_the_pass_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: default ``ScopesService.sync_scope``'s ``honor_backoff`` to True.

    POST /scopes/{id}/refresh and PUT /scopes both land here; a customer who repairs their repo
    would get no sync until the backoff expired, with a 200 OK telling them otherwise.
    """
    scope = _scope("s", "https://git/dead.git")
    # The sync does not notify: the endpoint is not used.
    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast("ScopeRepository", _FakeScopeRepository([scope])),
        pubsub_endpoint=PubSubEndpoint(),
    )
    source_id = GitPolicyFetcher.source_id(scope.policy)
    GitPolicyFetcher.source_backoff[source_id] = SourceBackoff(
        consecutive_failures=6,
        next_attempt_at=time.monotonic() + 3600,
        last_error="boom",
    )

    attempts: list[str | None] = []

    async def _fake(op: partial[object], *, busy_key: str | None = None, **_kwargs: object) -> None:
        attempts.append(busy_key)
        land_git_op(op)

    monkeypatch.setattr("opal_server.git_fetcher.run_git_cli_op", _fake)

    async def _no_notify(_self: GitPolicyFetcher, _repo: object) -> None:
        return None

    monkeypatch.setattr(GitPolicyFetcher, "_notify_on_changes", _no_notify)

    await svc.sync_scope(scope_id="s", force_fetch=True, notify_on_changes=False)

    assert attempts == [source_id]
    assert source_id not in GitPolicyFetcher.source_backoff, "success must reset"


# ---------------------------------------------------------------------------
# Review round 1: the schedule arithmetic vs the deployed timings.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_duplicates_of_a_dead_source_attempt_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent duplicates of a dead source attempt it once.

    Mutation: drop the second ``_backoff_entry()`` check — the one taken
    AFTER ``lock_source`` is acquired. Phase 2 runs the duplicates of a source
    concurrently (a semaphore of SCOPES_GIT_MAX_WORKERS), so all of them pass
    the cheap pre-lock check before the first has failed and recorded; without
    the re-check under the lock each then performs its own full clone attempt
    against the dead remote — the 56-scope repo costs min(N, 10) attempts per
    pass instead of 1.

    The first clone fails only once every other coroutine is queued on the
    lock.
    """
    calls: list[str | None] = []

    async def _slow_fail(_op: object, *, busy_key: str | None = None, **_kwargs: object) -> Never:
        calls.append(busy_key)
        lock = GitPolicyFetcher.repo_locks[fetchers[0]._source_id]
        await until(lambda: len(calls) != 1 or len(lock._waiters or ()) >= len(fetchers) - 1)
        raise GitCliError(128, "fatal: dead")

    monkeypatch.setattr("opal_server.git_fetcher.run_git_cli_op", _slow_fail)
    fetchers = [_fetcher(tmp_path, scope_id=f"dup-{i}") for i in range(6)]

    async with asyncio.timeout(30):
        await asyncio.gather(*(f.fetch_and_notify_on_changes(honor_backoff=True) for f in fetchers))

    assert len(calls) == 1
    entry = GitPolicyFetcher.source_backoff[fetchers[0]._source_id]
    assert entry.consecutive_failures == 1


@pytest.mark.asyncio
async def test_a_cap_below_the_base_still_skips_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """Mutation: drop the ``max(cap, base)`` floor on a configured cap.

    A cap shorter than the base would make every delay shorter than the base, i.e. the operator's
    "bound the staleness" knob would silently turn the feature off. Flooring it at the base turns a
    low value into "one pass at a time".
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_MAX_SECONDS", 1.0)
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: dead"))

    await fetcher.fetch_and_notify_on_changes()

    entry = GitPolicyFetcher.source_backoff[fetcher._source_id]
    assert entry.next_attempt_at - clock.now == _BASE


@pytest.mark.asyncio
async def test_the_gauge_counts_live_entries_only_and_is_emitted_per_pass(
    tmp_path: Path, emitted: _Emitted
) -> None:
    """The gauge counts live entries only, and is emitted once per pass.

    Mutations: (a) count ``len(source_backoff)`` instead of live entries —
    an expired entry (kept only so the consecutive-failure count survives) and
    a boot-preload failure for a source the timer never visits would then be
    reported as "being skipped" for the life of the process; (b) drop the
    per-pass emission in ``sync_scopes`` — a DogStatsD gauge is NO DATA
    between sends, and the steady state this feature creates has almost no
    transitions, so the one fleet-level number would gap out exactly during
    the incident it exists for.
    """
    fetcher = _fetcher(tmp_path)
    live = _fetcher(tmp_path, scope_id="s2", url="https://git/live.git")
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=3, next_attempt_at=time.monotonic() - 1, last_error="x"
    )
    GitPolicyFetcher.source_backoff[live._source_id] = SourceBackoff(
        consecutive_failures=1, next_attempt_at=time.monotonic() + 600, last_error="x"
    )

    gf._emit_sources_in_backoff()
    gauges = [c for c in emitted["gauge"] if c[0] == "opal_server.scopes.sources_in_backoff"]
    assert gauges
    assert gauges[-1][1] == 1

    # And sync_scopes emits it once per pass even with nothing to sync.
    class _NoScopes:
        async def all(self) -> list[Scope]:
            return []

    # A pass with no scope notifies no one: the endpoint is not used.
    service = ScopesService(
        base_dir=tmp_path,
        scopes=cast("ScopeRepository", _NoScopes()),
        pubsub_endpoint=PubSubEndpoint(),
    )
    before = len(gauges)
    await service.sync_scopes()
    gauges = [c for c in emitted["gauge"] if c[0] == "opal_server.scopes.sources_in_backoff"]
    assert len(gauges) == before + 1


@pytest.mark.asyncio
async def test_only_entering_backoff_and_reaching_the_cap_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: WARN on every recorded failure.

    The timer's own attempts get rarer as the delay grows, but an explicit refresh that keeps
    failing (policy-sync re-issues them constantly for a broken repo) bypasses the backoff and would
    then WARN on every call, on top of the ERROR the failing op already logs. Only the two
    transitions an operator can act on stay at WARNING: the source enters backoff, and its delay
    reaches the cap.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_MAX_SECONDS", 4 * _BASE)
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: dead"))
    records, sink = _capture_logs("WARNING")
    try:
        for _ in range(6):  # delays: 60,120,240,240,240,240 -> cap reached at #3 (cap configured)
            await fetcher.fetch_and_notify_on_changes()  # explicit path: bypasses
    finally:
        logger.remove(sink)
    warns = [r for r in records if "Backing off" in r]
    assert len(warns) == 2, warns
    assert "1 consecutive" in warns[0]
    assert "3 consecutive" in warns[1]


@pytest.mark.asyncio
async def test_without_a_periodic_pass_the_boot_sync_drops_inherited_entries_but_still_dedups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a periodic pass the boot sync drops inherited entries, but still dedups.

    Mutations: (a) keep the inherited entries when POLICY_REFRESH_INTERVAL
    <= 0 — the boot sync is then the ONLY pass-originated sync this process
    ever runs, so a source that failed transiently during the pre-fork preload
    (whose entry survives reset_caches on purpose) would never be attempted
    again; (b) "fix" that by passing honor_backoff=False instead — that also
    switches off the within-pass duplicate collapse for the whole boot pass,
    so a dead repo shared by 56 scopes costs 56 clone attempts at boot.
    """
    seen: list[tuple[bool, dict[str, SourceBackoff]]] = []

    async def _record(
        _self: ScopesPolicyWatcherTask,
        _only_poll_updates: bool,  # noqa: FBT001  # _SyncPassQueue passes both flags by position
        honor_backoff: bool,  # noqa: FBT001  # _SyncPassQueue passes both flags by position
    ) -> None:
        seen.append((honor_backoff, dict(GitPolicyFetcher.source_backoff)))

    monkeypatch.setattr(ScopesPolicyWatcherTask, "_run_pass", _record)

    async def _base_start(_self: BasePolicyWatcherTask) -> None:
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _base_start)
    monkeypatch.setattr(
        ScopesPolicyWatcherTask, "_periodic_polling", lambda _self: asyncio.sleep(0)
    )

    class _Notifier:
        def gen_subscriber_id(self) -> str:
            return "sub"

        async def subscribe(self, *_args: object, **_kwargs: object) -> None:
            return None

    class _Endpoint:
        notifier = _Notifier()
        broadcaster = None

    def _task() -> ScopesPolicyWatcherTask:
        t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
        t._pubsub_endpoint = cast("PubSubEndpoint", _Endpoint())
        t._purger = cast("LeaderScopePurger", type("P", (), {"handle": None})())
        t._tasks = []
        t._should_stop = None
        t._orphans = cast("OrphanCloneSweeper", _NoSweep())
        t._passes = _SyncPassQueue(t._run_pass)
        return t

    inherited = SourceBackoff(
        consecutive_failures=1, next_attempt_at=time.monotonic() + 600, last_error="x"
    )

    # No periodic pass: inherited entries are dropped, honouring stays on.
    GitPolicyFetcher.source_backoff["preload-failed"] = inherited
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    t = _task()
    await ScopesPolicyWatcherTask.start(t)
    await asyncio.gather(*t._tasks)
    assert seen == [(True, {})], seen

    # A periodic pass follows: inherited entries are kept.
    seen.clear()
    GitPolicyFetcher.source_backoff["preload-failed"] = inherited
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 60)
    t = _task()
    await ScopesPolicyWatcherTask.start(t)
    await asyncio.gather(*t._tasks)
    assert seen[0][0] is True
    assert "preload-failed" in seen[0][1]


@pytest.mark.asyncio
async def test_a_liveness_skip_is_not_a_source_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: record a failure when the liveness probe says the scope is gone.

    That skip returns before ``_clone()`` and says nothing about the remote; recording it would back
    off a source a re-created scope will need immediately.
    """
    calls = _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: never reached"))

    async def _dead() -> bool:
        return False

    fetcher = GitPolicyFetcher(
        base_dir=tmp_path,
        scope_id="s1",
        source=_source("https://git/backoff.git"),
        liveness_probe=_dead,
    )
    await fetcher.fetch_and_notify_on_changes()
    assert calls == []
    assert fetcher._source_id not in GitPolicyFetcher.source_backoff


@pytest.mark.asyncio
async def test_a_pass_that_does_not_fetch_leaves_the_entry_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that does not fetch leaves the backoff entry alone.

    Mutation: clear the entry whenever ``fetch_and_notify_on_changes``
    finds a repo, even when ``_should_fetch`` says no. No remote contact took
    place, so nothing has been learned about the remote; clearing would reset
    a dead source's history every time a hinted-hash sync short-circuits.
    """
    fetcher = _fetcher(tmp_path)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=2, next_attempt_at=time.monotonic() - 1, last_error="x"
    )

    class _Repo:
        remotes: ClassVar[dict[str, object]] = {}

        def lookup_reference(self, name: str) -> str:  # the branch is in the clone
            return name

    monkeypatch.setattr(fetcher, "_discover_repository", lambda _path: True)
    monkeypatch.setattr(fetcher, "_get_valid_repo", _Repo)

    async def _no_fetch(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(fetcher, "_should_fetch", _no_fetch)

    async def _no_notify(_repo: object) -> None:
        return None

    monkeypatch.setattr(fetcher, "_notify_on_changes", _no_notify)

    await fetcher.fetch_and_notify_on_changes(honor_backoff=True)
    assert GitPolicyFetcher.source_backoff[fetcher._source_id].consecutive_failures == 2


def test_forgetting_a_source_re_emits_the_gauge(tmp_path: Path, emitted: _Emitted) -> None:
    """Mutation: ``forget_source_backoff`` pops without emitting.

    The gauge is then stale until the next transition or pass boundary — a deleted scope's source
    keeps being reported as skipped.
    """
    fetcher = _fetcher(tmp_path)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=1, next_attempt_at=time.monotonic() + 600, last_error="x"
    )
    before = len(emitted["gauge"])
    GitPolicyFetcher.forget_source_backoff(fetcher._source_id)
    gauges = [
        c for c in emitted["gauge"][before:] if c[0] == "opal_server.scopes.sources_in_backoff"
    ]
    assert gauges
    assert gauges[-1][1] == 0


def test_purge_forgets_the_backoff_even_while_a_git_op_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: gate ``purge_local_memory``'s forget on ``git_op_in_flight`` like ``forget_repo``.

    The backoff entry holds no handle a lingering pool thread could be reading, so the in-flight
    guard does not apply — and a source purged mid-zombie would otherwise keep its entry (and its
    gauge count) for the life of the process.
    """
    fetcher = _fetcher(tmp_path)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=1, next_attempt_at=time.monotonic() + 600, last_error="x"
    )
    monkeypatch.setattr("opal_server.scopes.purge.git_op_in_flight", lambda _sid: True)
    purge_local_memory(fetcher._source_id, str(fetcher._repo_path))
    assert fetcher._source_id not in GitPolicyFetcher.source_backoff


def test_the_gauge_reads_zero_while_the_kill_switch_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """Mutation: emit the live count regardless of the kill switch.

    With the key at 0 nothing is skipped, but entries recorded earlier still have a future
    ``next_attempt_at`` — and the per-pass emission would then report "N sources in backoff" every
    pass while the feature is off.
    """
    fetcher = _fetcher(tmp_path)
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=1, next_attempt_at=time.monotonic() + 600, last_error="x"
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.0)
    gf._emit_sources_in_backoff()
    gauges = [c for c in emitted["gauge"] if c[0] == "opal_server.scopes.sources_in_backoff"]
    assert gauges
    assert gauges[-1][1] == 0


@pytest.mark.asyncio
async def test_crossing_a_day_of_backoff_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: drop the abandoned-threshold WARNING.

    Uncapped, a source's delay passes a day after ~11 doublings from 60s and from then on it is, for
    practical purposes, abandoned until a restart or an explicit refresh — the one later moment an
    operator should hear about, exactly once.
    """
    fetcher = _fetcher(tmp_path)
    _fail_git_ops_with(monkeypatch, GitCliError(128, "fatal: dead"))
    # Seed just below the day boundary: n=11 -> 60 * 2**10 = 61,440s < 86,400
    # < 122,880s = n=12. Three more failures: 11 (no), 12 (crosses), 13 (no).
    GitPolicyFetcher.source_backoff[fetcher._source_id] = SourceBackoff(
        consecutive_failures=10, next_attempt_at=time.monotonic() - 1, last_error="x"
    )
    records, sink = _capture_logs("WARNING")
    try:
        for _ in range(3):
            await fetcher.fetch_and_notify_on_changes()
    finally:
        logger.remove(sink)
    warns = [r for r in records if "Backing off" in r]
    assert len(warns) == 1, warns
    assert "12 consecutive" in warns[0], warns
