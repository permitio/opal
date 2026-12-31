"""SCOPES_GIT_MAX_TOTAL_CLONE_BYTES: the most the scope clones may take on disk together.

Their total is scanned once (an op's first check), each clone measured
again after its own ops, never all of them per op; read again, at most once
a minute, before an op is refused. At or over the limit a new clone or a
fetch is refused, and one that runs is stopped once its download takes the
total there, as for SCOPES_GIT_MIN_FREE_BYTES: an ERROR naming the total,
the limit and the setting; the clones on disk keep being served.
"""

import asyncio
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli, git_fetcher
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import LowDiskSpaceError, cli_fetch
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import clone_at as _clone_at
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.git_clone import git_source as _source

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(git_cli, "_clone_sizes", {})


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every path whose size on disk is measured."""
    paths: list[Path] = []
    measure = git_cli._disk_bytes

    def _disk_bytes(path: Path) -> int:
        paths.append(Path(path))
        return measure(path)

    monkeypatch.setattr(git_cli, "_disk_bytes", _disk_bytes)
    return paths


def _limit(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES", value)


def _fetcher(base: Path, url: str, scope: str = "scope-a") -> GitPolicyFetcher:
    return GitPolicyFetcher(base, scope, _source(url))


def _clones(base: Path) -> Path:
    return GitPolicyFetcher.base_dir(base)


def _taken(base: Path) -> int:
    """What the clones take together, read whole now."""
    return git_cli.clones_total(_clones(base), again=True)


def test_it_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_TOTAL_CLONE_BYTES", raising=False)
    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MAX_TOTAL_CLONE_BYTES == 0


@pytest.mark.asyncio
async def test_at_the_limit_a_new_clone_is_refused(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make_origin(tmp_path / "first.git")
    second = make_origin(tmp_path / "second.git")
    base = tmp_path / "base"
    await _fetcher(base, first.url).fetch_and_notify_on_changes()
    _limit(monkeypatch, _taken(base))
    fetcher = _fetcher(base, second.url, "scope-b")

    with pytest.raises(LowDiskSpaceError) as refused:
        await fetcher._clone_measured()

    message = str(refused.value)
    assert str(_taken(base)) in message
    assert "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES" in message
    assert not fetcher._repo_path.exists()


@pytest.mark.asyncio
async def test_a_refused_fetch_leaves_the_clone_served(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: counted.append((metric, tags)),
    )
    base = tmp_path / "base"
    fetcher = _fetcher(base, git_origin.url)
    await fetcher.fetch_and_notify_on_changes()
    _limit(monkeypatch, _taken(base))

    with capture_records() as logs:
        await _fetcher(base, git_origin.url).fetch_and_notify_on_changes(force_fetch=True)

    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert any("SCOPES_GIT_MAX_TOTAL_CLONE_BYTES" in e for e in errors), errors
    assert (
        "opal_server.scopes.git_op_failures",
        {"op": "fetch", "reason": "local"},
    ) in (counted)
    assert fetcher._backoff_entry() is None
    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.asyncio
async def test_below_the_limit_clones_run_and_count(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second clone fits; it takes the total to the limit, so the third is refused."""
    origins = [make_origin(tmp_path / f"o{n}.git") for n in range(3)]
    base = tmp_path / "base"
    await _fetcher(base, origins[0].url, "s0").fetch_and_notify_on_changes()
    _limit(monkeypatch, _taken(base) + 1)

    await _fetcher(base, origins[1].url, "s1").fetch_and_notify_on_changes()
    third = _fetcher(base, origins[2].url, "s2")
    with pytest.raises(LowDiskSpaceError):
        await third._clone_measured()


