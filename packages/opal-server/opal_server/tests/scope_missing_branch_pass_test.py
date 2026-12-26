"""A pass fetches a clone once per branch its remote lacks; a slow clone holds one slot.

A sync pass fetches a clone once for every branch its remote lacks, and one
clone's slow sync holds one phase-2 slot.

A scope whose branch is not in its clone makes its sync fetch the clone. A
pass (the periodic one, a refresh of every scope, the boot preload) kept no
record of that fetch, so each scope of a clone whose remote lacks its branch
fetched the clone again: N such scopes cost N fetches in every pass, and one
"Did not find target branch" ERROR each. Phase 1 of a pass already fetches
every clone, so a scope whose branch is missing no longer fetches its clone
again once the clone was fetched after the pass started, and the branch is
reported once per branch per pass (an ERROR the first time, DEBUG after it).

Phase 2 ran each scope as its own task under the SCOPES_GIT_MAX_WORKERS
semaphore, and a task takes its slot before it waits for its clone's lock. A
clone whose sync was slow then filled every slot with its own scopes, all
waiting for that lock, and no scope of any other clone ran. Phase 2 now gives
each clone one slot, in which a few of its scopes run at once, and runs the
clones side by side, so a slow clone holds one slot.

The tests use real clones of local origins. Fetches and clones are counted
on git_cli's calls, which still run.
"""

import asyncio
import collections
import contextlib
import contextvars
import datetime as dt
import os
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, cast

import git
import opal_server.scopes.task as task_module
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import _SCOPES_IN_FLIGHT_PER_CLONE, ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask
from opal_server.tests.scope_policy_fresh_fetch_test import _now

_AUTHOR = git.Actor("test", "test@example.com")
_MISSING = "Did not find target branch on remote: "
_WAIT = 10

# The number of the phase-2 slot the current task's scopes run under (see
# _NumberedSlots).
_slot: contextvars.ContextVar[int | None] = contextvars.ContextVar("_slot", default=None)
# How a failed op ends, as its on_gone is told (git_cli.OnGone).
_OP_FAILED = False


class _Scopes:
    """A scope store whose ``deleted`` scopes are gone by the time their sync reads them.

    ``deleted``: scopes the pass's listing has, but that are gone by the
    time their sync reads them.

    ``moved``: scopes that read back as these
    (repointed) versions.
    """

    def __init__(
        self,
        scopes: Iterable[Scope],
        deleted: Iterable[str] = (),
        moved: dict[str, Scope] | None = None,
    ) -> None:
        self._scopes = {s.scope_id: s for s in scopes}
        self._deleted = set(deleted)
        self._moved: dict[str, Scope] = dict(moved or {})

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self._scopes or scope_id in self._deleted:
            raise ScopeNotFoundError(scope_id)
        return self._moved.get(scope_id, self._scopes[scope_id])

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())


class _PubSub:
    def __init__(self) -> None:
        self.published: list[tuple[list[str], dict[str, Any] | None]] = []

    async def publish(self, topics: str | list[str], data: dict[str, Any] | None = None) -> None:
        self.published.append((list(topics), data))

    def notified_scopes(self) -> set[str]:
        return {topic.split(":", 1)[0] for topics, _ in self.published for topic in topics}


class _GitOps:
    """The URLs fetched and cloned, in order.

    ``fail``: how the next fetches fail, one each: a message, for the
    remote's error, or the exception to raise.
    """

    def __init__(self) -> None:
        self.fetches: list[str] = []
        self.clones: list[str] = []
        self.fail: list[str | BaseException] = []


class _NumberedSlots:
    """Wraps phase 2's semaphore and numbers each slot taken.

    The task that takes a slot, and every task it starts, sees the
    slot's number in _slot.
    """

    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self._semaphore = semaphore
        self._taken = 0

    async def acquire(self) -> None:
        await self._semaphore.acquire()
        self._taken += 1
        _slot.set(self._taken)

    def release(self) -> None:
        self._semaphore.release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *exc_info: object) -> None:
        self.release()


