"""The git command-line fetch and clone (``opal_server.git_cli``), with real git.

Real git against local remotes: ``file://`` origins, a ``git http-backend`` server
on localhost that can stall in the middle of a pack, a TCP endpoint that never
answers, one that drips its answer in forever, and an sshd where one can be
started. Nothing here leaves localhost.
"""

import asyncio
import base64
import ctypes
import errno
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never, override
from urllib.parse import unquote, urlsplit

import pygit2
import pytest
from opal_common.git_utils import process_group
from opal_common.git_utils.kill_leftovers import killed_by_signal
from opal_common.logger import logger
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliError,
    GitCliLocalError,
    GitCliRefusedSourceError,
    GitCliTimeoutError,
    OnGone,
    cli_clone,
    cli_fetch,
    cli_list_branches,
    clone_lock_path,
    kill_grace_seconds,
    known_hosts_file,
    validate_git_cli_settings,
)
from opal_server.tests.conftest import (
    Dripper,
    DumbHttpServer,
    GitHttpServer,
    GitOrigin,
    Sshd,
    TlsCert,
)
from opal_server.tests.git_clone import git_clone, ignore_sigterm, on_path, out_of_reach
from opal_server.tests.git_clone import git_source_with as _source
from opal_server.tests.git_clone import open_pipes_and_files as _open_pipes_and_files
from opal_server.tests.git_repack_test import _flock_fails_with

if TYPE_CHECKING:
    from loguru import Record


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_GRACE = 0.5  # _short_grace
# The timeout of an op that must not end by itself: it ends when the test moves
# the loop's clock (LoopClock) on by as much.
_AN_HOUR = 3600.0


class _Gone:
    """An on_gone that records its call."""

    def __init__(self) -> None:
        self.calls: list[bool | None] = []
        self.event = asyncio.Event()

    def __call__(self, succeeded: bool | None) -> None:  # noqa: FBT001  # git_cli's OnGone: called with the outcome, positionally
        self.calls.append(succeeded)
        self.event.set()

    async def wait(self, seconds: float = 30) -> None:
        await asyncio.wait_for(self.event.wait(), seconds)


@pytest.fixture(autouse=True)
def _short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scopes mode, with a short kill grace.

    In scopes mode the server checks the git command line's settings at start. A group gets 30
    seconds to go after SIGKILL, not the default 10: it goes at once, and the wait only turns one
    that never goes into a failure.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _GRACE)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 30.0)


def _refs(path: Path, prefix: str = "refs/remotes/") -> dict[str, str]:
    repo = pygit2.Repository(str(path))
    try:
        return {
            name: str(repo.references[name].resolve().target)
            for name in repo.references
            if name.startswith(prefix) and not name.endswith("/HEAD")
        }
    finally:
        repo.free()


def _origin_heads(origin: GitOrigin) -> dict[str, str]:
    """The remote-tracking ref a clone of ``origin`` has for each branch, and its commit.

    For each of the origin's branches, the commit the ref should point at.
    """
    return {
        name.replace("refs/heads/", "refs/remotes/origin/", 1): str(
            origin.repo.references[name].target
        )
        for name in origin.repo.references
        if name.startswith("refs/heads/")
    }


def _remote_urls(path: Path) -> list[tuple[str | None, str | None]]:
    repo = pygit2.Repository(str(path))
    try:
        return [(r.name, r.url) for r in repo.remotes]
    finally:
        repo.free()


async def _clone(
    url: str,
    dest: Path,
    source: GitPolicyScopeSource | None = None,
    op_timeout: float = 60,
    on_gone: OnGone | None = None,
) -> None:
    await cli_clone(
        url,
        dest,
        source or _source(url),
        remote="origin",
        timeout=op_timeout,
        on_gone=on_gone,
    )


async def _fetch(
    clone: Path,
    source: GitPolicyScopeSource,
    *,
    prune: bool = False,
    op_timeout: float = 60,
    on_gone: OnGone | None = None,
) -> None:
    await cli_fetch(clone, "origin", source, prune=prune, timeout=op_timeout, on_gone=on_gone)


def _point_at(clone: Path, url: str) -> None:
    repo = pygit2.Repository(str(clone))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


def _leftovers(clone: Path) -> list[str]:
    git_dir = clone / ".git"
    found = [
        str(p.relative_to(git_dir))
        for p in git_dir.rglob("*")
        if p.name.endswith(".lock") or p.name.startswith("tmp_")
    ]
    return sorted(found)


def _fsck(clone: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [on_path("git"), "-C", str(clone), "fsck", "--no-progress", "--no-dangling"],
        capture_output=True,
        text=True,
        check=False,
    )


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> Path:
    """Put an executable ``name`` that runs ``body`` (sh) first on PATH.

    Returns the file it creates first thing, to tell that it ran.
    """
    shims = tmp_path / "bin"
    shims.mkdir(exist_ok=True)
    path = shims / name
    started = shims / f"{name}.started"
    path.write_text(f"#!/bin/sh\n: > '{started}'\n{body}\n")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    return started


async def _until(predicate: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.02)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


async def _stopped_at_its_timeout(
    coro: Awaitable[object], hung: Callable[[], object]
) -> GitCliTimeoutError:
    """Run ``coro``, an op with a timeout of an hour: the hour goes by once ``hung()`` holds.

    The error the op then ends with.
    """
    clock = LoopClock()
    task = asyncio.ensure_future(coro)
    await _until(lambda: hung() or task.done())
    assert not task.done(), "the op ended before its timeout"
    clock.advance(_AN_HOUR)
    with pytest.raises(GitCliTimeoutError) as info:
        async with asyncio.timeout(30):
            await task
    return info.value


async def _run_and_watch(
    coro: Awaitable[object],
    marker: str,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    hung: Callable[[set[tuple[int, int, str]]], bool] | None = None,
) -> tuple[asyncio.Future[object], set[tuple[int, int, str]]]:
    """Run ``coro``, sampling over and over the processes whose command line holds ``marker``.

    Returns the finished task, and every process seen.

    ``hung(seen)``, for an op with a timeout of an hour, says when that
    hour goes by; nothing else ends such an op.
    """
    loop = asyncio.get_running_loop()
    clock = None if hung is None else LoopClock()
    seen: set[tuple[int, int, str]] = set()
    deadline = time.monotonic() + 45
    task = asyncio.ensure_future(coro)
    while not task.done():
        assert time.monotonic() < deadline, f"the op never ended; seen: {seen}"
        seen.update(await loop.run_in_executor(None, processes_with, marker))
        if clock is not None and hung is not None and hung(seen):
            clock.advance(_AN_HOUR)
            clock = None
        await asyncio.wait({task}, timeout=0.02)
    assert clock is None, f"the op ended before its timeout; seen: {seen}"
    return task, seen


def _ran(member: str, seen: Iterable[tuple[int, int, str]]) -> bool:
    """Whether a process whose command line holds ``member`` is in ``seen``."""
    return any(member in args for _, _, args in seen)


# --- the layout: what the scopes fetcher reads with pygit2 ---------------------


