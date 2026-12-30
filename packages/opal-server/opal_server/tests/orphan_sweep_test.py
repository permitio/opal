"""The orphan sweep: the scopes leader removes the clone directories no stored scope uses.

The orphan sweep: the scopes leader removes the clone directories in BASE_DIR's
git_sources that no stored scope uses, two sightings an interval apart, never
more than OPAL_SCOPES_ORPHAN_SWEEP_MAX_SHARE of them, never through a symlink,
and never while a git op, a repack or a delete holds the clone.

The scope store is a fake; the clone tree is real, under tmp_path. Each guard
has a test that fails with that guard alone removed.
"""

import asyncio
import datetime as dt
import errno
import fcntl
import math
import os
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Never, cast, override

import pygit2
import pytest
import redis.exceptions
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import (
    BasePolicyScopeSource,
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    _drop_repack_lock,
    _DueRepack,
    _fetch_mark_name,
    _mark_git_op_done,
    _mark_git_op_started,
    _repacks_due,
    _take_repack_lock,
    reclaim_clone_dir_unless_busy,
    remove_gone_clone_lock_file,
    remove_stale_fetch_marks,
    source_busy,
)
from opal_server.health import HEARTBEAT_FILE_NAME
from opal_server.redis_utils import RedisDB
from opal_server.scopes import orphans, source_changes
from opal_server.scopes.orphans import (
    OrphanCloneSweeper,
    SweepOutcome,
    orphan_sweep_interval,
    orphan_sweep_max_share,
)
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.source_changes import SourceChanges, move_field
from opal_server.tests.scope_policy_clone_wait_test import idle_clock
from opal_server.tests.scope_redis_fake import FakeRedis
from opal_server.tests.scope_repository_all_test import _Redis
from redis.asyncio import Redis

INTERVAL = 60.0
_TOKEN_URL = "https://git.example/org/policy.git"
_OTHER_TOKEN_URL = "https://git.example/org/other.git"


def _scope(scope_id: str, url: str | None = None, branch: str = "main") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url or f"https://git.example/{scope_id}.git",
            branch=branch,
            auth=NoAuthData(auth_type="none"),
        ),
    )


def _token_scope(scope_id: str, token: str, url: str = _TOKEN_URL) -> Scope:
    """A scope whose source carries a token, which has a clone of its own.

    A scope whose source carries a token: each token has a clone of its own
    (OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS), so a rotated token leaves the
    old one used by no scope.
    """
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch="main",
            auth=GitHubTokenAuthData(token=token),
        ),
    )


def _source_id(scope: Scope) -> str:
    return GitPolicyFetcher.source_id(scope.policy)


class FakeStore:
    """A ScopeRepository stand-in over a dict of scopes.

    A ScopeRepository: ids() lists the keys, all() reads the records, get()
    reads one and get_many() several.
    """

    def __init__(self, scopes: Iterable[Scope] = ()) -> None:
        self.scopes: dict[str, Scope] = {s.scope_id: s for s in scopes}
        self.not_returned: set[str] = set()  # all() skips these records
        self.not_listed: set[str] = set()  # ids() skips these keys
        self.error: Exception | None = None
        self.get_error: Exception | None = None
        self.reads: list[str] = []
        self.full_reads = 0  # all() calls

    def put(self, scope: Scope) -> None:
        self.scopes[scope.scope_id] = scope

    def remove(self, scope_id: str) -> None:
        self.scopes.pop(scope_id, None)

    async def ids(self) -> list[str]:
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return sorted(i for i in self.scopes if i not in self.not_listed)

    async def all(self) -> list[Scope]:
        await asyncio.sleep(0)
        self.full_reads += 1
        if self.error is not None:
            raise self.error
        return [s for i, s in self.scopes.items() if i not in self.not_returned]

    async def get(self, scope_id: str) -> Scope:
        await asyncio.sleep(0)
        self.reads.append(scope_id)
        if self.get_error is not None:
            raise self.get_error
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def get_many(self, scope_ids: Sequence[str]) -> dict[str, Scope]:
        await asyncio.sleep(0)
        self.reads.extend(scope_ids)
        if self.get_error is not None:
            raise self.get_error
        return {i: self.scopes[i] for i in scope_ids if i in self.scopes}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ReadTimeout:
    """SCOPES_STORE_READ_TIMEOUT, a minute, which runs out only when a test says so.

    SCOPES_STORE_READ_TIMEOUT, a minute: it runs out when a read that never
    answers calls ``run_out``, and not because the machine was slow.
    """

    _SECONDS = 60.0

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(opal_server_config, "SCOPES_STORE_READ_TIMEOUT", self._SECONDS)
        self._clock = LoopClock()

    async def run_out(self) -> None:
        self._clock.advance(self._SECONDS)
        await asyncio.Event().wait()

    def guard(self) -> asyncio.Timeout:
        """30 s of real time past the one timeout that runs out meanwhile."""
        return asyncio.timeout(self._SECONDS + 30)


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", INTERVAL)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_MAX_SHARE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [])


@pytest.fixture(autouse=True)
def _clean_caches() -> Iterator[None]:
    caches = (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
        GitPolicyFetcher.pending_branches,
        GitPolicyFetcher.branch_attempts,
        GitPolicyFetcher.source_backoff,
        GitPolicyFetcher.fetch_failures,
        _repacks_due,
    )
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    seen: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda name, tags=None: seen.append(("count", name, tags)),
    )
    monkeypatch.setattr(
        metrics,
        "gauge",
        lambda name, value, tags=None: seen.append(("gauge", name, value, tags)),
    )
    return seen


@pytest.fixture
def logs() -> Iterator[list[tuple[str, str]]]:
    lines: list[tuple[str, str]] = []
    sink = logger.add(
        lambda m: lines.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    yield lines
    logger.remove(sink)


@pytest.fixture
def clones(tmp_path: Path) -> Path:
    path = GitPolicyFetcher.base_dir(tmp_path)
    path.mkdir()
    return path


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _make_clone(clones: Path, source_id: str) -> Path:
    path = clones / source_id
    (path / ".git" / "objects" / "pack").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (path / ".git" / "objects" / "pack" / "pack-1.pack").write_bytes(b"x" * 64)
    return path


def _sweeper(
    tmp_path: Path, store: FakeStore | ScopeRepository, clock: Clock, **kwargs: Any
) -> OrphanCloneSweeper:
    return OrphanCloneSweeper(tmp_path, cast(ScopeRepository, store), clock=clock, **kwargs)


def _on_disk(clones: Path) -> set[str]:
    return {e.name for e in os.scandir(clones)}


async def _two_sightings(
    sweeper: OrphanCloneSweeper, clock: Clock
) -> tuple[SweepOutcome, SweepOutcome]:
    first = await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    second = await sweeper.sweep_once(INTERVAL)
    return first, second


def _live_and_orphans(
    clones: Path, live: int, unused: int, prefix: str = "s"
) -> tuple[FakeStore, list[str], list[str]]:
    """``live`` stored scopes with a clone each, and ``unused`` clones of scopes not stored.

    ``live`` stored scopes with a clone each, and ``unused`` clones of
    scopes that are not stored.
    """
    scopes = [_scope(f"{prefix}-live-{i}") for i in range(live)]
    for scope in scopes:
        _make_clone(clones, _source_id(scope))
    orphaned = [_source_id(_scope(f"{prefix}-gone-{i}")) for i in range(unused)]
    for source_id in orphaned:
        _make_clone(clones, source_id)
    return FakeStore(scopes), [_source_id(s) for s in scopes], orphaned


# --- corroboration --------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unused_clone_goes_after_two_sightings_an_interval_apart(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, live, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == "nothing"
    assert first.removed == 0
    assert (first.counted, first.unused, first.waiting) == (2, 1, 1)
    assert second.outcome == "removed"
    assert second.removed == 1
    assert second.waiting == 0
    assert not (clones / orphan).exists()
    assert (clones / live[0]).is_dir()


@pytest.mark.asyncio
async def test_the_clone_a_rotated_token_left_goes_at_the_second_look(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """Tenant-a's token was rotated: its new clone is used, the old one by no scope.

    The first look only sees it; the look an interval later removes it.
    """
    old, new = _token_scope("tenant-a", "t-old"), _token_scope("tenant-a", "t-new")
    other = _token_scope("tenant-b", "t-b")
    old_dir, new_dir, other_dir = (
        _make_clone(clones, _source_id(scope)) for scope in (old, new, other)
    )
    sweeper = _sweeper(tmp_path, FakeStore([new, other]), clock)

    first = await sweeper.sweep_once(INTERVAL)
    assert (first.outcome, first.unused, first.removed, first.waiting) == (
        "nothing",
        1,
        0,
        1,
    )
    assert old_dir.exists()

    clock.advance(INTERVAL)
    second = await sweeper.sweep_once(INTERVAL)

    assert (second.outcome, second.removed) == ("removed", 1)
    assert not old_dir.exists()
    assert new_dir.exists()
    assert other_dir.exists()
    assert _source_id(old) not in GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_a_second_sighting_inside_the_interval_removes_nothing(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL - 0.001)

    outcome = await sweeper.sweep_once(INTERVAL)

    assert outcome.outcome == "nothing"
    assert outcome.removed == 0
    assert (clones / orphan).is_dir()
    clock.advance(0.001)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1


@pytest.mark.asyncio
async def test_a_clone_seen_live_between_sightings_is_kept(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)
    comeback = _scope("comeback")
    path = _make_clone(clones, _source_id(comeback))
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)  # unused: first sighting
    clock.advance(INTERVAL / 2)
    store.put(comeback)
    await sweeper.sweep_once(INTERVAL)  # live again
    store.remove("comeback")
    clock.advance(INTERVAL / 2)

    third = await sweeper.sweep_once(INTERVAL)  # unused again: a first sighting

    assert third.removed == 0
    assert path.is_dir()
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_new_sweeper_starts_over(tmp_path: Path, clones: Path, clock: Clock) -> None:
    """A new sweeper starts over: what the old one saw is gone with it.

    A restart or a new leader: what the old one saw is gone with it, which
    delays a removal and never hastens one.
    """
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)
    clock.advance(INTERVAL)

    outcome = await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)

    assert outcome.removed == 0
    assert (clones / orphan).is_dir()