@pytest.mark.asyncio
async def test_an_op_measures_its_own_clone_not_all_of_them(
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured: list[Path],
) -> None:
    origins = [make_origin(tmp_path / f"o{n}.git") for n in range(3)]
    base = tmp_path / "base"
    for n, origin in enumerate(origins[:2]):
        await _fetcher(base, origin.url, f"s{n}").fetch_and_notify_on_changes()
    _limit(monkeypatch, 10**12)
    measured.clear()

    first = _fetcher(base, origins[2].url, "s2")
    await first.fetch_and_notify_on_changes()
    scanned = list(measured)
    measured.clear()
    await _fetcher(base, origins[2].url, "s2").fetch_and_notify_on_changes(force_fetch=True)

    assert {p.name for p in scanned} >= {
        GitPolicyFetcher.source_id(_source(o.url)) for o in origins[:2]
    }
    assert measured
    assert all(p == first._repo_path or first._repo_path in p.parents for p in measured), measured


@pytest.mark.asyncio
async def test_a_clone_removed_counts_no_more_once_read_again(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_cli, "_RESCAN_SECONDS", 0.0)
    first = make_origin(tmp_path / "first.git")
    second = make_origin(tmp_path / "second.git")
    base = tmp_path / "base"
    gone = _fetcher(base, first.url)
    await gone.fetch_and_notify_on_changes()
    _limit(monkeypatch, _taken(base))
    with pytest.raises(LowDiskSpaceError):
        await _fetcher(base, second.url, "s2")._clone_measured()

    shutil.rmtree(gone._repo_path)

    fetcher = _fetcher(base, second.url, "s2")
    await fetcher.fetch_and_notify_on_changes()
    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.asyncio
async def test_a_clone_this_server_removed_counts_no_more_at_once(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone made again right after it has its room, before every clone is read again."""
    base = tmp_path / "base"
    gone, kept = (_fetcher(base, make_origin(tmp_path / f"{n}.git").url, n) for n in ("a", "b"))
    _limit(monkeypatch, 10**12)
    for fetcher in (gone, kept):
        await fetcher.fetch_and_notify_on_changes()
    both = git_cli.clones_total(_clones(base))

    assert git_fetcher._rmtree_unless_locked(str(gone._repo_path))

    assert 0 < git_cli.clones_total(_clones(base)) < both


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.asyncio
async def test_a_limit_of_zero_or_less_reads_no_other_clone(
    value: int,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured: list[Path],
) -> None:
    """Only the clone an op is on is measured, for SCOPES_GIT_MAX_CLONE_BYTES (on by default)."""
    _limit(monkeypatch, value)
    origins = [make_origin(tmp_path / f"o{n}.git") for n in range(2)]
    base = tmp_path / "base"
    for n, origin in enumerate(origins):
        await _fetcher(base, origin.url, f"s{n}").fetch_and_notify_on_changes()
    measured.clear()

    fetcher = _fetcher(base, origins[0].url, "s0")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    own = fetcher._repo_path
    assert all(p == own or own in p.parents for p in measured), measured


@pytest.mark.asyncio
async def test_with_no_limit_on_a_clone_either_nothing_is_measured(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, measured: list[Path]
) -> None:
    _limit(monkeypatch, 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 0)

    await _fetcher(tmp_path / "base", git_origin.url).fetch_and_notify_on_changes()

    assert measured == []


@pytest.mark.asyncio
async def test_a_git_fetch_whose_download_crosses_the_limit_is_stopped(
    git_origin: GitOrigin, tmp_path: Path, blackhole: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    _limit(monkeypatch, git_cli.clones_total(clone.parent) + 1_000_000)
    pack = clone / ".git" / "objects" / "pack"

    def _download() -> None:
        """Called as git starts: what the clone held is read by then."""
        (pack / "tmp_pack_test").write_bytes(b"x" * 2_000_000)

    with pytest.raises(LowDiskSpaceError, match="SCOPES_GIT_MAX_TOTAL_CLONE_BYTES"):
        await asyncio.wait_for(
            cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=60,
                on_started=_download,
            ),
            30,
        )

    assert not (pack / "tmp_pack_test").exists()
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None
    git_cli.drop_clone_lock(fd)