@pytest.mark.asyncio
async def test_a_clone_is_laid_out_as_the_fetcher_reads_it(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A clone has the remote and its URL, a remote-tracking ref per branch, and FETCH_HEAD.

    The remote and its URL, a refs/remotes/origin/* for each branch, and
    an EMPTY FETCH_HEAD, whose age the probes read (``git clone`` writes none
    at all). No reflog is written for the clone's refs.
    """
    cli = tmp_path / "cli"

    await _clone(git_origin.url, cli)

    assert _refs(cli) == _origin_heads(git_origin)
    assert set(_refs(cli)) == {
        "refs/remotes/origin/master",
        "refs/remotes/origin/dev",
        "refs/remotes/origin/feature/x",
    }
    assert (cli / ".git" / "FETCH_HEAD").read_text() == ""
    assert _remote_urls(cli) == [("origin", git_origin.url)]
    repo = pygit2.Repository(str(cli))
    try:
        assert list(repo.remotes["origin"].fetch_refspecs) == [
            "+refs/heads/*:refs/remotes/origin/*"
        ]
    finally:
        repo.free()
    assert not (cli / ".git" / "logs" / "refs" / "remotes").exists()
    # The directory it was cloned into was renamed, and no hook was copied in.
    assert not (cli / ".git" / "hooks").exists()
    # Beside the clone only its lock file, which records no op under way.
    beside = tmp_path.iterdir()  # noqa: ASYNC240  # read as the op left it, without yielding to the loop
    assert sorted(p.name for p in beside if p.name.startswith(".")) == [".cli.lock"]
    assert clone_lock_path(cli).read_bytes() == b""
    assert _fsck(cli).returncode == 0


@pytest.mark.asyncio
async def test_a_clone_s_config_says_once_that_no_reflog_is_written(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A clone's config holds core.logAllRefUpdates=false once.

    The init a clone runs writes core.logAllRefUpdates=true where the
    setting is unset; the clone's config holds false alone, which a plain `git
    config` can then set again (it fails on a key set twice).
    """
    cli = tmp_path / "cli"

    await _clone(git_origin.url, cli)

    config = await asyncio.to_thread(
        subprocess.run,
        [on_path("git"), "-C", str(cli), "config", "--get-all", "core.logAllRefUpdates"],
        capture_output=True,
        text=True,
        check=True,
    )
    values = config.stdout.split()
    assert values == ["false"]


@pytest.mark.asyncio
async def test_a_clone_keeps_the_source_url_without_its_credentials(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """A clone's remote keeps the source URL without its user and password.

    Git is given the URL without its user and password, and the clone's
    remote keeps it so (stored_remote_url): no credential at rest in its
    config.

    The fetcher takes that URL for the source's, and a fetch gets the
    credentials from the source again.
    """
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git", userinfo="alice:p%40ss")
    git_http.authorization = _basic("alice", "p@ss")
    source = _source(url)

    await _clone(url, tmp_path / "cli", source)
    head = origin.commit("master")
    await _fetch(tmp_path / "cli", source)

    assert _remote_urls(tmp_path / "cli") == [("origin", git_http.url("repo.git"))]
    assert _refs(tmp_path / "cli")["refs/remotes/origin/master"] == head


@pytest.mark.asyncio
async def test_a_fetch_updates_fetch_head_and_the_remote_tracking_refs(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """FETCH_HEAD is rewritten, empty: nothing in OPAL reads what it holds, only its age."""
    cli = tmp_path / "cli"
    await _clone(git_origin.url, cli)
    fetch_head = cli / ".git" / "FETCH_HEAD"
    os.utime(fetch_head, (1_000_000, 1_000_000))
    git_origin.commit("master")
    git_origin.branch("new-branch")
    git_origin.delete("dev")
    before = time.time() - 1  # a file system's clock can be a little behind

    await _fetch(cli, _source(git_origin.url), prune=True)

    assert _refs(cli) == _origin_heads(git_origin)
    assert "refs/remotes/origin/new-branch" in _refs(cli)
    assert "refs/remotes/origin/dev" not in _refs(cli)
    assert before <= fetch_head.stat().st_mtime <= time.time()
    assert fetch_head.read_bytes() == b""


@pytest.mark.parametrize("offset", [-7200, 3600], ids=["past", "future"])
@pytest.mark.asyncio
async def test_a_fetch_with_nothing_new_dates_fetch_head_now(
    offset: int, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A fetch that brought nothing dates FETCH_HEAD now, however it was dated before.

    The probes read FETCH_HEAD's age: a fetch that brought nothing is still
    a fetch that succeeded, whenever FETCH_HEAD was dated (a clock that jumped
    either way).

    FETCH_HEAD is empty already: the open that empties it again dates
    it (O_TRUNC, by POSIX).
    """
    cli = tmp_path / "cli"
    await _clone(git_origin.url, cli)
    fetch_head = cli / ".git" / "FETCH_HEAD"
    assert fetch_head.read_bytes() == b""
    dated = time.time() + offset
    os.utime(fetch_head, (dated, dated))
    before = time.time() - 1  # a file system's clock can be a little behind

    await _fetch(cli, _source(git_origin.url))

    assert before <= fetch_head.stat().st_mtime <= time.time()


@pytest.mark.asyncio
async def test_a_fetch_git_fails_on_leaves_none_of_the_pack_it_was_writing(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch git fails on leaves none of the temp files of the pack it was writing.

    Git ends with an error of its own (here a full disk) with the pack it
    was writing still in temp files, which would keep the disk full and every
    later fetch failing; its locks it rolls back itself.

    Those temp files go, and so does a .keep it wrote with no pack to go
    with it; a .keep of a complete pack stays with it, and nothing that
    was there before the op goes. The next fetch, with room again,
    succeeds.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    pack_dir = clone / ".git" / "objects" / "pack"
    [complete] = [p.stem for p in pack_dir.glob("pack-*.pack")]
    earlier = [pack_dir / "tmp_pack_earlier", pack_dir / "pack-earlier.keep"]
    for path in earlier:
        path.write_text("x")
    real_path = os.environ["PATH"]
    _shim(
        tmp_path,
        monkeypatch,
        "git",
        f": > '{pack_dir / 'tmp_pack_Ab12'}'\n: > '{pack_dir / 'tmp_idx_Ab12'}'\n"
        f": > '{pack_dir}/pack-0123abcd.keep'\n: > '{pack_dir}/{complete}.keep'\n"
        "echo 'fatal: write error: No space left on device' >&2\nexit 128",
    )

    with pytest.raises(GitCliError) as info:
        await _fetch(clone, _source(git_origin.url))
    left = sorted(
        p.name for p in pack_dir.iterdir() if p.name.startswith("tmp_") or p.name.endswith(".keep")
    )
    monkeypatch.setenv("PATH", real_path)
    head = git_origin.commit("master")
    await _fetch(clone, _source(git_origin.url))

    assert info.value.returncode == 128
    assert "No space left on device" in info.value.stderr_tail
    assert left == sorted(["pack-earlier.keep", f"{complete}.keep", "tmp_pack_earlier"])
    assert _refs(clone)["refs/remotes/origin/master"] == head


def _download_temp_files(objects_dir: Path) -> list[str]:
    """What git's downloads left unfinished in ``objects_dir``, relative to it."""
    return sorted(
        str(p.relative_to(objects_dir))
        for p in objects_dir.rglob("*")
        if p.is_file() and (p.name.endswith((".temp", ".prev")) or p.name.startswith("tmp_"))
    )


@pytest.mark.asyncio
async def test_a_fetch_git_fails_on_leaves_none_of_its_dumb_http_downloads(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch git fails on leaves none of its unfinished dumb HTTP downloads.

    Git's dumb HTTP transport keeps what it had not finished downloading
    when it ends with an error of its own, for a later download to resume: a
    pack (pack/pack-*.temp), its index (tmp_* in objects) and a loose object
    (.temp or .prev in 00 to ff). Each would take the disk, counted in the
    clone's size, until a download of the same name, which may never come.

    The ones the op made go; the ones there before it stay.

    Mutation: matching only the pack dir's tmp_* names keeps them all.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    objects = clone / ".git" / "objects"
    (objects / "cd").mkdir(exist_ok=True)
    earlier = [
        "pack/pack-earlier.pack.temp",
        "tmp_pack_earlier",
        "cd/earlier.temp",
    ]
    for name in earlier:
        (objects / name).write_text("x")
    _shim(
        tmp_path,
        monkeypatch,
        "git",
        f"o='{objects}'\n"
        ': > "$o/pack/pack-0123.pack.temp"\n: > "$o/pack/pack-0123.pack.prev"\n'
        ': > "$o/tmp_pack_Ab12"\nmkdir -p "$o/ab"\n: > "$o/ab/cdef.temp"\n'
        ': > "$o/ab/cdef.prev"\n'
        "echo 'error: fetch failed.' >&2\nexit 128",
    )

    with pytest.raises(GitCliError):
        await _fetch(clone, _source(git_origin.url))

    assert _download_temp_files(objects) == sorted(earlier)


@pytest.fixture
def cut_http(dumb_http: DumbHttpServer) -> DumbHttpServer:
    """A static HTTP server (git's dumb transport) that cuts a larger file off after 1 MiB.

    It serves ``tmp_path / "served"``, and closes the connection after 1 MiB
    of a larger file.
    """
    dumb_http.stall_after = 1024 * 1024
    dumb_http.release.set()
    return dumb_http


@pytest.mark.parametrize("packed", [True, False], ids=["pack", "loose object"])
@pytest.mark.asyncio
async def test_a_dumb_http_fetch_cut_off_leaves_no_partial_download(
    *,
    packed: bool,
    cut_http: DumbHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    """A dumb HTTP fetch cut off mid-file leaves no partial download, and the next one succeeds.

    The server closes the connection in the middle of a 4 MiB pack, or of
    a 4 MiB loose object: git exits with an error of its own, and keeps what
    it had of the file for a later download to resume. The op removes it;
    the next fetch, with the whole file served, succeeds.

    Mutation: keeping the partial file fails the next fetch too.
    """
    origin = make_origin(cut_http.root / "repo.git")
    url = cut_http.url("repo.git")
    clone = tmp_path / "cli"
    await _clone(url, clone, _source(url))
    head = origin.commit("master", {"big.bin": os.urandom(4 * 1024 * 1024)})
    if packed:
        for args in (["repack", "-a", "-d", "-q"], ["prune-packed"]):
            await asyncio.to_thread(
                subprocess.run,
                [on_path("git"), "-C", str(origin.path), *args],
                check=True,
                capture_output=True,
            )

    with pytest.raises(GitCliError):
        await _fetch(clone, _source(url))

    assert _download_temp_files(clone / ".git" / "objects") == []
    # The server ignores a resume's Range: a partial file left behind would
    # have the whole one appended to it, and the next fetch fail on it.
    cut_http.stall_after = None
    await _fetch(clone, _source(url))
    assert _refs(clone)["refs/remotes/origin/master"] == head


type HttpClone = tuple[GitOrigin, str, Path, Path]
"""What http_clone gives: the origin, its URL, the clone and the clone's FETCH_HEAD."""


@pytest.fixture
def http_clone(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> HttpClone:
    """A clone of an origin served over HTTP, fetched once and dated long ago.

    Fetched once, so its FETCH_HEAD has content.
    """
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    clone = tmp_path / "cli"
    git_clone(url, clone)
    origin.commit("master")
    subprocess.run(
        [on_path("git"), "-C", str(clone), "fetch", "--quiet"], check=True, capture_output=True
    )
    fetch_head = clone / ".git" / "FETCH_HEAD"
    os.utime(fetch_head, (1_000_000, 1_000_000))
    return origin, url, clone, fetch_head


@pytest.mark.asyncio
async def test_a_fetch_stopped_mid_pack_leaves_fetch_head_as_it_was(
    http_clone: HttpClone, git_http: GitHttpServer
) -> None:
    """A fetch stopped in the middle of a pack leaves FETCH_HEAD as it was.

    Git empties FETCH_HEAD as it starts; a fetch that is stopped must not
    look like one that succeeded to whatever reads FETCH_HEAD's age.
    """
    origin, url, clone, fetch_head = http_clone
    before = fetch_head.read_text()
    origin.commit("master", {"big.bin": os.urandom(2 * 1024 * 1024)})
    git_http.stall_after = 1024

    await _stopped_at_its_timeout(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR), git_http.stalled.is_set
    )

    assert fetch_head.stat().st_mtime == 1_000_000
    assert fetch_head.read_text() == before


@pytest.mark.asyncio
async def test_a_failed_fetch_leaves_fetch_head_as_it_was(
    http_clone: HttpClone, tmp_path: Path
) -> None:
    origin, url, clone, fetch_head = http_clone
    before = fetch_head.read_text()
    shutil.move(str(origin.path), str(tmp_path / "moved.git"))

    with pytest.raises(GitCliError):
        await _fetch(clone, _source(url))

    assert fetch_head.stat().st_mtime == 1_000_000
    assert fetch_head.read_text() == before


@pytest.mark.asyncio
async def test_a_hung_fetch_that_is_cancelled_leaves_fetch_head_as_it_was(
    http_clone: HttpClone, git_http: GitHttpServer
) -> None:
    origin, url, clone, fetch_head = http_clone
    before = fetch_head.read_text()
    origin.commit("master", {"big.bin": os.urandom(2 * 1024 * 1024)})
    git_http.stall_after = 1024
    task = asyncio.ensure_future(_fetch(clone, _source(url)))
    await _until(git_http.stalled.is_set)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fetch_head.stat().st_mtime == 1_000_000
    assert fetch_head.read_text() == before


@pytest.mark.parametrize("op_timeout", [0, -1, float("inf"), float("nan")])
@pytest.mark.asyncio
async def test_a_timeout_of_zero_or_less_or_not_finite_means_no_limit(
    op_timeout: float, git_origin: GitOrigin, tmp_path: Path
) -> None:
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone, op_timeout=op_timeout)
    new = git_origin.commit("master")

    await _fetch(clone, _source(git_origin.url), op_timeout=op_timeout)

    assert _refs(clone)["refs/remotes/origin/master"] == new


@pytest.mark.asyncio
async def test_a_small_fetch_lands_in_one_new_pack_and_no_loose_objects(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """What the repack trigger (a pack count) is built for."""
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    objects = clone / ".git" / "objects"
    packs = set((objects / "pack").glob("*.pack"))
    git_origin.commit("master")

    await _fetch(clone, _source(git_origin.url))

    loose = [p for p in objects.iterdir() if len(p.name) == 2 and any(p.iterdir())]
    assert loose == []
    assert len(set((objects / "pack").glob("*.pack")) - packs) == 1


@pytest.mark.asyncio
async def test_a_fetch_into_a_clone_with_many_packs_starts_no_gc(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A fetch into a clone with more packs than gc.autoPackLimit starts no gc.

    Past gc.autoPackLimit (50 packs, the default of
    SCOPES_GIT_REPACK_PACK_LIMIT too), a plain git fetch starts ``git
    maintenance run --auto``, whose gc repacks the clone outside OPAL's repack
    and its lock.

    Here the fetch adds its one pack, and the clone's 55 others stay.
    The clone's config has gc run in the foreground, so that a gc would
    be over by the time the fetch returns.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    pack_dir = clone / ".git" / "objects" / "pack"
    repo = pygit2.Repository(str(clone))
    try:
        repo.config["gc.autoDetach"] = False
        repo.config["maintenance.autoDetach"] = False
        blobs = [str(repo.create_blob(f"blob {i}\n")) for i in range(55)]
    finally:
        repo.free()
    for blob in blobs:
        await asyncio.to_thread(
            subprocess.run,
            [on_path("git"), "-C", str(clone), "pack-objects", "-q", str(pack_dir / "pack")],
            input=f"{blob}\n",
            text=True,
            check=True,
            capture_output=True,
        )
    packs = set(pack_dir.glob("*.pack"))
    assert len(packs) > 55
    git_origin.commit("master")

    await _fetch(clone, _source(git_origin.url))

    after = set(pack_dir.glob("*.pack"))
    assert packs <= after
    assert len(after - packs) == 1


@pytest.mark.asyncio
async def test_a_fetch_uses_the_refspecs_in_the_clone_s_config(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A fetch uses the refspecs in the clone's config.

    Git is given the remote's URL instead of its name, so the refspecs it
    fetches come from the clone's config.
    """
    cli = tmp_path / "cli"
    await _clone(git_origin.url, cli)
    repo = pygit2.Repository(str(cli))
    try:
        repo.config["remote.origin.fetch"] = "+refs/heads/dev:refs/remotes/origin/dev"
    finally:
        repo.free()
    master = str(git_origin.repo.references["refs/heads/master"].target)
    git_origin.commit("master")
    dev = git_origin.commit("dev")

    await _fetch(cli, _source(git_origin.url))

    assert _refs(cli)["refs/remotes/origin/dev"] == dev
    assert _refs(cli)["refs/remotes/origin/master"] == master


@pytest.mark.asyncio
async def test_prune_off_keeps_a_deleted_branch_even_with_fetch_prune_in_the_clone_s_config(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """The clone's own config is read, but prune is the setting's alone."""
    cli = tmp_path / "cli"
    await _clone(git_origin.url, cli)
    repo = pygit2.Repository(str(cli))
    try:
        repo.config["fetch.prune"] = True
        repo.config["remote.origin.prune"] = True
    finally:
        repo.free()
    git_origin.delete("dev")

    await _fetch(cli, _source(git_origin.url))

    assert "refs/remotes/origin/dev" in _refs(cli)


@pytest.mark.parametrize("remote", ["", "-x", "a b", "--upload-pack=x"])
@pytest.mark.asyncio
async def test_remote_names_git_cannot_take_are_refused(
    remote: str, git_origin: GitOrigin, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="not a remote name git can be given"):
        await cli_fetch(tmp_path, remote, _source(git_origin.url), prune=False, timeout=1)
    with pytest.raises(ValueError, match="not a remote name git can be given"):
        await cli_clone(
            git_origin.url,
            tmp_path / "x",
            _source(git_origin.url),
            remote=remote,
            timeout=1,
        )


@pytest.mark.parametrize("what", ["no such remote", "not a repository", "no such directory"])
@pytest.mark.asyncio
async def test_a_fetch_of_a_clone_git_cannot_be_pointed_at_is_a_local_error(
    what: str, git_origin: GitOrigin, tmp_path: Path
) -> None:
    cli = tmp_path / "cli"
    await _clone(git_origin.url, cli)
    remote = "origin"
    if what == "no such remote":
        remote = "upstream"
    elif what == "not a repository":
        shutil.rmtree(cli / ".git")
    else:
        cli = tmp_path / "missing"
    gone = _Gone()

    with pytest.raises(GitCliLocalError) as info:
        await cli_fetch(cli, remote, _source(git_origin.url), prune=False, timeout=60, on_gone=gone)

    assert info.value.returncode == 128
    await gone.wait()
    assert gone.calls == [False]


@pytest.mark.asyncio
async def test_a_git_failure_is_a_git_cli_error_with_git_s_message(tmp_path: Path) -> None:
    """A git failure is a GitCliError with git's message, and nothing of sh's.

    Git's message, and nothing of the sh it ran under, which writes "Killed"
    for a job it killed and then waits for.
    """
    missing = f"file://{tmp_path / 'no-such-repo.git'}"
    gone = _Gone()
    with pytest.raises(GitCliError) as info:
        await _clone(missing, tmp_path / "cli", on_gone=gone)
    assert not isinstance(info.value, GitCliLocalError)
    assert info.value.returncode == 128
    assert "no-such-repo.git" in info.value.stderr_tail
    assert info.value.stderr_tail.endswith("and the repository exists.")
    left = tmp_path.iterdir()  # noqa: ASYNC240  # read before on_gone has run, without yielding
    assert [p.name for p in left] == [".cli.lock"]
    await gone.wait()
    assert gone.calls == [False]


@pytest.mark.asyncio
async def test_a_clone_into_a_directory_that_is_not_empty_is_refused(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    dest = tmp_path / "cli"
    dest.mkdir()
    (dest / "file").write_text("x")
    with pytest.raises(GitCliLocalError) as info:
        await _clone(git_origin.url, dest)
    assert info.value.returncode == 128
    assert sorted(p.name for p in dest.iterdir()) == ["file"]


@pytest.mark.parametrize("step", ["set_url", "rename"])
@pytest.mark.asyncio
async def test_a_clone_that_cannot_be_put_in_place_is_a_local_error_and_leaves_nothing(
    step: str, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> Never:
        raise OSError(28, "No space left on device")

    if step == "rename":
        monkeypatch.setattr(git_cli.os, "rename", _fail)
    else:
        monkeypatch.setattr(pygit2.remotes.RemoteCollection, "set_url", _fail)
    dest = tmp_path / "clones" / "cli"
    gone = _Gone()

    with pytest.raises(GitCliLocalError, match="could not put the clone in place"):
        await _clone(git_origin.url, dest, on_gone=gone)

    assert [p.name for p in dest.parent.iterdir()] == [".cli.lock"]
    await gone.wait()
    assert gone.calls == [False]


@pytest.mark.parametrize(
    "what",
    ["unreadable known_hosts", "key file", "newline", "no git", "no pipe", "no sh"],
)
@pytest.mark.asyncio
async def test_a_clone_that_never_runs_git_leaves_no_directory_behind(
    what: str, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone that never runs git leaves no directory behind, whatever kept git from running.

    Whatever keeps git from running once the directory the clone goes in
    is made: SSH settings or a key file that cannot be used, a credential git
    cannot be given, no git, no pipe for sh's watchdog, no sh.
    """
    url = git_origin.url
    source = _source(url)
    if what == "unreadable known_hosts":
        url = "ssh://git@127.0.0.1:1/repo.git"
        source = _source(url)
        monkeypatch.setattr(
            opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(tmp_path / "gone")
        )
    elif what == "key file":
        source = _source(url, SSHAuthData(username="git", private_key=_FAKE_KEY))

        def _no_key(_key_dir: str, _private_key: str) -> Never:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(git_cli, "_write_key", _no_key)
    elif what == "newline":
        url = "http://alice:a%0Ab@127.0.0.1:1/repo.git"
        source = _source(url)
    elif what == "no git":
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    elif what == "no pipe":
        real_pipe = os.pipe
        calls: list[bool] = []

        def _no_pipe() -> tuple[int, int]:
            calls.append(True)
            if len(calls) == 1:
                raise OSError(24, "Too many open files")
            return real_pipe()

        monkeypatch.setattr(git_cli.os, "pipe", _no_pipe)
    else:
        monkeypatch.setattr(git_cli, "SH", str(tmp_path / "no-sh"))
    dest = tmp_path / "clones" / "cli"
    gone = _Gone()

    with pytest.raises(GitCliLocalError):
        await _clone(url, dest, source, on_gone=gone)
    await gone.wait()

    assert gone.calls == [False]
    assert [p.name for p in dest.parent.iterdir()] == [".cli.lock"]
    assert clone_lock_path(dest).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_clone_whose_parent_cannot_be_made_is_a_local_error(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    (tmp_path / "file").write_text("x")
    with pytest.raises(GitCliLocalError):
        await _clone(git_origin.url, tmp_path / "file" / "cli")


@pytest.mark.parametrize(
    ("url_format", "message"),
    [
        ("alice:pw@127.0.0.1:{marker}.git", "scp-like URL with a password"),
        ("http://127.0.0.1:99999/{marker}.git", "does not parse"),
        ("http://[::1/{marker}.git", "does not parse"),
        ("https://127.0.0.1/{marker}.git?private_token=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?x=1&Access_Token=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?token=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?password=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?api_key=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?apikey=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?key=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?secret=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?sig=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?signature=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?x=1;key=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?%74oken=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git#token=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?x=1#y=2&Password=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?refresh_token=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?client_secret=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?X-Amz-Signature=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?access-token=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git?jwt=abc", "token auth"),
        ("https://127.0.0.1/{marker}.git;private_token=abc", "token auth"),
        ("https://127.0.0.1/o;Client-Secret=abc/{marker}.git", "token auth"),
        ("ssh://pw:pw@127.0.0.1/{marker}.git", "cannot be taken out"),
    ],
    ids=[
        "scp-password",
        "bad-port",
        "bad-host",
        "private_token",
        "access_token",
        "token",
        "password",
        "api_key",
        "apikey",
        "key",
        "secret",
        "sig",
        "signature",
        "after-a-semicolon",
        "encoded-name",
        "fragment",
        "fragment-after-a-query",
        "refresh_token",
        "client_secret",
        "X-Amz-Signature",
        "access-token",
        "jwt",
        "path-parameter",
        "path-parameter-mid-path",
        "ssh-user-is-the-password",
    ],
)
@pytest.mark.asyncio
async def test_a_url_git_cannot_be_given_without_a_credential_on_its_command_line_is_refused(
    url_format: str,
    message: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A URL whose credential git would put on a command line is refused before anything runs.

    Refused before anything runs: git would put the URL on its remote helper's
    command line, and print it in its errors.

    A credential in the path (``;name=value``), the query string or the
    fragment is any parameter OPAL's redaction counts as one: GitLab's
    private_token, a name that ends in a secret word such as client_secret
    or X-Amz-Signature, and the like.
    """
    marker = f"refused-{uuid.uuid4().hex}"
    url = url_format.format(marker=marker)
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    _point_at(clone, url)
    for run in (
        lambda: _clone(url, tmp_path / "new"),
        lambda: _fetch(clone, _source(git_origin.url)),
    ):
        task, seen = await _run_and_watch(run(), marker, processes_with)
        error = task.exception()
        assert isinstance(error, GitCliLocalError), error
        assert message in str(error)
        assert "abc" not in str(error)
        assert "pw" not in str(error)
        assert seen == set()


@pytest.mark.parametrize(
    "query",
    [
        "?ref=main",
        "?keys=1&tokens=2",
        "?token=",
        "#key",
        "?keyword=x&monkey=y",
        "?author=x&tokens_count=2",
        ";type=a",
        ";token=",
        ";a/token=x",
    ],
    ids=str,
)
def test_a_url_whose_query_or_fragment_holds_no_credential_is_not_refused(query: str) -> None:
    """A URL whose query or fragment holds no credential is given to git as it is.

    A parameter of another name, or one of those names with no value, is
    no credential: the URL is given to git as it is. So is a path's ``;``
    whose name has a ``/`` in it, which is not a parameter's.
    """
    url = f"https://127.0.0.1/repo.git{query}"

    assert git_cli._remote_for_git(url, _source(url)).url == url


def test_the_remote_s_repr_names_only_the_url() -> None:
    """The remote's repr names the URL git is given and nothing else.

    The repr goes into logs and tracebacks, so it names the URL git is
    given and nothing else: not a user that is a secret as a word of its own,
    nor the text kept from redaction.
    """
    remote = git_cli._remote_for_git(
        "https://ci@127.0.0.1:8443/repo.git", _source("https://127.0.0.1:8443/repo.git")
    )
    assert remote.word_secrets
    assert remote.kept
    assert repr(remote) == f"_Remote(url={remote.url!r})"


@pytest.mark.parametrize(
    "url_format",
    [
        "ssh://127.0.0.1/{marker}.git",
        "git@127.0.0.1:{marker}.git",
        "127.0.0.1:{marker}.git",
        "git://127.0.0.1/{marker}.git",
        "file:///srv/{marker}.git",
    ],
    ids=["ssh-url", "scp-like", "scp-like-with-no-user", "git", "file"],
)
@pytest.mark.asyncio
async def test_a_user_and_password_for_a_url_that_is_not_http_are_refused(
    url_format: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A user and password for a URL that is not HTTP are refused before anything runs.

    Only HTTP takes a user and password: a clone or fetch of such a source
    fails before anything runs, saying why.
    """
    marker = f"refused-{uuid.uuid4().hex}"
    url = url_format.format(marker=marker)
    source = _source(url, UserPassAuthData(username="alice", password="pw"))
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    _point_at(clone, url)

    for run in (
        lambda: _clone(url, tmp_path / "new", source),
        lambda: _fetch(clone, source),
    ):
        task, seen = await _run_and_watch(run(), marker, processes_with)
        error = task.exception()
        assert isinstance(error, GitCliRefusedSourceError), error
        assert "userpass auth needs an http(s) URL" in str(error)
        assert seen == set()
    assert not (tmp_path / "new").exists()


@pytest.mark.asyncio
async def test_a_clone_into_an_empty_directory_takes_its_place(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    dest = tmp_path / "cli"
    dest.mkdir()
    await _clone(git_origin.url, dest)
    assert "refs/remotes/origin/master" in _refs(dest)


@pytest.mark.parametrize("what", ["git on PATH", "sh", "the SSH key directory"])
@pytest.mark.asyncio
async def test_what_cannot_be_started_or_set_up_is_a_local_error(
    what: str, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = tmp_path / "cli"
    await _clone(git_origin.url, cli)
    source = _source(git_origin.url)
    if what == "git on PATH":
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        returncode = 127
    elif what == "sh":
        monkeypatch.setattr(git_cli, "SH", str(tmp_path / "no-sh"))
        returncode = 127
    else:
        source = _source(git_origin.url, SSHAuthData(username="git", private_key=_FAKE_KEY))
        monkeypatch.setattr(git_cli, "_key_dir_parent", lambda: str(tmp_path / "none"))
        returncode = 128
    gone = _Gone()

    with pytest.raises(GitCliLocalError) as info:
        await _fetch(cli, source, on_gone=gone)

    assert info.value.returncode == returncode
    await gone.wait()
    assert gone.calls == [False]
    assert clone_lock_path(cli).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_git_whose_sh_was_killed_is_never_a_success(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git whose sh was killed before it reported git's status is a failure.

    Git exits 0, but the sh it runs under is killed before it can report
    that: with no status there is no telling what git did, so it is a
    failure, whatever the reaped sh's own status reads, and what a git
    killed in the middle could have left in the clone is removed.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("x")
    _shim(tmp_path, monkeypatch, "git", "kill -9 $PPID\nexit 0")
    gone = _Gone()

    with pytest.raises(GitCliError) as info:
        await _fetch(clone, _source(git_origin.url), on_gone=gone)

    assert info.value.returncode == -1
    assert "before it reported git's exit status" in info.value.stderr_tail
    assert not stale.exists()
    await gone.wait()
    assert gone.calls == [False]


@pytest.mark.parametrize(
    ("dies", "status"),
    [
        ("kill -KILL $$", 137),
        ("kill -TERM $$", 143),
        ("kill -SEGV $$", 139),
        ("exit 128", 128),
        ("exit 255", 255),
    ],
    ids=["sigkill", "sigterm", "sigsegv", "fatal", "fatal-255"],
)
@pytest.mark.asyncio
async def test_what_a_git_killed_by_a_signal_opal_did_not_send_left_is_removed(
    dies: str, status: int, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locks a git killed by a signal OPAL did not send left are removed.

    An OOM kill (status 137) or a crash leaves the locks git held, and the
    packed-refs.new it was writing under packed-refs.lock, which would fail
    every later fetch of the clone that has to write them.

    A git that exited by itself, with 255 as some of its fatal errors do
    included, removed its own, and the locks it found held may be live:
    they stay. The temp files of a pack go either way.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    lock = clone / ".git" / "refs" / "remotes" / "origin" / "master.lock"
    tmp_pack = clone / ".git" / "objects" / "pack" / "tmp_pack_Ab12"
    new_packed_refs = clone / ".git" / "packed-refs.new"
    _shim(
        tmp_path,
        monkeypatch,
        "git",
        f": > '{lock}'\n: > '{tmp_pack}'\n: > '{new_packed_refs}'\n{dies}",
    )

    with pytest.raises(GitCliError) as info:
        await _fetch(clone, _source(git_origin.url))

    assert info.value.returncode == status
    removed = status in (137, 139, 143)
    assert lock.exists() is not removed
    assert new_packed_refs.exists() is not removed
    assert not tmp_pack.exists()


def test_a_death_by_signal_is_sh_s_128_plus_a_signal_number_or_no_status() -> None:
    killed = [None, -9, 129, 137, 143, 192]
    exited = [0, 1, 128, 193, 255]
    assert [killed_by_signal(s) for s in killed] == [True] * len(killed)
    assert [killed_by_signal(s) for s in exited] == [False] * len(exited)


@pytest.mark.asyncio
async def test_a_pruning_fetch_after_a_git_killed_mid_packed_refs_deletes_the_branch(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A pruning fetch after a git killed while it rewrote packed-refs deletes the branch.

    A git SIGKILLed while it rewrote packed-refs (as a clone git made has
    it) leaves packed-refs.new beside packed-refs.lock; git creates that file
    O_EXCL, so every later rewrite of packed-refs fails on it, the ref
    deletions of a pruning fetch included, and a branch deleted on the remote
    would be served on.

    The next op on the clone removes both, and its pruning fetch deletes
    the branch.
    """
    git_origin.branch("gone")
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    git_dir = clone / ".git"
    assert "refs/remotes/origin/gone" in (git_dir / "packed-refs").read_text()
    (git_dir / "packed-refs.lock").write_text("")
    (git_dir / "packed-refs.new").write_text("")
    clone_lock_path(clone).write_text("4194303\n")  # an op whose process died
    git_origin.delete("gone")

    await _fetch(clone, _source(git_origin.url), prune=True)

    assert "refs/remotes/origin/gone" not in _refs(clone)
    assert "refs/remotes/origin/master" in _refs(clone)
    assert not (git_dir / "packed-refs.new").exists()
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_dead_op_s_record_stays_until_all_it_left_is_removed(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A dead op's record stays in the lock file until all it left is removed.

    What an op whose process died left that cannot be removed (here a
    directory where packed-refs.new would be, which unlink cannot remove) keeps
    that op recorded in the clone's lock file, so the next op tries again; once
    it is all gone, the record goes.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    stuck = clone / ".git" / "packed-refs.new"
    (stuck / "x").mkdir(parents=True)
    clone_lock_path(clone).write_text("4194303\n")

    await _fetch(clone, _source(git_origin.url))
    kept = clone_lock_path(clone).read_bytes()
    shutil.rmtree(stuck)
    await _fetch(clone, _source(git_origin.url))

    assert kept != b""
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_an_op_that_cannot_record_itself_keeps_a_dead_op_s_record(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An op that cannot record itself fails without git, and keeps a dead op's record.

    The lock file holds a dead op's record, and the next op cannot write its
    own (a full disk: ENOSPC).

    That op fails without running git, and the dead op stays recorded,
    so the op after it still removes what it left (here a stale packed-
    refs.lock).
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("")
    clone_lock_path(clone).write_text("4194303\n")

    def _full(_fd: int, _data: bytes, _offset: int) -> Never:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as full_disk:
        full_disk.setattr(git_cli.os, "pwrite", _full)
        with pytest.raises(GitCliLocalError, match="cannot record the op"):
            await _fetch(clone, _source(git_origin.url))
    kept = clone_lock_path(clone).read_bytes()
    await _fetch(clone, _source(git_origin.url))

    assert kept != b""
    assert not stale.exists()
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_dead_op_s_clone_that_cannot_be_looked_at_keeps_its_record(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A dead op's clone whose git dir cannot be looked at keeps its record.

    The next op on a clone whose git dir cannot be looked at (EACCES here,
    EIO on a failing disk) cannot remove what a dead op left there: it fails as
    a local error, and the clone stays recorded as having an op that never
    finished, for an op after it to try again.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    clone_lock_path(clone).write_text("4194303\n")
    clone.chmod(0o600)
    try:
        if os.access(clone, os.X_OK):
            pytest.skip("this user reads every directory (root)")
        assert git_cli.remove_dead_op_leftovers(clone) is False
        with pytest.raises(GitCliLocalError):
            await _clone(git_origin.url, clone)
    finally:
        clone.chmod(0o700)

    assert clone_lock_path(clone).read_bytes() != b""
    assert git_cli._lock_fds == {}


@pytest.mark.asyncio
async def test_a_dead_op_s_git_dir_that_fails_to_stat_keeps_what_the_op_left(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead op's git dir that fails to stat keeps what the op left, until it can be looked at.

    The same with EIO, injected rather than made with permissions, so that
    it runs as root too: the clean-up removes nothing in a git dir it cannot
    look at, and says not all of it is gone, so the dead op stays recorded.
    Once the git dir can be looked at, the next clean-up removes it.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    leftover = clone / ".git" / "packed-refs.lock"
    leftover.write_text("")
    git_dir = os.fspath(clone / ".git")
    real_stat = os.stat

    def _stat(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(path) == git_dir:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(git_cli.os, "stat", _stat)
        assert git_cli.remove_dead_op_leftovers(clone) is False
    assert leftover.exists()

    assert git_cli.remove_dead_op_leftovers(clone) is True
    assert not leftover.exists()


def test_a_clone_path_that_is_a_file_has_nothing_of_a_dead_op_to_remove(tmp_path: Path) -> None:
    """A file where a clone would be has nothing of a dead op to remove.

    A file where a clone would be (a name in the clones directory that could
    be a source id's) has no git dir: as for a clone that is not there, nothing
    a dead op left is in it, and all of it counts as gone.
    """
    stray = tmp_path / "stray"
    stray.write_text("not a clone")

    assert git_cli.remove_dead_op_leftovers(stray) is True
    assert stray.read_text() == "not a clone"


@pytest.mark.asyncio
async def test_an_op_that_cannot_clear_its_record_still_succeeds(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An op that cannot clear its own record from the lock file still succeeds, and says so.

    The ftruncate that clears it as the op ends fails.

    It stays recorded, so the next op on the clone cleans up once more
    before it runs, and clears it.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    truncate = os.ftruncate

    def _cannot_clear(fd: int, length: int) -> None:
        if length == 0:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        truncate(fd, length)

    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
    gone = _Gone()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(git_cli.os, "ftruncate", _cannot_clear)
            await _fetch(clone, _source(git_origin.url), on_gone=gone)
    finally:
        logger.remove(sink)
    kept = clone_lock_path(clone).read_bytes()
    await _fetch(clone, _source(git_origin.url))

    assert gone.calls == [True]
    assert kept == f"{os.getpid()}\n".encode()
    assert [m for m in warnings if "Could not clear a finished git op" in m]
    assert git_cli._lock_fds == {}
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_killed_git_s_leftover_that_cannot_be_removed_keeps_its_op_recorded(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed git's leftover that cannot be removed keeps its op recorded.

    The same for what a git killed by a signal left: the op stays recorded,
    and the next op on the clone tries again.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    stuck = clone / ".git" / "packed-refs.new"
    _shim(tmp_path, monkeypatch, "git", f"mkdir -p '{stuck}/x'\nkill -KILL $$")

    with pytest.raises(GitCliError):
        await _fetch(clone, _source(git_origin.url))

    assert stuck.exists()
    assert clone_lock_path(clone).read_bytes() != b""


@pytest.mark.parametrize("unfinished", [True, False], ids=["dead-op", "none"])
@pytest.mark.asyncio
async def test_a_fetch_after_a_dead_op_removes_the_directories_its_clones_left(
    *, unfinished: bool, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A fetch after a dead op removes the directories its clones left.

    A clone whose process died leaves the directory it was cloning into; the
    next op on the path removes it whatever that op is, a fetch included (a
    clone of the path made since comes first).

    With no op unfinished, a directory named like one is not one, and
    stays.
    """
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    left = tmp_path / ".cli.clone-0000000000000000"
    (left / ".git").mkdir(parents=True)
    if unfinished:
        clone_lock_path(clone).write_text("4194303\n")

    await _fetch(clone, _source(git_origin.url))

    assert left.exists() is not unfinished
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_clone_after_one_whose_process_died_removes_the_directories_it_left(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A clone after one whose process died removes the directories that one left.

    A clone whose process died leaves the directory it was cloning into, and
    its pid in the clone's lock file.

    The next clone of that path, under the lock, removes every such
    directory of that path, however young, and no other path's.
    """
    dest = tmp_path / "clones" / "source"
    dest.parent.mkdir()
    left = [dest.parent / f".source.clone-{n}" for n in ("0" * 16, "1" * 16)]
    other = dest.parent / ".other.clone-2222222222222222"
    for d in (*left, other):
        (d / ".git").mkdir(parents=True)
    clone_lock_path(dest).write_text("4194303\n")

    await _clone(git_origin.url, dest)

    assert [d for d in left if d.exists()] == []
    assert other.exists()
    assert clone_lock_path(dest).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_clone_after_ops_that_all_finished_leaves_other_directories_alone(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A clone after ops that all finished leaves directories named like a clone's alone.

    No op of that path is unfinished, so a directory named like one of its
    clones is not one: left for the pre-fork sweep, which runs before any
    op.
    """
    dest = tmp_path / "clones" / "source"
    dest.parent.mkdir()
    odd = dest.parent / ".source.clone-3333333333333333"
    odd.mkdir()

    await _clone(git_origin.url, dest)

    assert odd.exists()


def test_kill_grace_is_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    for value, expected in ((2.5, 2.5), (0, 0.0)):
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", value)
        assert kill_grace_seconds() == expected
        validate_git_cli_settings()
    for value in (-1, float("nan"), float("inf"), "soon"):
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", value)
        assert kill_grace_seconds() == 5.0
        with pytest.raises(ValueError, match="SCOPES_GIT_CLI_KILL_GRACE"):
            validate_git_cli_settings()


def test_a_clone_size_leaves_out_the_reflogs_set_aside_for_removal(tmp_path: Path) -> None:
    """A clone's size leaves out the reflogs a repack set aside for removal.

    SCOPES_GIT_MAX_CLONE_BYTES counts the git directory without the reflogs
    a repack moved aside (git_cli.REFLOGS_SET_ASIDE): every fetch walks the
    clone twice, and those are a file per ref, on their way out.

    Mutation: counting the set-aside directory, or leaving out the live
    logs/ directory, fails it.
    """
    git_dir = tmp_path / "clone" / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "objects" / "pack" / "pack-1.pack").write_bytes(b"x" * 8192)
    (git_dir / "logs").mkdir()
    (git_dir / "logs" / "HEAD").write_bytes(b"y" * 4096)
    before = git_cli.git_dir_bytes(git_dir)
    aside = git_dir / f"{git_cli.REFLOGS_SET_ASIDE}a1b2"
    (aside / "refs" / "remotes" / "origin").mkdir(parents=True)
    for n in range(50):
        (aside / "refs" / "remotes" / "origin" / f"b{n}").write_bytes(b"z" * 4096)

    assert git_cli.git_dir_bytes(git_dir) == before
    assert before == sum(git_cli._disk_bytes(git_dir / d) for d in ("objects", "logs"))


@pytest.mark.parametrize("unreadable", [".git", ".git/objects"])
def test_a_clone_size_that_cannot_be_read_counts_as_nothing_with_one_warning(
    unreadable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone size that cannot be read counts as 0 bytes, with one WARNING.

    The size limits fail open on a clone they cannot read (EACCES, EMFILE):
    it counts as 0 bytes, which a WARNING says, once per path and process.
    A clone that is gone counts as 0 bytes with nothing logged.

    Mutation: a silent 0 for either read fails it.
    """
    monkeypatch.setattr(git_cli, "_unread_sizes_warned", set())
    git_dir = tmp_path / "clone" / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "objects" / "pack" / "pack-1.pack").write_bytes(b"x" * 8192)
    path = tmp_path / "clone" / unreadable
    path.chmod(0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("this user reads every directory (root)")
        with capture_records() as logs:
            sizes = [
                (git_cli.git_dir_bytes(git_dir), git_cli._objects_bytes(path)) for _ in range(2)
            ]
            gone = git_cli.git_dir_bytes(tmp_path / "gone" / ".git")
    finally:
        path.chmod(0o700)

    if unreadable == ".git":
        assert sizes == [(0, 0)] * 2
    else:
        assert sizes[0][1] == 0
        assert sizes[0] == sizes[1]
    assert gone == 0
    assert [
        (r["level"].name, r["message"]) for r in logs.emitted if "takes on disk" in r["message"]
    ] == [
        (
            "WARNING",
            (
                f"Could not read what {path} takes on disk; the scope clone size "
                "limits count it as 0 bytes: PermissionError(13, 'Permission denied')"
            ),
        )
    ]


@pytest.mark.parametrize(
    ("fetch", "clone", "expected"),
    [
        (
            60.0,
            30.0,
            (
                "SCOPES_GIT_CLONE_TIMEOUT=30.0 is below SCOPES_GIT_FETCH_TIMEOUT=60.0: "
                "a clone downloads the whole repository, so it gets at least a "
                "fetch's time; raise it, or unset it for 5 times the fetch timeout"
            ),
        ),
        (
            0.0,
            600.0,
            (
                "SCOPES_GIT_CLONE_TIMEOUT=600.0 sets a limit, but "
                "SCOPES_GIT_FETCH_TIMEOUT=0.0 sets none: a clone gets at least a "
                "fetch's time; set SCOPES_GIT_CLONE_TIMEOUT to 0 or unset it, or give "
                "fetches a timeout"
            ),
        ),
    ],
    ids=["below", "fetches-unlimited"],
)
def test_a_refused_clone_timeout_says_what_to_change(
    fetch: float, clone: float, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused clone timeout says what to change, in a way that can be followed.

    A clone timeout while fetches have no limit is refused with advice that
    can be followed: raising it never helps, as no number is above no limit.

    Mutation: one message for both cases fails "fetches-unlimited".
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", clone)

    with pytest.raises(ValueError, match="SCOPES_GIT_CLONE_TIMEOUT=") as info:
        validate_git_cli_settings()

    assert str(info.value) == expected


# --- stopping an op that hangs ---------------------------------------------------


type HungClone = tuple[Path, Callable[[str], tuple[str, str]]]
"""What hung_clone gives: the clone, and the function that points it at a URL."""


@pytest.fixture
def hung_clone(git_origin: GitOrigin, tmp_path: Path) -> HungClone:
    """A clone, and a function that points its origin at a URL with a unique marker.

    The marker is in the URL's path, to find the op's processes by.
    """
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)

    def _point(url_format: str) -> tuple[str, str]:
        marker = f"hung-{uuid.uuid4().hex}"
        url = url_format.format(marker=marker)
        _point_at(clone, url)
        return url, marker

    return clone, _point


@pytest.mark.parametrize(
    ("url_format", "member"),
    [
        ("http://127.0.0.1:{port}/{{marker}}.git", "remote-http"),
        ("ssh://git@127.0.0.1:{port}/{{marker}}.git", "ssh "),
    ],
    ids=["http", "ssh"],
)
@pytest.mark.asyncio
async def test_a_fetch_from_a_blackholed_remote_ends_at_its_timeout_with_no_process_left(
    url_format: str,
    member: str,
    hung_clone: HungClone,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """The remote takes the connection and never answers.

    Git is stopped at the timeout, and every process of the op is gone
    when the call returns: git, its remote helper, ssh. By then on_gone
    has been called, and the clone's lock is free.
    """
    clone, point = hung_clone
    url, marker = point(url_format.format(port=blackhole))
    gone = _Gone()

    task, _seen = await _run_and_watch(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR, on_gone=gone),
        marker,
        processes_with,
        hung=lambda seen: _ran(member, seen),
    )

    error = task.exception()
    assert isinstance(error, GitCliTimeoutError), error
    assert isinstance(error, TimeoutError)
    await gone.wait()
    assert gone.calls == [False]
    assert processes_with(marker) == []
    assert _leftovers(clone) == []
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_fetch_whose_answer_drips_in_forever_is_stopped_at_its_timeout(
    hung_clone: HungClone,
    dripper: Dripper,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A fetch whose answer drips in forever is stopped at its timeout.

    A remote that keeps sending, slowly: the transfer never stalls, so no
    read timeout would ever end it.
    """
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{dripper.port}/{{marker}}.git")

    task, _ = await _run_and_watch(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR),
        marker,
        processes_with,
        hung=lambda seen: bool(seen) and dripper.bytes_sent > 0,
    )

    assert isinstance(task.exception(), GitCliTimeoutError)
    assert processes_with(marker) == []


@pytest.mark.asyncio
async def test_a_git_that_ends_on_sigterm_is_not_kept_for_the_kill_grace(
    hung_clone: HungClone,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A git that ends on the stop's SIGTERM ends the op then, not after the kill grace.

    The stop's SIGTERM reaches every member of the group, git's remote
    helper included, not sh alone (which outlives it, to report git's status).

    A git that ends on it ends the op then, long before the grace, an
    hour here, is over.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{blackhole}/{{marker}}.git")

    task, _ = await _run_and_watch(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR),
        marker,
        processes_with,
        hung=lambda seen: _ran("remote-http", seen),
    )

    assert isinstance(task.exception(), GitCliTimeoutError)
    assert processes_with(marker) == []


@pytest.mark.parametrize(
    "stderr", ["kept open", "closed early"], ids=["stderr-open", "stderr-closed"]
)
@pytest.mark.asyncio
async def test_a_member_that_ignores_sigterm_is_killed_whatever_it_does_with_stderr(
    stderr: str,
    hung_clone: HungClone,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """An ssh that ignores SIGTERM outlives the SIGTERM git gets.

    Whether it keeps the op's stderr open or closed it early, the group
    is not taken for gone while it runs: it gets SIGKILL after the grace,
    and the op returns once it is dead.
    """
    closing = "exec 2>&-\n" if stderr == "closed early" else ""
    ready = tmp_path / "ssh.ready"
    _shim(tmp_path, monkeypatch, "ssh", closing + ignore_sigterm(ready))
    clone, point = hung_clone
    url, marker = point("ssh://git@127.0.0.1:1/{marker}.git")
    gone = _Gone()

    with capture_records() as logs:
        task, _ = await _run_and_watch(
            _fetch(clone, _source(url), op_timeout=_AN_HOUR, on_gone=gone),
            marker,
            processes_with,
            hung=lambda seen: ready.exists() and _ran(sys.executable, seen),
        )

    assert isinstance(task.exception(), GitCliTimeoutError)
    await gone.wait()
    assert gone.calls == [False]
    # SIGKILL at the grace's end: the member itself would go on for an hour.
    killed = f"still running {_GRACE}s after SIGTERM; sending SIGKILL"
    assert [r for r in logs.emitted if killed in r["message"]]
    assert processes_with(marker) == []


@pytest.mark.parametrize("grace", [0.0, _AN_HOUR], ids=["sigkill", "sigterm"])
@pytest.mark.asyncio
async def test_a_fetch_stopped_mid_pack_leaves_a_clone_the_next_fetch_and_fsck_accept(
    grace: float,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fetch stopped mid-pack leaves a clone that the next fetch and fsck accept.

    Stopped while the pack comes in, git leaves its partial pack
    (objects/pack/tmp_pack_*) and, under SIGKILL, any lock it held.

    Every one of them is gone once the op returns, the next fetch
    succeeds, and fsck finds nothing wrong.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", grace)
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    clone = tmp_path / "cli"
    await _clone(url, clone)
    big = origin.commit("master", {"big.bin": os.urandom(4 * 1024 * 1024)})
    git_http.stall_after = 256 * 1024
    pack_dir = clone / ".git" / "objects" / "pack"

    def _mid_pack() -> bool:
        return git_http.stalled.is_set() and any(
            path.stat().st_size > 0 for path in pack_dir.glob("tmp_*")
        )

    await _stopped_at_its_timeout(_fetch(clone, _source(url), op_timeout=_AN_HOUR), _mid_pack)

    assert _leftovers(clone) == []
    git_http.stall_after = None
    await _fetch(clone, _source(url))
    assert _refs(clone)["refs/remotes/origin/master"] == big
    fsck = _fsck(clone)
    assert fsck.returncode == 0, fsck.stdout + fsck.stderr


@pytest.mark.asyncio
async def test_what_a_killed_fetch_left_is_removed_once_its_group_is_gone(
    hung_clone: HungClone,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    """What a killed fetch left is removed once its group is gone.

    The lock files git takes while it updates refs, its partial pack, and
    the .keep index-pack writes for a fetch, whatever pid and host it names:
    under the clone's lock, no fetch that wrote one is alive.

    A .keep that is not a fetch's stays.
    """
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{blackhole}/{{marker}}.git")
    git_dir = clone / ".git"
    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    left = [
        git_dir / "refs" / "remotes" / "origin" / "master.lock",
        git_dir / "refs" / "remotes" / "origin" / "feature" / "x.lock",
        git_dir / "packed-refs.lock",
        git_dir / "FETCH_HEAD.lock",
        git_dir / "shallow.lock",
        git_dir / "index.lock",
        pack_dir / "tmp_pack_AbCdEf",
        pack_dir / "tmp_idx_AbCdEf",
    ]
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    host = socket.gethostname()
    fetch_keeps = {
        pack_dir / "pack-1111.keep": f"fetch-pack {_dead_pid()} on {host}\n",
        pack_dir / "pack-2222.keep": f"fetch-pack {os.getpid()} on {host}\n",
        pack_dir / "pack-4444.keep": f"fetch-pack {_dead_pid()} on not-{host}\n",
    }
    for keep, text in fetch_keeps.items():
        keep.write_text(text)
    kept = pack_dir / "pack-3333.keep"
    kept.write_text("keep this one\n")

    await _stopped_at_its_timeout(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR),
        lambda: processes_with(marker) and git_groups,
    )

    assert [p for p in left if p.exists()] == []
    assert [k for k in fetch_keeps if k.exists()] == []
    assert kept.exists()


def _dead_pid() -> int:
    proc = subprocess.Popen([on_path("true")])
    proc.wait()
    return proc.pid


@pytest.mark.asyncio
async def test_a_cancelled_fetch_still_stops_git_and_waits_for_it(
    hung_clone: HungClone,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{blackhole}/{{marker}}.git")
    gone = _Gone()
    task = asyncio.ensure_future(_fetch(clone, _source(url), on_gone=gone))
    await _until(lambda: processes_with(marker) and git_groups)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert processes_with(marker) == []
    assert _leftovers(clone) == []
    await gone.wait()
    assert gone.calls == [False]


@pytest.mark.asyncio
async def test_a_timed_out_clone_leaves_nothing_behind(
    tmp_path: Path,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    marker = f"hung-{uuid.uuid4().hex}"
    url = f"http://127.0.0.1:{blackhole}/{marker}.git"
    dest = tmp_path / "clones" / "source"

    await _stopped_at_its_timeout(
        _clone(url, dest, op_timeout=_AN_HOUR), lambda: processes_with(marker) and git_groups
    )

    assert not dest.exists()
    assert [p.name for p in dest.parent.iterdir()] == [".source.lock"]
    assert processes_with(marker) == []


@pytest.mark.asyncio
async def test_a_cancelled_clone_leaves_nothing_behind(
    tmp_path: Path,
    blackhole: int,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    marker = f"hung-{uuid.uuid4().hex}"
    url = f"http://127.0.0.1:{blackhole}/{marker}.git"
    dest = tmp_path / "clones" / "source"
    task = asyncio.ensure_future(_clone(url, dest))
    await _until(lambda: processes_with(marker) and git_groups)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert processes_with(marker) == []
    assert not dest.exists()
    assert [p.name for p in dest.parent.iterdir()] == [".source.lock"]


@pytest.mark.asyncio
async def test_a_member_that_outlives_sigkill_keeps_the_clone_until_it_exits(
    hung_clone: HungClone, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member of the group that outlives SIGKILL keeps the clone until it exits.

    A process of the group that SIGKILL cannot stop (in the wild, one in
    uninterruptible I/O; here, one that moved to a session of its own, out of
    the group's reach) may still write to the clone: nothing is removed and
    on_gone is not called until it has exited, and meanwhile it holds the
    clone's lock, so no other op touches the clone.

    It exits once let go.
    """
    out = tmp_path / "out"
    release = tmp_path / "release"
    _shim(tmp_path, monkeypatch, "ssh", out_of_reach(out, release))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.3)
    clone, point = hung_clone
    url, _ = point("ssh://git@127.0.0.1:1/{marker}.git")
    stale = clone / ".git" / "packed-refs.lock"
    stale.write_text("x")
    gone = _Gone()
    waits_for_good = asyncio.Event()

    class _Watched(git_cli._Group):
        @override
        async def wait(self, timeout: float | None) -> bool:
            if timeout is None:
                waits_for_good.set()
            return await super().wait(timeout)

    monkeypatch.setattr(git_cli, "_Group", _Watched)

    try:
        await _stopped_at_its_timeout(
            _fetch(clone, _source(url), op_timeout=_AN_HOUR, on_gone=gone), out.exists
        )

        with pytest.raises(git_cli.GitCliBusyError):
            await _fetch(clone, _source(git_origin.url))
        # The op's own task waits for it with no limit, and is still under way.
        await asyncio.wait_for(waits_for_good.wait(), 30)
        assert not await git_cli.wait_for_background_ops(0)
        assert gone.calls == []
        assert stale.exists()
    finally:
        release.touch()
    await gone.wait()
    assert gone.calls == [False]
    assert not stale.exists()
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.parametrize("where", ["live_members", "kill_grace_seconds"])
@pytest.mark.asyncio
async def test_a_stop_that_fails_still_kills_git_and_finishes_the_op(
    *,
    where: str,
    hung_clone: HungClone,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    git_groups: list[git_cli._Group],
) -> None:
    """A stop that fails still kills git's group and finishes the op.

    Something other than a cancellation goes wrong in a stop: an OSError
    out of the check for the group's members once git has ended on SIGTERM,
    or out of the stop's first step, while git still runs.

    The op is not left waiting for good with its clone's lock held: its
    group gets SIGKILL, the op finishes (on_gone, the lock released) and
    the fetch raises its timeout.
    """

    def _broken(*_args: object) -> bool:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    monkeypatch.setattr(git_cli, where, _broken)
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{blackhole}/{{marker}}.git")
    gone = _Gone()

    await _stopped_at_its_timeout(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR, on_gone=gone),
        lambda: processes_with(marker) and git_groups,
    )

    await gone.wait()
    assert gone.calls == [False]
    assert clone_lock_path(clone).read_bytes() == b""
    assert await git_cli.wait_for_background_ops(30)
    await _until(lambda: not processes_with(marker))


@pytest.mark.skipif(not Path("/proc/self").is_dir(), reason="the filter reads /proc")
def test_a_group_whose_processes_cannot_be_listed_counts_as_having_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group whose processes cannot be listed counts as having members.

    An error listing /proc (EMFILE, say) says nothing of the group: its
    members are taken to be there, as without /proc, and the stop goes on to
    SIGKILL rather than fail.
    """
    live = subprocess.Popen([on_path("sleep"), "30"], start_new_session=True)

    def _emfile() -> Never:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    try:
        with monkeypatch.context() as patched:
            patched.setattr(process_group, "_proc_names", _emfile)
            members = process_group.live_members(live.pid)
    finally:
        live.kill()
        live.wait()

    assert members is True


@pytest.mark.skipif(not Path("/proc/self").is_dir(), reason="the filter reads /proc")
@pytest.mark.parametrize(
    ("code", "members"),
    [(errno.EMFILE, True), (errno.ENOENT, False), (errno.EACCES, False)],
    ids=["EMFILE", "gone", "another-user-s"],
)
def test_a_process_that_cannot_be_read_counts_as_a_member_unless_it_is_gone(
    *, code: int, members: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process whose stat cannot be read counts as a member, unless it is gone.

    A process whose /proc/<pid>/stat cannot be read for want of an fd
    (EMFILE) may be the group's: as when /proc cannot be listed, the group is
    taken to have members, and the op waits rather than finish under a live
    git.

    One whose stat is not there any more exited meanwhile, and one this
    user may not read (/proc mounted with hidepid=1) is another user's,
    not git's.
    """
    live = subprocess.Popen([on_path("sleep"), "30"], start_new_session=True)

    def _unreadable(_name: str) -> Never:
        raise OSError(code, os.strerror(code))

    try:
        with monkeypatch.context() as patched:
            patched.setattr(process_group, "_read_proc_stat", _unreadable)
            found = process_group.live_members(live.pid)
    finally:
        live.kill()
        live.wait()

    assert found is members


def test_a_member_listed_after_another_user_s_process_still_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member listed after another user's process still counts.

    A process this user may not read (another user's, under /proc's
    hidepid=1) says nothing of the group, and the look through /proc goes on
    past it: a live member listed after it is found.
    """
    pgid = 4242
    stats: dict[str, str | None] = {
        "100": None,
        "200": f"200 (git) S 1 {pgid} 0",
    }

    def _read_proc_stat(name: str) -> str:
        stat = stats[name]
        if stat is None:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return stat

    def _killpg(pgid: int, signal: int) -> None:
        pass

    with monkeypatch.context() as patched:
        patched.setattr(process_group.os, "killpg", _killpg)
        patched.setattr(process_group, "_proc_mounted", lambda: True)
        patched.setattr(process_group, "_proc_names", lambda: ["self", "100", "200"])
        patched.setattr(process_group, "_read_proc_stat", _read_proc_stat)
        found = process_group.live_members(pgid)

    assert found is True


@pytest.fixture
def reaped_elsewhere(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every child is reaped by someone else as it exits, before the wait for it.

    As when the gunicorn master's SIGCHLD handler gets to it first: the
    wait (a blocking one, or a poll once its pidfd is readable) fails with
    ECHILD, and subprocess then reads 0 for the child.

    The pids taken are recorded.
    """
    real_waitpid = os.waitpid
    real_poll = subprocess.Popen.poll
    taken: list[int] = []

    def _waitpid(pid: int, options: int) -> tuple[int, int]:
        result = real_waitpid(pid, options)
        if pid > 0 and result[0] == pid:
            taken.append(pid)
            raise ChildProcessError(errno.ECHILD, os.strerror(errno.ECHILD))
        return result

    def _poll(self: subprocess.Popen[Any]) -> int | None:
        # subprocess's poll calls the waitpid it was defined with, which the
        # patch above does not reach: the other reaper goes first here.
        if self.returncode is None:
            try:
                pid, _ = real_waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                pid = 0
            if pid == self.pid:
                taken.append(pid)
        return real_poll(self)

    monkeypatch.setattr(os, "waitpid", _waitpid)
    monkeypatch.setattr(subprocess.Popen, "poll", _poll)
    return taken


@pytest.mark.asyncio
async def test_git_s_status_survives_another_reaper_taking_its_process(
    git_origin: GitOrigin, tmp_path: Path, reaped_elsewhere: list[int]
) -> None:
    """Git's status survives another reaper taking its process: it comes from sh's stdout.

    Git's status comes from sh's stdout, not from waitpid: a fetch that
    succeeded still succeeds, and one that failed reports git's own status.
    """
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)
    new = git_origin.commit("master")

    await _fetch(clone, _source(git_origin.url))
    _point_at(clone, f"file://{tmp_path / 'gone.git'}")
    with pytest.raises(GitCliError) as info:
        await _fetch(clone, _source(git_origin.url))

    assert len(reaped_elsewhere) >= 2
    assert _refs(clone)["refs/remotes/origin/master"] == new
    assert info.value.returncode == 128


@pytest.mark.asyncio
async def test_a_timeout_ends_the_same_when_another_reaper_takes_git_s_process(
    hung_clone: HungClone,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
    reaped_elsewhere: list[int],
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """Git ends on the stop's SIGTERM and the op with it: not after the kill grace, an hour here."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{blackhole}/{{marker}}.git")

    gone = _Gone()
    task, _ = await _run_and_watch(
        _fetch(clone, _source(url), op_timeout=_AN_HOUR, on_gone=gone),
        marker,
        processes_with,
        hung=lambda seen: _ran("remote-http", seen),
    )

    assert isinstance(task.exception(), GitCliTimeoutError)
    assert reaped_elsewhere
    await gone.wait()
    assert gone.calls == [False]
    assert processes_with(marker) == []


def _state(pid: int) -> str:
    with Path(f"/proc/{pid}/stat").open(encoding="utf-8") as f:
        return f.read().rpartition(")")[2].split()[0]


@pytest.mark.skipif(not Path("/proc/self").is_dir(), reason="the filter reads /proc")
def test_a_group_whose_only_member_left_is_a_zombie_is_gone() -> None:
    """A group whose only member left is a zombie is gone: it runs nothing.

    A zombie keeps its process group's id in use until its parent reaps it
    (pid 1, once the git that started it is gone), so the group is still there
    for kill(); but it runs nothing, and the op is over.

    A group with a live member is not.
    """
    zombie = subprocess.Popen([on_path("true")], start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while _state(zombie.pid) != "Z":
            assert time.monotonic() < deadline, "true never exited"
            time.sleep(0.01)
        os.killpg(zombie.pid, 0)  # the group is still there
        assert process_group.live_members(zombie.pid) is False
    finally:
        zombie.wait()
    live = subprocess.Popen([on_path("sleep"), "30"], start_new_session=True)
    try:
        assert process_group.live_members(live.pid) is True
    finally:
        live.kill()
        live.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS's answer to kill()")
def test_on_macos_a_group_of_zombies_kill_refuses_is_gone() -> None:
    """On macOS a group of zombies, which kill() refuses with EPERM, is gone.

    MacOS has no /proc, and its kill() of a group whose members have all
    exited but are not reaped yet fails with EPERM: the same answer, a group
    that runs nothing.

    A group with a live member is not.
    """
    zombie = subprocess.Popen([on_path("true")], start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                os.killpg(zombie.pid, 0)
            except PermissionError:
                break
            assert time.monotonic() < deadline, "true never exited"
            time.sleep(0.01)
        assert process_group.live_members(zombie.pid) is False
    finally:
        zombie.wait()
    live = subprocess.Popen([on_path("sleep"), "30"], start_new_session=True)
    try:
        assert process_group.live_members(live.pid) is True
    finally:
        live.kill()
        live.wait()


_PR_SET_CHILD_SUBREAPER = 36


@pytest.fixture
def subreaper(process_table: Callable[[], list[tuple[int, int, int, str]]]) -> Iterator[None]:
    """This process as the subreaper of what it starts (prctl's PR_SET_CHILD_SUBREAPER).

    An orphan, which would go to pid 1, comes to it,
    and it reaps none meanwhile, so a zombie left for pid 1 stays where a test
    sees it, whatever pid 1 is.

    Those it has at the end are reaped then.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_CHILD_SUBREAPER): {os.strerror(err)}")
    try:
        yield
    finally:
        libc.prctl(_PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0)
        for pid, ppid, _, _ in process_table():
            if ppid != os.getpid():
                continue
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                continue  # reaped meanwhile by what started it


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="PR_SET_CHILD_SUBREAPER is Linux's"
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("subreaper")
async def test_an_op_s_end_leaves_no_process_of_its_group_zombies_included(
    git_origin: GitOrigin, tmp_path: Path, git_groups: list[git_cli._Group]
) -> None:
    """An op's end leaves no process of its group, not even a zombie.

    Sh reaps its watchdog before it exits: once the op is over, nothing of
    its group is left, not even a zombie for pid 1 to reap (this process
    stands in for pid 1 here, and reaps none).

    Ten ops: a shell not told to reap a child that died before it exits
    sometimes does so all the same.
    """
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)

    for _ in range(10):
        git_origin.commit("master")
        await _fetch(clone, _source(git_origin.url))

        with pytest.raises(ProcessLookupError):
            os.killpg(git_groups[-1].pid, 0)
    assert len(git_groups) == 10


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="on macOS a group's SIGKILL can miss the child sh is forking",
)
@pytest.mark.asyncio
async def test_a_hundred_timeouts_leave_the_process_and_descriptor_counts_flat(
    hung_clone: HungClone,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    process_table: Callable[[], list[tuple[int, int, int, str]]],
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.2)
    clone, point = hung_clone
    url, marker = point(f"http://127.0.0.1:{blackhole}/{{marker}}.git")

    def _children() -> int:
        return sum(1 for _, ppid, _, _ in process_table() if ppid == os.getpid())

    # Real time on purpose: a hundred real stops of git, wherever it got to in 50 ms.
    async def _time_out() -> None:
        with pytest.raises(GitCliTimeoutError):
            await _fetch(clone, _source(url), op_timeout=0.05)

    await _time_out()  # what the first op sets up for good (watcher, executor)
    children, fds = _children(), _open_pipes_and_files()
    for _ in range(100):
        await _time_out()

    # <=: a child of an earlier test (a git http-backend a server thread runs)
    # may end meanwhile.
    assert _children() <= children
    assert _open_pipes_and_files() <= fds  # sh's pipes and the lock's: all closed
    assert processes_with(marker) == []
    assert git_cli.background_ops() == 0


# --- credentials -----------------------------------------------------------------


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.parametrize("where", ["token", "userpass", "url"])
@pytest.mark.asyncio
async def test_no_credential_reaches_a_command_line_an_error_or_a_log(
    *,
    op: str,
    where: str,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """No credential reaches a command line, an error or a log, in any form.

    A source token (sent as user ``git``), the source's
    user and password, or a user and password in the URL: the server gets them,
    and no command line of any process (git, git-remote-http, anything else),
    sampled over and over while a clone or fetch hangs, nor any exception or
    log line holds them, in any form, when it times out or fails.
    """
    origin = make_origin(git_http.root / "repo.git")
    secret = f"s3cr3t{uuid.uuid4().hex}"
    url, source = _secret_source(where, git_http, secret)
    assert git_http.authorization is not None
    forms = {secret, git_http.authorization.split()[1]}
    port = git_http.server_address[1]

    def _sampled(seen: set[tuple[int, int, str]]) -> bool:
        return git_http.stalled.is_set() and any(
            "remote-http" in args and f"127.0.0.1:{port}/repo.git" in args for _, _, args in seen
        )

    clone = tmp_path / "cli"
    logs: list[str] = []
    sink = logger.add(logs.append, level="DEBUG")
    try:
        if op == "clone":
            origin.commit("master", {"big.bin": os.urandom(1024 * 1024)})
            git_http.stall_after = 1024
            hanging = _clone(url, clone, source, op_timeout=_AN_HOUR)
        else:
            await _clone(url, clone, source)
            assert git_http.requests
            origin.commit("master", {"big.bin": os.urandom(1024 * 1024)})
            git_http.stall_after = 1024
            hanging = _fetch(clone, source, op_timeout=_AN_HOUR)
        task, seen = await _run_and_watch(hanging, "", processes_with, hung=_sampled)
        timed_out = task.exception()
        git_http.stall_after = None
        git_http.authorization = _basic("someone", "else")
        retry = _clone(url, tmp_path / "cli2", source) if op == "clone" else _fetch(clone, source)
        with pytest.raises(GitCliError) as failed:
            await retry
    finally:
        logger.remove(sink)

    assert isinstance(timed_out, GitCliTimeoutError)
    texts = [args for _, _, args in seen]
    texts += [str(timed_out), str(failed.value), failed.value.stderr_tail]
    texts += [str(m) for m in logs]
    for text in texts:
        for form in forms:
            assert form not in text
    assert failed.value.returncode == 128
    assert f"127.0.0.1:{port}" in failed.value.stderr_tail


def _secret_source(
    where: str, git_http: GitHttpServer, secret: str
) -> tuple[str, GitPolicyScopeSource]:
    """The URL and source with ``secret`` where ``where`` says; the server asks for it.

    ``where``: the source's token, the source's user and password, or a user
    and password in the URL.
    """
    if where == "token":
        url = git_http.url("repo.git")
        source = _source(url, GitHubTokenAuthData(token=secret))
        git_http.authorization = _basic("git", secret)
    elif where == "userpass":
        url = git_http.url("repo.git")
        source = _source(url, UserPassAuthData(username="alice", password=secret))
        git_http.authorization = _basic("alice", secret)
    else:
        url = git_http.url("repo.git", userinfo=f"alice:{secret}")
        source = _source(url)
        git_http.authorization = _basic("alice", secret)
    return url, source


@pytest.mark.parametrize(
    ("userinfo", "auth", "expected"),
    [
        ("", GitHubTokenAuthData(token="the-token"), _basic("git", "the-token")),
        ("al%40ce:p%3Ass", None, _basic("al@ce", "p:ss")),
        ("al:pw", GitHubTokenAuthData(token="the-token"), _basic("al", "pw")),
        ("t%40ken", None, _basic("t@ken", "")),
        ("al", GitHubTokenAuthData(token="the-token"), _basic("git", "the-token")),
        ("", UserPassAuthData(username="bob", password="pw"), _basic("bob", "pw")),
        ("al:pw", UserPassAuthData(username="bob", password="x"), _basic("al", "pw")),
        ("al", UserPassAuthData(username="bob", password="pw"), _basic("bob", "pw")),
        ("", None, None),
    ],
    ids=[
        "token",
        "url",
        "url-before-token",
        "user-only",
        "token-before-user",
        "userpass",
        "url-before-userpass",
        "userpass-before-user",
        "none",
    ],
)
@pytest.mark.asyncio
async def test_the_server_gets_the_source_s_credentials_when_it_asks(
    *,
    userinfo: str,
    auth: GitHubTokenAuthData | UserPassAuthData | None,
    expected: str | None,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    """The server gets the credentials of the URL or the source when it asks.

    The server asks (401) and gets the URL's user and password (a user
    alone with an empty password), else the source's token as user ``git``
    or its own user and password; with a user alone in the URL and
    credentials on the source, the source's.

    Each op's first request goes without credentials, as git sends them
    only when asked, so git's credential helper is what answers.
    """
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git", userinfo=userinfo)
    git_http.authorization = expected

    await _clone(url, tmp_path / "cli", _source(url, auth))
    clone_requests = list(git_http.requests)
    origin.commit("master")
    await _fetch(tmp_path / "cli", _source(url, auth))
    fetch_requests = git_http.requests[len(clone_requests) :]

    for requests in (clone_requests, fetch_requests):
        sent = [h.get("Authorization") for _, _, h in requests]
        if expected is None:
            assert set(sent) == {None}
        else:
            assert sent[0] is None
            assert sent[-1] == expected
            assert set(sent) == {None, expected}


# What the remote redirects to: the same host on another port, or another
# host name for the same address.
_REDIRECT_TARGET_HOST = {"other-port": "127.0.0.1", "other-host": "localhost"}


@pytest.mark.parametrize("target_asks", [False, True])
@pytest.mark.parametrize("target", ["other-port", "other-host"])
@pytest.mark.asyncio
async def test_a_redirect_to_another_host_or_port_gets_no_credentials(
    *,
    target: str,
    target_asks: bool,
    git_http: GitHttpServer,
    make_git_http: Callable[[Path], GitHttpServer],
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    """The remote redirects to another port, or another host name.

    git asks its credential helper per host, and the helper answers only
    for the remote's own host and port, so git follows either redirect
    and the other server never gets the token.
    """
    other = make_git_http(tmp_path / "other")
    make_origin(other.root / "repo.git")
    port = other.server_address[1]
    git_http.redirect_to = f"http://{_REDIRECT_TARGET_HOST[target]}:{port}"
    other.authorization = _basic("git", "the-token") if target_asks else None
    url = git_http.url("repo.git")
    source = _source(url, GitHubTokenAuthData(token="the-token"))
    dest = tmp_path / "cli"

    if target_asks:
        with pytest.raises(GitCliError):
            await _clone(url, dest, source)
    else:
        await _clone(url, dest, source)
        assert "refs/remotes/origin/master" in _refs(dest)

    assert git_http.requests
    assert other.requests
    assert {h.get("Authorization") for _, _, h in other.requests} == {None}


@pytest.mark.parametrize("where", ["token", "url"])
@pytest.mark.asyncio
async def test_an_http_remote_that_redirects_to_https_on_its_host_gets_its_credentials(
    *,
    where: str,
    git_http: GitHttpServer,
    tls_cert: TlsCert,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An http:// remote that redirects to https:// on its host gets its credentials there.

    An http:// source whose server redirects every request to https:// on
    the same host and port, and asks for credentials there.

    git asks its credential helper for https after the redirect, and
    gets the source's credentials; they are never sent over plain http.
    """
    origin = make_origin(git_http.root / "repo.git")
    git_http.tls = tls_cert.context
    git_http.redirect_to = git_http.url("", scheme="https")
    monkeypatch.setenv("GIT_SSL_CAINFO", str(tls_cert.path))
    if where == "token":
        url = git_http.url("repo.git")
        source = _source(url, GitHubTokenAuthData(token="the-token"))
        git_http.authorization = _basic("git", "the-token")
    else:
        url = git_http.url("repo.git", userinfo="alice:pw")
        source = _source(url)
        git_http.authorization = _basic("alice", "pw")

    await _clone(url, tmp_path / "cli", source)
    head = origin.commit("master")
    await _fetch(tmp_path / "cli", source)

    assert _refs(tmp_path / "cli")["refs/remotes/origin/master"] == head
    auths = [h.get("Authorization") for _, _, h in git_http.requests]
    sent = list(zip(git_http.schemes, auths, strict=False))
    assert ("http", None) in sent
    assert ("https", git_http.authorization) in sent
    assert {auth for scheme, auth in sent if scheme == "http"} == {None}


@pytest.mark.asyncio
async def test_the_token_is_in_no_git_config_or_command_line_given_to_git(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token is in no git config or command line given to git, nor in the clone's config.

    The credential helper in git's environment config reads the token from a
    variable of git's environment: neither the helper's text, nor any other
    config git is given, nor git's command line, nor the clone's config holds
    it.
    """
    make_origin(git_http.root / "repo.git")
    token = f"tok{uuid.uuid4().hex}"
    url = git_http.url("repo.git")
    git_http.authorization = _basic("git", token)
    seen = tmp_path / "seen"
    real_git = shutil.which("git")
    _shim(
        tmp_path,
        monkeypatch,
        "git",
        f"env | grep '^GIT_CONFIG' >> '{seen}'\n"
        f"echo \"args: $*\" >> '{seen}'\n"
        f'exec "{real_git}" "$@"',
    )

    await _clone(url, tmp_path / "cli", _source(url, GitHubTokenAuthData(token=token)))

    given = seen.read_text()
    assert "credential.helper" in given
    assert "args: " in given
    assert token not in given
    for path in (tmp_path / "cli" / ".git").rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes(), path


_HTTP_REMOTE = "http://git.example:8080/org/repo.git"
_HTTPS_REMOTE = "https://git.example:8080/org/repo.git"


_HELPER_CASES = [
    (_HTTP_REMOTE, "protocol=http\nhost=git.example:8080\n", True),
    (
        _HTTP_REMOTE,
        "protocol=http\nhost=git.example:8080\npath=other/r.git\n",
        True,
    ),
    (_HTTP_REMOTE, "protocol=https\nhost=git.example:8080\n", True),
    (_HTTP_REMOTE, "protocol=http\nhost=git.example\n", False),
    (_HTTP_REMOTE, "protocol=http\nhost=elsewhere.example:8080\n", False),
    (_HTTP_REMOTE, "protocol=https\nhost=git.example\n", False),
    (_HTTP_REMOTE, "protocol=https\nhost=elsewhere.example:8080\n", False),
    (_HTTPS_REMOTE, "protocol=https\nhost=git.example:8080\n", True),
    (_HTTPS_REMOTE, "protocol=http\nhost=git.example:8080\n", False),
]
_HELPER_CASE_IDS = [
    "its-host",
    "other-path",
    "https-on-its-host",
    "other-port",
    "other-host",
    "https-other-port",
    "https-other-host",
    "https-remote",
    "https-remote-asked-for-http",
]


# A source's credentials for an http(s) remote, and the user and password
# they are sent as.
_SOURCE_CREDENTIALS = {
    "token": (GitHubTokenAuthData(token="the-token"), ("git", "the-token")),
    "userpass": (
        UserPassAuthData(username="alice", password="the-token"),
        ("alice", "the-token"),
    ),
}


@pytest.mark.parametrize("kind", sorted(_SOURCE_CREDENTIALS))
@pytest.mark.parametrize(("url", "asked", "answers"), _HELPER_CASES, ids=_HELPER_CASE_IDS)
def test_the_credential_helper_answers_only_for_the_remote_s_protocol_and_host(
    *, url: str, asked: str, answers: bool, kind: str, tmp_path: Path
) -> None:
    """The credential helper answers only for the remote's own protocol and host:port.

    What git asks its credential helpers, asked of git itself (git
    credential fill) with the environment an op gives git: the user and
    password come back for the remote's own host:port, any path
    (credential.useHttpPath is off), over the remote's protocol or, for an
    http remote, https (where a redirect to https on its host takes git),
    and for nothing else: not another host or port, a redirect's target
    included, and not http for an https remote.
    """
    auth, (user, password) = _SOURCE_CREDENTIALS[kind]
    source = _source(url, auth)
    remote = git_cli._remote_for_git(url, source)
    with git_cli._git_env(source, remote, tmp_path / "clone") as (env, _):
        filled = subprocess.run(
            [on_path("git"), "credential", "fill"],
            input=asked + "\n",
            env=env,
            capture_output=True,
            text=True,
            cwd=tmp_path,  # outside any repository
            check=False,
        )

    if answers:
        assert filled.returncode == 0, filled.stderr
        assert f"username={user}\n" in filled.stdout
        assert f"password={password}\n" in filled.stdout
    else:
        assert filled.returncode != 0
        assert "the-token" not in filled.stdout + filled.stderr


@pytest.mark.parametrize("where", ["token", "userpass", "url"])
@pytest.mark.asyncio
async def test_what_the_server_says_back_is_redacted_from_git_s_errors(
    where: str, git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """What the server says back is redacted from git's errors, in every form.

    A server that echoes the credential it was given in its error, which git
    prints as is (``fatal: remote error: ...``): the error, its stderr tail and
    its message show *** in its place, in every form.
    """
    make_origin(git_http.root / "repo.git")
    secret = f"s3cr3t{uuid.uuid4().hex}"
    if where == "token":
        url = git_http.url("repo.git")
        source = _source(url, GitHubTokenAuthData(token=secret))
        git_http.authorization = _basic("git", secret)
    elif where == "userpass":
        url = git_http.url("repo.git")
        source = _source(url, UserPassAuthData(username="alice", password=secret))
        git_http.authorization = _basic("alice", secret)
    else:
        url = git_http.url("repo.git", userinfo=f"alice:{secret}")
        source = _source(url)
        git_http.authorization = _basic("alice", secret)
    header = git_http.authorization
    git_http.error = f"no access for {secret}, sent as {header}"

    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli", source)

    tail = info.value.stderr_tail
    assert "remote error" in tail
    assert tail.count("***") >= 2
    for text in (tail, str(info.value)):
        assert secret not in text
        assert header.split()[1] not in text


def _failing_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str) -> None:
    """Put a git first on PATH that writes ``stderr`` and exits 128."""
    text = tmp_path / "stderr.txt"
    text.write_text(stderr)
    _shim(tmp_path, monkeypatch, "git", f"cat '{text}' >&2\nexit 128")


def _shows_part_of(secret: str, text: str) -> bool:
    return any(secret[i : i + 8] in text for i in range(len(secret) - 7))


@pytest.mark.parametrize(
    ("url", "token", "stderr", "shown"),
    [
        (
            "ssh://git@github.com/acme/repo.git",
            None,
            (
                "ssh: connect to host github.com port 22: Connection refused\n"
                "fatal: 'acme/repo.git' does not appear to be a git repository"
            ),
            (
                "ssh: connect to host github.com port 22: Connection refused\n"
                "fatal: 'acme/repo.git' does not appear to be a git repository"
            ),
        ),
        (
            "https://git:mygitpass@127.0.0.1/r.git",
            None,
            "fatal: git was refused mygitpass",
            "fatal: git was refused ***",
        ),
        (
            "https://alice:s3cret@127.0.0.1/r.git",
            None,
            "fatal: alice was refused s3cret",
            "fatal: alice was refused ***",
        ),
        (
            "https://t0ken@127.0.0.1/r.git",
            None,
            "fatal: t0ken was refused",
            "fatal: *** was refused",
        ),
        (
            "https://tok@127.0.0.1/r.git",
            "tok-and-more",
            "fatal: tok-and-more was refused",
            "fatal: *** was refused",
        ),
        (
            "https://git@127.0.0.1/r.git",
            None,
            "fatal: 'r.git' does not appear to be a git repository",
            "fatal: 'r.git' does not appear to be a git repository",
        ),
        (
            "https://t0kenvalue:x-oauth-basic@127.0.0.1/r.git",
            None,
            "fatal: t0kenvalue was refused",
            "fatal: *** was refused",
        ),
        (
            "https://ci@127.0.0.1/r.git",
            None,
            "fatal: circuit open for ci; ci-runner, cigar",
            "fatal: circuit open for ***; ***-runner, cigar",
        ),
        (
            "https://tok:127@127.0.0.1:8127/r.git",
            None,
            (
                "fatal: unable to access 'https://127.0.0.1:8127/r.git/': 127 refused\n"
                "fatal: could not connect to 127.0.0.1 port 8127: 127"
            ),
            (
                "fatal: unable to access 'https://127.0.0.1:8127/r.git/': *** refused\n"
                "fatal: could not connect to 127.0.0.1 port 8127: ***"
            ),
        ),
        (
            "https://alice:s3cret@127.0.0.1/r.git",
            None,
            "fatal: refused s3cretXs3cret",
            "fatal: refused ***X***",
        ),
    ],
    ids=[
        "ssh-user-git",
        "git-and-password",
        "user-and-password",
        "user-alone",
        "longest",
        "git-alone",
        "token-as-user",
        "short-user-alone",
        "password-in-the-host",
        "inside-a-word",
    ],
)
@pytest.mark.asyncio
async def test_what_can_be_a_credential_is_redacted_from_git_s_errors_and_no_more(
    *,
    url: str,
    token: str | None,
    stderr: str,
    shown: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What can be a credential is redacted from git's errors, and nothing more.

    A URL's password and a source's token, wherever they are, so that no
    part of one is left; the user of a URL whose password is x-oauth-basic
    (GitHub's form for a token as the user); and a user alone in an HTTP URL
    (which can be a token) where it is a word of its own.

    Not the user of a URL with another password, nor ``git`` (the user
    of every SSH URL to GitHub, and a word of git's errors and of its
    hosts' names), nor a user alone inside a longer word, nor the URL
    git is given or its host, which hold no credential even where a
    password's text is part of them.
    """
    _failing_git(tmp_path, monkeypatch, stderr)
    auth = GitHubTokenAuthData(token=token) if token is not None and token != "" else None

    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli", _source(url, auth))

    assert info.value.stderr_tail == shown


@pytest.mark.parametrize(
    ("url", "text", "shown"),
    [
        ("https://alice:zz@127.0.0.1/r.git", "refused zzz", "refused ***"),
        ("https://ci@127.0.0.1/r.git", "ci failed", "*** failed"),
        ("https://ci@127.0.0.1/r.git", "pci, then ci", "pci, then ***"),
        ("https://ci@127.0.0.1/r.git", "ci2 failed", "ci2 failed"),
        ("https://ci-@127.0.0.1/r.git", "ci-x", "***x"),
        ("https://-ci@127.0.0.1/r.git", "x-ci", "x***"),
        ("https://ci@127.0.0.1/r.git", "-" * 300 + " ci", "-" * 300 + " ***"),
    ],
    ids=[
        "overlapping",
        "word-at-the-start",
        "word-at-the-end",
        "longer-word-at-the-start",
        "ends-in-punctuation",
        "starts-with-punctuation",
        "word-at-the-end-of-a-long-text",
    ],
)
def test_redaction_at_the_edges_of_the_text_and_of_words(url: str, text: str, shown: str) -> None:
    """A password is redacted wherever it is, and a user alone where it is a word of its own.

    A password is redacted wherever it is, places that overlap included
    (``zz`` twice in ``zzz``), so that no part of it is left.

    A user alone is redacted where it is a word of its own: at the very
    start or end of the text, however long the text, and where its own
    punctuation meets a letter; not where a letter or digit runs on into
    it (``pci``, ``ci2``).
    """
    assert git_cli._remote_for_git(url, _source(url)).redact(text) == shown


@pytest.mark.parametrize(
    ("password", "redacted"),
    [
        ("x-oauth-basic", True),
        ("X-OAuth-Basic", True),
        ("x-oauth-basic2", False),
        ("zebra", False),
    ],
)
def test_the_user_is_a_secret_only_with_the_password_x_oauth_basic(
    *, password: str, redacted: bool
) -> None:
    """The user is a secret only with the password x-oauth-basic, in any case.

    GitHub's form for a token as the user has the password x-oauth-basic,
    in any case: the user is then redacted. With any other password, however
    close, the user is no secret and shows.
    """
    url = f"https://t0kenvalue:{password}@127.0.0.1/r.git"
    remote = git_cli._remote_for_git(url, _source(url))

    shown = remote.redact("fatal: t0kenvalue was refused")

    user = "***" if redacted else "t0kenvalue"
    assert shown == f"fatal: {user} was refused"


@pytest.mark.parametrize("cut", ["tail", "kept"])
@pytest.mark.asyncio
async def test_no_part_of_a_secret_cut_by_the_error_s_length_limits_shows(
    cut: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No part of a secret cut by the error's length limits shows.

    An error quotes the last _STDERR_TAIL_CHARS characters of git's stderr,
    of which only the last four times that many bytes are kept.

    A password that either cut goes through shows no part of itself:
    redacted before the tail is cut, and, where the kept bytes start in
    the middle of a line, that line is dropped (here the password fills
    every line, so what is kept is far shorter than the tail once
    redacted).
    """
    secret = f"s3cr3t{uuid.uuid4().hex}"
    url = f"https://alice:{secret}@127.0.0.1/r.git"
    tail = git_cli._STDERR_TAIL_CHARS
    if cut == "tail":
        stderr = "x" * 100 + secret + "y" * (tail - len(secret) // 2)
    else:
        line, kept = secret + "\n", 4 * tail
        lines = 2 * kept // len(line)
        pad = (len(line) // 2 - (lines * len(line) - kept)) % len(line)
        stderr = line * lines + "p" * pad
    _failing_git(tmp_path, monkeypatch, stderr)

    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli", _source(url))

    assert "***" in info.value.stderr_tail
    for text in (info.value.stderr_tail, str(info.value)):
        assert not _shows_part_of(secret, text), text


@pytest.mark.parametrize(
    ("password", "repo"),
    [("x", "policy-x.git"), ("127", "repo.git")],
    ids=["in-the-path", "in-the-host"],
)
@pytest.mark.asyncio
async def test_a_password_whose_text_is_elsewhere_in_the_url_is_still_used(
    password: str,
    repo: str,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    """A password whose text is elsewhere in the URL is still used, and not refused.

    The URL given to git keeps no password, whatever its path or host
    holds: a password whose text appears there is not refused, and the
    server gets it.
    """
    make_origin(git_http.root / repo)
    url = git_http.url(repo, userinfo=f"tok:{password}")
    git_http.authorization = _basic("tok", password)

    await _clone(url, tmp_path / "cli", _source(url))

    assert "refs/remotes/origin/master" in _refs(tmp_path / "cli")


@pytest.mark.parametrize(
    ("userinfo", "token"),
    [("alice:a%0Ab", None), ("alice:a%00b", None), ("", "to\0ken")],
    ids=["newline", "NUL-in-the-url", "NUL-in-the-token"],
)
@pytest.mark.asyncio
async def test_a_credential_with_a_newline_or_a_nul_is_refused(
    userinfo: str, token: str | None, git_http: GitHttpServer, tmp_path: Path
) -> None:
    """A credential with a newline or a NUL is refused before git runs.

    Git's credential protocol cannot carry a newline, and no environment
    variable can hold a NUL: such a user, password or token is refused as the
    source's, before git runs, with git's status for a fatal error.
    """
    url = git_http.url("repo.git", userinfo=userinfo)
    auth = GitHubTokenAuthData(token=token) if token is not None and token != "" else None

    with pytest.raises(GitCliRefusedSourceError, match="newline or a NUL") as info:
        await _clone(url, tmp_path / "cli", _source(url, auth))

    assert info.value.returncode == 128
    assert git_http.requests == []


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


_FAKE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nbm90IGEga2V5\n-----END OPENSSH PRIVATE KEY-----"


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.asyncio
async def test_the_ssh_key_is_in_a_private_file_removed_after_a_kill_or_failure(
    *,
    op: str,
    hung_clone: HungClone,
    blackhole: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """The SSH key is in a private file while git runs, removed once the op is over.

    0600, in a 0700 directory of its own named after this process, in memory
    (/dev/shm) where there is one, while git runs, and on no command line (ssh
    gets the file's path), nor is the URL's password; gone once the op has
    returned, killed or failed.
    """
    keys = tmp_path / "shm"
    keys.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(keys))
    disk = tmp_path / "tmp"
    disk.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(disk))
    clone, point = hung_clone
    url, marker = point(f"ssh://git:urlpw{uuid.uuid4().hex}@127.0.0.1:{blackhole}/{{marker}}.git")
    password = url.split(":")[2].split("@")[0]
    source = _source(url, SSHAuthData(username="git", private_key=_FAKE_KEY))
    seen: list[tuple[str, int, int, str]] = []
    command_lines: set[str] = set()

    async def _look() -> None:
        while True:
            for d in keys.iterdir():
                seen.extend(
                    (
                        d.name,
                        stat.S_IMODE(d.stat().st_mode),
                        stat.S_IMODE(f.stat().st_mode),
                        f.read_text(),
                    )
                    for f in d.iterdir()
                )
            command_lines.update(a for _, _, a in processes_with(""))
            await asyncio.sleep(0.02)

    looker = asyncio.ensure_future(_look())
    if op == "clone":
        hanging = _clone(url, tmp_path / "new", source, op_timeout=_AN_HOUR)
    else:
        hanging = _fetch(clone, source, op_timeout=_AN_HOUR)
    try:
        await _stopped_at_its_timeout(
            hanging,
            lambda: seen and any(marker in a and str(keys) in a for a in command_lines),
        )
    finally:
        looker.cancel()

    for name, dir_mode, file_mode, content in seen:
        assert name.startswith(f"opal-git-ssh-{os.getpid()}-")
        assert (dir_mode, file_mode) == (0o700, 0o600)
        assert content == _FAKE_KEY + "\n"
    assert list(keys.iterdir()) == []
    assert list(disk.iterdir()) == []
    assert not any("bm90IGEga2V5" in a or password in a for a in command_lines)

    _point_at(clone, f"ssh://git@127.0.0.1:{_closed_port()}/repo.git")
    with pytest.raises(GitCliError):
        await _fetch(clone, source, op_timeout=30)
    assert list(keys.iterdir()) == []


def test_ssh_key_files_go_to_dev_shm_only_where_it_is_a_writable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    shm = tmp_path / "shm"
    monkeypatch.setattr(git_cli, "_SHM", str(shm))
    assert git_cli._key_dir_parent() == str(tmp_path / "tmp")
    shm.write_text("")
    assert git_cli._key_dir_parent() == str(tmp_path / "tmp")
    shm.unlink()
    shm.mkdir()
    assert git_cli._key_dir_parent() == str(shm)
    shm.chmod(0o500)
    try:
        if not os.access(shm, os.W_OK):
            assert git_cli._key_dir_parent() == str(tmp_path / "tmp")
    finally:
        shm.chmod(0o700)


def _open_directories() -> set[tuple[int, int, int]]:
    """This process's fds open on directories, as (fd, device, inode).

    Compare with ``<=``, as for _open_pipes_and_files.
    """
    found: set[tuple[int, int, int]] = set()
    for entry in Path("/dev/fd").iterdir():
        name = entry.name
        try:
            st = os.fstat(int(name))
        except OSError as e:
            if e.errno != errno.EBADF:
                raise
            continue  # closed since the listing: the listing's own
        if stat.S_ISDIR(st.st_mode):
            found.add((int(name), st.st_dev, st.st_ino))
    return found


def test_an_ssh_key_dir_whose_lock_fails_is_removed_and_fails_the_op_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SSH key dir whose lock fails is removed, and the op fails as a local error.

    Where the filesystem the key files go to refuses an flock (ENOLCK), the
    op's key directory cannot be held against the sweep: it is removed, its fd
    closed, and the op fails as a local error before git runs.
    """
    keys = tmp_path / "shm"
    keys.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(keys))
    url = "ssh://git@127.0.0.1:22/repo.git"
    source = _source(url, SSHAuthData(username="git", private_key=_FAKE_KEY))
    directories = _open_directories()
    _flock_fails_with(monkeypatch, errno.ENOLCK)

    with (
        pytest.raises(GitCliLocalError, match="cannot write the SSH key file"),
        git_cli._git_env(source, git_cli._remote_for_git(url, source), tmp_path / "clone"),
    ):
        pass

    assert list(keys.iterdir()) == []
    assert _open_directories() <= directories


def test_the_ssh_command_never_falls_back_to_the_server_user_s_own_keys(tmp_path: Path) -> None:
    """The SSH command never falls back to the server user's own keys.

    IdentityFile=none comes before any -i: no key of ~/.ssh is tried, with
    the op's own key or without one.
    """
    url = "ssh://git@127.0.0.1:22/repo.git"
    for auth in (None, SSHAuthData(username="git", private_key=_FAKE_KEY)):
        source = _source(url, auth)
        with git_cli._git_env(source, git_cli._remote_for_git(url, source), tmp_path / "clone") as (
            env,
            _,
        ):
            ssh = shlex.split(env["GIT_SSH_COMMAND"])
        assert "IdentityFile=none" in ssh
        if auth is not None:
            assert ssh.index("IdentityFile=none") < ssh.index("-i")


@pytest.mark.asyncio
async def test_the_ssh_git_runs_ends_a_silent_link_on_its_own(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ssh git runs ends a connect or a silent link on its own, before the op's timeout.

    The ssh git runs gives up on a connect after 30 s, and on a link the
    server stays silent on after 4 keepalives 15 s apart (about a minute), with
    an error of its own rather than at the op's timeout.
    """
    argv = tmp_path / "ssh.argv"
    _shim(tmp_path, monkeypatch, "ssh", f'printf "%s\\n" "$@" > "{argv}"\nexit 255')
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)
    url = "ssh://git@127.0.0.1:1/repo.git"
    _point_at(clone, url)

    with pytest.raises(GitCliError):
        await _fetch(clone, _source(url))

    ssh = argv.read_text().splitlines()
    for option in (
        "ConnectTimeout=30",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=4",
    ):
        assert ssh[ssh.index(option) - 1] == "-o", ssh


@pytest.mark.parametrize("op", ["clone", "fetch", "list"])
@pytest.mark.asyncio
async def test_the_https_git_runs_ends_a_connection_its_host_has_forgotten(
    op: str, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git gives up after 4 TCP keepalives 15 s apart, the first after 15 s of silence.

    Without them it waits for the rest of an answer until the op's timeout. A git before 2.50
    ignores the settings, so this reads what git is given.
    """
    url = "https://127.0.0.1:1/repo.git"
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)
    _point_at(clone, url)
    given = tmp_path / "git.config"
    real_git = on_path("git")
    _shim(
        tmp_path,
        monkeypatch,
        "git",
        f"'{real_git}' config --get-regexp '^http[.]keepalive' > '{given}'\nexit 128",
    )

    ops: dict[str, Callable[[], Awaitable[object]]] = {
        "clone": lambda: _clone(url, tmp_path / "new"),
        "fetch": lambda: _fetch(clone, _source(url)),
        "list": lambda: cli_list_branches(_source(url), tmp_path / "remote-check-1", timeout=60),
    }

    with pytest.raises(GitCliError):
        await ops[op]()

    assert given.read_text().splitlines() == [
        "http.keepaliveidle 15",
        "http.keepaliveinterval 15",
        "http.keepalivecount 4",
    ]


@pytest.mark.parametrize("known_hosts", [False, True], ids=["on-first-use", "file"])
@pytest.mark.asyncio
async def test_the_ssh_git_runs_reads_no_ssh_config_and_no_system_known_hosts(
    *, known_hosts: bool, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ssh git runs reads no ssh config and no system known_hosts.

    The ssh git runs is given -F /dev/null and
    GlobalKnownHostsFile=/dev/null, with SCOPES_GIT_SSH_KNOWN_HOSTS too.

    Without them it would read /etc/ssh/ssh_config, ssh_config.d and the
    server user's ~/.ssh/config (its home comes from the user database,
    not HOME), which can bring a ProxyCommand, a ControlMaster, an
    IdentityFile or SendEnv to every op; and it would trust the host
    keys of /etc/ssh/ssh_known_hosts beside those of the configured
    file.
    """
    argv = tmp_path / "ssh.argv"
    _shim(tmp_path, monkeypatch, "ssh", f'printf "%s\\n" "$@" > "{argv}"\nexit 255')
    path = tmp_path / "known_hosts"
    if known_hosts:
        path.write_text("")
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    clone = tmp_path / "cli"
    git_clone(git_origin.url, clone)
    url = "ssh://git@127.0.0.1:1/repo.git"
    _point_at(clone, url)

    with pytest.raises(GitCliError):
        await _fetch(clone, _source(url))

    ssh = argv.read_text().splitlines()
    assert ssh[ssh.index("-F") + 1] == "/dev/null", ssh
    assert ssh[ssh.index("GlobalKnownHostsFile=/dev/null") - 1] == "-o", ssh
    if known_hosts:
        assert f"UserKnownHostsFile={path}" in ssh, ssh
    else:
        record = git_cli.host_key_record(clone.parent, "127.0.0.1", 1)
        assert f"UserKnownHostsFile={record}" in ssh, ssh


@pytest.mark.parametrize(
    ("url", "username", "given"),
    [
        ("ssh://127.0.0.1:2222/r.git", "alice", "ssh://alice@127.0.0.1:2222/r.git"),
        ("git+ssh://127.0.0.1/r.git", "alice", "git+ssh://alice@127.0.0.1/r.git"),
        ("ssh://127.0.0.1/r.git", "a%b@c", "ssh://a%25b%40c@127.0.0.1/r.git"),
        ("ssh://:pw@127.0.0.1/r.git", "alice", "ssh://alice@127.0.0.1/r.git"),
        ("127.0.0.1:r.git", "alice", "alice@127.0.0.1:r.git"),
        ("127.0.0.1:r.git", "a%b", "a%b@127.0.0.1:r.git"),
        ("@127.0.0.1:r.git", "alice", "alice@127.0.0.1:r.git"),
        ("ssh://bob@127.0.0.1/r.git", "alice", "ssh://bob@127.0.0.1/r.git"),
        ("bob@127.0.0.1:r.git", "alice", "bob@127.0.0.1:r.git"),
        ("ssh://bob@127.0.0.1/r.git", "a b", "ssh://bob@127.0.0.1/r.git"),
        ("ssh://127.0.0.1/r.git", "", "ssh://127.0.0.1/r.git"),
        ("https://127.0.0.1/r.git", "alice", "https://127.0.0.1/r.git"),
    ],
    ids=[
        "ssh-url",
        "git+ssh-url",
        "quoted-in-an-ssh-url",
        "ssh-url-with-only-a-password",
        "scp-like",
        "as-is-in-an-scp-like-url",
        "scp-like-url-with-an-empty-user",
        "the-ssh-url-s-user-wins",
        "the-scp-like-url-s-user-wins",
        "a-username-unused-is-not-checked",
        "no-username",
        "not-ssh",
    ],
)
def test_an_ssh_url_with_no_user_names_the_source_s_username(
    url: str, username: str, given: str
) -> None:
    """Git is given an SSH URL with no user with the source's username in it.

    Git is given the URL with the user in it: ssh's ``-l`` would win over
    a user the URL names, which wins here.
    """
    source = _source(url, SSHAuthData(username=username, private_key=_FAKE_KEY))

    assert git_cli._remote_for_git(url, source).url == given


@pytest.mark.parametrize(
    "username", ["a b", "a\tb", "a\nb", "a/b", "a:b", "-oProxyCommand=x", "a\x7fb"]
)
@pytest.mark.parametrize("url", ["ssh://127.0.0.1/r.git", "127.0.0.1:r.git"])
def test_a_username_ssh_would_read_otherwise_is_refused(url: str, username: str) -> None:
    """A username ssh would read as something else is refused.

    A user that would change the URL's host or path, or be read as an
    option or as more than one word: the URL can name the user instead.
    """
    source = _source(url, SSHAuthData(username=username, private_key=_FAKE_KEY))

    with pytest.raises(GitCliRefusedSourceError, match="name the user in the URL"):
        git_cli._remote_for_git(url, source)


@pytest.mark.asyncio
async def test_ssh_is_given_the_source_s_username_as_the_user_of_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = tmp_path / "ssh.argv"
    _shim(tmp_path, monkeypatch, "ssh", f'printf "%s\\n" "$@" > "{argv}"\nexit 255')
    url = f"ssh://127.0.0.1:{_closed_port()}/repo.git"
    source = _source(url, SSHAuthData(username="alice", private_key=_FAKE_KEY))

    with pytest.raises(GitCliError):
        await _clone(url, tmp_path / "cli", source)

    ssh = argv.read_text().splitlines()
    assert "alice@127.0.0.1" in ssh, ssh
    assert "-l" not in ssh, ssh


def _without_user(sshd: Sshd, repo: Path) -> str:
    return f"ssh://127.0.0.1:{sshd.port}{repo}"


@pytest.mark.parametrize(
    ("url_names_me", "username_is_me", "connects"),
    [(False, True, True), (False, False, False), (True, False, True)],
    ids=["username", "another-username", "the-url-s-user-wins"],
)
@pytest.mark.asyncio
async def test_an_ssh_source_connects_as_the_url_s_user_else_as_its_username(
    *,
    url_names_me: bool,
    username_is_me: bool,
    connects: bool,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    """An SSH source connects as the URL's user, else as the source's username.

    The local sshd lets in only the user it runs as, ``me``: a URL with no
    user connects as the source's username, a URL with a user as that user.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    with_me = sshd.url(origin.path)
    me = unquote(urlsplit(with_me).username or "")
    url = with_me if url_names_me else _without_user(sshd, origin.path)
    username = me if username_is_me else f"nobody{uuid.uuid4().hex[:8]}"
    source = _source(url, SSHAuthData(username=username, private_key=sshd.client_key))
    dest = tmp_path / "cli"

    if connects:
        await _clone(url, dest, source)
    else:
        with pytest.raises(GitCliError) as info:
            await _clone(url, dest, source)
        assert "Permission denied" in info.value.stderr_tail
    if connects:
        assert "refs/remotes/origin/master" in _refs(dest)


@pytest.mark.asyncio
async def test_git_speaks_protocol_v2_whatever_the_clone_s_config_says(
    http_clone: HttpClone, git_http: GitHttpServer
) -> None:
    """Protocol v2 is git's default; a clone's own config, which git reads, could set another."""
    _, url, clone, _ = http_clone
    await asyncio.to_thread(
        subprocess.run,
        [on_path("git"), "-C", str(clone), "config", "protocol.version", "1"],
        check=True,
    )
    git_http.requests.clear()

    await _fetch(clone, _source(url))

    protocols = [headers.get("Git-Protocol") for _, _, headers in git_http.requests]
    assert "version=2" in protocols, protocols
    assert "version=1" not in protocols, protocols


@pytest.mark.asyncio
async def test_a_clone_over_ssh_with_a_key_works_and_removes_the_key(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = tmp_path / "shm"
    keys.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(keys))
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = sshd.url(origin.path)
    source = _source(url, SSHAuthData(username="git", private_key=sshd.client_key))

    await _clone(url, tmp_path / "cli", source)
    head = origin.commit("master")
    await _fetch(tmp_path / "cli", source)

    assert _refs(tmp_path / "cli")["refs/remotes/origin/master"] == head
    assert _remote_urls(tmp_path / "cli") == [("origin", url)]
    assert list(keys.iterdir()) == []


@pytest.mark.asyncio
async def test_an_ssh_rsa_only_server_fails_with_ssh_s_reason_in_the_error(
    make_sshd: Callable[..., Sshd], make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """An ssh-rsa-only server fails the op with ssh's reason in the error.

    A server that offers only an ssh-rsa (SHA-1) host key, which ssh from
    OpenSSH 8.8 on refuses: ssh says why at its INFO level, and the error has
    that line, not only git's "Could not read from remote repository".
    """
    server = make_sshd(host_key_type="rsa", config="HostKeyAlgorithms ssh-rsa\n")
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = server.url(origin.path)
    source = _source(url, SSHAuthData(username="git", private_key=server.client_key))

    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli", source)

    assert "no matching host key type found. Their offer: ssh-rsa" in (info.value.stderr_tail)


@pytest.mark.parametrize("server_takes", ["ssh-rsa only", "any"])
@pytest.mark.asyncio
async def test_an_rsa_user_key_where_a_server_takes_only_ssh_rsa_signatures(
    server_takes: str,
    make_sshd: Callable[..., Sshd],
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
) -> None:
    """An RSA user key fails where a server takes only ssh-rsa signatures, and works elsewhere.

    A server that takes only ssh-rsa (SHA-1) signatures of a user's key
    (PubkeyAcceptedAlgorithms ssh-rsa), and a user's RSA key: ssh refuses to
    sign with ssh-rsa, so git fails here whatever the server advertises.

    The same key works against a server that takes any signature.
    """
    config = "PubkeyAcceptedAlgorithms ssh-rsa\n" if server_takes != "any" else ""
    server = make_sshd(config=config)
    rsa = tmp_path / "rsa"
    await asyncio.to_thread(
        subprocess.run,
        [on_path("ssh-keygen"), "-q", "-t", "rsa", "-b", "2048", "-N", "", "-f", str(rsa)],
        check=True,
        capture_output=True,
    )
    (server.base / "authorized_keys").write_text((tmp_path / "rsa.pub").read_text())
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = server.url(origin.path)
    source = _source(url, SSHAuthData(username="git", private_key=rsa.read_text()))

    if server_takes == "any":
        await _clone(url, tmp_path / "cli", source)
        assert "refs/remotes/origin/master" in _refs(tmp_path / "cli")
        return
    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli", source)
    assert "Permission denied (publickey)" in info.value.stderr_tail


@pytest.mark.asyncio
async def test_an_ssh_error_does_not_say_the_host_key_was_added(
    sshd: Sshd, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """An SSH error does not say the host key was added to known_hosts.

    Without SCOPES_GIT_SSH_KNOWN_HOSTS ssh takes the server's host key and,
    on every op, says it added it to known_hosts, which is /dev/null: the error
    (here for a key the server does not authorize) leaves that out.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = sshd.url(origin.path)
    unauthorized = (sshd.base / "other_host_key").read_text()
    source = _source(url, SSHAuthData(username="git", private_key=unauthorized))

    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli", source)

    assert "Permission denied (publickey)" in info.value.stderr_tail
    assert "Permanently added" not in info.value.stderr_tail


@pytest.mark.asyncio
async def test_the_error_keeps_ssh_s_reason_and_drops_its_host_key_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error keeps ssh's reason, and drops its host-key note.

    What ssh writes, each line ending in CRLF as ssh ends it: the error
    keeps why the op failed (a link the server went silent on, here) and drops
    the host-key note every op without a known_hosts file gets.
    """
    _shim(
        tmp_path,
        monkeypatch,
        "ssh",
        (
            r"""printf "Warning: Permanently added '[127.0.0.1]:1' (ED25519) """
            r"""to the list of known hosts.\r\n" >&2"""
            "\n"
            r"""printf 'Timeout, server 127.0.0.1 not responding.\r\n' >&2"""
            "\nexit 255"
        ),
    )
    url = "ssh://git@127.0.0.1:1/repo.git"

    with pytest.raises(GitCliError) as info:
        await _clone(url, tmp_path / "cli")

    assert "Timeout, server 127.0.0.1 not responding." in info.value.stderr_tail
    assert "Permanently added" not in info.value.stderr_tail


# --- SSH host keys -------------------------------------------------------------


def _known_hosts(sshd: Sshd, case: str) -> str:
    entry = f"[127.0.0.1]:{sshd.port}"
    return {
        "another host only": f"[127.0.0.2]:{sshd.port} {sshd.public_key('host_key')}\n",
        "this host, its key": f"{entry} {sshd.public_key('host_key')}\n",
        "this host, another key": f"{entry} {sshd.public_key('other_host_key')}\n",
    }[case]


@pytest.mark.parametrize(
    ("known_hosts", "accepted"),
    [
        ("this host, its key", True),
        ("another host only", False),
        ("this host, another key", False),
    ],
)
@pytest.mark.asyncio
async def test_with_a_known_hosts_file_only_a_host_with_its_key_in_it_is_accepted(
    *,
    known_hosts: str,
    accepted: bool,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a known_hosts file, only a host with its key in it is accepted.

    SCOPES_GIT_SSH_KNOWN_HOSTS: the git host's SSH key is verified against
    that file, which is never written to.
    """
    path = tmp_path / "known_hosts"
    contents = _known_hosts(sshd, known_hosts)
    path.write_text(contents)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    validate_git_cli_settings()
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = sshd.url(origin.path)
    source = _source(url, SSHAuthData(username="git", private_key=sshd.client_key))

    if accepted:
        await _clone(url, tmp_path / "cli", source)
        await _fetch(tmp_path / "cli", source)
        assert "refs/remotes/origin/master" in _refs(tmp_path / "cli")
    else:
        with pytest.raises(GitCliError) as info:
            await _clone(url, tmp_path / "cli", source)
        assert "Host key verification failed" in info.value.stderr_tail
        assert not (tmp_path / "cli").exists()
    assert path.read_text() == contents


@pytest.mark.parametrize(
    "url_format",
    ["ssh://git@127.0.0.1:{port}/{marker}.git", "git@127.0.0.1:{marker}.git"],
    ids=["ssh-url", "scp-like"],
)
@pytest.mark.parametrize("problem", ["missing", "unreadable", "a directory"])
@pytest.mark.asyncio
async def test_a_known_hosts_file_that_cannot_be_read_fails_fast(
    *,
    problem: str,
    url_format: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """A known_hosts file that cannot be read fails the start and every SSH op, fast.

    At startup, and at every SSH op after that (the file can go away
    meanwhile), before any git runs, whether the source's URL is ssh:// or
    git's scp-like ``user@host:path``.
    """
    path = tmp_path / "known_hosts"
    if problem == "unreadable":
        path.write_text("")
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("this user reads every file (root)")
    elif problem == "a directory":
        path.mkdir()
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    marker = f"never-{uuid.uuid4().hex}"
    url = url_format.format(port=_closed_port(), marker=marker)

    with pytest.raises(ValueError, match="no readable file"):
        validate_git_cli_settings()
    task, seen = await _run_and_watch(_clone(url, tmp_path / "cli"), marker, processes_with)

    error = task.exception()
    assert isinstance(error, GitCliLocalError)
    assert "no readable file" in error.stderr_tail
    assert seen == set()
    # An HTTP or local source does not use the file.
    await _clone(git_origin.url, tmp_path / "local")


def test_outside_scopes_mode_the_ssh_settings_stop_no_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside scopes mode the SSH settings stop no server.

    A server that is not in scopes mode runs no scope git op: neither the
    known_hosts setting nor BASE_DIR is checked.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "a:b"))

    validate_git_cli_settings()


def test_the_known_hosts_setting_is_checked_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The known_hosts setting is checked at start.

    A readable file starts the server with nothing logged; one ssh would
    misread stops it; unset, there is no file.
    """
    path = tmp_path / "known_hosts"
    path.write_text("")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")
    try:
        validate_git_cli_settings()
    finally:
        logger.remove(sink)
    assert [r for r in records if r["level"].name in ("WARNING", "ERROR")] == []
    assert known_hosts_file() == str(path)
    spaced = tmp_path / "known hosts"
    spaced.write_text("")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(spaced))
    with pytest.raises(ValueError, match="whitespace"):
        validate_git_cli_settings()
    for unset in (None, ""):
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", unset)
        validate_git_cli_settings()
        assert known_hosts_file() is None


_EXPANDED = r"holds % or \$"
_QUOTING = "a quote or a backslash"
_KNOWN_HOSTS_SSH_MISREADS = [
    ("100%_hosts", _EXPANDED),
    ("at-%h", _EXPANDED),
    ("in-${HOME}", _EXPANDED),
    ("a$b", _EXPANDED),
    ("kn'own", _QUOTING),
    ('kn"own"x', _QUOTING),
    ("kn\\own", _QUOTING),
]


@pytest.mark.parametrize(
    ("name", "message"),
    _KNOWN_HOSTS_SSH_MISREADS,
    ids=[name for name, _ in _KNOWN_HOSTS_SSH_MISREADS],
)
def test_a_known_hosts_path_that_ssh_would_misread_is_refused(
    name: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r"""A known_hosts path that ssh would misread is refused, at start and at each SSH op.

    Ssh expands % tokens and ${VAR} in UserKnownHostsFile: with OpenSSH
    9.2, ``%_`` fails every op, and ``%h`` or ``${HOME}`` read another file.
    It also splits the value of an -o option with quotes and backslashes: a
    ``'`` fails every op (invalid quotes), ``kn"own"x`` reads ``knownx`` and
    ``kn\\own`` reads ``kn\\own`` with one backslash. Such a path is refused
    at startup, as one with whitespace is, and fails each SSH op at once,
    before ssh runs.
    """
    path = tmp_path / name
    path.write_text("")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))

    with pytest.raises(ValueError, match=message):
        validate_git_cli_settings()
    remote = git_cli._remote_for_git("ssh://git@h/r.git", _source("ssh://git@h/r.git"))
    with pytest.raises(GitCliLocalError, match=message):
        git_cli._ssh_host_key_options(remote, tmp_path / ".clone.known_hosts")


@pytest.mark.parametrize("name", ["100%", "in-${HOME}"])
def test_the_server_does_not_start_when_ssh_key_files_would_go_to_a_path_ssh_expands(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server does not start when SSH key files would go to a path ssh expands.

    With no writable /dev/shm, an SSH key file goes to the temp dir, and ssh
    expands % tokens and ${VAR} in its -i path too.
    """
    monkeypatch.setattr(git_cli, "_SHM", str(tmp_path / "no-shm"))
    temp = tmp_path / name
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))

    with pytest.raises(ValueError, match=r"SSH key files go to .*holds % or \$"):
        validate_git_cli_settings()

    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(shm))
    validate_git_cli_settings()


def test_a_relative_known_hosts_path_is_the_server_s_working_directory_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taken at startup, so that ssh, which runs in the clone, reads the file the server checked."""
    (tmp_path / "known_hosts").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", "known_hosts")

    validate_git_cli_settings()

    assert known_hosts_file() == str(tmp_path / "known_hosts")
    remote = git_cli._remote_for_git("ssh://git@h/r.git", _source("ssh://git@h/r.git"))
    assert f"UserKnownHostsFile={tmp_path / 'known_hosts'}" in (
        git_cli._ssh_host_key_options(remote, tmp_path / ".clone.known_hosts")
    )


@pytest.mark.parametrize(
    ("version", "starts"),
    [
        ("git version 2.31.8", False),
        ("git version 1.99.0", False),
        ("nonsense", False),
        ("git version 2.32.0", True),
        ("git version 2.39.5 (Apple Git-154)", True),
        ("git version 3.0.0", True),
    ],
)
def test_scopes_mode_does_not_start_with_a_git_older_than_2_32(
    *, version: str, starts: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(tmp_path, monkeypatch, "git", f"echo '{version}'")
    if starts:
        validate_git_cli_settings()
        return
    with pytest.raises(ValueError, match=r"needs git 2\.32") as info:
        validate_git_cli_settings()
    assert version in str(info.value)


def test_scopes_mode_does_not_start_with_no_git_or_no_sh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    not_executable = tmp_path / "sh"
    not_executable.write_text("")
    monkeypatch.setattr(git_cli, "SH", str(not_executable))
    with pytest.raises(ValueError, match="not executable"):
        validate_git_cli_settings()

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(ValueError, match="no git on PATH"):
        validate_git_cli_settings()

    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    validate_git_cli_settings()


def test_a_uid_with_no_user_entry_is_logged_as_an_error_that_names_ssh_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ssh exits at once under a uid with no passwd entry (an arbitrary uid given at runtime, say).

    The server still starts, as HTTP sources work, but says so once at
    startup.
    """

    def no_entry(uid: int) -> Never:
        msg = f"getpwuid(): uid not found: {uid}"
        raise KeyError(msg)

    errors: list[str] = []
    sink = logger.add(lambda m: errors.append(m.record["message"]), level="ERROR")
    try:
        validate_git_cli_settings()
        with_entry = list(errors)
        monkeypatch.setattr(git_cli.pwd, "getpwuid", no_entry)
        validate_git_cli_settings()
        without_entry = errors[len(with_entry) :]
        monkeypatch.setattr(opal_server_config, "SCOPES", False)
        validate_git_cli_settings()
    finally:
        logger.remove(sink)

    assert with_entry == []
    assert len(without_entry) == 1
    assert errors == without_entry
    assert f"uid {os.getuid()} has no entry" in without_entry[0]
    assert "over SSH fails" in without_entry[0]
    assert "nss_wrapper" in without_entry[0]


def test_nss_wrapper_s_variables_reach_git_and_no_other_server_variable_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The variables of nss_wrapper reach git, and no other variable of the server does.

    nss_wrapper gives a uid with no passwd entry one, for ssh too, through
    LD_PRELOAD and NSS_WRAPPER_*; nothing else the server has gets through.
    """
    wrapper = {
        "LD_PRELOAD": "libnss_wrapper.so",
        "NSS_WRAPPER_PASSWD": "/srv/passwd",
        "NSS_WRAPPER_GROUP": "/srv/group",
        "NSS_WRAPPER_HOSTS": "/srv/hosts",
    }
    for key, value in wrapper.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/srv/lib")
    monkeypatch.setenv("OPAL_AUTH_MASTER_TOKEN", "not-for-git")
    url = "ssh://git@127.0.0.1/repo.git"
    source = _source(url, SSHAuthData(username="git", private_key=_FAKE_KEY))

    with git_cli._git_env(source, git_cli._remote_for_git(url, source), tmp_path / "clone") as (
        env,
        _,
    ):
        given = dict(env)

    assert {k: given.get(k) for k in wrapper} == wrapper
    assert "LD_LIBRARY_PATH" not in given
    assert "OPAL_AUTH_MASTER_TOKEN" not in given


@pytest.mark.parametrize("timeout", [0, -1, float("nan")])
def test_no_fetch_timeout_is_warned_about(timeout: float, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", timeout)
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")
    try:
        validate_git_cli_settings()
    finally:
        logger.remove(sink)
    assert [r["level"].name for r in records] == ["WARNING"]
    assert "no time limit" in records[0]["message"]


# --- a lock file unlinked while held (the orphan sweep's) ----------------------


def _unlink_on_flock(monkeypatch: pytest.MonkeyPatch, path: Path, times: int) -> list[bool]:
    """Unlink ``path`` right before each of the next ``times`` flocks of the clone lock.

    This is what the orphan sweep does to a reclaimed clone's lock file,
    between another op's open and its flock. The sweep only unlinks a lock
    file it holds, so the flock that follows takes a lock on a file no path
    names any more. Returns, per flock, whether the file was unlinked first.
    """
    real_flock = git_cli.fcntl.flock
    unlinked: list[bool] = []

    def flock(fd: int, operation: int) -> None:
        unlink = sum(unlinked) < times
        if unlink:
            path.unlink()
        unlinked.append(unlink)
        return real_flock(fd, operation)

    monkeypatch.setattr(git_cli.fcntl, "flock", flock)
    return unlinked


def test_take_clone_lock_retries_on_an_unlinked_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path / ("a" * 64 + "-0")
    lock = clone_lock_path(clone)
    lock.write_text("")
    unlinked = _unlink_on_flock(monkeypatch, lock, times=1)

    fd = git_cli.take_clone_lock(clone)

    try:
        assert fd is not None
        assert unlinked == [True, False]
        held = os.fstat(fd)
        at_path = lock.stat()
        assert (held.st_dev, held.st_ino) == (at_path.st_dev, at_path.st_ino)
        assert list(git_cli._lock_fds) == [fd]
    finally:
        git_cli.drop_clone_lock(fd)
    assert git_cli._lock_fds == {}


def test_take_clone_lock_gives_up_when_its_file_is_unlinked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking the clone lock gives up, holding nothing, when its file is unlinked again.

    Unlinked once more after the retry's open: the lock is in someone's
    hands, so this is the busy answer, holding nothing.
    """
    clone = tmp_path / ("b" * 64 + "-0")
    lock = clone_lock_path(clone)
    lock.write_text("")
    unlinked = _unlink_on_flock(monkeypatch, lock, times=2)

    assert git_cli.take_clone_lock(clone) is None

    assert unlinked == [True, True]
    assert git_cli._lock_fds == {}
