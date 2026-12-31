"""SCOPES_GIT_MAX_CLONE_BYTES: a scope clone may not grow past it.

5 GiB by default; 0 or less sets no limit. A clone or fetch is stopped once
the clone, with what git has downloaded into it so far, passes the limit
(read every half second while git runs): a stopped clone leaves nothing, a
stopped fetch leaves the clone as it was. A clone past the limit once a
clone or fetch ended, or was stopped, is removed. Either way the op counts
as failed with reason too_large, the source is backed off, and an ERROR
names the setting.

The same holds for a source served over git's dumb HTTP transport, which
git falls back to on its own when a server's info/refs is not a smart
answer: a static web server serving a bare repository. git then writes
every object it downloads as a loose object (objects/00 to ff), or a whole
pack of the server's (objects/pack, through a .temp file), never through
the pack a smart fetch writes. The watch reads the whole objects directory,
so it stops such a download as it does a smart one, for
SCOPES_GIT_MAX_TOTAL_CLONE_BYTES too. A stopped fetch leaves no partial
object behind; the complete objects it downloaded stay, counted in the
clone's size, for its next fetch to start from.
"""

import asyncio
import datetime as dt
import os
import shutil
import threading
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import (
    CloneTooLargeError,
    LowDiskSpaceError,
    cli_clone,
    cli_fetch,
)
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.conftest import DumbHttpServer, GitHttpServer, GitOrigin
from opal_server.tests.git_clone import RecordedUpdates as _Updates
from opal_server.tests.git_clone import clone_at as _clone_at
from opal_server.tests.git_clone import fresh_fetcher_state, updates_of
from opal_server.tests.git_clone import remote_refs as _refs
from opal_server.tests.scope_policy_clone_wait_test import until

type _HttpServer = GitHttpServer | DumbHttpServer

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_MIB = 1024 * 1024
# The timeout of a clone or fetch: an hour, which no test here waits out. One
# whose download is held ends only if the watch stops it (_stopped), or once
# the test moves the loop's clock past it.
_OP_TIMEOUT = 3600.0


@pytest.fixture(params=["smart", "dumb"])
def http_server(request: pytest.FixtureRequest) -> _HttpServer:
    """A server for the repositories in ``tmp_path / "served"``, over git's smart or dumb HTTP.

    A server for the repositories in ``tmp_path / "served"``, over git's
    smart HTTP transport (git_http) or its dumb one (dumb_http).
    """
    server = request.getfixturevalue("git_http" if request.param == "smart" else "dumb_http")
    return cast("_HttpServer", server)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _OP_TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _OP_TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)


def _limit(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", value)


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData())


def _fetcher(url: str) -> GitPolicyFetcher:
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", _source(url), callbacks=_Updates()
    )


