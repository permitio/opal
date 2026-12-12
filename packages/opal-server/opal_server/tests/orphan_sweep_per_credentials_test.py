"""The orphan sweep (scopes.orphans): every SCOPES_ORPHAN_SWEEP_INTERVAL
seconds, the leader removes the scope clones no stored scope uses, such as the
clone a rotated token or key left behind.

A clone goes once two looks an interval apart found it unused; never one
a scope stored since uses, nor one a git op holds; and no look removes
anything while the store lists no scope, or while more than
SCOPES_ORPHAN_SWEEP_MAX_SHARE of the clones are unused.
"""

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from opal_common.schemas.policy_source import GitHubTokenAuthData, GitPolicyScopeSource
from opal_common.schemas.scopes import Scope
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, reclaim_clone_dir_unless_busy
from opal_server.scopes.orphans import OrphanCloneSweeper
from opal_server.scopes.scope_repository import ScopeNotFoundError

_URL = "https://git.example.test/org/policy.git"
_OTHER_URL = "https://git.example.test/org/other.git"
_INTERVAL = 600.0


class _Scopes:
    """A scope store whose listings can be scripted: ``listings`` gives what
    each call of all() returns, in turn, then the stored scopes."""

    def __init__(self, scopes=()):
        self.stored = {s.scope_id: s for s in scopes}
        self.listings = []
        self.fail = False

    async def ids(self):
        if self.fail:
            raise ConnectionError("store down")
        listing = self.listings[0] if self.listings else self.stored.values()
        return [s.scope_id for s in listing]

    async def all(self):
        if self.fail:
            raise ConnectionError("store down")
        if self.listings:
            return self.listings.pop(0)
        return list(self.stored.values())

    async def get(self, scope_id):
        if scope_id not in self.stored:
            raise ScopeNotFoundError(scope_id)
        return self.stored[scope_id]


def _scope(
    scope_id: str, token: str = "t-1", branch: str = "main", url: str = _URL
) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch=branch,
            auth=GitHubTokenAuthData(token=token),
        ),
    )


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", _INTERVAL)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_MAX_SHARE", 0.5)
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _clones() -> Path:
    return GitPolicyFetcher.base_dir(Path(opal_server_config.BASE_DIR))


def _clone(scope: Scope, branches=()) -> Path:
    """A clone dir for ``scope``'s source, with local branches for the scope
    ids in ``branches``."""
    path = _clones() / GitPolicyFetcher.source_id(scope.policy)
    heads = path / ".git" / "refs" / "heads"
    heads.mkdir(parents=True)
    for scope_id in branches:
        ref = heads / "scopes" / scope_id
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text("0" * 40 + "\n")
    return path


def _sweeper(store, clock):
    return OrphanCloneSweeper(Path(opal_server_config.BASE_DIR), store, clock=clock)


@pytest.mark.asyncio
async def test_the_clone_a_rotated_token_left_goes_at_the_second_look():
    """Tenant-a's token was rotated: its new clone is used, the old one by no
    scope.

    The first look only sees it; the look an interval later removes it.
    """
    old, new = _scope("tenant-a", "t-old"), _scope("tenant-a", "t-new")
    other = _scope("tenant-b", "t-b")
    old_dir, new_dir, other_dir = _clone(old), _clone(new), _clone(other)
    store, clock = _Scopes([new, other]), _Clock()
    sweeper = _sweeper(store, clock)

    first = await sweeper.sweep_once(_INTERVAL)
    assert (first.outcome, first.unused, first.removed, first.waiting) == (
        "nothing",
        1,
        0,
        1,
    )
    assert old_dir.exists()

    clock.now += _INTERVAL
    second = await sweeper.sweep_once(_INTERVAL)

    assert (second.outcome, second.removed) == ("removed", 1)
    assert not old_dir.exists()
    assert new_dir.exists() and other_dir.exists()
    assert GitPolicyFetcher.source_id(old.policy) not in GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_the_sweep_looks_once_an_interval(monkeypatch):
    """The first look an interval after the start, then one each interval; a
    look that fails is logged and the sweep goes on."""
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0.05)
    sweeper = _sweeper(_Scopes(), time.monotonic)
    looks = []

    async def _look(interval):
        looks.append((time.monotonic(), interval))
        if len(looks) == 2:
            raise RuntimeError("a look that fails")

    monkeypatch.setattr(sweeper, "sweep_once", _look)
    started = time.monotonic()
    running = asyncio.ensure_future(sweeper.run())
    try:
        while len(looks) < 4:
            assert not running.done(), running
            await asyncio.sleep(0.01)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    assert looks[0][0] - started >= 0.05
    assert all(b[0] - a[0] >= 0.05 for a, b in zip(looks, looks[1:]))
    assert {interval for _, interval in looks} == {0.05}


