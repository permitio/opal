"""SCOPES_GIT_MIN_FREE_BYTES: the free space the scope clones' filesystem
keeps.

A new clone or a fetch is refused before it starts while less is free, and
one that runs is stopped once less is free, leaving the clone as it was (a
new one is not left behind). The op counts as a failure on the server's own
side: an ERROR that names the free space, the threshold and the setting,
reason `local`, no backoff. Existing clones keep being served.
"""

import asyncio
import shutil
import time
import uuid
from pathlib import Path

import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import LowDiskSpaceError, cli_clone, cli_fetch
from opal_server.git_fetcher import GitCallback, GitPolicyFetcher

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_FLOOR = 1_000_000


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", _FLOOR)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


class _Disk:
    """What the clones' filesystem has free: ``free`` bytes, or, once ``after``
    reads have been answered, ``then``; the paths asked about."""

    def __init__(self, free: int) -> None:
        self.free = free
        self.after = None
        self.then = None
        self.asked = []

    def __call__(self, path) -> int:
        self.asked.append(Path(path))
        if self.after is not None and len(self.asked) > self.after:
            return self.then
        return self.free


@pytest.fixture
def disk(monkeypatch):
    fake = _Disk(10 * _FLOOR)
    monkeypatch.setattr(git_cli, "free_bytes", fake)
    return fake


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData(auth_type="none")
    )


def _fetcher(base: Path, url: str) -> GitPolicyFetcher:
    return GitPolicyFetcher(base, "scope-a", _source(url))


def _refs(path: Path) -> dict:
    repo = pygit2.Repository(str(path))
    try:
        return {
            name: str(repo.references[name].resolve().target)
            for name in repo.references
            if name.startswith("refs/remotes/") and not name.endswith("/HEAD")
        }
    finally:
        repo.free()


