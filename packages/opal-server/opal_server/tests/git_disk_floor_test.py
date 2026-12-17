"""SCOPES_GIT_MIN_FREE_BYTES: the free space the scope clones' filesystem keeps.

A new clone or a fetch is refused before it starts while less is free, and
one that runs is stopped once less is free, leaving the clone as it was (a
new one is not left behind). The op counts as a failure on the server's own
side: an ERROR that names the free space, the threshold and the setting,
reason `local`, no backoff. Existing clones keep being served.
"""

import asyncio
import shutil
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import LowDiskSpaceError, cli_clone, cli_fetch
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.git_clone import clone_at as _clone_at
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.git_clone import git_source as _source
from opal_server.tests.git_clone import remote_refs as _refs

if TYPE_CHECKING:
    from opal_server.tests.conftest import GitOrigin

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_FLOOR = 1_000_000


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", _FLOOR)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


class _Disk:
    """What the clones' filesystem has free, and the paths asked about.

    It has ``free`` bytes, or, once ``after`` reads have been answered, ``then``.
    """

    def __init__(self, free: int) -> None:
        self.free = free
        self.after: int | None = None
        self.then: int | None = None
        self.asked: list[Path] = []

    def __call__(self, path: Path) -> int:
        self.asked.append(Path(path))
        if self.after is not None and len(self.asked) > self.after:
            assert self.then is not None, "a test that sets after sets then"
            return self.then
        return self.free


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> _Disk:
    fake = _Disk(10 * _FLOOR)
    monkeypatch.setattr(git_cli, "free_bytes", fake)
    return fake


def _fetcher(base: Path, url: str) -> GitPolicyFetcher:
    return GitPolicyFetcher(base, "scope-a", _source(url))


def _pack_leftovers(clone: Path) -> list[str]:
    pack = clone / ".git" / "objects" / "pack"
    return sorted(
        p.name
        for p in pack.iterdir()
        if p.name.startswith(("tmp_", ".tmp-", "pack_git2_")) or p.suffix == ".keep"
    )


def test_the_floor_is_unset_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_SCOPES_GIT_MIN_FREE_BYTES", raising=False)
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MIN_FREE_BYTES is None


_MIB, _GIB = 2**20, 2**30


@pytest.fixture
def size(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The size of the clones' filesystem, as statvfs gives it."""
    sizes = {"total": 20 * _GIB}
    monkeypatch.setattr(git_cli, "filesystem_bytes", lambda _path: sizes["total"])
    return sizes


@pytest.mark.parametrize(
    ("total", "floor"),
    [
        (24 * _MIB, 24 * _MIB // 10),
        (1 * _GIB, _GIB // 10),
        (5 * _GIB, 512 * _MIB),
        (20 * _GIB, 512 * _MIB),
    ],
)
@pytest.mark.asyncio
async def test_unset_the_floor_is_the_smaller_of_512_mib_and_a_tenth_of_the_disk(
    *,
    total: int,
    floor: int,
    disk: _Disk,
    size: dict[str, int],
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", None)
    size["total"] = total
    disk.free = floor
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)
    disk.free = floor - 1
    with pytest.raises(LowDiskSpaceError, match=f"SCOPES_GIT_MIN_FREE_BYTES \\({floor} "):
        await _fetcher(tmp_path / "other", git_origin.url)._clone_measured()


@pytest.mark.asyncio
async def test_unset_a_small_clones_volume_with_room_keeps_cloning(
    disk: _Disk,
    size: dict[str, int],
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 1 GiB volume holding 600 MiB of clones: 424 MiB free, over a tenth."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", None)
    size["total"] = _GIB
    disk.free = _GIB - 600 * _MIB
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.asyncio
async def test_a_floor_set_wins_over_the_disk_s_share(
    disk: _Disk,
    size: dict[str, int],
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", 1000)
    size["total"] = 24 * _MIB
    disk.free = 1000
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


def test_the_filesystem_s_size_is_statvfs_s(tmp_path: Path) -> None:
    usage = shutil.disk_usage(tmp_path)

    assert git_cli.filesystem_bytes(tmp_path / "not" / "made") == usage.total


def test_the_free_space_is_the_filesystem_s(tmp_path: Path) -> None:
    usage = shutil.disk_usage(tmp_path)

    free = git_cli.free_bytes(tmp_path / "not" / "made" / "yet")

    assert abs(free - usage.free) < 2**30


@pytest.mark.asyncio
async def test_a_clone_is_refused_while_the_disk_is_below_the_floor(
    disk: _Disk, git_origin: GitOrigin, tmp_path: Path
) -> None:
    disk.free = _FLOOR - 1
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    with pytest.raises(LowDiskSpaceError) as refused:
        await fetcher._clone_measured()

    message = str(refused.value)
    assert str(_FLOOR - 1) in message
    assert str(_FLOOR) in message
    assert "SCOPES_GIT_MIN_FREE_BYTES" in message
    assert not fetcher._repo_path.exists()
    assert disk.asked
    assert all(
        fetcher._repo_path.parent == p or fetcher._repo_path.parent in p.parents for p in disk.asked
    ), disk.asked


@pytest.mark.asyncio
async def test_a_refused_sync_is_a_local_failure_and_the_clone_is_still_served(
    disk: _Disk, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: counted.append((metric, tags)),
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


@pytest.mark.parametrize("floor", [0, -1])
@pytest.mark.asyncio
async def test_a_floor_of_zero_or_less_checks_nothing(
    floor: int, disk: _Disk, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", floor)
    disk.free = 0
    fetcher = _fetcher(tmp_path / "base", git_origin.url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)
    assert disk.asked == []


@pytest.mark.asyncio
async def test_a_git_fetch_that_takes_the_disk_below_the_floor_is_stopped(
    disk: _Disk, git_origin: GitOrigin, tmp_path: Path, blackhole: int
) -> None:
    """Git, waiting on its remote, is stopped once the disk is below the floor.

    That is well before its timeout; the clone is as it was, its lock free and nothing
    of the fetch left in it.
    """
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    before = _refs(clone)
    disk.after, disk.then = 1, _FLOOR - 1

    with pytest.raises(LowDiskSpaceError) as stopped:
        await asyncio.wait_for(
            cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=60),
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
    disk: _Disk, tmp_path: Path, blackhole: int
) -> None:
    clone = tmp_path / "clones" / "src"
    disk.after, disk.then = 1, _FLOOR - 1
    url = f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}"

    with pytest.raises(LowDiskSpaceError):
        await asyncio.wait_for(cli_clone(url, clone, _source(url), remote="origin", timeout=60), 30)

    assert not clone.exists()
    lock = git_cli.clone_lock_path(clone).name
    assert [p.name for p in clone.parent.iterdir() if p.name != lock] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("disk")
async def test_a_git_op_above_the_floor_is_not_stopped(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    clone = tmp_path / "clones" / "src"

    await cli_clone(git_origin.url, clone, _source(git_origin.url), remote="origin", timeout=60)

    assert _refs(clone)