@pytest.mark.asyncio
async def test_a_clone_used_again_between_two_looks_starts_over():
    old, new, other = _scope("s", "t-old"), _scope("s", "t-new"), _scope("o", "t-o")
    old_dir = _clone(old)
    _clone(new), _clone(other)
    store, clock = _Scopes([new, other]), _Clock()
    sweeper = _sweeper(store, clock)
    await sweeper.sweep_once(_INTERVAL)
    store.stored["s"] = old
    clock.now += _INTERVAL
    await sweeper.sweep_once(_INTERVAL)
    store.stored["s"] = new

    clock.now += _INTERVAL
    third = await sweeper.sweep_once(_INTERVAL)

    assert third.removed == 0 and old_dir.exists()


@pytest.mark.asyncio
async def test_a_scope_stored_since_the_look_keeps_its_clone():
    """The look's listing does not have tenant-c; the store, read again under
    the clone's lock right before the removal, does."""
    unused = _scope("tenant-c", "t-c")
    used = [_scope("tenant-a", "t-a"), _scope("tenant-b", "t-b")]
    unused_dir = _clone(unused)
    for scope in used:
        _clone(scope)
    store, clock = _Scopes(used), _Clock()
    sweeper = _sweeper(store, clock)
    await sweeper.sweep_once(_INTERVAL)
    store.listings = [list(used)]
    store.stored["tenant-c"] = unused

    clock.now += _INTERVAL
    outcome = await sweeper.sweep_once(_INTERVAL)

    assert (outcome.removed, outcome.used_again) == (0, 1)
    assert unused_dir.exists()


@pytest.mark.asyncio
async def test_a_scope_a_branch_names_that_the_listing_missed_stops_the_look():
    """The clone's branch names tenant-c, which is stored and uses it, but no
    listing returns it: the store cannot be trusted this look."""
    scope = _scope("tenant-c", "t-c")
    used = [_scope("tenant-a", "t-a"), _scope("tenant-b", "t-b")]
    clone = _clone(scope, branches=["tenant-c"])
    for other in used:
        _clone(other)
    store, clock = _Scopes(used), _Clock()
    sweeper = _sweeper(store, clock)
    await sweeper.sweep_once(_INTERVAL)
    store.stored["tenant-c"] = scope
    store.listings = [list(used), list(used)]

    clock.now += _INTERVAL
    outcome = await sweeper.sweep_once(_INTERVAL)

    assert outcome.outcome == "store_inconsistent"
    assert clone.exists()


@pytest.mark.parametrize("listed", ["none", "most-unused"])
@pytest.mark.asyncio
async def test_a_store_that_cannot_vouch_for_its_clones_removes_nothing(listed):
    """No scope at all, or more than half the clones unused: what a store that
    lost its scopes, or a server pointed at another store, looks like."""
    scopes = [_scope(f"s{i}", f"t-{i}") for i in range(3)]
    dirs = [_clone(scope) for scope in scopes]
    store = _Scopes([] if listed == "none" else scopes[:1])
    clock = _Clock()
    sweeper = _sweeper(store, clock)

    for _ in range(3):
        outcome = await sweeper.sweep_once(_INTERVAL)
        clock.now += _INTERVAL
        assert outcome.outcome == "refused"

    assert all(d.exists() for d in dirs)