def _errors(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


def _partial_downloads(clone: Path) -> list[str]:
    """The files of a download not yet complete in the clone's objects.

    The files of a download not yet complete in the clone's objects: a
    smart fetch's partial pack (tmp_) and the .keep beside a pack whose
    refs it has not updated; a dumb one's loose object or pack (.temp, or
    the .prev git resumes one from) and a pack's index (tmp_).
    """
    objects = clone / ".git" / "objects"
    return sorted(
        str(path.relative_to(objects))
        for path in objects.rglob("*")
        if path.is_file()
        and (path.suffix in (".temp", ".prev", ".keep") or path.name.startswith("tmp_"))
    )


def _partial_clones(fetcher: GitPolicyFetcher) -> list[str]:
    """The directories a clone into the fetcher's clone path is made in."""
    path = fetcher._repo_path
    mark = f".{path.name}{git_cli._CLONE_DIR_MARK}"
    return [p.name for p in path.parent.iterdir() if p.name.startswith(mark)]


async def _stopped(op: Awaitable[object]) -> None:
    """Await ``op``, whose download is held: that it ends at all is the proof that it was stopped.

    The timeout only turns one that runs on into a failure.
    """
    async with asyncio.timeout(30):
        await op


def _watch_once_stalled(monkeypatch: pytest.MonkeyPatch, server: _HttpServer) -> None:
    """The watch stops a git that waits for the rest of a download, however late it reads.

    The watch of a download finds nothing until ``server`` has sent its
    part: it stops a git that waits for the rest, however late it reads.
    """
    problem = git_cli._DiskWatch.problem
    monkeypatch.setattr(
        git_cli._DiskWatch,
        "problem",
        lambda watch: problem(watch) if server.stalled.is_set() else None,
    )


def test_the_limit_is_5_gib_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_CLONE_BYTES", raising=False)

    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MAX_CLONE_BYTES == 5 * 1024**3


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.asyncio
async def test_a_limit_of_zero_or_less_limits_nothing(
    value: int,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    head = origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, value)
    fetcher = _fetcher(git_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert updates_of(fetcher)[-1][1] == head


@pytest.mark.asyncio
async def test_a_clone_past_the_limit_is_not_kept(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert updates_of(fetcher) == []
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_fetch_past_the_limit_is_not_served(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    first = list(updates_of(fetcher))
    assert failures == []
    assert first
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert updates_of(fetcher) == first
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_fetch_whose_clone_is_not_kept_is_on_record_as_failed(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """It goes on record as done before the clone is measured, and as failed once that is known.

    Git ends here before the watch reads the clone.

    Mutation: leaving the first record has a sync that waited for this fetch go on as if its
    branch were in the clone.
    """
    monkeypatch.setattr(git_cli._DiskWatch, "problem", lambda _watch: None)
    origin = make_origin(git_http.root / "repo.git")
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    before = dt.datetime.now(dt.UTC)

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher._fetched_after("master", before) is False


@pytest.mark.parametrize("held", [_MIB // 4, 2 * _MIB], ids=["within", "past"])
def test_git_is_stopped_for_what_the_clone_takes_and_not_for_a_noted_size_alone(
    held: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the clone took after its last fetch is noted; a repack since makes it smaller.

    Mutation: stopping git for the noted size fails the clone that is within the limit now, and
    reading the clone at each look of the watch counts more than one read.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", 0)
    git_dir = tmp_path / "clone" / ".git"
    objects = git_dir / "objects"
    objects.mkdir(parents=True)
    (objects / "pack-1.pack").write_bytes(os.urandom(held))
    measured = git_cli.git_dir_bytes
    reads: list[Path] = []

    def _counted(path: Path) -> int:
        reads.append(path)
        return measured(path)

    monkeypatch.setattr(git_cli, "git_dir_bytes", _counted)
    watch = git_cli._DiskWatch(
        clones_dir=tmp_path,
        objects_dir=objects,
        clone_limit=_MIB,
        clone_before=8 * _MIB,
        objects_before=git_cli._objects_bytes(objects),
        before_is_noted=True,
    )

    found = [watch.problem() for _ in range(3)]

    assert [isinstance(problem, CloneTooLargeError) for problem in found] == [held > _MIB] * 3
    assert reads == [git_dir]


@pytest.mark.asyncio
async def test_a_clone_within_the_limit_is_served(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    _limit(monkeypatch, 64 * _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    head = origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert updates_of(fetcher)[-1][1] == head


@pytest.mark.asyncio
async def test_git_takes_a_static_server_s_repository_over_the_dumb_transport(
    dumb_http: DumbHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    failures: list[dict[str, str] | None],
) -> None:
    """What the dumb transport's tests stand on.

    git clones from dumb_http, and writes what it downloads as loose objects.
    """
    origin = make_origin(dumb_http.root / "repo.git")
    head = origin.commit("master", {"big.bin": os.urandom(_MIB)})
    fetcher = _fetcher(dumb_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert updates_of(fetcher)[-1][1] == head
    assert any(p.startswith("/repo.git/objects/") for p in dumb_http.paths)
    assert not any("git-upload-pack" in p.partition("?")[0] for p in dumb_http.paths)


@pytest.mark.asyncio
async def test_a_clone_growing_past_the_limit_is_stopped_during_its_download(
    http_server: _HttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """A clone whose download stalls past the limit is stopped once the limit is on disk.

    The server sends 3 MiB of a 4 MiB pack or object, then nothing: git,
    waiting for the rest, is stopped once those 3 MiB are on disk, not at
    its timeout, and nothing of the clone is left.
    """
    origin = make_origin(http_server.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    http_server.stall_after = 3 * _MIB
    _watch_once_stalled(monkeypatch, http_server)
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(http_server.url("repo.git"))

    with capture_records() as logs:
        await _stopped(fetcher.fetch_and_notify_on_changes(force_fetch=True))

    assert failures == [{"op": "clone", "reason": "too_large"}]
    assert http_server.stalled.is_set(), "git was not stopped while it downloaded"
    assert not fetcher._repo_path.exists()
    assert _partial_clones(fetcher) == []
    assert updates_of(fetcher) == []
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_fetch_growing_past_the_limit_is_stopped_and_the_clone_kept(
    http_server: _HttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """A fetch stopped at the limit removes its download, and the clone is still served.

    As for a clone; the clone the fetch was stopped in keeps its refs, the
    pack or object git was downloading is removed, and the clone is still
    served.
    """
    origin = make_origin(http_server.root / "repo.git")
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(http_server.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    first = list(updates_of(fetcher))
    refs = _refs(fetcher._repo_path)
    assert failures == []
    assert first
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    http_server.stall_after = 3 * _MIB
    _watch_once_stalled(monkeypatch, http_server)

    with capture_records() as logs:
        await _stopped(fetcher.fetch_and_notify_on_changes(force_fetch=True))

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert http_server.stalled.is_set(), "git was not stopped while it downloaded"
    assert _refs(fetcher._repo_path) == refs
    assert _partial_downloads(fetcher._repo_path) == []
    assert updates_of(fetcher) == first
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_dumb_http_clone_past_the_total_budget_is_stopped_during_its_download(
    dumb_http: DumbHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = make_origin(dumb_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    dumb_http.stall_after = 3 * _MIB
    _watch_once_stalled(monkeypatch, dumb_http)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES", _MIB)
    url = dumb_http.url("repo.git")
    clones = tmp_path / "clones"

    with pytest.raises(LowDiskSpaceError, match="SCOPES_GIT_MAX_TOTAL_CLONE_BYTES"):
        await _stopped(
            cli_clone(url, clones / "src", _source(url), remote="origin", timeout=_OP_TIMEOUT)
        )

    assert dumb_http.stalled.is_set(), "git was not stopped while it downloaded"
    assert not (clones / "src").exists()
    assert [p.name for p in clones.iterdir() if p.is_dir()] == []


@pytest.mark.asyncio
async def test_a_clone_already_past_the_limit_is_removed_at_its_next_fetch(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """A clone made under a higher limit is removed at its next fetch once the limit is lowered.

    A clone made while the limit was higher (or off), then lowered: its
    next fetch, held until the watch has read it, counts too_large, removes
    the clone and backs the source off.
    """
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, 0)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert failures == []
    assert updates_of(fetcher)
    _limit(monkeypatch, _MIB)
    origin.commit("master")
    git_http.hold = threading.Event()

    with capture_records() as logs:
        await _stopped(fetcher.fetch_and_notify_on_changes(force_fetch=True))

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_clone_past_the_limit_whose_fetch_times_out_is_removed(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failures: list[dict[str, str] | None],
) -> None:
    """A fetch that times out before the watch reads the clone is still measured and removed.

    A fetch that times out before the watch first reads the clone (its first
    read is an hour past the timeout here): the clone is measured all the
    same once git is stopped, and removed as one past the limit, not kept
    until its next fetch.
    """
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, 0)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert failures == []
    assert updates_of(fetcher)
    _limit(monkeypatch, _MIB)
    origin.commit("master")
    git_http.hold = threading.Event()
    monkeypatch.setattr(git_cli, "_DISK_POLL_SECONDS", 2 * _OP_TIMEOUT)
    asked = len(git_http.bodies)

    def git_waits_for_the_pack() -> bool:
        return any(b"command=fetch" in b or b"want " in b for b in git_http.bodies[asked:])

    clock = LoopClock()

    with capture_records() as logs:
        fetching = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
        await until(lambda: git_waits_for_the_pack() or fetching.done())
        await loop_turns()
        clock.advance(_OP_TIMEOUT)
        await _stopped(fetching)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


def _download_once_git_runs(
    monkeypatch: pytest.MonkeyPatch, pack: Path, size: int
) -> list[Exception | None]:
    """Write a download's files into the pack directory when the watch first reads the clone.

    Write what a download writes into the pack directory, as git would, when
    the watch first reads the clone; what each of its reads found.
    """
    found: list[Exception | None] = []
    problem = git_cli._DiskWatch.problem

    def _downloaded(watch: git_cli._DiskWatch) -> Exception | None:
        if not found:
            (pack / "tmp_pack_test").write_bytes(os.urandom(size))
        found.append(problem(watch))
        return found[-1]

    monkeypatch.setattr(git_cli._DiskWatch, "problem", _downloaded)
    return found


@pytest.mark.asyncio
async def test_a_git_fetch_whose_download_passes_the_limit_is_stopped(
    git_origin: GitOrigin, tmp_path: Path, blackhole: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    _limit(monkeypatch, _MIB)
    pack = clone / ".git" / "objects" / "pack"

    _download_once_git_runs(monkeypatch, pack, 2 * _MIB)

    with pytest.raises(CloneTooLargeError, match="SCOPES_GIT_MAX_CLONE_BYTES"):
        await _stopped(
            cli_fetch(
                clone,
                "origin",
                _source(git_origin.url),
                prune=False,
                timeout=_OP_TIMEOUT,
            )
        )

    assert _partial_downloads(clone) == []
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None
    git_cli.drop_clone_lock(fd)


@pytest.mark.asyncio
async def test_a_git_fetch_whose_download_stays_under_the_limit_runs_on(
    git_origin: GitOrigin, tmp_path: Path, blackhole: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download under the limit lets git run on, however often the watch reads the clone.

    2 MiB downloaded into a clone that may take 64 MiB: git runs on, however
    often the watch reads the clone, until the test cancels the fetch.
    """
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    _limit(monkeypatch, 64 * _MIB)
    pack = clone / ".git" / "objects" / "pack"

    found = _download_once_git_runs(monkeypatch, pack, 2 * _MIB)

    fetch = asyncio.ensure_future(
        cli_fetch(clone, "origin", _source(git_origin.url), prune=False, timeout=_OP_TIMEOUT)
    )
    await until(lambda: len(found) >= 3 or fetch.done())
    assert not fetch.done(), fetch
    assert found[:3] == [None, None, None]
    fetch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fetch