def _clone_at(path: Path, origin_url: str, url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pygit2.clone_repository(origin_url, str(path)).free()
    repo = pygit2.Repository(str(path))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


def _pack_leftovers(clone: Path) -> list:
    pack = clone / ".git" / "objects" / "pack"
    return sorted(
        p.name
        for p in pack.iterdir()
        if p.name.startswith(("tmp_", ".tmp-", "pack_git2_")) or p.suffix == ".keep"
    )


def test_the_floor_is_unset_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_SCOPES_GIT_MIN_FREE_BYTES", raising=False)
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MIN_FREE_BYTES is None


_MIB, _GIB = 2**20, 2**30


@pytest.fixture
def size(monkeypatch):
    """The size of the clones' filesystem, as statvfs gives it."""
    sizes = {"total": 20 * _GIB}
    monkeypatch.setattr(git_cli, "filesystem_bytes", lambda path: sizes["total"])
    return sizes


@pytest.mark.parametrize(
    "total, floor",
    [
        (24 * _MIB, 24 * _MIB // 10),
        (1 * _GIB, _GIB // 10),
        (5 * _GIB, 512 * _MIB),
        (20 * _GIB, 512 * _MIB),
    ],
)
@pytest.mark.asyncio
async def test_unset_the_floor_is_the_smaller_of_512_mib_and_a_tenth_of_the_disk(
    total, floor, disk, size, git_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", None)
    size["total"] = total
    disk.free = floor

    await _fetcher(tmp_path / "base", git_origin.url).fetch_and_notify_on_changes()
    disk.free = floor - 1
    with pytest.raises(
        LowDiskSpaceError, match=f"SCOPES_GIT_MIN_FREE_BYTES \\({floor} "
    ):
        await _fetcher(tmp_path / "other", git_origin.url)._clone_repository()


@pytest.mark.asyncio
async def test_unset_a_small_clones_volume_with_room_keeps_cloning(
    disk, size, git_origin, tmp_path, monkeypatch
):
    """A 1 GiB volume holding 600 MiB of clones: 424 MiB free, over a tenth."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", None)
    size["total"] = _GIB
    disk.free = _GIB - 600 * _MIB
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.asyncio
async def test_a_floor_set_wins_over_the_disk_s_share(
    disk, size, git_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", 1000)
    size["total"] = 24 * _MIB
    disk.free = 1000
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


def test_the_filesystem_s_size_is_statvfs_s(tmp_path):
    usage = shutil.disk_usage(tmp_path)

    assert git_cli.filesystem_bytes(tmp_path / "not" / "made") == usage.total


def test_the_free_space_is_the_filesystem_s(tmp_path):
    usage = shutil.disk_usage(tmp_path)

    free = git_cli.free_bytes(tmp_path / "not" / "made" / "yet")

    assert abs(free - usage.free) < 2**30


@pytest.mark.parametrize("backend", ["cli", "libgit2"])
@pytest.mark.asyncio
async def test_a_clone_is_refused_while_the_disk_is_below_the_floor(
    backend, disk, git_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", backend == "cli"
    )
    disk.free = _FLOOR - 1
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    with pytest.raises(LowDiskSpaceError) as refused:
        await fetcher._clone_repository()

    message = str(refused.value)
    assert str(_FLOOR - 1) in message and str(_FLOOR) in message
    assert "SCOPES_GIT_MIN_FREE_BYTES" in message
    assert not fetcher._repo_path.exists()
    assert disk.asked and all(
        fetcher._repo_path.parent == p or fetcher._repo_path.parent in p.parents
        for p in disk.asked
    ), disk.asked


@pytest.mark.parametrize("backend", ["cli", "libgit2"])
@pytest.mark.asyncio
async def test_a_refused_sync_is_a_local_failure_and_the_clone_is_still_served(
    backend, disk, git_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", backend == "cli"
    )
    counted = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, value=1, tags=None: counted.append((metric, tags)),
    )
    fetcher = _fetcher(tmp_path / "base", git_origin.url)
    await fetcher.fetch_and_notify_on_changes()
    before = _refs(fetcher._repo_path)
    git_origin.commit("master", {"later.rego": "package later\n"})
    disk.free = _FLOOR - 1

    with capture_records() as logs:
        await _fetcher(tmp_path / "base", git_origin.url).fetch_and_notify_on_changes(
            force_fetch=True
        )

    assert (
        "opal_server.scopes.git_op_failures",
        {"op": "fetch", "reason": "local"},
    ) in (counted)
    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert any("SCOPES_GIT_MIN_FREE_BYTES" in e for e in errors), errors
    assert fetcher._backoff_entry() is None
    assert _refs(fetcher._repo_path) == before
    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.asyncio
async def test_above_the_floor_a_clone_runs(disk, git_origin, tmp_path):
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.parametrize("floor", [0, -1])
@pytest.mark.asyncio
async def test_a_floor_of_zero_or_less_checks_nothing(
    floor, disk, git_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", floor)
    disk.free = 0
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)
    assert disk.asked == []


@pytest.mark.asyncio
async def test_a_git_fetch_that_takes_the_disk_below_the_floor_is_stopped(
    disk, git_origin, tmp_path, blackhole
):
    """Git, waiting on its remote, is stopped once the disk is below the floor,
    well before its timeout; the clone is as it was, its lock free and nothing
    of the fetch left in it."""
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    before = _refs(clone)
    disk.after, disk.then = 1, _FLOOR - 1

    with pytest.raises(LowDiskSpaceError) as stopped:
        await asyncio.wait_for(
            cli_fetch(
                clone, "origin", _source(git_origin.url), prune=False, timeout=60
            ),
            30,
        )

    assert "SCOPES_GIT_MIN_FREE_BYTES" in str(stopped.value)
    assert _refs(clone) == before
    assert _pack_leftovers(clone) == []
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None
    git_cli.drop_clone_lock(fd)


@pytest.mark.asyncio
async def test_a_git_clone_that_takes_the_disk_below_the_floor_leaves_no_clone(
    disk, tmp_path, blackhole
):
    clone = tmp_path / "clones" / "src"
    disk.after, disk.then = 1, _FLOOR - 1
    url = f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}"

    with pytest.raises(LowDiskSpaceError):
        await asyncio.wait_for(
            cli_clone(url, clone, _source(url), remote="origin", timeout=60), 30
        )

    assert not clone.exists()
    lock = git_cli.clone_lock_path(clone).name
    assert [p.name for p in clone.parent.iterdir() if p.name != lock] == []


@pytest.mark.asyncio
async def test_a_git_op_above_the_floor_is_not_stopped(disk, git_origin, tmp_path):
    clone = tmp_path / "clones" / "src"

    await cli_clone(
        git_origin.url, clone, _source(git_origin.url), remote="origin", timeout=60
    )

    assert _refs(clone)


class _Stats:
    def __init__(self, received_bytes: int) -> None:
        self.received_bytes = received_bytes


def test_libgit2_stops_a_download_once_the_disk_is_below_the_floor(disk, tmp_path):
    callback = GitCallback(_source("https://repo.example.test/r.git"), tmp_path)
    callback.transfer_progress(_Stats(10))
    disk.free = _FLOOR - 1
    time.sleep(0.6)

    with pytest.raises(LowDiskSpaceError, match="SCOPES_GIT_MIN_FREE_BYTES"):
        callback.transfer_progress(_Stats(20))


def test_libgit2_reads_the_free_space_at_most_a_few_times_a_second(disk, tmp_path):
    callback = GitCallback(_source("https://repo.example.test/r.git"), tmp_path)

    for n in range(10_000):
        callback.transfer_progress(_Stats(n))

    assert 1 <= len(disk.asked) <= 3


@pytest.mark.fetch_backend("libgit2")
@pytest.mark.asyncio
async def test_a_libgit2_clone_stopped_below_the_floor_leaves_no_clone(
    disk, git_http, make_origin, tmp_path
):
    make_origin(git_http.root / "repo.git")
    url = f"http://127.0.0.1:{git_http.server_address[1]}/repo.git"
    disk.after, disk.then = 1, _FLOOR - 1
    fetcher = _fetcher(tmp_path / "base", url)

    with pytest.raises(LowDiskSpaceError):
        await fetcher._clone_repository()

    assert not fetcher._discover_repository(fetcher._repo_path)