@pytest.mark.asyncio
async def test_with_the_share_raised_to_one_an_emptied_store_s_clones_go(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_MAX_SHARE", 1.0)
    dirs = [_clone(_scope(f"s{i}", f"t-{i}")) for i in range(3)]
    clock = _Clock()
    sweeper = _sweeper(_Scopes(), clock)

    await sweeper.sweep_once(_INTERVAL)
    clock.now += _INTERVAL
    outcome = await sweeper.sweep_once(_INTERVAL)

    assert outcome.removed == 3
    assert not any(d.exists() for d in dirs)


@pytest.mark.asyncio
async def test_a_store_that_fails_forgets_every_sighting():
    old, new, other = _scope("s", "t-old"), _scope("s", "t-new"), _scope("o", "t-o")
    old_dir = _clone(old)
    _clone(new), _clone(other)
    store, clock = _Scopes([new, other]), _Clock()
    sweeper = _sweeper(store, clock)
    await sweeper.sweep_once(_INTERVAL)
    store.fail = True
    clock.now += _INTERVAL
    assert (await sweeper.sweep_once(_INTERVAL)).outcome == "store_error"
    store.fail = False

    clock.now += _INTERVAL
    assert (await sweeper.sweep_once(_INTERVAL)).removed == 0
    clock.now += _INTERVAL
    assert (await sweeper.sweep_once(_INTERVAL)).removed == 1
    assert not old_dir.exists()


@pytest.mark.parametrize("held", ["lock_source", "git_op", "clone_lock", "repack_lock"])
@pytest.mark.asyncio
async def test_a_clone_something_holds_is_kept_for_the_next_look(held, monkeypatch):
    old, new, other = _scope("s", "t-old"), _scope("s", "t-new"), _scope("o", "t-o")
    old_dir = _clone(old)
    _clone(new), _clone(other)
    source_id = GitPolicyFetcher.source_id(old.policy)
    store, clock = _Scopes([new, other]), _Clock()
    sweeper = _sweeper(store, clock)
    await sweeper.sweep_once(_INTERVAL)
    clock.now += _INTERVAL
    release = None
    if held == "lock_source":
        lock = asyncio.Lock()
        await lock.acquire()
        GitPolicyFetcher.repo_locks[source_id] = lock
        release = lock.release
    elif held == "git_op":
        in_flight = {source_id}
        monkeypatch.setattr(
            git_fetcher_module, "git_op_in_flight", lambda key: key in in_flight
        )
        release = in_flight.clear
    elif held == "clone_lock":
        fd = git_cli.take_clone_lock(old_dir)
        release = lambda: git_cli.drop_clone_lock(fd)  # noqa: E731
    else:
        fd = git_fetcher_module._take_repack_lock(_clones())
        release = lambda: git_fetcher_module._drop_repack_lock(fd)  # noqa: E731

    try:
        kept = await sweeper.sweep_once(_INTERVAL)
    finally:
        if release is not None:
            release()

    assert (kept.removed, kept.busy) == (0, 1)
    assert old_dir.exists()
    clock.now += _INTERVAL
    assert (await sweeper.sweep_once(_INTERVAL)).removed == 1
    assert not old_dir.exists()


@pytest.mark.asyncio
async def test_only_clone_directories_are_counted_or_removed(tmp_path):
    """Symlinks named like a clone, host-key records, lock files, hung-op
    markers, libgit2's home and a clone being made beside its path are
    neither counted nor removed as clones. A lock file that no op holds, of
    a clone that is gone, goes at the first look, with no second sighting."""
    new, other = _scope("s", "t-new"), _scope("o", "t-o")
    _clone(new), _clone(other)
    clones = _clones()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (clones / ("a" * 64 + "-0")).symlink_to(target)
    leftovers = [
        clones / ".libgit2-home",
        clones / f".{'b' * 64}-0.clone-1234",
        clones / f"{'c' * 64}-0.hung",
    ]
    for path in leftovers:
        path.mkdir()
    (clones / f".{'d' * 64}-0.lock").write_text("")
    (clones / ".host-0123.known_hosts").write_text("")
    clock = _Clock()
    sweeper = _sweeper(_Scopes([new, other]), clock)

    first = await sweeper.sweep_once(_INTERVAL)
    clock.now += _INTERVAL
    outcome = await sweeper.sweep_once(_INTERVAL)

    assert (first.lock_files_removed, outcome.lock_files_removed) == (1, 0)
    assert (outcome.counted, outcome.unused, outcome.removed) == (2, 0, 0)
    assert target.exists() and all(p.exists() for p in leftovers)
    assert sorted(os.listdir(clones)) == sorted(
        [
            ".host-0123.known_hosts",
            ".libgit2-home",
            f".{'b' * 64}-0.clone-1234",
            "a" * 64 + "-0",
            f"{'c' * 64}-0.hung",
            GitPolicyFetcher.source_id(new.policy),
            GitPolicyFetcher.source_id(other.policy),
        ]
    )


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
async def test_a_clone_being_made_keeps_its_lock_file_while_its_op_runs():
    """A clone that a git op of another process is making has no directory at
    its path yet: git clones into one beside it, under the clone's lock. No
    look removes that lock file, its record or that directory while the op
    holds the lock. Once the op's process is gone, the next look removes what
    it left, then the lock file.

    Mutation: removing a lock file of a clone that is gone without taking its
    lock removes it under the running clone.
    """
    scope = _scope("s", "t-1")
    _clone(scope)
    path = _clones() / ("b" * 64 + "-0")
    being_made = path.parent / f".{path.name}.clone-0123456789abcdef"
    (being_made / ".git").mkdir(parents=True)
    lock = git_cli.clone_lock_path(path)
    clock = _Clock()
    sweeper = _sweeper(_Scopes([scope]), clock)
    op = subprocess.Popen(
        [sys.executable, "-c", _OP_OF_ANOTHER_PROCESS, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert op.stdout is not None
        assert op.stdout.readline() == "holding\n"
        held = [await sweeper.sweep_once(_INTERVAL)]
        clock.now += _INTERVAL
        held.append(await sweeper.sweep_once(_INTERVAL))

        assert [outcome.lock_files_removed for outcome in held] == [0, 0]
        assert lock.read_text() == f"{op.pid}\n"
        assert being_made.is_dir() and not path.exists()
    finally:
        op.kill()
        op.communicate()

    clock.now += _INTERVAL
    assert (await sweeper.sweep_once(_INTERVAL)).lock_files_removed == 1
    assert not being_made.exists() and not lock.exists()


def test_a_clone_already_gone_is_none_and_one_held_is_kept(tmp_path):
    clones = tmp_path / "git_sources"
    clone = clones / ("e" * 64 + "-0")
    (clone / ".git").mkdir(parents=True)

    assert reclaim_clone_dir_unless_busy(str(clones / ("f" * 64 + "-0"))) is None
    fd = git_cli.take_clone_lock(clone)
    try:
        assert reclaim_clone_dir_unless_busy(str(clone)) is False
    finally:
        git_cli.drop_clone_lock(fd)
    assert clone.exists()
    assert reclaim_clone_dir_unless_busy(str(clone)) is True
    assert not clone.exists()


def test_the_sweep_is_on_by_default_with_half_the_clones_allowed_unused():
    entries = opal_server_config.entries

    assert entries["SCOPES_ORPHAN_SWEEP_INTERVAL"].default == 600.0
    assert entries["SCOPES_ORPHAN_SWEEP_MAX_SHARE"].default == 0.5


@pytest.mark.asyncio
async def test_a_required_repository_keeps_the_clones_readiness_waits_for(
    monkeypatch,
):
    """Readiness waits for the clones the stored scopes on a required URL use,
    one per set of credentials (scopes.readiness): those stay.

    The clone a rotated token left on that URL is one no scope uses, and
    goes; so does the clone named by the URL alone, which no stored
    scope on it uses.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_URL])
    old, new = _scope("tenant-a", "t-old"), _scope("tenant-a", "t-new")
    others = [_scope(f"tenant-{i}", f"t-{i}", url=_OTHER_URL) for i in range(3)]
    by_url = _clones() / GitPolicyFetcher.repo_source_ids(_URL)[0]
    old_dir, new_dir = _clone(old), _clone(new)
    other_dirs = [_clone(scope) for scope in others]
    (by_url / ".git").mkdir(parents=True)
    store, clock = _Scopes([new, *others]), _Clock()
    sweeper = _sweeper(store, clock)

    await sweeper.sweep_once(_INTERVAL)
    clock.now += _INTERVAL
    second = await sweeper.sweep_once(_INTERVAL)

    assert second.removed == 2
    assert not old_dir.exists() and not by_url.exists()
    assert new_dir.exists() and all(d.exists() for d in other_dirs)


@pytest.mark.asyncio
async def test_a_required_repository_no_stored_scope_uses_keeps_its_url_clone(
    monkeypatch,
):
    """With no stored scope on a required URL, readiness waits for the clone a
    source without credentials makes (repo_source_ids): it stays, and is not
    judged against the share."""
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_URL])
    by_url = _clones() / GitPolicyFetcher.repo_source_ids(_URL)[0]
    (by_url / ".git").mkdir(parents=True)
    used = _scope("tenant-b", "t-b", url=_OTHER_URL)
    _clone(used)
    store, clock = _Scopes([used]), _Clock()
    sweeper = _sweeper(store, clock)

    await sweeper.sweep_once(_INTERVAL)
    clock.now += _INTERVAL
    second = await sweeper.sweep_once(_INTERVAL)

    assert (second.counted, second.unused, second.removed) == (2, 0, 0)
    assert by_url.exists()


@pytest.mark.asyncio
async def test_a_required_repository_not_cloned_yet_counts_on_neither_side(
    monkeypatch,
):
    """A required URL no stored scope uses, whose clone is not on disk (no
    sync has made it yet): what is judged is the clones counted on disk, so
    the clone it will have neither tips the share nor is looked at, and the
    orphan beside the used clone goes.

    Mutation: judging the required clones that are not on disk too refuses
    the look, as two of three clones unused, and fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_URL])
    used = _scope("tenant-b", "t-b", url=_OTHER_URL)
    _clone(used)
    orphan = _clone(_scope("tenant-c", "t-c", url=_OTHER_URL))
    store, clock = _Scopes([used]), _Clock()
    sweeper = _sweeper(store, clock)

    first = await sweeper.sweep_once(_INTERVAL)
    clock.now += _INTERVAL
    second = await sweeper.sweep_once(_INTERVAL)

    assert (first.outcome, first.counted, first.unused) == ("nothing", 2, 1)
    assert (second.outcome, second.removed) == ("removed", 1)
    assert not orphan.exists()
    assert not (_clones() / GitPolicyFetcher.repo_source_ids(_URL)[0]).exists()