@pytest.fixture(autouse=True)
def _clean_fetcher_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # One clone per URL whatever the environment says, and no repack at the
    # end of a pass: neither is what these tests are about.
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def git_ops(monkeypatch: pytest.MonkeyPatch) -> _GitOps:
    ops = _GitOps()
    real_cli_fetch = git_fetcher.cli_fetch
    real_cli_clone = git_fetcher.cli_clone

    async def cli_fetch(
        repo_path: Path, remote: str, source: GitPolicyScopeSource, **kwargs: Any
    ) -> None:
        ops.fetches.append(source.url)
        if ops.fail:
            kwargs["on_gone"](_OP_FAILED)
            failure = ops.fail.pop()
            if isinstance(failure, str):
                raise GitCliError(128, f"fatal: {failure}")
            raise failure
        return await real_cli_fetch(repo_path, remote, source, **kwargs)

    async def cli_clone(url: str, *args: Any, **kwargs: Any) -> None:
        ops.clones.append(url)
        return await real_cli_clone(url, *args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_fetch", cli_fetch)
    monkeypatch.setattr(git_fetcher, "cli_clone", cli_clone)
    return ops


def _working_tree(repo: git.Repo) -> str:
    """The repository's working tree, which is the URL of the scopes on it."""
    working_tree = repo.working_tree_dir
    assert working_tree is not None
    return os.fspath(working_tree)


def _commit(repo: git.Repo, relpath: str, contents: str) -> None:
    path = Path(_working_tree(repo)) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    repo.index.commit(f"update {relpath}", author=_AUTHOR, committer=_AUTHOR)


def _origin(path: Path) -> git.Repo:
    repo = git.Repo.init(path, initial_branch="main")
    _commit(repo, "policy/a.rego", "package a\n")
    return repo


def _scope(scope_id: str, origin: git.Repo, branch: str = "main") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=_working_tree(origin),
            branch=branch,
            auth=NoAuthData(),
        ),
    )


def _service_on(tmp_path: Path, store: _Scopes, pubsub: _PubSub) -> ScopesService:
    """A ScopesService on the fake scope store and pub/sub."""
    return ScopesService(
        base_dir=tmp_path / "opal",
        scopes=cast(ScopeRepository, store),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )


def _service(
    tmp_path: Path, scopes: Iterable[Scope], pubsub: _PubSub | None = None
) -> ScopesService:
    return _service_on(tmp_path, _Scopes(scopes), pubsub if pubsub is not None else _PubSub())


def _missing_branch_errors(
    records: list[dict[str, Any]], level: str = "ERROR"
) -> collections.Counter[str]:
    """The missing-branch lines logged at ``level``, counted by branch.

    The missing-branch lines logged at ``level``, counted by branch (each
    line ends in the source's URL, in parentheses).
    """
    return collections.Counter(
        r["message"][len(_MISSING) :].split(" (", 1)[0]
        for r in records
        if r["level"].name == level and r["message"].startswith(_MISSING)
    )


def _scopes_on_missing_branches(origin: git.Repo) -> list[Scope]:
    """One scope on main, then five whose branches the origin lacks."""
    return [_scope("s-main", origin)] + [_scope(f"s{i}", origin, f"gone-{i}") for i in range(1, 6)]


# --- one fetch per clone per pass --------------------------------------------