@pytest.mark.asyncio
async def test_waiting_counts_the_clones_first_seen_less_than_an_interval_ago(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """A look counts as waiting each unused clone it first saw less than an interval before.

    A look counts as waiting each unused clone it first saw less than an
    interval before, whatever the clock reads: here a monotonic clock near 0,
    as a host that just booted has. A clone seen an interval or more after
    its first sighting is due, not waiting.

    Mutation: comparing anything but the time since the first sighting with
    the interval, or counting a clone seen more than an interval later,
    fails here.
    """
    store, _, (first,) = _live_and_orphans(clones, live=3, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    clock.now = 10.0
    looks = [await sweeper.sweep_once(INTERVAL)]
    second = _make_clone(clones, _source_id(_scope("s-gone-later")))
    clock.now = 20.0
    looks.append(await sweeper.sweep_once(INTERVAL))
    for now in (70.0, 90.0):
        clock.now = now
        looks.append(await sweeper.sweep_once(INTERVAL))

    assert [(look.waiting, look.removed) for look in looks] == [
        (1, 0),
        (2, 0),
        (1, 1),
        (0, 1),
    ]
    assert not (clones / first).exists()
    assert not second.exists()


class _SlowStore(FakeStore):
    """A store whose next listing of the keys takes ``slow`` seconds of the test's clock."""

    def __init__(self, scopes: Iterable[Scope], clock: Clock) -> None:
        super().__init__(scopes)
        self._clock = clock
        self.slow = 0.0

    @override
    async def ids(self) -> list[str]:
        self._clock.advance(self.slow)
        self.slow = 0.0
        return await super().ids()


@pytest.mark.parametrize("slow_part", ["the read of the store", "the lock files"])
@pytest.mark.asyncio
async def test_a_first_look_slower_than_the_second_puts_no_removal_off(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch, slow_part: str
) -> None:
    """The interval between two sightings is counted between the starts of their looks.

    The first look takes 5 seconds longer than the second, which starts an
    interval after the first started.

    Mutation: dating the sighting when the store was read, or once the lock
    files are gone, leaves the clone 5 seconds short at the second look.
    """
    live, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    store = _SlowStore(live.scopes.values(), clock)
    sweeper = _sweeper(tmp_path, store, clock)
    if slow_part == "the read of the store":
        store.slow = 5.0
    else:
        _lock_of(clones, _source_id(_scope("long-gone")))
        real = orphans.remove_gone_clone_lock_file

        def slowly(path: str) -> bool:
            clock.advance(5.0)
            return real(path)

        monkeypatch.setattr(orphans, "remove_gone_clone_lock_file", slowly)
    started = clock.now

    first = await sweeper.sweep_once(INTERVAL)
    assert clock.now == started + 5.0
    clock.now = started + INTERVAL
    second = await sweeper.sweep_once(INTERVAL)

    assert (first.removed, first.waiting) == (0, 1)
    assert (second.removed, second.waiting) == (1, 0)
    assert not (clones / orphan).exists()


@pytest.mark.asyncio
async def test_a_failed_removal_of_a_slow_look_is_tried_again_one_interval_later(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait after a failed removal is counted from the start of the look that failed.

    Mutation: counting it from when that look had read the store, 5 seconds
    later, makes the look an interval later pass the clone by.
    """
    live, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    store = _SlowStore(live.scopes.values(), clock)
    sweeper = _sweeper(tmp_path, store, clock)
    started = clock.now
    await sweeper.sweep_once(INTERVAL)
    real = orphans.reclaim_clone_dir_unless_busy

    def failing(path: str) -> bool | None:
        raise PermissionError(errno.EPERM, "Operation not permitted", path)

    monkeypatch.setattr(orphans, "reclaim_clone_dir_unless_busy", failing)
    clock.now = started + INTERVAL
    store.slow = 5.0
    assert (await sweeper.sweep_once(INTERVAL)).failed == 1
    monkeypatch.setattr(orphans, "reclaim_clone_dir_unless_busy", real)
    clock.now = started + 2 * INTERVAL

    assert (await sweeper.sweep_once(INTERVAL)).removed == 1
    assert not (clones / orphan).exists()


@pytest.mark.asyncio
async def test_a_look_is_dated_with_the_start_it_is_given(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """``run`` gives each look the time it waited for, whatever the clock reads by then."""
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    started = clock.now
    clock.advance(1.0)
    await sweeper.sweep_once(INTERVAL, started)

    early = await sweeper.sweep_once(INTERVAL, started + INTERVAL - 0.5)
    assert (early.removed, early.waiting) == (0, 1)
    assert (await sweeper.sweep_once(INTERVAL, started + INTERVAL)).removed == 1
    assert not (clones / orphan).exists()


@pytest.mark.asyncio
async def test_a_stored_scope_not_on_git_uses_no_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """A stored scope whose policy is not on git uses no clone.

    A scope whose policy is not on git has no clone: the look skips it, and
    the orphan beside the live clone still goes. Scope.policy admits only
    GitPolicyScopeSource today; model_construct builds a scope on the base
    source type, as one of a later non-git type would be.
    """
    store, live, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    policy = BasePolicyScopeSource(
        source_type="bundle",
        url="https://bundles.example/p",
        auth=NoAuthData(auth_type="none"),
    )
    store.put(Scope.model_construct(scope_id="s-bundle", policy=policy, data={"entries": []}))
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert (first.counted, first.unused) == (2, 1)
    assert second.removed == 1
    assert not (clones / orphan).exists()
    assert (clones / live[0]).is_dir()


# --- the share guard ------------------------------------------------------------


@pytest.mark.asyncio
async def test_more_unused_than_the_max_share_is_refused(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    sent: list[tuple[object, ...]],
    logs: list[tuple[str, str]],
) -> None:
    store, _, orphaned = _live_and_orphans(clones, live=2, unused=3)
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == second.outcome == "refused"
    assert (second.counted, second.unused, second.removed) == (5, 3, 0)
    assert all((clones / s).is_dir() for s in orphaned)
    assert ("count", "opal_server.scopes.orphan_sweep", {"outcome": "refused"}) in sent
    assert ("gauge", "opal_server.scopes.orphan_clone_dirs", 3, None) in sent
    assert any(level == "WARNING" and "refused" in m for level, m in logs)
    assert any(
        level == "INFO"
        and m.startswith("Orphan sweep: 5 clone dirs, 3 unused, 0 removed, outcome refused")
        for level, m in logs
    )


@pytest.mark.asyncio
async def test_a_share_equal_to_the_max_is_allowed(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, orphaned = _live_and_orphans(clones, live=2, unused=2)
    sweeper = _sweeper(tmp_path, store, clock)

    _, second = await _two_sightings(sweeper, clock)

    assert second.outcome == "removed"
    assert second.removed == 2
    assert not any((clones / s).exists() for s in orphaned)


@pytest.mark.asyncio
async def test_an_empty_store_is_refused(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty store is refused: nothing goes until a person raises the share.

    A wiped store, or a server pointed at another one, looks the same as a
    store whose scopes were all deleted: nothing goes until a person raises
    the share.
    """
    _, live, orphaned = _live_and_orphans(clones, live=2, unused=1)
    sweeper = _sweeper(tmp_path, FakeStore(), clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == second.outcome == "refused"
    assert all((clones / s).is_dir() for s in live + orphaned)

    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_MAX_SHARE", 1.0)
    clock.advance(INTERVAL)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 3
    assert _on_disk(clones) == set()


@pytest.mark.asyncio
async def test_a_refused_sweep_forgets_its_sightings(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)  # first sighting of the orphan
    extra = [_source_id(_scope(f"extra-{i}")) for i in range(2)]
    for source_id in extra:
        _make_clone(clones, source_id)
    clock.advance(INTERVAL / 2)
    assert (await sweeper.sweep_once(INTERVAL)).outcome == "refused"  # 3 of 4 unused
    for source_id in extra:
        shutil.rmtree(clones / source_id)
    clock.advance(INTERVAL / 2)

    after = await sweeper.sweep_once(INTERVAL)

    assert after.outcome == "nothing"
    assert (clones / orphan).is_dir()
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1


@pytest.mark.asyncio
async def test_junk_names_are_not_counted(tmp_path: Path, clones: Path, clock: Clock) -> None:
    """Only real directories named like a clone are counted.

    Only real directories named like a clone are counted, so junk cannot buy
    headroom under the share.
    """
    store, live, orphaned = _live_and_orphans(clones, live=1, unused=2)
    junk = [
        "notaclone",
        "A" * 64 + "-0",  # upper-case hex
        "a" * 63 + "-0",
        "a" * 64 + "-x",
        "a" * 64 + "-0.hung",
        ".libgit2-home",
        f".{live[0]}.clone-1234",
    ]
    for name in junk:
        (clones / name).mkdir()
    (clones / ("b" * 64 + "-0")).write_text("a file, not a directory")
    (clones / f".{live[0]}.lock").write_text("")
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.counted == 3
    assert first.unused == 2
    assert second.outcome == "refused"
    assert all((clones / name).is_dir() for name in junk)
    assert (clones / ("b" * 64 + "-0")).is_file()
    assert all((clones / s).is_dir() for s in orphaned)


@pytest.mark.asyncio
async def test_a_symlink_named_like_a_clone_is_never_removed_or_counted(
    tmp_path: Path, clones: Path, clock: Clock, logs: list[tuple[str, str]]
) -> None:
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)
    target = tmp_path / "elsewhere"
    (target / ".git").mkdir(parents=True)
    (target / "keep-me").write_text("data outside the clones")
    link = clones / _source_id(_scope("linked"))
    link.symlink_to(target, target_is_directory=True)
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.counted == second.counted == 1
    assert second.removed == 0
    assert link.is_symlink()
    assert (target / "keep-me").is_file()
    assert any("symlink" in m for _, m in logs)


def test_the_reclaim_never_follows_a_symlink(tmp_path: Path, clones: Path) -> None:
    """A directory swapped for a symlink after the listing is not removed, nor what it points at."""
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep-me").write_text("data outside the clones")
    link = clones / ("c" * 64 + "-0")
    link.symlink_to(target, target_is_directory=True)

    with pytest.raises(NotADirectoryError):
        reclaim_clone_dir_unless_busy(str(link))

    assert link.is_symlink()
    assert (target / "keep-me").is_file()


@pytest.mark.asyncio
async def test_the_clones_of_required_repos_are_kept(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://git.example/required.git"
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [url])
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)
    (required,) = GitPolicyFetcher.repo_source_ids(url)
    _make_clone(clones, required)
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.unused == second.unused == 0
    assert (clones / required).is_dir()


@pytest.mark.asyncio
async def test_an_earlier_release_s_other_shard_dirs_of_a_repository_go(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """The shard dirs an earlier release made beside a repository's one clone go.

    N1: a repository has one clone (shard 0), so the other shard dirs an
    earlier release made (OPAL_SCOPES_REPO_CLONES_SHARDS above 1) are used by
    no scope.
    """
    scopes = [_scope(f"shard-{i}", url="https://git.example/root.git") for i in range(3)]
    base = GitPolicyFetcher.repo_hash("https://git.example/root.git")
    for index in range(3):
        _make_clone(clones, f"{base}-{index}")
    others = [_scope(f"other-{i}") for i in range(2)]
    for scope in others:
        _make_clone(clones, _source_id(scope))
    sweeper = _sweeper(tmp_path, FakeStore(scopes + others), clock)

    _, second = await _two_sightings(sweeper, clock)

    assert second.removed == 2
    assert _on_disk(clones) >= {f"{base}-0"} | {_source_id(s) for s in others}
    assert not (clones / f"{base}-1").exists()
    assert not (clones / f"{base}-2").exists()


@pytest.mark.asyncio
async def test_the_heartbeat_and_other_base_dir_files_are_never_touched(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, _ = _live_and_orphans(clones, live=1, unused=1)
    heartbeat = tmp_path / HEARTBEAT_FILE_NAME
    heartbeat.write_text('{"pid": 1, "at": 0}')
    home = clones / ".libgit2-home" / ".ssh"
    home.mkdir(parents=True)
    (home / "known_hosts").write_text("host ssh-ed25519 AAAA\n")
    sweeper = _sweeper(tmp_path, store, clock)

    await _two_sightings(sweeper, clock)

    assert heartbeat.read_text() == '{"pid": 1, "at": 0}'
    assert (home / "known_hosts").read_text() == "host ssh-ed25519 AAAA\n"


# --- the store ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_store_error_decides_nothing(
    tmp_path: Path, clones: Path, clock: Clock, sent: list[tuple[object, ...]]
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    store.error = ConnectionError("store down")
    clock.advance(INTERVAL)

    failed = await sweeper.sweep_once(INTERVAL)

    assert failed.outcome == "store_error"
    assert (clones / orphan).is_dir()
    assert failed.counted == 2
    assert (
        "count",
        "opal_server.scopes.orphan_sweep",
        {"outcome": "store_error"},
    ) in sent
    store.error = None
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 0  # sightings were forgotten
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1


@pytest.mark.asyncio
async def test_a_look_counts_nothing_it_did_not_do(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """A look reports 0 for each thing it did not do.

    A look at no clone, and one that a store error stops, report 0 for each
    thing they did not do.
    """
    empty = await _sweeper(tmp_path, FakeStore(), clock).sweep_once(INTERVAL)
    store, _, _ = _live_and_orphans(clones, live=1, unused=1)
    store.error = ConnectionError("store down")
    stopped = await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)

    nothing_done = {
        "counted": 0,
        "unused": 0,
        "removed": 0,
        "failed": 0,
        "busy": 0,
        "used_again": 0,
        "waiting": 0,
        "marks_removed": 0,
        "lock_files_removed": 0,
    }
    assert asdict(empty) == {**nothing_done, "outcome": "nothing"}
    assert asdict(stopped) == {**nothing_done, "outcome": "store_error", "counted": 2}


@pytest.mark.asyncio
async def test_a_record_that_does_not_parse_decides_nothing(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    store.error = ValueError("a scope record does not parse")
    clock.advance(INTERVAL)

    assert (await sweeper.sweep_once(INTERVAL)).outcome == "store_error"
    assert (clones / orphan).is_dir()


@pytest.mark.asyncio
async def test_a_scope_listed_by_key_but_not_returned_stops_the_sweep(
    tmp_path: Path, clones: Path, clock: Clock, sent: list[tuple[object, ...]]
) -> None:
    """A scope listed by key but not returned by all() stops the sweep.

    ids() lists its key, all() does not return its record, and a read of
    it finds it: the listing was incomplete, so nothing is decided.
    """
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)
    hidden = _scope("hidden")
    path = _make_clone(clones, _source_id(hidden))
    store.put(hidden)
    store.not_returned.add("hidden")
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == second.outcome == "store_inconsistent"
    assert path.is_dir()
    assert store.reads == ["hidden", "hidden"]
    assert (
        "count",
        "opal_server.scopes.orphan_sweep",
        {"outcome": "store_inconsistent"},
    ) in sent
    store.not_returned.clear()
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).outcome == "nothing"


@pytest.mark.parametrize("failed", ["the listing", "a listed scope"])
@pytest.mark.asyncio
async def test_a_store_error_is_logged_with_its_message(
    tmp_path: Path, clones: Path, clock: Clock, logs: list[tuple[str, str]], failed: str
) -> None:
    """A store error is logged with its message at every look, and the orphan stays.

    A listing that fails, or a read of a scope listed by key but missing
    from the records, is a store_error at every look, and the orphan stays.

    From redis-py 7.2 on, a Redis error's repr is its kind and class alone
    (``network:ConnectionError``), without the message.
    """
    error = redis.exceptions.ConnectionError("Connection closed by server.")
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    if failed == "the listing":
        store.error = error
    else:
        store.put(_scope("unreadable"))
        store.not_returned.add("unreadable")
        store.get_error = error
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == second.outcome == "store_error"
    assert (clones / orphan).is_dir()
    assert any(
        level == "WARNING"
        and "store_error" in message
        and "ConnectionError: Connection closed by server." in message
        for level, message in logs
    )


@pytest.mark.parametrize("hung", ["ids", "all", "get"])
@pytest.mark.asyncio
async def test_the_look_s_own_read_is_bounded_by_the_store_read_timeout(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    logs: list[tuple[str, str]],
    hung: str,
) -> None:
    """The look's own read of the store is bounded by SCOPES_STORE_READ_TIMEOUT.

    A read that does not end (a slow store: the Redis client's own timeouts
    bound only each connect and each reply) ends the look as a store_error
    once SCOPES_STORE_READ_TIMEOUT runs out, and the next look reads again.
    """
    read_timeout = _ReadTimeout(monkeypatch)
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    if hung == "get":
        store.put(_scope("unreturned"))
        store.not_returned.add("unreturned")
    sweeper = _sweeper(tmp_path, store, clock)
    real = getattr(store, hung)

    async def never_answers(*_args: Any) -> None:
        await read_timeout.run_out()

    monkeypatch.setattr(store, hung, never_answers)

    async with read_timeout.guard():
        outcome = await sweeper.sweep_once(INTERVAL)

    assert outcome.outcome == "store_error"
    assert outcome.counted == 2
    assert (clones / orphan).is_dir()
    assert any(level == "WARNING" and "took more than 60.0s" in message for level, message in logs)
    monkeypatch.setattr(store, hung, real)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).outcome != "store_error"


@pytest.mark.asyncio
async def test_as_many_listed_scopes_as_the_reads_allow_are_each_read(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """Scopes listed by key and missing from the records are read one by one, up to a limit.

    Up to _MAX_LISTING_GAP_READS scopes listed by key and missing from the
    records are read one by one; deleted meanwhile, they count as deleted.
    """
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    gap = {f"deleted-{i}" for i in range(orphans._MAX_LISTING_GAP_READS)}

    class DeletedBetweenReads(FakeStore):
        @override
        async def ids(self) -> list[str]:
            return sorted(set(await super().ids()) | gap)

    racing = DeletedBetweenReads(store.scopes.values())
    sweeper = _sweeper(tmp_path, racing, clock)

    _, second = await _two_sightings(sweeper, clock)

    assert second.outcome == "removed"
    assert not (clones / orphan).exists()
    assert set(racing.reads) == gap


@pytest.mark.asyncio
async def test_many_listed_scopes_not_returned_stop_the_sweep_without_reads(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    for i in range(orphans._MAX_LISTING_GAP_READS + 1):
        store.put(_scope(f"gap-{i}"))
        store.not_returned.add(f"gap-{i}")
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == second.outcome == "store_inconsistent"
    assert store.reads == []
    assert (clones / orphan).is_dir()


@pytest.mark.asyncio
async def test_an_evicted_record_counts_as_deleted_after_two_sightings(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """An evicted record counts as deleted, and its clone goes after two sightings.

    A record gone from the store (evicted, lost in a restore) is listed by
    neither ids() nor all(): its clone goes like a deleted scope's.
    """
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)
    evicted = _scope("evicted")
    path = _make_clone(clones, _source_id(evicted))
    store.put(evicted)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    store.remove("evicted")
    clock.advance(INTERVAL)

    assert (await sweeper.sweep_once(INTERVAL)).removed == 0  # first unused sighting
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_missing_clones_dir_is_nothing_and_an_unreadable_one_decides_nothing(
    tmp_path: Path, clock: Clock, sent: list[tuple[object, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeStore([_scope("live")])
    sweeper = _sweeper(tmp_path, store, clock)
    # no git_sources yet
    assert (await sweeper.sweep_once(INTERVAL)).outcome == "nothing"

    clones = GitPolicyFetcher.base_dir(tmp_path)
    clones.mkdir()
    _make_clone(clones, _source_id(_scope("live")))
    orphan = _make_clone(clones, _source_id(_scope("gone")))
    await sweeper.sweep_once(INTERVAL)
    real_scandir = os.scandir

    def unreadable(
        path: int | str | os.PathLike[str] = ".", *args: Any
    ) -> Iterator[os.DirEntry[str]]:
        if isinstance(path, (str, os.PathLike)) and Path(path) == clones:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_scandir(path, *args)

    monkeypatch.setattr(orphans.os, "scandir", unreadable)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).outcome == "disk_error"
    monkeypatch.setattr(orphans.os, "scandir", real_scandir)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 0  # sightings were forgotten
    assert orphan.is_dir()
    assert (
        "count",
        "opal_server.scopes.orphan_sweep",
        {"outcome": "disk_error"},
    ) in sent


# --- living with live ops -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_busy_lock_source_skips_the_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    held, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with GitPolicyFetcher.lock_source(orphan):
            held.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await held.wait()
    try:
        busy = await sweeper.sweep_once(INTERVAL)
    finally:
        release.set()
        await holder

    assert busy.removed == 0
    assert busy.busy == 1
    assert (clones / orphan).is_dir()
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1


@pytest.mark.asyncio
async def test_a_lock_source_with_a_task_queued_for_it_is_busy() -> None:
    """Released with a task still queued for it, the lock is busy: the queued task takes it next.

    A waiter that was cancelled does not count. (Checked
    on source_busy itself: the look's own awaits let the waiter run.)
    """
    source_id = "1" * 64 + "-0"
    lock = GitPolicyFetcher.repo_locks.setdefault(source_id, asyncio.Lock())
    await lock.acquire()
    waiter = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()  # the waiter is woken, but has not run yet

    assert not lock.locked()
    assert source_busy(source_id)

    await waiter
    cancelled = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    cancelled.cancel()  # its wait is cancelled; it has not run since
    lock.release()

    assert not source_busy(source_id)
    await asyncio.gather(cancelled, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_in_flight_git_op_skips_the_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    _mark_git_op_started(orphan)
    try:
        busy = await sweeper.sweep_once(INTERVAL)
    finally:
        _mark_git_op_done(orphan)

    assert busy.removed == 0
    assert busy.busy == 1
    assert (clones / orphan).is_dir()


@pytest.mark.asyncio
async def test_a_held_repack_lock_skips_the_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    fd = _take_repack_lock(clones)
    assert fd is not None
    try:
        busy = await sweeper.sweep_once(INTERVAL)
    finally:
        _drop_repack_lock(fd)

    assert busy.removed == 0
    assert busy.busy == 1
    assert (clones / orphan).is_dir()
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1


@pytest.mark.asyncio
async def test_while_a_repack_runs_a_look_reads_the_store_for_16_clones_at_most(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """While a repack runs, a look reads the store for 16 clones at most.

    Each clone a look tries to remove costs a read of the whole store under
    its lock_source, and while a repack holds the repack lock, one for every
    clone of the pod, every one of them is refused after that read. The
    clones tried count toward the 16 a look, whatever comes of them, so a
    look reads the store 17 times at most.

    Mutation: counting only the clones removed or failed reads the store
    once for every clone due.
    """
    store, _, _ = _live_and_orphans(clones, live=40, unused=20)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    fd = _take_repack_lock(clones)
    assert fd is not None
    reads = store.full_reads
    try:
        busy = await sweeper.sweep_once(INTERVAL)
    finally:
        _drop_repack_lock(fd)

    assert store.full_reads - reads == 1 + 16
    assert (busy.removed, busy.busy, busy.unused) == (0, 16, 20)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 16
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 4


@pytest.mark.asyncio
async def test_a_clone_this_process_holds_does_not_use_the_budget(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """Kept before any read of the store: a git op of it still runs here.

    Mutation: counting it toward the 16 removes 15.
    """
    store, _, orphaned = _live_and_orphans(clones, live=40, unused=17)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    held = min(orphaned)  # the first due: all were first seen together
    _mark_git_op_started(held)
    try:
        outcome = await sweeper.sweep_once(INTERVAL)
    finally:
        _mark_git_op_done(held)

    assert (outcome.removed, outcome.busy) == (16, 1)
    assert (clones / held).is_dir()


@pytest.mark.asyncio
async def test_a_held_clone_lock_skips_the_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    fd = git_cli.take_clone_lock(clones / orphan)
    assert fd is not None
    try:
        busy = await sweeper.sweep_once(INTERVAL)
    finally:
        git_cli.drop_clone_lock(fd)

    assert busy.removed == 0
    assert busy.busy == 1
    assert (clones / orphan).is_dir()
    assert git_cli.clone_lock_path(clones / orphan).exists()


@pytest.mark.parametrize("which", ["repack", "clone"])
@pytest.mark.asyncio
async def test_a_lock_that_cannot_be_taken_keeps_the_clone_and_backs_off(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    which: str,
    logs: list[tuple[str, str]],
) -> None:
    """A lock that cannot be taken keeps the clone, and the sweep backs off.

    Flock failing (ENOLCK, an NFS mount without local_lock=flock): never
    removed without its locks, with the git command-line fetch on or off.
    """
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    real_flock = fcntl.flock
    clones_ino = (await asyncio.to_thread(clones.stat)).st_ino

    def failing(fd: int, op: int) -> None:
        is_repack = os.fstat(fd).st_ino == clones_ino
        if is_repack == (which == "repack"):
            raise OSError(errno.ENOLCK, "No locks available")
        return real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", failing)

    failed = await sweeper.sweep_once(INTERVAL)

    assert failed.removed == 0
    assert failed.failed == 1
    assert (clones / orphan).is_dir()
    assert any(level == "WARNING" and orphan in m for level, m in logs)
    clock.advance(INTERVAL)
    # retried after one interval
    assert (await sweeper.sweep_once(INTERVAL)).failed == 1
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).failed == 0  # now waits two
    monkeypatch.setattr(fcntl, "flock", real_flock)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 1


@pytest.mark.asyncio
async def test_a_failed_removal_backs_off_doubling_from_the_interval(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    sent: list[tuple[object, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    # The real rmtree, given whatever its caller passed.
    real_rmtree = cast(Callable[..., None], shutil.rmtree)
    attempts: list[float] = []

    def failing(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        if Path(path).name == orphan:
            attempts.append(clock.now)
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", failing)
    for _ in range(16):
        clock.advance(INTERVAL)
        await sweeper.sweep_once(INTERVAL)

    start = attempts[0]
    assert [round((a - start) / INTERVAL) for a in attempts] == [0, 1, 3, 7, 15]
    assert (clones / orphan).is_dir()
    assert ("count", "opal_server.scopes.orphan_clone_remove_failed", None) in sent


@pytest.mark.asyncio
async def test_a_clone_in_backoff_does_not_use_the_budget(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _, (stuck,) = _live_and_orphans(clones, live=20, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    # The real rmtree, given whatever its caller passed.
    real_rmtree = cast(Callable[..., None], shutil.rmtree)

    def failing(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        if Path(path).name == stuck:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", failing)
    clock.advance(INTERVAL)
    # retried after one interval
    assert (await sweeper.sweep_once(INTERVAL)).failed == 1
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).failed == 1  # then after two
    others = [_source_id(_scope(f"other-gone-{i}")) for i in range(16)]
    for source_id in others:
        _make_clone(clones, source_id)
    await sweeper.sweep_once(INTERVAL)  # the others' first sighting
    clock.advance(INTERVAL)

    in_backoff = await sweeper.sweep_once(INTERVAL)

    assert (in_backoff.removed, in_backoff.failed) == (16, 0)
    assert (clones / stuck).is_dir()
    assert not any((clones / s).exists() for s in others)


@pytest.mark.asyncio
async def test_at_most_16_removals_per_sweep_the_longest_unused_first(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, older = _live_and_orphans(clones, live=20, unused=8, prefix="a")
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL / 2)
    newer = [_source_id(_scope(f"b-gone-{i}")) for i in range(12)]
    for source_id in newer:
        _make_clone(clones, source_id)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)

    capped = await sweeper.sweep_once(INTERVAL)

    assert capped.removed == 16
    assert not any((clones / s).exists() for s in older)
    assert sum((clones / s).exists() for s in newer) == 4
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).removed == 4


@pytest.mark.asyncio
async def test_a_clone_removed_by_someone_else_meanwhile_is_not_counted(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _, (_orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    real = git_fetcher_module.reclaim_clone_dir_unless_busy

    def removed_first(path: str) -> bool | None:
        shutil.rmtree(path)  # the DELETE floor of another worker, say
        return real(path)

    monkeypatch.setattr(orphans, "reclaim_clone_dir_unless_busy", removed_first)

    outcome = await sweeper.sweep_once(INTERVAL)

    assert outcome.removed == 0
    assert outcome.failed == 0
    assert outcome.outcome == "nothing"


# --- what goes with a clone, and the caches -------------------------------------


@pytest.mark.asyncio
async def test_hung_markers_clone_dirs_and_lock_file_go_with_the_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """What is the clone's own goes with it.

    The SSH host keys recorded for its host stay: every clone of that
    host shares the record, and removing it would have the next clone
    trust whatever key the host shows.
    """
    store, live, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    host_keys = git_cli.host_key_record(clones, "git.example", 22)
    host_keys.write_text("git.example ssh-ed25519 AAAA\n")

    def beside(source_id: str) -> list[Path]:
        markers = clones / f"{source_id}.hung"
        markers.mkdir()
        (markers / "host-1-0-abcd").write_text("")
        clone_dir = clones / f".{source_id}.clone-x1y2"
        (clone_dir / ".git").mkdir(parents=True)
        lock = git_cli.clone_lock_path(clones / source_id)
        lock.write_text("")
        return [markers, clone_dir, lock]

    orphan_beside = beside(orphan)
    live_beside = beside(live[0])
    sweeper = _sweeper(tmp_path, store, clock)

    await _two_sightings(sweeper, clock)

    assert not (clones / orphan).exists()
    assert not any(p.exists() for p in orphan_beside)
    assert all(p.exists() for p in live_beside)
    assert host_keys.read_text() == "git.example ssh-ed25519 AAAA\n"


@pytest.mark.asyncio
async def test_the_reclaim_drops_this_process_s_caches_of_the_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, live, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    freed: list[str] = []

    class Handle:
        def __init__(self, name: str) -> None:
            self._name = name

        def free(self) -> None:
            freed.append(self._name)

    for source_id in (orphan, live[0]):
        path = str(clones / source_id)
        GitPolicyFetcher.repos[path] = cast(pygit2.Repository, Handle(source_id))
        GitPolicyFetcher.repos_last_fetched[source_id] = cast(dt.datetime, object())
        GitPolicyFetcher.pending_branches[source_id] = {"main": 1}
        GitPolicyFetcher.fetch_failures[source_id] = 3
        _repacks_due[source_id] = _DueRepack(
            source_id=source_id, repo_path=path, scope_id="s", url="u"
        )
    sweeper = _sweeper(tmp_path, store, clock)

    await _two_sightings(sweeper, clock)

    assert freed == [orphan]
    for cache in (
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.pending_branches,
        GitPolicyFetcher.fetch_failures,
        _repacks_due,
    ):
        assert orphan not in cache
        assert live[0] in cache
    assert str(clones / live[0]) in GitPolicyFetcher.repos


@pytest.mark.asyncio
async def test_the_repo_locks_entry_is_popped_on_every_exit(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No repo_locks entry is left for a source no scope uses, whatever the removal's outcome.

    Invariant I4: no repo_locks entry is left for a source no scope uses,
    whether the clone went, was busy in another process, or failed.
    """
    store, _, orphaned = _live_and_orphans(clones, live=3, unused=3)
    _removed, busy, failing = sorted(orphaned)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    # The real rmtree, given whatever its caller passed.
    real_rmtree = cast(Callable[..., None], shutil.rmtree)

    def rmtree(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        if Path(path).name == failing:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    fd = git_cli.take_clone_lock(clones / busy)
    assert fd is not None, "the busy clone's lock was held already"
    clock.advance(INTERVAL)
    try:
        outcome = await sweeper.sweep_once(INTERVAL)
    finally:
        git_cli.drop_clone_lock(fd)

    assert (outcome.removed, outcome.busy, outcome.failed) == (1, 1, 1)
    assert not set(orphaned) & set(GitPolicyFetcher.repo_locks)


@pytest.mark.asyncio
async def test_a_live_sibling_s_lock_entry_survives(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, live, _ = _live_and_orphans(clones, live=1, unused=1)
    lock = GitPolicyFetcher.repo_locks.setdefault(live[0], asyncio.Lock())
    sweeper = _sweeper(tmp_path, store, clock)

    await _two_sightings(sweeper, clock)

    assert GitPolicyFetcher.repo_locks.get(live[0]) is lock


def test_reclaim_says_whether_it_removed_was_busy_or_found_nothing(clones: Path) -> None:
    path = _make_clone(clones, "d" * 64 + "-0")
    fd = git_cli.take_clone_lock(path)
    assert fd is not None, "the clone's lock was held already"
    try:
        assert reclaim_clone_dir_unless_busy(str(path)) is False
    finally:
        git_cli.drop_clone_lock(fd)
    assert path.is_dir()

    assert reclaim_clone_dir_unless_busy(str(path)) is True
    assert not path.exists()
    assert not git_cli.clone_lock_path(path).exists()

    assert reclaim_clone_dir_unless_busy(str(path)) is None
    assert not git_cli.clone_lock_path(path).exists()


def test_a_lock_file_that_cannot_be_unlinked_is_logged_and_the_clone_still_goes(
    clones: Path, monkeypatch: pytest.MonkeyPatch, logs: list[tuple[str, str]]
) -> None:
    path = _make_clone(clones, "e" * 64 + "-0")
    lock = git_cli.clone_lock_path(path)
    real_unlink = Path.unlink

    def unlink(self: Path, *, missing_ok: bool = False) -> None:
        if self == lock:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)

    assert reclaim_clone_dir_unless_busy(str(path)) is True

    assert not path.exists()
    assert lock.exists()
    assert any(level == "WARNING" and str(lock) in m for level, m in logs)


# --- lock files of clones that are gone -------------------------------------------


def _lock_of(clones: Path, source_id: str, record: str = "") -> Path:
    lock = git_cli.clone_lock_path(clones / source_id)
    lock.write_text(record)
    return lock


@pytest.mark.asyncio
async def test_a_look_removes_the_lock_files_of_clones_that_are_gone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """At the first look, with no second sighting: a clone that is gone needs no lock file.

    One whose lock a git op holds, the lock file of a clone that is there, and a name that is no
    clone's stay.

    Mutation: skipping lock files, as the listing of clones does, keeps them
    all; removing one whose lock is held removes it under a running git op.
    """
    store, live, _ = _live_and_orphans(clones, live=1, unused=0)
    live_lock = _lock_of(clones, live[0])
    gone = _lock_of(clones, "a" * 64 + "-0")
    held = _lock_of(clones, "b" * 64 + "-0")
    stray = clones / ".not-a-clone.lock"
    stray.write_text("")
    fd = git_cli.take_clone_lock(clones / ("b" * 64 + "-0"))
    assert fd is not None
    try:
        outcome = await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)
    finally:
        git_cli.drop_clone_lock(fd)

    assert outcome.lock_files_removed == 1
    assert not gone.exists()
    assert held.exists()
    assert live_lock.exists()
    assert stray.exists()
    assert (clones / live[0]).is_dir()


def test_a_lock_file_goes_only_while_its_clone_is_gone(clones: Path) -> None:
    """A lock file goes only while its clone is gone, read again under the lock.

    Read again under the lock: a clone made since the look listed it keeps
    its lock file, and one gone already is not made again.

    Mutation: dropping either check removes a live clone's lock file, or
    leaves an empty one behind.
    """
    path = _make_clone(clones, "9" * 64 + "-0")
    lock = _lock_of(clones, path.name)

    assert remove_gone_clone_lock_file(str(path)) is False
    assert lock.exists()
    shutil.rmtree(path)
    assert remove_gone_clone_lock_file(str(path)) is True
    assert not lock.exists()
    assert remove_gone_clone_lock_file(str(path)) is False
    assert not lock.exists()


@pytest.mark.parametrize("store_state", ["no_clone_left", "store_down"])
@pytest.mark.asyncio
async def test_lock_files_of_clones_that_are_gone_go_whatever_the_store_says(
    tmp_path: Path, clones: Path, clock: Clock, store_state: str
) -> None:
    """Lock files of clones that are gone go, whatever the store says.

    A lock file says nothing about whether a scope uses its clone, and the
    next op on the clone makes a new one: neither a look with no clone left
    nor one the store stops keeps it.
    """
    if store_state == "no_clone_left":
        store = FakeStore()
    else:
        store, _, _ = _live_and_orphans(clones, live=1, unused=1)
        store.error = ConnectionError("store down")
    gone = _lock_of(clones, "a" * 64 + "-0")

    outcome = await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)

    assert outcome.lock_files_removed == 1
    assert not gone.exists()


@pytest.mark.asyncio
async def test_the_lock_file_of_a_source_this_process_holds_stays(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """A sync of this process about to clone it would find the lock taken."""
    source_id = "c" * 64 + "-0"
    lock = _lock_of(clones, source_id)
    sweeper = _sweeper(tmp_path, FakeStore(), clock)
    _mark_git_op_started(source_id)
    try:
        held = await sweeper.sweep_once(INTERVAL)
    finally:
        _mark_git_op_done(source_id)

    assert held.lock_files_removed == 0
    assert lock.exists()
    assert (await sweeper.sweep_once(INTERVAL)).lock_files_removed == 1
    assert not lock.exists()
    assert source_id not in GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_a_dead_op_s_record_goes_once_what_it_left_is_gone(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead op's record goes once what it left beside the clone is gone.

    A lock file recording an op whose process died stays while what it left
    beside the clone stays, and goes with it.

    Mutation: removing it first strands that directory with no record.
    """
    source_id = "d" * 64 + "-0"
    lock = _lock_of(clones, source_id, "4194303\n")
    left = clones / f".{source_id}.clone-dead1"
    (left / ".git").mkdir(parents=True)
    sweeper = _sweeper(tmp_path, FakeStore(), clock)
    real = git_cli.remove_dead_op_leftovers
    monkeypatch.setattr(git_cli, "remove_dead_op_leftovers", lambda _path: False)

    kept = await sweeper.sweep_once(INTERVAL)

    assert kept.lock_files_removed == 0
    assert lock.read_text() == "4194303\n"
    monkeypatch.setattr(git_cli, "remove_dead_op_leftovers", real)
    assert (await sweeper.sweep_once(INTERVAL)).lock_files_removed == 1
    assert not left.exists()
    assert not lock.exists()


# A git op of another process: it holds a clone's lock, its pid recorded in
# the lock file as a running op's is, until it is killed.
_OP_OF_ANOTHER_PROCESS = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from opal_server import git_cli

    fd = git_cli.take_clone_lock(Path(sys.argv[1]))
    assert fd is not None
    git_cli.mark_op_started(fd)
    print("holding", flush=True)
    sys.stdin.read()
    """
)


@pytest.mark.asyncio
async def test_a_clone_being_made_keeps_its_lock_file_while_its_op_runs(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """A clone being made keeps its lock file, its record and its directory while its op runs.

    A clone that a git op of another process is making has no directory at
    its path yet: git clones into one beside it, under the clone's lock. No
    look removes that lock file, its record or that directory while the op
    holds the lock. Once the op's process is gone, the next look removes what
    it left, then the lock file.

    Mutation: removing a lock file of a clone that is gone without taking its
    lock removes it under the running clone.
    """
    scope = _scope("s")
    _make_clone(clones, _source_id(scope))
    path = clones / ("b" * 64 + "-0")
    being_made = path.parent / f".{path.name}.clone-0123456789abcdef"
    (being_made / ".git").mkdir(parents=True)
    lock = git_cli.clone_lock_path(path)
    sweeper = _sweeper(tmp_path, FakeStore([scope]), clock)
    # This Python, on the test's own script; the loop may wait on it.
    op = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-c", _OP_OF_ANOTHER_PROCESS, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert op.stdout is not None
        assert op.stdout.readline() == "holding\n"
        held = [await sweeper.sweep_once(INTERVAL)]
        clock.advance(INTERVAL)
        held.append(await sweeper.sweep_once(INTERVAL))

        assert [outcome.lock_files_removed for outcome in held] == [0, 0]
        assert lock.read_text() == f"{op.pid}\n"
        assert being_made.is_dir()
        assert not path.exists()
    finally:
        op.kill()
        op.communicate()

    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).lock_files_removed == 1
    assert not being_made.exists()
    assert not lock.exists()


@pytest.mark.asyncio
async def test_a_lock_file_that_cannot_be_locked_or_removed_is_logged_and_stays(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    logs: list[tuple[str, str]],
) -> None:
    """A lock file that cannot be locked or removed is logged and stays.

    Flock failing (ENOLCK), or the removal refused: the lock file stays,
    and the look goes on to the clones.
    """
    flocked = _lock_of(clones, "e" * 64 + "-0")
    refused = _lock_of(clones, "f" * 64 + "-0")
    real_flock = fcntl.flock
    flocked_ino = (await asyncio.to_thread(flocked.stat)).st_ino

    def flock(fd: int, op: int) -> None:
        if os.fstat(fd).st_ino == flocked_ino:
            raise OSError(errno.ENOLCK, "No locks available")
        return real_flock(fd, op)

    real_remove = Path.unlink

    def remove(self: Path, *, missing_ok: bool = False) -> None:
        if self == refused:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_remove(self, missing_ok=missing_ok)

    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(Path, "unlink", remove)
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)

    outcome = await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)

    assert outcome.lock_files_removed == 0
    assert outcome.counted == 1
    assert flocked.exists()
    assert refused.exists()
    for lock in (flocked, refused):
        assert any(level == "WARNING" and str(lock) in m for level, m in logs)


# --- fetch marks ----------------------------------------------------------------


def _marks(clone: Path) -> Path:
    marks = clone / ".git" / "opal-fetched"
    marks.mkdir(exist_ok=True)
    return marks


def _mark(marks: Path, name: str, mtime: float) -> Path:
    path = marks / name
    path.write_text("")
    os.utime(path, (mtime, mtime))
    return path


@pytest.mark.asyncio
async def test_stale_fetch_marks_go_and_the_others_stay(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """G3a's marks: one file per branch ever fetched.

    The sweep removes the marks of branches no stored scope of the clone
    tracks, dated before it read the store; a fetch that started after
    that may be for a scope the read missed.
    """
    url = "https://git.example/shared.git"
    scopes = [_scope("a", url=url, branch="main"), _scope("b", url=url, branch="dev")]
    clone = _make_clone(clones, _source_id(scopes[0]))
    marks = _marks(clone)
    listed_at = 5_000_000.0
    old = listed_at - 100
    kept = [
        _mark(marks, _fetch_mark_name("main"), old),
        _mark(marks, _fetch_mark_name("dev"), old),
        _mark(marks, "ALL", old),
        _mark(marks, "FAILED", old),
        _mark(marks, f".{_fetch_mark_name('gone')}.ab12cd34", old),  # a temp name
        _mark(marks, "README", old),
        _mark(marks, _fetch_mark_name("brand-new"), listed_at),
    ]
    gone = [_mark(marks, _fetch_mark_name(f"deleted-{i}"), old) for i in range(3)]
    sweeper = _sweeper(tmp_path, FakeStore(scopes), clock, wall_clock=lambda: listed_at)

    outcome = await sweeper.sweep_once(INTERVAL)

    assert outcome.marks_removed == 3
    assert all(p.exists() for p in kept)
    assert not any(p.exists() for p in gone)


@pytest.mark.asyncio
async def test_fetch_marks_of_a_busy_clone_are_left(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    scope = _scope("a")
    clone = _make_clone(clones, _source_id(scope))
    stale = _mark(_marks(clone), _fetch_mark_name("gone"), 1.0)
    sweeper = _sweeper(tmp_path, FakeStore([scope]), clock)
    _mark_git_op_started(_source_id(scope))
    try:
        busy = await sweeper.sweep_once(INTERVAL)
    finally:
        _mark_git_op_done(_source_id(scope))
    assert busy.marks_removed == 0
    assert stale.exists()

    held, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with GitPolicyFetcher.lock_source(_source_id(scope)):
            held.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await held.wait()
    try:
        locked = await sweeper.sweep_once(INTERVAL)
    finally:
        release.set()
        await holder
    assert locked.marks_removed == 0
    assert stale.exists()
    GitPolicyFetcher.repo_locks.clear()  # the holder's

    assert (await sweeper.sweep_once(INTERVAL)).marks_removed == 1
    assert _source_id(scope) not in GitPolicyFetcher.repo_locks  # none minted


@pytest.mark.asyncio
async def test_no_fetch_mark_goes_when_the_sweep_decides_nothing(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    scope = _scope("a")
    clone = _make_clone(clones, _source_id(scope))
    stale = _mark(_marks(clone), _fetch_mark_name("gone"), 1.0)
    for i in range(2):
        _make_clone(clones, _source_id(_scope(f"gone-{i}")))
    sweeper = _sweeper(tmp_path, FakeStore([scope]), clock)

    assert (await sweeper.sweep_once(INTERVAL)).outcome == "refused"
    assert stale.exists()


def test_failed_marks_and_dead_temp_files_go_with_the_branch_marks(clones: Path) -> None:
    """Failed marks and dead temp files go with the marks of untracked branches.

    A narrow fetch that failed at the remote writes <hash>.failed for each
    branch it asked for, and a mark writer that died leaves its temp file:
    the sweep removes those of untracked branches, and every temp file older
    than a minute at its read of the store, tracked or not. A tracked
    branch's marks stay.

    Mutation: matching only <hash> names keeps the failed marks and the temp
    files.
    """
    clone = _make_clone(clones, "f" * 64 + "-2")
    marks = _marks(clone)
    read_at = time.time() + 3600
    old = time.time() - 10
    main = _fetch_mark_name("main")
    gone = [
        _mark(marks, f"{_fetch_mark_name('gone')}.failed", old),
        _mark(marks, f".{_fetch_mark_name('gone')}.ab12cd34", old),
        _mark(marks, f".{main}.failed.ab12cd34", old),
        _mark(marks, ".ALL.ab12cd34", old),
    ]
    kept = [
        _mark(marks, main, old),
        _mark(marks, f"{main}.failed", old),
        _mark(marks, "ALL", old),
        _mark(marks, "FAILED", old),
        _mark(marks, f"{_fetch_mark_name('gone')}.other", old),
        _mark(marks, ".README", old),
        _mark(marks, f"{_fetch_mark_name('fresh')}.failed", read_at + 1),
    ]

    assert remove_stale_fetch_marks(clone, {"main"}, read_at) == len(gone)
    assert [p.name for p in gone if p.exists()] == []
    assert [p.name for p in kept if not p.exists()] == []


def test_a_live_mark_writer_s_temp_file_is_left(clones: Path) -> None:
    """A temp file made less than a minute before the sweep read the store is left.

    A temp file made less than a minute before the sweep read the store may
    be a live writer's, about to be renamed into place.
    """
    clone = _make_clone(clones, "f" * 64 + "-3")
    temp = _mark(_marks(clone), f".{_fetch_mark_name('gone')}.ab12cd34", 1.0)
    made = temp.stat().st_ctime

    assert remove_stale_fetch_marks(clone, set(), made + 59) == 0
    assert temp.exists()


def test_fetch_marks_through_a_symlink_are_left(tmp_path: Path, clones: Path) -> None:
    clone = _make_clone(clones, "f" * 64 + "-0")
    outside = tmp_path / "outside"
    outside.mkdir()
    stale = _mark(outside, _fetch_mark_name("gone"), 1.0)
    (clone / ".git" / "opal-fetched").symlink_to(outside, target_is_directory=True)

    assert remove_stale_fetch_marks(clone, set(), 1e12) == 0
    assert stale.exists()


def test_a_mark_s_name_on_what_is_not_a_file_is_left(tmp_path: Path, clones: Path) -> None:
    """A directory, or a symlink to a file elsewhere, named like a stale mark is not a mark."""
    clone = _make_clone(clones, "f" * 64 + "-4")
    marks = _marks(clone)
    outside = _mark(tmp_path, "outside", 1.0)
    linked = marks / _fetch_mark_name("linked")
    linked.symlink_to(outside)
    directory = marks / _fetch_mark_name("directory")
    directory.mkdir()
    os.utime(directory, (1.0, 1.0))

    assert remove_stale_fetch_marks(clone, set(), 1e12) == 0
    assert linked.is_symlink()
    assert directory.is_dir()
    assert outside.exists()


def test_no_marks_directory_removes_nothing(clones: Path) -> None:
    clone = _make_clone(clones, "f" * 64 + "-1")
    assert remove_stale_fetch_marks(clone, {"main"}, 1e12) == 0


# --- metrics, the heartbeat line, the settings, the task ------------------------


@pytest.mark.asyncio
async def test_a_look_forgets_when_the_filters_of_scopes_gone_for_a_week_changed(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """A scope that only one of the two listings has is a stored one."""
    store, _, _ = _live_and_orphans(clones, live=3, unused=0)
    store.not_listed = {"s-live-0"}
    redis = FakeRedis()
    sweeper = _sweeper(tmp_path, store, clock, source_changes=SourceChanges(redis.db()))
    long_ago = b"1000"
    times = redis.hashes[source_changes._FILTERS_KEY] = {
        b"s-live-0": long_ago,
        b"s-live-1": long_ago,
        b"s-gone": long_ago,
    }

    assert (await sweeper.sweep_once(INTERVAL)).outcome == "nothing"

    assert times == {b"s-live-0": long_ago, b"s-live-1": long_ago}


@pytest.mark.asyncio
async def test_a_look_forgets_the_moves_to_places_no_stored_scope_is_on(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """Fails when the sweep makes the fields of the stored scopes otherwise than a PUT does."""
    store, _, _ = _live_and_orphans(clones, live=2, unused=0)
    redis = FakeRedis()
    sweeper = _sweeper(tmp_path, store, clock, source_changes=SourceChanges(redis.db()))
    scope = store.scopes["s-live-0"]
    source_id = GitPolicyFetcher.source_id(scope.policy)

    def field(scope_id: str, branch: str) -> bytes:
        return move_field(scope_id, source_id, branch).encode()

    there = field(scope.scope_id, scope.policy.branch)
    moves = redis.hashes[source_changes._MOVES_KEY] = {
        there: b"1000",
        field(scope.scope_id, "a-branch-it-left"): b"1000",
        field("s-gone", scope.policy.branch): b"1000",
    }

    assert (await sweeper.sweep_once(INTERVAL)).outcome == "nothing"

    assert moves == {there: b"1000"}


@pytest.mark.asyncio
async def test_a_look_that_decides_nothing_forgets_no_time_of_a_change(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """An emptied store lists no scope: their times would all go."""
    _live_and_orphans(clones, live=0, unused=3)
    redis = FakeRedis()
    sweeper = _sweeper(tmp_path, FakeStore(), clock, source_changes=SourceChanges(redis.db()))
    times = redis.hashes[source_changes._FILTERS_KEY] = {b"s-gone-0": b"1000"}

    assert (await sweeper.sweep_once(INTERVAL)).outcome == "refused"

    assert times == {b"s-gone-0": b"1000"}


@pytest.mark.asyncio
async def test_a_look_that_cannot_forget_the_times_of_changes_still_removes_the_clones(
    tmp_path: Path, clones: Path, clock: Clock, logs: list[tuple[str, str]]
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    redis = FakeRedis()
    redis.hash_error = ConnectionError("Redis is away")
    sweeper = _sweeper(tmp_path, store, clock, source_changes=SourceChanges(redis.db()))

    _, second = await _two_sightings(sweeper, clock)

    assert second.outcome == "removed"
    assert not (clones / orphan).exists()
    about = "Orphan sweep: could not remove the times of the changes of scopes that are gone"
    assert [level for level, line in logs if line.startswith(about)] == ["WARNING"] * 2


@pytest.mark.asyncio
async def test_metrics_and_the_heartbeat_line_name_the_outcome(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    sent: list[tuple[object, ...]],
    logs: list[tuple[str, str]],
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)

    await _two_sightings(sweeper, clock)

    assert sent.count(("count", "opal_server.scopes.orphan_sweep", {"outcome": "nothing"})) == 1
    assert sent.count(("count", "opal_server.scopes.orphan_sweep", {"outcome": "removed"})) == 1
    assert sent.count(("count", "opal_server.scopes.orphan_clone_removed", None)) == 1
    assert ("gauge", "opal_server.scopes.orphan_clone_dirs", 1, None) in sent
    heartbeats = [m for level, m in logs if level == "INFO" and m.startswith("Orphan sweep: ")]
    assert heartbeats[0].startswith(
        "Orphan sweep: 2 clone dirs, 1 unused, 0 removed, outcome nothing"
    )
    assert heartbeats[-1].startswith(
        "Orphan sweep: 2 clone dirs, 1 unused, 1 removed, outcome removed"
    )
    assert any(orphan in m and "removed" in m for level, m in logs if level == "INFO")
    assert not any("https://" in m for _, m in logs)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, 0.0),
        (-5.0, 0.0),
        (math.nan, 0.0),
        (math.inf, 0.0),
        (30.0, 30.0),
        ("soon", 0.0),
        (None, 0.0),
    ],
)
def test_the_interval_reads_off_unless_positive_and_finite(
    monkeypatch: pytest.MonkeyPatch, value: object, expected: float
) -> None:
    """A value that is no number reads off too.

    A value that is no number, which only an assignment at runtime can
    give (the environment's is parsed at import), reads off too.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", value)
    assert orphan_sweep_interval() == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.5, 0.5),
        (-1.0, 0.0),
        (2.0, 1.0),
        (math.nan, 0.0),
        (math.inf, 1.0),
        ("half", 0.0),
        (None, 0.0),
    ],
)
def test_the_max_share_is_clamped_and_nan_refuses(
    monkeypatch: pytest.MonkeyPatch, value: object, expected: float
) -> None:
    """A value that is no number refuses as nan does.

    A value that is no number, which only an assignment at runtime can give, refuses as nan does.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_MAX_SHARE", value)
    assert orphan_sweep_max_share() == expected


def test_the_sweep_is_on_by_default_with_half_the_clones_allowed_unused() -> None:
    entries = opal_server_config.entries

    assert entries["SCOPES_ORPHAN_SWEEP_INTERVAL"].default == 600.0
    assert entries["SCOPES_ORPHAN_SWEEP_MAX_SHARE"].default == 0.5


@pytest.mark.asyncio
async def test_the_sweep_looks_once_an_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep looks once an interval, and goes on after a look that fails.

    The first look an interval after the start, then one each interval; a
    look that fails is logged and the sweep goes on.
    """
    loop = asyncio.get_running_loop()
    looks: list[tuple[float, float]] = []
    dated: list[float] = []  # the start each look was given, which dates what it finds
    looked_four_times = asyncio.Event()

    async def _look(interval: float, look_started: float) -> None:
        looks.append((loop.time() - started, interval))
        dated.append(look_started - started)
        if len(looks) == 2:
            msg = "a look that fails"
            raise RuntimeError(msg)
        if len(looks) == 4:
            looked_four_times.set()

    with idle_clock.driving():
        sweeper = OrphanCloneSweeper(tmp_path, cast(ScopeRepository, FakeStore()), clock=loop.time)
        monkeypatch.setattr(sweeper, "sweep_once", _look)
        started = loop.time()
        running = asyncio.ensure_future(sweeper.run())
        try:
            async with asyncio.timeout(10 * INTERVAL):  # of the idle clock
                await looked_four_times.wait()
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    times = [at for at, _ in looks]
    assert times == pytest.approx([INTERVAL * n for n in (1, 2, 3, 4)])
    assert dated == times
    assert {interval for _, interval in looks} == {INTERVAL}


@pytest.mark.asyncio
async def test_run_survives_a_sweep_that_raises(
    tmp_path: Path, logs: list[tuple[str, str]]
) -> None:
    loop = asyncio.get_running_loop()
    calls: list[int] = []

    class Raising(OrphanCloneSweeper):
        @override
        async def sweep_once(self, interval: float, started: float | None = None) -> Never:
            calls.append(1)
            if len(calls) == 1:
                msg = "a bug"
                raise RuntimeError(msg)
            raise asyncio.CancelledError

    # Each interval goes by once nothing else is left to run (the idle clock).
    with idle_clock.driving(), pytest.raises(asyncio.CancelledError):
        await Raising(tmp_path, cast(ScopeRepository, FakeStore()), clock=loop.time).run()

    assert len(calls) == 2
    assert any(level == "ERROR" and "Orphan sweep" in m for level, m in logs)


# --- the store read again before each removal (a scope that came back) ---------


class _Repointing(FakeStore):
    """A store that, once armed, stores scope ``back`` right after all()'s scan passed its key.

    All() returns what its scan read, and, once armed, the scope ``back`` is
    stored (a PUT repointing it onto the orphan clone, or creating it there)
    right after the scan passed its key.
    """

    def __init__(self, scopes: Iterable[Scope], back: Scope) -> None:
        super().__init__(scopes)
        self.back = back
        self.armed = False

    @override
    async def all(self) -> list[Scope]:
        snapshot = await super().all()
        if self.armed:
            self.armed = False
            self.put(self.back)
        return snapshot


@pytest.mark.asyncio
async def test_a_scope_repointed_onto_an_orphan_during_the_look_keeps_it(
    tmp_path: Path, clones: Path, clock: Clock, logs: list[tuple[str, str]]
) -> None:
    live = _scope("live")
    _make_clone(clones, _source_id(live))
    away = _scope("s", url="https://git.example/elsewhere.git")
    back = _scope("s", url="https://git.example/old-home.git")
    path = _make_clone(clones, _source_id(back))
    store = _Repointing([live, away], back)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    store.armed = True

    second = await sweeper.sweep_once(INTERVAL)

    assert second.removed == 0
    assert second.used_again == 1
    assert path.is_dir()
    assert any("used by scope s" in m for _, m in logs)
    clock.advance(INTERVAL)
    assert (await sweeper.sweep_once(INTERVAL)).unused == 0


@pytest.mark.asyncio
async def test_a_scope_stored_on_an_orphan_while_an_earlier_one_goes_keeps_it(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _, orphaned = _live_and_orphans(clones, live=2, unused=2)
    first, second_orphan = sorted(orphaned)
    comeback = next(
        _scope("comeback", url=f"https://git.example/s-gone-{i}.git")
        for i in range(2)
        if _source_id(_scope("x", url=f"https://git.example/s-gone-{i}.git")) == second_orphan
    )
    real = orphans.reclaim_clone_dir_unless_busy
    calls: list[str] = []

    def reclaim(path: str) -> bool | None:
        calls.append(path)
        if len(calls) == 1:
            store.put(comeback)  # while the first rmtree runs
        return real(path)

    monkeypatch.setattr(orphans, "reclaim_clone_dir_unless_busy", reclaim)
    sweeper = _sweeper(tmp_path, store, clock)

    _, outcome = await _two_sightings(sweeper, clock)

    assert calls == [str(clones / first)]
    assert (outcome.removed, outcome.used_again) == (1, 1)
    assert (clones / second_orphan).is_dir()
    assert not (clones / first).exists()


def _write_scope_ref(clone: Path, scope_id: str, *, packed: bool) -> None:
    name = f"scopes/{scope_id}"
    if not pygit2.reference_is_valid_name(f"refs/heads/{name}"):
        name = f"scopes/{scope_id.encode().hex()}"
    if packed:
        with (clone / ".git" / "packed-refs").open("a") as f:
            f.write(f"{'1' * 40} refs/heads/{name}\n")
        return
    ref = clone / ".git" / "refs" / "heads" / name
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text("1" * 40 + "\n")


@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
@pytest.mark.parametrize("scope_id", ["hidden", "hidden one"], ids=["plain", "hex"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("sent")
async def test_a_scope_the_listings_miss_but_the_clone_s_branch_names_stops_the_look(
    tmp_path: Path, clones: Path, clock: Clock, *, packed: bool, scope_id: str
) -> None:
    """A scope the listings miss but the clone's branches name stops the look.

    Listed by neither ids() nor all(), yet stored: a get() of the scope id
    the clone's own branch names finds it, so the listing is incomplete.
    """
    store, _, _ = _live_and_orphans(clones, live=1, unused=0)
    hidden = _scope(scope_id)
    path = _make_clone(clones, _source_id(hidden))
    _write_scope_ref(path, scope_id, packed=packed)
    store.put(hidden)
    store.not_listed.add(scope_id)
    store.not_returned.add(scope_id)
    sweeper = _sweeper(tmp_path, store, clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == "nothing"
    assert second.outcome == "store_inconsistent"
    assert second.removed == 0
    assert path.is_dir()
    assert scope_id in store.reads
    assert not GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_branches_of_scopes_deleted_or_moved_elsewhere_do_not_keep_a_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    live = _scope("live")
    _make_clone(clones, _source_id(live))
    moved = _scope("moved", url="https://git.example/new-home.git")
    _make_clone(clones, _source_id(moved))
    orphan = _make_clone(clones, _source_id(_scope("gone")))
    for scope_id in ("gone", "moved"):
        _write_scope_ref(orphan, scope_id, packed=scope_id == "moved")
    store = FakeStore([live, moved])
    sweeper = _sweeper(tmp_path, store, clock)

    _, second = await _two_sightings(sweeper, clock)

    assert second.removed == 1
    assert not orphan.exists()
    assert store.reads == ["gone"]  # moved's record came with the fresh listing


@pytest.mark.asyncio
async def test_a_clone_whose_branches_name_hundreds_of_deleted_scopes_goes(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone whose branches name hundreds of deleted scopes goes within the read timeout.

    The read before a removal reads the scopes the clone's branches name in
    a few round trips, so a clone with hundreds of branches of deleted
    scopes goes within SCOPES_STORE_READ_TIMEOUT. Scaled down: 800 branches,
    a 1 ms round trip and 0.5s, as thousands of branches against a Redis a
    few ms away run out of the 10s default.

    Mutation: a GET per named scope runs out of time at every look, and the
    clone is never removed.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_STORE_READ_TIMEOUT", 0.5)
    live = _scope("live")
    _make_clone(clones, _source_id(live))
    orphan = _make_clone(clones, _source_id(_scope("gone")))
    for i in range(800):
        _write_scope_ref(orphan, f"deleted-{i:04d}", packed=i % 2 == 0)
    redis = _Redis(latency=0.001)
    redis.values[b"permit.io/Scope:live"] = live.model_dump_json().encode()
    db = RedisDB("redis://localhost:1")
    db._redis = cast(Redis, redis)
    sweeper = _sweeper(tmp_path, ScopeRepository(db), clock)

    _, second = await _two_sightings(sweeper, clock)

    gets = redis.calls.count("GET")
    assert second.outcome == "removed", f"{second.outcome} after {gets} GETs"
    assert second.removed == 1
    assert not orphan.exists()


@pytest.mark.asyncio
async def test_a_store_error_before_a_removal_keeps_the_clone(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store error before a removal keeps that clone and stops the look.

    The read before the second removal fails: that clone stays, the look
    stops as store_error, and it still reports the removal it made.
    """
    store, _, orphaned = _live_and_orphans(clones, live=2, unused=2)
    first, second = sorted(orphaned)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    reads = 0
    real_all = store.all

    async def failing_third_read() -> list[Scope]:
        nonlocal reads
        reads += 1
        if reads == 3:
            msg = "store down"
            raise ConnectionError(msg)
        return await real_all()

    monkeypatch.setattr(store, "all", failing_third_read)

    outcome = await sweeper.sweep_once(INTERVAL)

    assert outcome.outcome == "store_error"
    assert (outcome.counted, outcome.unused, outcome.removed) == (4, 2, 1)
    assert not (clones / first).exists()
    assert (clones / second).is_dir()
    assert not GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_the_read_before_a_removal_is_bounded_by_the_store_read_timeout(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_timeout = _ReadTimeout(monkeypatch)
    store, _, (orphan,) = _live_and_orphans(clones, live=1, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    clock.advance(INTERVAL)
    reads = 0
    real_all = store.all

    async def hanging_second_read() -> list[Scope]:
        nonlocal reads
        reads += 1
        if reads == 2:
            await read_timeout.run_out()
        return await real_all()

    monkeypatch.setattr(store, "all", hanging_second_read)

    async with read_timeout.guard():
        outcome = await sweeper.sweep_once(INTERVAL)

    assert outcome.outcome == "store_error"
    assert (clones / orphan).is_dir()
    assert not GitPolicyFetcher.repo_locks


@pytest.mark.parametrize("read", ["hangs", "fails"])
@pytest.mark.asyncio
async def test_a_clone_whose_read_before_removal_fails_waits_and_the_others_go(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    logs: list[tuple[str, str]],
    read: str,
) -> None:
    """A clone whose read before removal fails waits, and the other unused clones go.

    The read back of a scope a branch of the first clone tried names
    hangs or fails: that look ends as store_error, naming the clone. The
    clone then waits like one that could not be removed, one interval, then
    two, while the other unused clones keep their sightings and go.
    """
    read_timeout = _ReadTimeout(monkeypatch)
    store, _, orphaned = _live_and_orphans(clones, live=2, unused=2)
    stuck, other = sorted(orphaned)  # same first sighting: stuck is tried first
    _write_scope_ref(clones / stuck, "deleted-long-ago", packed=False)
    real_get_many = store.get_many

    async def get_many(scope_ids: Sequence[str]) -> dict[str, Scope]:
        if "deleted-long-ago" in scope_ids:
            if read == "hangs":
                await read_timeout.run_out()
            msg = "store down"
            raise ConnectionError(msg)
        return await real_get_many(scope_ids)

    monkeypatch.setattr(store, "get_many", get_many)
    sweeper = _sweeper(tmp_path, store, clock)

    outcomes = [await sweeper.sweep_once(INTERVAL)]
    for _ in range(3):
        clock.advance(INTERVAL)
        async with read_timeout.guard():
            outcomes.append(await sweeper.sweep_once(INTERVAL))

    assert [o.outcome for o in outcomes] == [
        "nothing",
        "store_error",
        "store_error",
        "removed",
    ]
    assert not (clones / other).exists()
    assert (clones / stuck).is_dir()
    assert any(
        level == "WARNING" and f"before removing scope clone {stuck}" in message
        for level, message in logs
    )
    assert not GitPolicyFetcher.repo_locks


# --- required clones and a wiped store ------------------------------------------


@pytest.mark.parametrize(("required", "others"), [(1, 1), (2, 2), (3, 1)])
@pytest.mark.asyncio
async def test_a_wiped_store_is_refused_whatever_the_required_clones(
    tmp_path: Path,
    clones: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    required: int,
    others: int,
) -> None:
    urls = [f"https://git.example/required-{i}.git" for i in range(required)]
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", urls)
    for url in urls:
        for source_id in GitPolicyFetcher.repo_source_ids(url):
            _make_clone(clones, source_id)
    tenants = [_source_id(_scope(f"tenant-{i}")) for i in range(others)]
    for source_id in tenants:
        _make_clone(clones, source_id)
    sweeper = _sweeper(tmp_path, FakeStore(), clock)

    first, second = await _two_sightings(sweeper, clock)

    assert first.outcome == second.outcome == "refused"
    assert all((clones / s).is_dir() for s in tenants)


@pytest.mark.asyncio
async def test_a_wiped_store_with_only_required_clones_is_refused(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://git.example/required.git"
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [url])
    (required,) = GitPolicyFetcher.repo_source_ids(url)
    _make_clone(clones, required)

    outcome = await _sweeper(tmp_path, FakeStore(), clock).sweep_once(INTERVAL)

    assert outcome.outcome == "refused"
    assert (clones / required).is_dir()


@pytest.mark.asyncio
async def test_required_clones_count_on_neither_side_of_the_share(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = [f"https://git.example/required-{i}.git" for i in range(3)]
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", urls)
    for url in urls:
        _make_clone(clones, GitPolicyFetcher.repo_source_ids(url)[0])
    store, _, orphaned = _live_and_orphans(clones, live=1, unused=2)

    # 2 of 3, not 2 of 6
    refused = await _sweeper(tmp_path, store, clock).sweep_once(INTERVAL)

    assert refused.outcome == "refused"
    shutil.rmtree(clones / orphaned[0])
    sweeper = _sweeper(tmp_path, store, clock)
    _, allowed = await _two_sightings(sweeper, clock)  # 1 of 2
    assert allowed.removed == 1


@pytest.mark.asyncio
async def test_a_required_repository_keeps_the_clones_readiness_waits_for(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A required repository keeps the clones readiness waits for.

    Readiness waits for the clones the stored scopes on a required URL use,
    one per set of credentials (scopes.readiness): those stay.

    The clone a rotated token left on that URL is one no scope uses, and
    goes; so does the clone named by the URL alone, which no stored
    scope on it uses.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_TOKEN_URL])
    old, new = _token_scope("tenant-a", "t-old"), _token_scope("tenant-a", "t-new")
    others = [_token_scope(f"tenant-{i}", f"t-{i}", url=_OTHER_TOKEN_URL) for i in range(3)]
    by_url = _make_clone(clones, GitPolicyFetcher.repo_source_ids(_TOKEN_URL)[0])
    old_dir = _make_clone(clones, _source_id(old))
    new_dir = _make_clone(clones, _source_id(new))
    other_dirs = [_make_clone(clones, _source_id(scope)) for scope in others]
    sweeper = _sweeper(tmp_path, FakeStore([new, *others]), clock)

    _, second = await _two_sightings(sweeper, clock)

    assert second.removed == 2
    assert not old_dir.exists()
    assert not by_url.exists()
    assert new_dir.exists()
    assert all(d.exists() for d in other_dirs)


@pytest.mark.asyncio
async def test_a_required_repository_not_cloned_yet_counts_on_neither_side(
    tmp_path: Path, clones: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A required repository not cloned yet counts on neither side of the share.

    A required URL no stored scope uses, whose clone is not on disk (no
    sync has made it yet): what is judged is the clones counted on disk, so
    the clone it will have neither tips the share nor is looked at, and the
    orphan beside the used clone goes.

    Mutation: judging the required clones that are not on disk too refuses
    the look, as two of three clones unused, and fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_TOKEN_URL])
    used = _token_scope("tenant-b", "t-b", url=_OTHER_TOKEN_URL)
    _make_clone(clones, _source_id(used))
    orphan = _make_clone(clones, _source_id(_token_scope("tenant-c", "t-c", url=_OTHER_TOKEN_URL)))
    sweeper = _sweeper(tmp_path, FakeStore([used]), clock)

    first, second = await _two_sightings(sweeper, clock)

    assert (first.outcome, first.counted, first.unused) == ("nothing", 2, 1)
    assert (second.outcome, second.removed) == ("removed", 1)
    assert not orphan.exists()
    assert not (clones / GitPolicyFetcher.repo_source_ids(_TOKEN_URL)[0]).exists()


# --- after a refusal: a store being refilled -------------------------------------


def _refilling(clones: Path, total: int) -> tuple[list[Scope], FakeStore]:
    scopes = [_scope(f"r-{i}") for i in range(total)]
    for scope in scopes:
        _make_clone(clones, _source_id(scope))
    return scopes, FakeStore()


@pytest.mark.asyncio
async def test_after_a_refusal_a_store_being_refilled_loses_no_clone(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    scopes, store = _refilling(clones, 10)
    sweeper = _sweeper(tmp_path, store, clock)
    outcomes = []
    for restored in (2, 5, 8, 10, 10):
        for scope in scopes[:restored]:
            store.put(scope)
        outcomes.append(await sweeper.sweep_once(INTERVAL))
        clock.advance(INTERVAL)

    assert outcomes[0].outcome == "refused"
    assert sum(o.removed for o in outcomes) == 0
    assert all((clones / _source_id(s)).is_dir() for s in scopes)


@pytest.mark.asyncio
async def test_after_a_refusal_two_looks_with_the_store_not_growing_remove(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    scopes, store = _refilling(clones, 10)
    sweeper = _sweeper(tmp_path, store, clock)
    removed = []
    for restored in (2, 5, 5):
        for scope in scopes[:restored]:
            store.put(scope)
        removed.append((await sweeper.sweep_once(INTERVAL)).removed)
        clock.advance(INTERVAL)

    assert removed == [0, 0, 5]


@pytest.mark.asyncio
async def test_with_no_refusal_a_growing_store_still_reclaims(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    store, _, (orphan,) = _live_and_orphans(clones, live=2, unused=1)
    sweeper = _sweeper(tmp_path, store, clock)
    await sweeper.sweep_once(INTERVAL)
    newcomer = _scope("newcomer")
    _make_clone(clones, _source_id(newcomer))
    store.put(newcomer)
    clock.advance(INTERVAL)

    assert (await sweeper.sweep_once(INTERVAL)).removed == 1
    assert not (clones / orphan).exists()


@pytest.mark.asyncio
async def test_once_the_store_stopped_growing_a_growing_store_reclaims_again(
    tmp_path: Path, clones: Path, clock: Clock
) -> None:
    """Once the store stopped growing, removals go on again.

    The refill rule ends with the first pair of looks that found the store
    no bigger: later growth no longer holds removals back.
    """
    scopes, store = _refilling(clones, 4)
    sweeper = _sweeper(tmp_path, store, clock)
    for restored in (0, 4, 4):  # refused, then two looks no bigger
        for scope in scopes[:restored]:
            store.put(scope)
        await sweeper.sweep_once(INTERVAL)
        clock.advance(INTERVAL)
    orphan = _make_clone(clones, _source_id(_scope("late-gone")))
    removed = []
    for i in range(2):
        newcomer = _scope(f"newcomer-{i}")
        _make_clone(clones, _source_id(newcomer))
        store.put(newcomer)
        removed.append((await sweeper.sweep_once(INTERVAL)).removed)
        clock.advance(INTERVAL)

    assert removed == [0, 1]
    assert not orphan.exists()
