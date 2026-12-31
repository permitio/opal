"""The scopes leader's heartbeat and the per-repository fetch metrics it sends.

The heartbeat file says the leader's event loop still turns, for
/healthz/live and /healthz/started on every worker of the pod; it is
held only by a git command-line op still awaited well past the point
where it should have stopped git. The fetch metrics carry what the old
FETCH_HEAD probe scripts measured, as gauges for monitors instead of a
restart.
"""

import asyncio
import datetime as dt
import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Never, cast

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli, health
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import OnGone
from opal_server.git_fetcher import GitPolicyFetcher, cli_ops_past_bound, run_git_cli_op
from opal_server.health import (
    HEARTBEAT_FILE_NAME,
    LeaderHeartbeat,
    emit_repo_fetch_metrics,
)
from opal_server.scopes.service import ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask, _SyncPassQueue
from opal_server.tests.git_clone import ManualClock
from opal_server.tests.scope_policy_clone_wait_test import until

_URL = "https://git.example.com/org/policy.git"

# Each gauge sent: its name, value and tags.
_Sent = list[tuple[str, float, dict[str, str] | None]]


@pytest.fixture(autouse=True)
def base(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    caches = (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
        GitPolicyFetcher.source_backoff,
        GitPolicyFetcher.pending_branches,
        GitPolicyFetcher.branch_attempts,
        GitPolicyFetcher.fetch_failures,
    )
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> _Sent:
    """Every gauge sent, as (name, value, tags)."""
    sent: _Sent = []
    monkeypatch.setattr(
        metrics,
        "gauge",
        lambda name, value, tags=None: sent.append((name, value, tags)),
    )
    return sent


@pytest.fixture
def wall(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The time of day the health module reads; it stands still until the test moves it."""
    clock = ManualClock()
    monkeypatch.setattr(health, "time", SimpleNamespace(time=clock))
    return clock


def _gauges(sent: _Sent, name: str) -> list[tuple[float, dict[str, str] | None]]:
    return [(value, tags) for metric, value, tags in sent if metric == name]


def _repo_tags(tags: dict[str, str] | None) -> dict[str, str]:
    """The tags of a repository's gauge, which it always sends with them."""
    assert tags is not None, "a repository's gauge was sent with no tags"
    return tags


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every line the health module logs, as (level, message)."""
    seen: list[tuple[str, str]] = []
    for level in ("info", "warning", "debug"):
        monkeypatch.setattr(
            health.logger,
            level,
            lambda message, *_a, _level=level, **_k: seen.append((_level, message)),
        )
    return seen


def _read(base: Path) -> dict[str, Any]:
    return json.loads((base / HEARTBEAT_FILE_NAME).read_text())


def _source(url: str = _URL, branch: str = "main") -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch=branch, auth=NoAuthData(auth_type="none")
    )


def _clone(base: Path, source_id: str, fetch_head_age: float | None = None) -> Path:
    git_dir = GitPolicyFetcher.base_dir(base) / source_id / ".git"
    git_dir.mkdir(parents=True)
    if fetch_head_age is not None:
        fetch_head = git_dir / "FETCH_HEAD"
        fetch_head.write_text("")
        stamp = health.time.time() - fetch_head_age
        os.utime(fetch_head, (stamp, stamp))
    return git_dir


# --- the heartbeat file -------------------------------------------------------


def test_a_beat_writes_the_heartbeat_in_base_dir(base: Path) -> None:
    before = time.time()
    LeaderHeartbeat().beat(0)
    beat = _read(base)
    assert beat == {
        "pid": os.getpid(),
        "at": beat["at"],
        "last_attempt_at": None,
        "last_attempt": None,
    }
    assert before <= beat["at"] <= time.time()
    assert sorted(p.name for p in base.iterdir()) == [HEARTBEAT_FILE_NAME]


def test_the_next_beat_carries_the_last_attempt(base: Path) -> None:
    heartbeat = LeaderHeartbeat()
    heartbeat.note_attempt(ok=False)
    heartbeat.beat(1)
    first = _read(base)
    assert first["last_attempt"] == "failed"
    assert first["last_attempt_at"] <= first["at"]
    heartbeat.note_attempt(ok=True)
    heartbeat.beat(2)
    assert _read(base)["last_attempt"] == "ok"


def test_a_beat_creates_base_dir(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base / "new" / "dir"))
    LeaderHeartbeat().beat(1)
    assert _read(base / "new" / "dir")["pid"] == os.getpid()


def test_a_beat_that_cannot_write_warns_once_then_recovers(
    base: Path, monkeypatch: pytest.MonkeyPatch, logs: list[tuple[str, str]]
) -> None:
    blocked = base / "blocked"
    blocked.write_text("a file where BASE_DIR should be")
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(blocked))
    heartbeat = LeaderHeartbeat()
    for tick in (1, 2, 4):
        heartbeat.beat(tick)
    warnings = [m for level, m in logs if level == "warning"]
    assert len(warnings) == 1, logs
    assert "/healthz/live" in warnings[0]

    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base))
    heartbeat.beat(5)
    assert _read(base)["pid"] == os.getpid()
    assert any(level == "info" and "heartbeat" in m for level, m in logs), logs
    heartbeat.beat(7)
    assert [m for level, m in logs if level == "warning"] == warnings


def _no_space(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> Never:
    raise OSError(28, "No space left on device")


def test_a_failed_write_leaves_no_temporary_file(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health.os, "replace", _no_space)
    LeaderHeartbeat().beat(1)
    assert list(base.iterdir()) == []


def test_a_beat_that_cannot_write_sets_the_time_of_the_heartbeat_that_is_there(
    base: Path,
    wall: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    logs: list[tuple[str, str]],
) -> None:
    """One WARNING says so, and another one when that fails as well."""
    heartbeat = LeaderHeartbeat()
    heartbeat.beat(1)
    written = _read(base)
    monkeypatch.setattr(health.os, "replace", _no_space)
    for _ in range(2):
        wall.now += 100
        heartbeat.beat(1)

    path = base / HEARTBEAT_FILE_NAME
    assert _read(base) == written
    assert path.stat().st_mtime == pytest.approx(wall.now, rel=0, abs=0.001)
    assert [p.name for p in base.iterdir()] == [HEARTBEAT_FILE_NAME]
    assert len([m for level, m in logs if level == "warning"]) == 1, logs

    path.unlink()
    for _ in range(2):
        heartbeat.beat(1)
    assert len([m for level, m in logs if level == "warning"]) == 2, logs


def test_each_beat_sends_the_leader_gauge_and_every_third_the_fetch_metrics(
    sink: _Sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted: list[Path] = []
    monkeypatch.setattr(health, "emit_repo_fetch_metrics", emitted.append)
    heartbeat = LeaderHeartbeat()
    for tick in range(7):
        heartbeat.beat(tick)
    assert _gauges(sink, "opal_server.scopes.leader") == [(1, None)] * 7
    assert len(emitted) == 3


def test_the_fetch_metrics_failing_does_not_stop_the_heartbeat(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(_base_dir: Path) -> Never:
        msg = "cannot list the clones"
        raise RuntimeError(msg)

    monkeypatch.setattr(health, "emit_repo_fetch_metrics", _broken)
    LeaderHeartbeat().beat(0)
    assert _read(base)["pid"] == os.getpid()


_SINCE = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


def test_a_beat_says_that_policy_updates_are_degraded_for_as_long_as_they_are(
    base: Path, logs: list[tuple[str, str]]
) -> None:
    """One line is logged as that begins, and one as it ends."""
    failing: dict[str, dt.datetime] = {}
    heartbeat = LeaderHeartbeat()
    heartbeat.follow_updates(lambda: failing)
    heartbeat.beat(1)
    assert "policy_updates" not in _read(base)

    for number, source_id in ((2, "a-0"), (4, "b-0")):
        failing[source_id] = _SINCE
        heartbeat.beat(number)
        assert _read(base)["policy_updates"] == "degraded"
    failing.clear()
    heartbeat.beat(5)
    assert "policy_updates" not in _read(base)

    assert [level for level, message in logs if "degraded" in message] == ["warning", "info"]


def test_every_third_beat_sends_whether_policy_updates_are_degraded(sink: _Sent) -> None:
    """Not where no repository is required: a 0 would say that somebody looks."""
    failing: dict[str, dt.datetime] = {}
    following = LeaderHeartbeat()
    following.follow_updates(lambda: failing)
    for number in range(7):
        if number == 2:
            failing["a-0"] = _SINCE
        following.beat(number)
        LeaderHeartbeat().beat(number)

    name = "opal_server.scopes.policy_updates_degraded"
    assert _gauges(sink, name) == [(0, None), (1, None), (1, None)]


def test_a_beat_is_written_when_the_policy_updates_cannot_be_looked_at(base: Path) -> None:
    """Without it liveness restarts the pod. What the last beat found stands."""
    failing: dict[str, dt.datetime] | None = {"a-0": _SINCE}

    def _look() -> dict[str, dt.datetime]:
        if failing is None:
            msg = "a bug in the look"
            raise RuntimeError(msg)
        return failing

    heartbeat = LeaderHeartbeat()
    heartbeat.follow_updates(_look)
    heartbeat.beat(1)
    (base / HEARTBEAT_FILE_NAME).unlink()
    failing = None
    heartbeat.beat(2)

    assert _read(base)["policy_updates"] == "degraded"


@pytest.mark.asyncio
async def test_run_beats_at_once_then_every_interval(
    base: Path, wall: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    interval = 3600.0
    monkeypatch.setattr(health, "_HEARTBEAT_INTERVAL_SECONDS", interval)
    clock = LoopClock()
    task = asyncio.create_task(LeaderHeartbeat().run())
    try:
        await until((base / HEARTBEAT_FILE_NAME).exists)
        for _ in range(2):
            wall.now += interval
            clock.advance(interval)
            await until(lambda: _read(base)["at"] == wall.now)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_run_goes_on_after_a_beat_that_raises(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interval = 3600.0
    monkeypatch.setattr(health, "_HEARTBEAT_INTERVAL_SECONDS", interval)
    clock = LoopClock()
    heartbeat = LeaderHeartbeat()
    beat = heartbeat.beat
    calls: list[int] = []

    def _first_raises(number: int) -> None:
        calls.append(number)
        if len(calls) == 1:
            msg = "a bug in one beat"
            raise RuntimeError(msg)
        beat(number)

    monkeypatch.setattr(heartbeat, "beat", _first_raises)
    task = asyncio.create_task(heartbeat.run())
    try:
        await until(lambda: calls)
        clock.advance(interval)
        await until((base / HEARTBEAT_FILE_NAME).exists)
        assert _read(base)["pid"] == os.getpid()
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# --- a git command-line op past its bound holds the heartbeat -------------------


class _StuckOp:
    """A git command-line op that returns only when released."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, on_gone: OnGone, on_started: Callable[[], None]) -> None:
        on_started()
        self.started.set()
        try:
            await self.release.wait()
        finally:
            on_gone(True)  # noqa: FBT003  # OnGone takes how the op went positionally


@pytest.fixture
def tight_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bound of just the op's timeout: no kill grace, wait or slack."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(git_fetcher_module, "_CLI_OP_BOUND_SLACK_SECONDS", 0.0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("tight_bound")
async def test_the_heartbeat_stops_while_a_cli_op_is_past_its_bound(
    base: Path, wall: ManualClock, logs: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    heartbeat = LeaderHeartbeat()
    op = _StuckOp()
    running = asyncio.create_task(run_git_cli_op(op, timeout=600, busy_key="stuck-0"))
    try:
        await until(op.started.is_set)
        heartbeat.beat(1)
        within = _read(base)["at"]
        past = time.monotonic() + 601
        monkeypatch.setattr(health, "cli_ops_past_bound", lambda: cli_ops_past_bound(now=past))
        assert cli_ops_past_bound(now=past) == 1
        wall.now += 10
        heartbeat.beat(2)
        heartbeat.beat(4)
        assert _read(base)["at"] == within, "the heartbeat moved past a stuck op"
        held = [m for level, m in logs if level == "warning"]
        assert len(held) == 1, logs
        assert "/healthz/live" in held[0], logs
    finally:
        op.release.set()
        await running
    assert cli_ops_past_bound(now=past) == 0
    heartbeat.beat(5)
    assert _read(base)["at"] > within
    assert any(level == "info" for level, _ in logs), logs


@pytest.mark.asyncio
async def test_the_heartbeat_ticks_through_a_slow_op_within_its_bound(
    base: Path, wall: ManualClock
) -> None:
    heartbeat = LeaderHeartbeat()
    op = _StuckOp()
    running = asyncio.create_task(run_git_cli_op(op, timeout=60, busy_key="slow-0"))
    try:
        await until(op.started.is_set)
        heartbeat.beat(1)
        first = _read(base)["at"]
        wall.now += 10
        heartbeat.beat(2)
        assert _read(base)["at"] > first
    finally:
        op.release.set()
        await running


@pytest.mark.asyncio
async def test_the_bound_is_the_timeout_the_kill_grace_the_kill_wait_and_30s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 5.0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 10.0)
    op = _StuckOp()
    started = time.monotonic()
    running = asyncio.create_task(run_git_cli_op(op, timeout=60, busy_key="b-0"))
    try:
        await until(op.started.is_set)
        bound = 60 + 5 + 10 + 30
        assert cli_ops_past_bound(now=started + bound - 0.5) == 0
        assert cli_ops_past_bound(now=time.monotonic() + bound + 0.5) == 1
    finally:
        op.release.set()
        await running
    assert cli_ops_past_bound(now=time.monotonic() + 10_000) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("op_timeout", [0, -1, float("inf")])
async def test_an_op_with_no_timeout_never_holds_the_heartbeat(op_timeout: float) -> None:
    op = _StuckOp()
    running = asyncio.create_task(run_git_cli_op(op, timeout=op_timeout, busy_key="n-0"))
    try:
        await until(op.started.is_set)
        assert cli_ops_past_bound(now=time.monotonic() + 10**9) == 0
    finally:
        op.release.set()
        await running


@pytest.mark.asyncio
@pytest.mark.usefixtures("tight_bound")
async def test_an_op_that_raises_leaves_the_awaited_ops() -> None:
    async def _fails(on_gone: OnGone, on_started: Callable[[], None]) -> Never:
        on_started()
        on_gone(True)  # noqa: FBT003  # OnGone takes how the op went positionally
        msg = "git failed"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError):
        await run_git_cli_op(_fails, timeout=0.01, busy_key="f-0")
    assert cli_ops_past_bound(now=time.monotonic() + 10**6) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("tight_bound")
async def test_a_cancelled_op_leaves_the_awaited_ops() -> None:
    op = _StuckOp()
    running = asyncio.create_task(run_git_cli_op(op, timeout=0.01, busy_key="c-0"))
    await until(op.started.is_set)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert cli_ops_past_bound(now=time.monotonic() + 10**6) == 0


# --- the fetch metrics --------------------------------------------------------


@pytest.mark.usefixtures("wall")
def test_fetch_age_equals_now_minus_fetch_head_mtime(base: Path, sink: _Sent) -> None:
    old = f"{'a' * 64}-0"
    new = f"{'b' * 64}-2"
    _clone(base, old, fetch_head_age=123)
    _clone(base, new, fetch_head_age=7)
    emit_repo_fetch_metrics(base)
    ages = sorted(
        (_repo_tags(tags)["repo"], _repo_tags(tags)["shard"], value)
        for value, tags in _gauges(sink, "opal_server.scopes.repo_fetch_age_seconds")
    )
    assert ages == [("a" * 12, "0", 123), ("b" * 12, "2", 7)]


def test_a_clone_with_no_fetch_head_sends_no_age_but_its_failures(base: Path, sink: _Sent) -> None:
    source_id = f"{'c' * 64}-0"
    _clone(base, source_id)
    emit_repo_fetch_metrics(base)
    assert _gauges(sink, "opal_server.scopes.repo_fetch_age_seconds") == []
    assert _gauges(sink, "opal_server.scopes.repo_fetch_failures") == [
        (0, {"repo": "c" * 12, "shard": "0"})
    ]


def test_a_fetch_head_from_the_future_reads_as_age_0(base: Path, sink: _Sent) -> None:
    _clone(base, f"{'d' * 64}-0", fetch_head_age=-600)
    emit_repo_fetch_metrics(base)
    assert _gauges(sink, "opal_server.scopes.repo_fetch_age_seconds")[0][0] == 0


def test_only_clone_directories_are_measured(base: Path, sink: _Sent) -> None:
    clones = GitPolicyFetcher.base_dir(base)
    _clone(base, f"{'e' * 64}-0", fetch_head_age=1)
    (clones / ".libgit2-home").mkdir()
    (clones / f".{'e' * 64}-0.lock").write_text("")
    (clones / f".{'e' * 64}-0.known_hosts").write_text("")
    (clones / f"{'f' * 64}-0").write_text("a file named like a clone")
    (clones / f"{'e' * 64}-0.tmp-clone").mkdir()
    emit_repo_fetch_metrics(base)
    repos = {_repo_tags(tags)["repo"] for _, _, tags in sink}
    assert repos == {"e" * 12}


def test_no_clone_directory_sends_nothing(base: Path, sink: _Sent) -> None:
    emit_repo_fetch_metrics(base)
    assert sink == []


def test_a_source_that_never_cloned_still_reports_its_failures(base: Path, sink: _Sent) -> None:
    GitPolicyFetcher.fetch_failures[f"{'9' * 64}-1"] = 4
    emit_repo_fetch_metrics(base)
    assert _gauges(sink, "opal_server.scopes.repo_fetch_failures") == [
        (4, {"repo": "9" * 12, "shard": "1"})
    ]


def test_the_tags_carry_no_url(base: Path, sink: _Sent) -> None:
    fetcher = GitPolicyFetcher(base, "scope", _source("https://u:hunter2@h.example/r.git"))
    fetcher._record_source_failure(TimeoutError("timed out"))
    _clone(base, fetcher._source_id, fetch_head_age=1)
    sink.clear()
    emit_repo_fetch_metrics(base)
    assert len(sink) == 2
    for _, _, sent_tags in sink:
        tags = _repo_tags(sent_tags)
        assert set(tags) == {"repo", "shard"}
        assert all(c in "0123456789abcdef" for c in tags["repo"] + tags["shard"])


@pytest.mark.parametrize("backoff_base", [0.0, 30.0])
def test_fetch_failures_count_with_the_backoff_on_or_off(
    base: Path, sink: _Sent, monkeypatch: pytest.MonkeyPatch, backoff_base: float
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", backoff_base)
    fetcher = GitPolicyFetcher(base, "scope", _source())
    _clone(base, fetcher._source_id, fetch_head_age=1)
    for _ in range(3):
        fetcher._record_source_failure(TimeoutError("timed out"))
    emit_repo_fetch_metrics(base)
    tags = {"repo": fetcher._source_id[:12], "shard": "0"}
    assert _gauges(sink, "opal_server.scopes.repo_fetch_failures") == [(3, tags)]

    fetcher._clear_source_backoff()
    sink.clear()
    emit_repo_fetch_metrics(base)
    assert _gauges(sink, "opal_server.scopes.repo_fetch_failures") == [(0, tags)]


def test_a_purged_source_drops_its_failure_count(base: Path) -> None:
    fetcher = GitPolicyFetcher(base, "scope", _source())
    fetcher._record_source_failure(TimeoutError("timed out"))
    GitPolicyFetcher.forget_source_backoff(fetcher._source_id)
    assert fetcher._source_id not in GitPolicyFetcher.fetch_failures


def test_the_failure_counts_survive_the_pre_fork_reset(base: Path) -> None:
    fetcher = GitPolicyFetcher(base, "scope", _source())
    fetcher._record_source_failure(TimeoutError("timed out"))
    GitPolicyFetcher.reset_caches()
    assert GitPolicyFetcher.fetch_failures == {fetcher._source_id: 1}


@pytest.mark.asyncio
async def test_a_real_failing_clone_is_counted_while_the_heartbeat_ticks(
    base: Path, sink: _Sent, wall: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone git refuses counts one failure, and the heartbeat goes on through it.

    A clone git refuses (no such repository) counts one failure, and the
    heartbeat goes on through it.
    """
    interval = 3600.0
    monkeypatch.setattr(health, "_HEARTBEAT_INTERVAL_SECONDS", interval)
    clock = LoopClock()
    missing = base / "no-such-repo.git"
    fetcher = GitPolicyFetcher(base, "scope", _source(url=missing.as_uri()))
    beating = asyncio.create_task(LeaderHeartbeat().run())
    try:
        await until((base / HEARTBEAT_FILE_NAME).exists)
        for _ in range(2):
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
        wall.now += interval
        clock.advance(interval)
        await until(lambda: _read(base)["at"] == wall.now)
    finally:
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)
    assert GitPolicyFetcher.fetch_failures == {fetcher._source_id: 2}
    sink.clear()
    emit_repo_fetch_metrics(base)
    assert _gauges(sink, "opal_server.scopes.repo_fetch_failures") == [
        (2, {"repo": fetcher._source_id[:12], "shard": "0"})
    ]


# --- the leader task ----------------------------------------------------------


class _Service:
    def __init__(self, *, fail: bool) -> None:
        self._fail = fail

    async def sync_scopes(self, *_args: Any, **_kwargs: Any) -> None:
        if self._fail:
            msg = "the scope store is down"
            raise RuntimeError(msg)

    async def sync_scope(self, *_args: Any, **_kwargs: Any) -> None:
        if self._fail:
            msg = "the scope store is down"
            raise RuntimeError(msg)


def _task(*, fail: bool = False) -> ScopesPolicyWatcherTask:
    task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    task._service = cast(ScopesService, _Service(fail=fail))
    task._passes = _SyncPassQueue(task._run_pass)
    return task


# The topic a scope refresh arrives on, which trigger() does not read.
_WEBHOOK_TOPIC = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC


@pytest.fixture
def heartbeat(monkeypatch: pytest.MonkeyPatch) -> LeaderHeartbeat:
    """The process's heartbeat, fresh for the test."""
    fresh = LeaderHeartbeat()
    monkeypatch.setattr(health, "leader_heartbeat", fresh)
    return fresh


@pytest.mark.asyncio
@pytest.mark.parametrize(("fail", "outcome"), [(False, "ok"), (True, "failed")])
async def test_a_sync_pass_notes_its_attempt(
    base: Path, heartbeat: LeaderHeartbeat, *, fail: bool, outcome: str
) -> None:
    await _task(fail=fail)._passes.request(only_poll_updates=False, honor_backoff=True)
    heartbeat.beat(1)
    assert _read(base)["last_attempt"] == outcome


@pytest.mark.asyncio
async def test_a_scope_refresh_notes_its_attempt(base: Path, heartbeat: LeaderHeartbeat) -> None:
    await _task().trigger(topic=_WEBHOOK_TOPIC, data={"scope_id": "s1"})
    heartbeat.beat(1)
    assert _read(base)["last_attempt"] == "ok"
    with pytest.raises(RuntimeError):
        await _task(fail=True).trigger(topic=_WEBHOOK_TOPIC, data={"scope_id": "s1"})
    heartbeat.beat(2)
    assert _read(base)["last_attempt"] == "failed"


@pytest.mark.asyncio
async def test_an_invalid_refresh_is_no_attempt(base: Path, heartbeat: LeaderHeartbeat) -> None:
    await _task().trigger(topic=_WEBHOOK_TOPIC, data={"no_scope_id": "s1"})
    heartbeat.beat(1)
    assert _read(base)["last_attempt"] is None