@pytest.mark.asyncio
async def test_a_pass_fetches_a_clone_once_for_all_its_missing_branches(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """Scopes on a missing branch do not fetch again within the pass.

    Mutation: dropping the pass-start check from _should_fetch makes each of
    the five scopes on a missing branch fetch again (six fetches).
    """
    origin = _origin(tmp_path / "origin")
    svc = _service(tmp_path, _scopes_on_missing_branches(origin))
    await svc.sync_scope(scope_id="s-main")
    assert git_ops.clones == [origin.working_tree_dir]

    await svc.sync_scopes()

    assert git_ops.fetches == [origin.working_tree_dir]


@pytest.mark.asyncio
async def test_a_clone_phase_1_did_not_fetch_is_fetched_once_in_phase_2(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """A deleted scope's clone is fetched once in phase 2, by the first scope on a missing branch.

    Phase 1 fetches nothing for a clone whose scope was deleted after the
    pass listed it; the first phase-2 scope on a missing branch fetches the
    clone, and the others ride that fetch.
    """
    origin = _origin(tmp_path / "origin")
    scopes = _scopes_on_missing_branches(origin)
    await _service(tmp_path, scopes).sync_scope(scope_id="s-main")
    svc = _service_on(tmp_path, _Scopes(scopes, deleted={"s-main"}), _PubSub())

    await svc.sync_scopes()

    assert git_ops.fetches == [origin.working_tree_dir]


@pytest.mark.asyncio
async def test_the_next_pass_fetches_a_missing_branch_again_when_phase_1_did_not(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """The rule lasts one pass.

    Phase 1 fetches nothing here (its scope is gone), so only the pass rule decides: the next pass
    fetches again and finds the branch pushed in between.

    Mutation: a pass start that stays the same across passes keeps the
    branch missing.
    """
    origin = _origin(tmp_path / "origin")
    scopes = _scopes_on_missing_branches(origin)
    await _service(tmp_path, scopes).sync_scope(scope_id="s-main")
    pubsub = _PubSub()
    svc = _service_on(tmp_path, _Scopes(scopes, deleted={"s-main"}), pubsub)
    await svc.sync_scopes()
    assert len(git_ops.fetches) == 1

    origin.create_head("gone-3")
    await svc.sync_scopes()

    assert len(git_ops.fetches) == 2
    assert "s3" in pubsub.notified_scopes()


@pytest.mark.asyncio
async def test_a_branch_pushed_between_passes_is_served_by_the_next_pass(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """The next pass's forced fetch brings the branch, and the scope on it is notified.

    Phase 1's forced fetch of the next pass brings the branch, and the scope
    on it is notified; nothing from the pass before keeps it missing.
    """
    origin = _origin(tmp_path / "origin")
    pubsub = _PubSub()
    svc = _service(tmp_path, _scopes_on_missing_branches(origin), pubsub)
    await svc.sync_scope(scope_id="s-main")
    await svc.sync_scopes()
    assert len(git_ops.fetches) == 1
    assert "s3" not in pubsub.notified_scopes()

    origin.create_head("gone-3")
    await svc.sync_scopes()

    assert len(git_ops.fetches) == 2
    assert "s3" in pubsub.notified_scopes()


@pytest.mark.asyncio
async def test_a_failed_phase_1_fetch_is_tried_again_by_the_next_pass_not_by_phase_2(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """A pass tries each clone once, whatever its op ends in.

    A pass tries each clone once, whatever its op ends in: a fetch that
    failed in phase 1 is not tried again by the clone's phase-2 scopes (each
    would fail, and log it, once more), and the next pass tries it again.
    """
    origin = _origin(tmp_path / "origin")
    scopes = [_scope("s-main", origin), _scope("s-new", origin, "new")]
    pubsub = _PubSub()
    svc = _service(tmp_path, scopes, pubsub)
    await svc.sync_scope(scope_id="s-main")
    origin.create_head("new")
    git_ops.fail.append("remote hung up")

    # The refresh-all pass: no backoff, so only the pass keeps the source
    # from being tried again.
    await svc.sync_scopes(honor_backoff=False)

    assert len(git_ops.fetches) == 1
    assert "s-new" not in pubsub.notified_scopes()

    await svc.sync_scopes(honor_backoff=False)

    assert len(git_ops.fetches) == 2
    assert "s-new" in pubsub.notified_scopes()


@pytest.mark.usefixtures("no_redis")
def test_the_preload_clones_once_and_fetches_nothing_for_missing_branches(
    tmp_path: Path, git_ops: _GitOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boot preload is a pass too: phase 1 clones, and scopes on missing branches fetch nothing.

    The boot preload is a pass too: phase 1 clones the repository, and the
    scopes whose branches it lacks fetch nothing more.
    """
    origin = _origin(tmp_path / "origin")
    scopes = _Scopes(_scopes_on_missing_branches(origin))
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "opal"))
    monkeypatch.setattr(task_module, "ScopeRepository", lambda _db: scopes)
    # Both would replace this test's log sinks and metrics client.
    monkeypatch.setattr(task_module, "configure_logs", lambda: None)
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)

    ScopesPolicyWatcherTask.preload_scopes()

    assert git_ops.clones == [origin.working_tree_dir]
    assert git_ops.fetches == []


@pytest.mark.asyncio
async def test_a_requested_sync_during_a_pass_fetches_a_branch_pushed_after_the_pass_fetched(
    tmp_path: Path, git_ops: _GitOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule belongs to the pass's own syncs.

    A sync a bundle request asks for while a pass runs keeps the request's rule (#988): it fetches
    unless a fetch started after the request.

    Mutation: keeping the pass start in a process-wide variable instead of the
    pass's context makes this sync skip its fetch, and the branch pushed after
    the pass fetched is not served.
    """
    origin = _origin(tmp_path / "origin")
    scopes = [
        _scope("s-main", origin),
        _scope("s-hold", origin, "gone"),
        _scope("s-new", origin, "new"),
    ]
    store = _Scopes(scopes)
    svc = _service_on(tmp_path, store, _PubSub())
    await svc.sync_scope(scope_id="s-main")
    git_ops.fetches.clear()

    paused, resume = asyncio.Event(), asyncio.Event()
    real_sync_scope = svc.sync_scope

    async def sync_scope(**kwargs: Any) -> str | None:
        if kwargs["scope_id"] == "s-hold":
            paused.set()
            await resume.wait()
        return await real_sync_scope(**kwargs)

    monkeypatch.setattr(svc, "sync_scope", sync_scope)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "opal"))
    monkeypatch.setattr(task_module, "RedisDB", lambda _url: None)
    monkeypatch.setattr(task_module, "ScopeRepository", lambda _db: store)
    watcher = ScopesPolicyWatcherTask(_PubSub())

    sync_pass = asyncio.create_task(svc.sync_scopes())
    try:
        await asyncio.wait_for(paused.wait(), _WAIT)
        assert len(git_ops.fetches) == 1, "phase 1 did not fetch the clone"
        origin.create_head("new")
        # What a bundle request for s-new publishes (scopes/api.py).
        await watcher.trigger(
            opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
            {"scope_id": "s-new", "honor_backoff": True},
        )
    finally:
        resume.set()
        await asyncio.wait_for(sync_pass, _WAIT)

    assert len(git_ops.fetches) == 2
    fetcher = GitPolicyFetcher(tmp_path / "opal", "s-new", scopes[2].policy)
    assert fetcher.has_branch_ref()


@pytest.mark.asyncio
async def test_a_burst_for_a_missing_branch_costs_one_fetch(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """Outside a pass, a sync request fetches only if no fetch started after it arrived.

    The request's rule outside a pass: a fetch that started after a sync
    request arrived already looked for the branch, so that request's sync does
    not fetch again; a request that arrived after that fetch started fetches.

    Mutation: dropping the `_stood_in(branch, req_time)` check in the
    missing-branch arm of `_should_fetch` fetches for every request.
    """
    origin = _origin(tmp_path / "origin")
    svc = _service(tmp_path, [_scope("s-main", origin), _scope("s-gone", origin, "gone")])
    await svc.sync_scope(scope_id="s-main")
    assert git_ops.clones == [origin.working_tree_dir]
    asked = _now()
    await svc.sync_scope(scope_id="s-gone", force_fetch=True)
    assert len(git_ops.fetches) == 1

    await svc.sync_scope(scope_id="s-gone", req_time=asked, honor_backoff=True)

    assert len(git_ops.fetches) == 1, "a request the last fetch started after fetched"

    await svc.sync_scope(scope_id="s-gone", req_time=_now(), honor_backoff=True)

    assert len(git_ops.fetches) == 2


# --- the missing-branch ERROR -------------------------------------------------


@pytest.mark.asyncio
async def test_a_pass_logs_a_missing_branch_once_however_many_scopes_name_it(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """Once per branch and per pass, counted each time; an ERROR in the first pass only.

    The next pass reports it at DEBUG. A pass that finds the branch on the
    remote again logs that once, at INFO.

    Mutation: dropping the per-pass check counts and logs it once per scope;
    logging every pass's report at ERROR gives the second pass two ERROR lines.
    """
    origin = _origin(tmp_path / "origin")
    scopes = [_scope("s-main", origin)]
    scopes += [_scope(f"x{i}", origin, "gone-x") for i in range(3)]
    scopes += [_scope(f"y{i}", origin, "gone-y") for i in range(2)]
    svc = _service(tmp_path, scopes)
    await svc.sync_scope(scope_id="s-main")

    with capture_records() as first:
        await svc.sync_scopes()
    with capture_records() as second:
        await svc.sync_scopes()
    origin.create_head("gone-x")
    with capture_records() as third:
        await svc.sync_scopes()

    assert _missing_branch_errors(first.emitted) == {"gone-x": 1, "gone-y": 1}
    assert _missing_branch_errors(second.emitted) == {}
    assert _missing_branch_errors(second.emitted, "DEBUG") == {"gone-x": 1, "gone-y": 1}
    assert _missing_branch_errors(third.emitted, "DEBUG") == {"gone-y": 1}
    assert [r["message"] for r in third.emitted if r["message"].startswith("Found target")] == [
        f"Found target branch on remote again: gone-x ({_working_tree(origin)})"
    ]
    counted = [metric for metric, _ in emitted if metric == "opal_server.scopes.missing_branches"]
    assert len(counted) == 5


@pytest.mark.asyncio
async def test_a_branch_missing_from_two_clones_is_logged_once_for_each(tmp_path: Path) -> None:
    a, b = _origin(tmp_path / "a"), _origin(tmp_path / "b")
    scopes = [_scope("a-main", a), _scope("b-main", b)]
    scopes += [_scope(f"a{i}", a, "production") for i in range(2)]
    scopes += [_scope(f"b{i}", b, "production") for i in range(2)]
    svc = _service(tmp_path, scopes)

    with capture_records() as logs:
        await svc.sync_scopes()

    assert _missing_branch_errors(logs.emitted) == {"production": 2}
    assert sorted(
        r["message"] for r in logs.emitted if r["message"].startswith(_MISSING)
    ) == sorted(f"{_MISSING}production ({origin.working_tree_dir})" for origin in (a, b))


@pytest.mark.parametrize(
    "failure",
    ["remote hung up", TimeoutError("git fetch exceeded 60s")],
    ids=["remote", "timeout"],
)
@pytest.mark.asyncio
async def test_a_pass_whose_fetch_failed_reports_no_branch_missing_on_the_remote(
    tmp_path: Path, git_ops: _GitOps, failure: str | BaseException
) -> None:
    """A failed phase-1 fetch is not tried again by the clone's scope on a missing branch.

    Phase 1's fetch of the clone fails, and the clone's phase-2 scope whose
    branch it lacks does not fetch it again: the pass never reached the
    remote, which has the branch. That scope's sync says so at DEBUG, and no
    "Did not find target branch on remote"; the fetch's own failure is
    logged. The refresh-all pass, which does not honour the backoff, so
    that phase 2 does sync the scope.

    Mutation: reporting the missing branch whatever the pass's fetch ended
    in logs the ERROR for a branch the remote has.
    """
    origin = _origin(tmp_path / "origin")
    svc = _service(tmp_path, [_scope("s-main", origin), _scope("s-new", origin, "new")])
    await svc.sync_scope(scope_id="s-main")
    origin.create_head("new")
    git_ops.fail.append(failure)

    with capture_records() as logs:
        await svc.sync_scopes(honor_backoff=False)

    assert len(git_ops.fetches) == 1
    assert _missing_branch_errors(logs.emitted) == {}
    assert [
        r["message"]
        for r in logs.emitted
        if r["level"].name == "DEBUG" and "is not in the clone" in r["message"]
    ] == [
        (
            f"scope s-new: target branch new is not in the clone of "
            f"{origin.working_tree_dir}, and no fetch of it in this sync pass reached "
            "the remote"
        )
    ]


# --- phase 2: one slot per clone ----------------------------------------------


class _SyncsAtALock:
    """Phase 2's syncs, held from the first one until a lock of clone a's is taken.

    Something slow (a long fetch holds it the same way) takes clone a's lock
    at the first sync of phase 2, and holds it until ``release`` is set. Per
    clone, named by its scopes' first letter: the syncs running at once
    (``in_sync``) and at most (``peak``), and the numbers of the slots they ran
    in (``slots``); and the scopes done (``done``), ``others_done`` set once
    every one of ``others`` is.
    """

    def __init__(self, svc: ScopesService, a_clone: str, others: set[str]) -> None:
        self._real_sync_scope = svc.sync_scope
        self._a_clone = a_clone
        self._others = others
        self.held, self.release, self.others_done = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        self.holder: asyncio.Task[None] | None = None
        self.in_sync: collections.Counter[str] = collections.Counter()
        self.peak: collections.Counter[str] = collections.Counter()
        self.slots: collections.defaultdict[str, set[int | None]] = collections.defaultdict(set)
        self.done: set[str] = set()

    async def _hold_a(self) -> None:
        async with GitPolicyFetcher.lock_source(self._a_clone):
            self.held.set()
            await self.release.wait()

    async def sync_scope(self, **kwargs: Any) -> str | None:
        scope_id = kwargs["scope_id"]
        if kwargs["force_fetch"]:
            return await self._real_sync_scope(**kwargs)
        if self.holder is None:
            self.holder = asyncio.create_task(self._hold_a())
        await self.held.wait()
        clone = scope_id[0]
        self.slots[clone].add(_slot.get())
        self.in_sync[clone] += 1
        self.peak[clone] = max(self.peak[clone], self.in_sync[clone])
        try:
            return await self._real_sync_scope(**kwargs)
        finally:
            self.in_sync[clone] -= 1
            self.done.add(scope_id)
            if self._others <= self.done:
                self.others_done.set()


@pytest.mark.asyncio
async def test_a_blocked_clone_holds_one_phase_two_slot_and_the_other_clones_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone whose lock is held waits in one phase-2 slot while the other clones finish.

    Phase 2 with two slots, clone a's scopes first in line, and a's lock
    held by something slow (a long fetch holds it the same way) from the
    start of phase 2: b's and c's scopes all finish while a waits; a waits in
    one slot, with as many of its scopes waiting at its lock at once as phase
    2 runs per clone (one more is on a).

    Mutations: one task per scope, each taking a slot, puts a1 and a2 in
    both slots, and no other scope runs until a's lock is released; one scope
    at a time per clone leaves a single one of a's scopes at the lock, and no
    bound leaves all of them there.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 2)
    lanes = _SCOPES_IN_FLIGHT_PER_CLONE
    origins = {name: _origin(tmp_path / name) for name in "abc"}
    scopes = [_scope(f"{name}0", origins[name]) for name in "abc"]
    scopes += [_scope(f"a{i}", origins["a"]) for i in range(1, lanes + 2)]
    scopes += [_scope(f"{name}{i}", origins[name]) for name in "bc" for i in (1, 2)]
    svc = _service(tmp_path, scopes)
    a_clone = GitPolicyFetcher.source_id(scopes[0].policy)
    a_scopes = {f"a{i}" for i in range(1, lanes + 2)}
    others = {"b1", "b2", "c1", "c2"}

    syncs = _SyncsAtALock(svc, a_clone, others)
    real_concurrently = svc._sync_scopes_concurrently

    async def sync_scopes_concurrently(
        groups: Iterable[list[Scope]], semaphore: asyncio.Semaphore, **kwargs: Any
    ) -> object:
        if kwargs["force_fetch"]:
            return await real_concurrently(groups, semaphore, **kwargs)
        return await real_concurrently(groups, _NumberedSlots(semaphore), **kwargs)

    monkeypatch.setattr(svc, "_sync_scopes_concurrently", sync_scopes_concurrently)
    monkeypatch.setattr(svc, "sync_scope", syncs.sync_scope)

    sync_pass = asyncio.create_task(svc.sync_scopes())
    try:
        try:
            await asyncio.wait_for(syncs.others_done.wait(), _WAIT)
        except TimeoutError:
            pytest.fail(
                f"with a's lock held, only {sorted(syncs.done)} finished; "
                f"slots per clone: {dict(syncs.slots)}"
            )
        assert not sync_pass.done()
        assert syncs.done & a_scopes == set()
        assert syncs.in_sync["a"] == lanes
        assert len(syncs.slots["a"]) == 1
    finally:
        syncs.release.set()
        await asyncio.wait_for(sync_pass, _WAIT)
        if syncs.holder is not None:
            await syncs.holder

    assert syncs.done == a_scopes | others
    assert {clone: len(numbers) for clone, numbers in syncs.slots.items()} == {
        "a": 1,
        "b": 1,
        "c": 1,
    }
    assert syncs.peak["a"] == lanes


# More scopes on the clone than phase 2 runs at once in its slot, so that some
# are still to start when s1 fails.
_MANY = 2 * _SCOPES_IN_FLIGHT_PER_CLONE + 2


@pytest.mark.asyncio
async def test_a_scope_deleted_mid_group_does_not_skip_the_rest_of_its_clone(
    tmp_path: Path,
) -> None:
    origin = _origin(tmp_path / "origin")
    scopes = [_scope(f"s{i}", origin) for i in range(_MANY)]
    pubsub = _PubSub()
    svc = _service_on(tmp_path, _Scopes(scopes, deleted={"s1"}), pubsub)

    await svc.sync_scopes()

    assert pubsub.notified_scopes() == {f"s{i}" for i in range(_MANY)} - {"s1"}


@pytest.mark.asyncio
async def test_a_scope_whose_sync_raises_mid_group_does_not_skip_the_rest_of_its_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = _origin(tmp_path / "origin")
    scopes = [_scope(f"s{i}", origin) for i in range(_MANY)]
    pubsub = _PubSub()
    svc = _service(tmp_path, scopes, pubsub)
    real_sync_scope = svc.sync_scope

    async def sync_scope(**kwargs: Any) -> str | None:
        if kwargs["scope_id"] == "s1":
            msg = "store hiccup"
            raise RuntimeError(msg)
        return await real_sync_scope(**kwargs)

    monkeypatch.setattr(svc, "sync_scope", sync_scope)

    with capture_records() as logs:
        await svc.sync_scopes()

    assert pubsub.notified_scopes() == {f"s{i}" for i in range(_MANY)} - {"s1"}
    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert errors == ["sync_scope failed for s1: RuntimeError: store hiccup"]


@pytest.mark.asyncio
async def test_a_scope_repointed_after_the_pass_listed_it_is_left_to_its_repoint(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """The pass syncs a scope in the group of the clone it listed it under.

    A scope a PUT moved to another repository since then is skipped there, at DEBUG: the repoint's
    own sync handles it.

    Mutation: syncing it anyway clones the new repository in the old clone's
    slot.
    """
    a, b = _origin(tmp_path / "a"), _origin(tmp_path / "b")
    scopes = [_scope("s0", a), _scope("s1", a)]
    pubsub = _PubSub()
    svc = _service_on(tmp_path, _Scopes(scopes, moved={"s1": _scope("s1", b)}), pubsub)

    with capture_records() as logs:
        await svc.sync_scopes()

    assert git_ops.clones == [a.working_tree_dir]
    assert pubsub.notified_scopes() == {"s0"}
    skipped = [
        r
        for r in logs.emitted
        if r["level"].name == "DEBUG"
        and r["message"].startswith("Skipping scope s1 in this sync pass")
    ]
    assert len(skipped) == 1


@pytest.mark.asyncio
async def test_a_scope_moved_to_another_branch_after_the_pass_listed_it_gets_it(
    tmp_path: Path, git_ops: _GitOps
) -> None:
    """A pass's fetch brings the branch of a scope that a PUT moved since the pass read the store.

    A pass's fetch asks for the branches the scopes it listed track, and
    for the branch of the scope it syncs as that scope reads now: a scope a
    PUT moved to another branch of its clone since the pass read the store is
    synced on its new branch, which that fetch brings.

    Mutation: leaving the syncing scope's own branch out of a pass's fetch
    (the git command line) leaves the new branch missing.
    """
    origin = _origin(tmp_path / "origin")
    origin.create_head("old")
    moved = _scope("s-x", origin, "new")
    pubsub = _PubSub()
    svc = _service_on(
        tmp_path, _Scopes([_scope("s-x", origin, "old")], moved={"s-x": moved}), pubsub
    )
    await svc.sync_scope(scope_id="s-x")
    origin.create_head("new")

    await svc.sync_scopes()

    assert len(git_ops.fetches) == 1
    assert GitPolicyFetcher(tmp_path / "opal", "s-x", moved.policy).has_branch_ref()
    assert "s-x" in pubsub.notified_scopes()


# --- the pass context -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pass_records_its_start_for_its_own_syncs_only() -> None:
    """GitPolicyFetcher.current_pass_started() is the start of the calling task's pass, or None.

    GitPolicyFetcher.current_pass_started() is the start of the pass the
    calling task runs in, and None outside one, a task running beside the pass
    included.
    """
    go = asyncio.Event()

    async def pass_started(after: asyncio.Event | None = None) -> dt.datetime | None:
        if after is not None:
            await after.wait()
        return GitPolicyFetcher.current_pass_started()

    beside = asyncio.create_task(pass_started(after=go))
    before = _now()
    with GitPolicyFetcher.sync_pass():
        started = GitPolicyFetcher.current_pass_started()
        inside = await asyncio.create_task(pass_started())
        go.set()
        beside_saw = await beside
    assert started is not None
    assert before <= started <= _now()
    assert inside == started
    assert beside_saw is None
    assert GitPolicyFetcher.current_pass_started() is None


@pytest.mark.asyncio
async def test_a_task_that_outlives_its_pass_is_no_longer_in_it() -> None:
    """A task started in a pass keeps the pass in its context after the pass ended.

    It must not use the pass's start, nor log a missing branch once per pass for a pass that is
    over.

    Mutation: not marking the pass ended gives the task the pass's start, and
    its second missing-branch report is dropped as a repeat. Outside a pass
    both are logged: an ERROR, then DEBUG for the same branch.
    """
    source = GitPolicyScopeSource(
        source_type="git", url="https://git/a.git", branch="gone", auth=NoAuthData()
    )
    fetcher = GitPolicyFetcher(Path("/unused"), "s", source)
    go = asyncio.Event()

    async def straggler() -> dt.datetime | None:
        await go.wait()
        fetcher._report_missing_branch()
        fetcher._report_missing_branch()
        return GitPolicyFetcher.current_pass_started()

    with GitPolicyFetcher.sync_pass():
        task = asyncio.create_task(straggler())
        await asyncio.sleep(0)
    go.set()
    with capture_records() as logs:
        started = await task

    assert started is None
    assert _missing_branch_errors(logs.emitted) == {"gone": 1}
    assert _missing_branch_errors(logs.emitted, "DEBUG") == {"gone": 1}


def test_a_fetch_that_started_when_the_pass_did_is_not_one_of_the_pass() -> None:
    """A fetch that started at the pass's start, to the microsecond, is not one of the pass.

    A clone whose last fetch started at the pass's start, to the
    microsecond, was not fetched in the pass, as _should_fetch counts it too:
    its missing branch is logged at DEBUG. A fetch one microsecond later is one
    of the pass, and the branch is logged as missing on the remote.

    Mutation: comparing with < instead of <= takes the fetch at the pass's
    start for one of the pass, and logs the ERROR.
    """
    source = GitPolicyScopeSource(
        source_type="git", url="https://git/a.git", branch="gone", auth=NoAuthData()
    )
    fetcher = GitPolicyFetcher(Path("/unused"), "s", source)
    last_fetched = GitPolicyFetcher.repos_last_fetched

    with GitPolicyFetcher.sync_pass():
        started = GitPolicyFetcher.current_pass_started()
        assert started is not None
        last_fetched[fetcher._source_id] = started
        with capture_records() as at_start:
            fetcher._report_missing_branch()
        last_fetched[fetcher._source_id] = started + dt.timedelta(microseconds=1)
        with capture_records() as after_start:
            fetcher._report_missing_branch()

    assert _missing_branch_errors(at_start.emitted) == {}
    assert [
        (r["level"].name, r["message"])
        for r in at_start.emitted
        if "is not in the clone" in r["message"]
    ] == [
        (
            "DEBUG",
            (
                "scope s: target branch gone is not in the clone of https://git/a.git, "
                "and no fetch of it in this sync pass reached the remote"
            ),
        )
    ]
    assert _missing_branch_errors(after_start.emitted) == {"gone": 1}


def test_a_pass_closed_outside_its_context_still_leaves_the_in_flight_count() -> None:
    """A pass coroutine closed outside its task's context still leaves _sync_passes_in_flight.

    A pass coroutine can be closed outside its task's context (the garbage
    collector closing one whose loop is gone), where the pass's context cannot
    be reset. It must still leave _sync_passes_in_flight, or no repack runs in
    this process again.

    Mutation: resetting the context before the count is decremented leaves
    the count at 1.
    """

    async def a_pass() -> None:
        with GitPolicyFetcher.sync_pass():
            await asyncio.sleep(0)

    coro = a_pass()
    contextvars.copy_context().run(coro.send, None)
    assert git_fetcher._sync_passes_in_flight == 1

    with contextlib.suppress(ValueError):
        coro.close()

    assert git_fetcher._sync_passes_in_flight == 0
