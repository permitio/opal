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
import functools
import os
import shutil
import subprocess
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, List, Optional, cast

import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import (
    CloneTooLargeError,
    GitCliTimeoutError,
    LowDiskSpaceError,
    cli_clone,
    cli_fetch,
)
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.tests.git_clone import git_clone

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_MIB = 1024 * 1024
# A clone or fetch that is not stopped runs to this.
_OP_TIMEOUT = 20.0
# The watch reads the objects directory every half second; git then gets
# SCOPES_GIT_CLI_KILL_GRACE (0.5 here) to exit on SIGTERM.
_STOPPED_WITHIN = 3.0


class _DumbHttpServer(ThreadingHTTPServer):
    """The files under ``root`` over HTTP on localhost, as a static web server
    serves them: no smart answer at info/refs. A repository's info/refs is
    written again (git update-server-info) each time it is asked for, as
    the post-update hook of such a server's repositories does.
    ``stall_after``: of a file larger than this, send this many bytes, then
    hold the connection until the server closes (its Content-Length is the
    whole file's, so the client waits for the rest)."""

    daemon_threads = True

    def __init__(self, root: Path) -> None:
        handler = functools.partial(_DumbHttpHandler, directory=str(root))
        super().__init__(("127.0.0.1", 0), handler)
        self.root = root
        self.stall_after: Optional[int] = None
        self.stalled = threading.Event()
        self.release = threading.Event()
        self.paths: List[str] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/{name}"

    def close(self) -> None:
        self.release.set()
        self.shutdown()
        self.server_close()


class _DumbHttpHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_head(self):
        server = cast(_DumbHttpServer, self.server)
        server.paths.append(self.path)
        path = self.path.partition("?")[0]
        if path.endswith("/info/refs"):
            repo = server.root / path.removeprefix("/").removesuffix("/info/refs")
            subprocess.run(
                [shutil.which("git") or "git", "-C", str(repo), "update-server-info"],
                check=True,
                capture_output=True,
            )
        return super().send_head()

    def copyfile(self, source, outputfile) -> None:
        server = cast(_DumbHttpServer, self.server)
        size = os.fstat(source.fileno()).st_size
        if server.stall_after is None or size <= server.stall_after:
            shutil.copyfileobj(source, outputfile)
            return
        outputfile.write(source.read(server.stall_after))
        outputfile.flush()
        server.stalled.set()
        server.release.wait()


@pytest.fixture
def dumb_http(tmp_path):
    """A static HTTP server for the repositories in ``tmp_path / "served"``."""
    root = tmp_path / "served"
    root.mkdir()
    server = _DumbHttpServer(root)
    yield server
    server.close()


@pytest.fixture(params=["smart", "dumb"])
def http_server(request):
    """A server for the repositories in ``tmp_path / "served"``, over git's
    smart HTTP transport (git_http) or its dumb one (dumb_http)."""
    return request.getfixturevalue(
        "git_http" if request.param == "smart" else "dumb_http"
    )


class _Updates(PolicyFetcherCallbacks):
    def __init__(self):
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _OP_TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _OP_TIMEOUT)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)


@pytest.fixture
def failures(monkeypatch):
    counted = []
    increment = metrics.increment

    def _increment(metric, tags=None):
        if metric == "opal_server.scopes.git_op_failures":
            counted.append(tags)
        return increment(metric, tags=tags)

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


def _limit(monkeypatch, value: int) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", value)


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )


def _fetcher(url: str) -> GitPolicyFetcher:
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", _source(url), callbacks=_Updates()
    )


def _errors(logs):
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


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


def _partial_downloads(clone: Path) -> List[str]:
    """The files of a download not yet complete in the clone's objects: a
    smart fetch's partial pack (tmp_) and the .keep beside a pack whose
    refs it has not updated; a dumb one's loose object or pack (.temp, or
    the .prev git resumes one from) and a pack's index (tmp_)."""
    objects = clone / ".git" / "objects"
    return sorted(
        str(path.relative_to(objects))
        for path in objects.rglob("*")
        if path.is_file()
        and (path.suffix in (".temp", ".prev", ".keep") or path.name.startswith("tmp_"))
    )


def _partial_clones(fetcher: GitPolicyFetcher) -> list:
    """The directories a clone into the fetcher's clone path is made in."""
    path = fetcher._repo_path
    mark = f".{path.name}{git_cli._CLONE_DIR_MARK}"
    return [p.name for p in path.parent.iterdir() if p.name.startswith(mark)]


async def _seconds_after_the_stall(sync, server) -> float:
    """Run ``sync`` to its end: how long it took once ``server`` had sent the
    part of the download it sends."""
    running = asyncio.ensure_future(sync)
    stalled = await asyncio.to_thread(server.stalled.wait, _OP_TIMEOUT)
    assert stalled, "the server never sent the first part of the download"
    stalled_at = time.monotonic()
    await running
    return time.monotonic() - stalled_at


def test_the_limit_is_5_gib_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_SCOPES_GIT_MAX_CLONE_BYTES", raising=False)

    assert OpalServerConfig(prefix="OPAL_").SCOPES_GIT_MAX_CLONE_BYTES == 5 * 1024**3


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.asyncio
async def test_a_limit_of_zero_or_less_limits_nothing(
    value, git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    head = origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, value)
    fetcher = _fetcher(git_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert fetcher.callbacks.updates[-1][1] == head


@pytest.mark.asyncio
async def test_a_clone_past_the_limit_is_not_kept(
    git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher.callbacks.updates == []
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_fetch_past_the_limit_is_not_served(
    git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    first = list(fetcher.callbacks.updates)
    assert failures == [] and first
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert fetcher.callbacks.updates == first
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_clone_within_the_limit_is_served(
    git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    _limit(monkeypatch, 64 * _MIB)
    fetcher = _fetcher(git_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    head = origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert fetcher.callbacks.updates[-1][1] == head


@pytest.mark.asyncio
async def test_git_takes_a_static_server_s_repository_over_the_dumb_transport(
    dumb_http, make_origin, failures
):
    """What the dumb transport's tests stand on: git clones from dumb_http,
    and writes what it downloads as loose objects."""
    origin = make_origin(dumb_http.root / "repo.git")
    head = origin.commit("master", {"big.bin": os.urandom(_MIB)})
    fetcher = _fetcher(dumb_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert fetcher.callbacks.updates[-1][1] == head
    assert any(p.startswith("/repo.git/objects/") for p in dumb_http.paths)
    assert not any("git-upload-pack" in p.partition("?")[0] for p in dumb_http.paths)


@pytest.mark.asyncio
async def test_a_clone_growing_past_the_limit_is_stopped_during_its_download(
    http_server, make_origin, monkeypatch, failures
):
    """The server sends 3 MiB of a 4 MiB pack or object, then nothing: git,
    waiting for the rest, is stopped once those 3 MiB are on disk, not at
    its timeout, and nothing of the clone is left."""
    origin = make_origin(http_server.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    http_server.stall_after = 3 * _MIB
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(http_server.url("repo.git"))

    with capture_records() as logs:
        seconds = await _seconds_after_the_stall(
            fetcher.fetch_and_notify_on_changes(force_fetch=True), http_server
        )

    assert failures == [{"op": "clone", "reason": "too_large"}]
    assert seconds < _STOPPED_WITHIN, seconds
    assert not fetcher._repo_path.exists()
    assert _partial_clones(fetcher) == []
    assert fetcher.callbacks.updates == []
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_fetch_growing_past_the_limit_is_stopped_and_the_clone_kept(
    http_server, make_origin, monkeypatch, failures
):
    """As for a clone; the clone the fetch was stopped in keeps its refs, the
    pack or object git was downloading is removed, and the clone is still
    served."""
    origin = make_origin(http_server.root / "repo.git")
    _limit(monkeypatch, _MIB)
    fetcher = _fetcher(http_server.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    first = list(fetcher.callbacks.updates)
    refs = _refs(fetcher._repo_path)
    assert failures == [] and first
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    http_server.stall_after = 3 * _MIB

    with capture_records() as logs:
        seconds = await _seconds_after_the_stall(
            fetcher.fetch_and_notify_on_changes(force_fetch=True), http_server
        )

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert seconds < _STOPPED_WITHIN, seconds
    assert _refs(fetcher._repo_path) == refs
    assert _partial_downloads(fetcher._repo_path) == []
    assert fetcher.callbacks.updates == first
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_dumb_http_clone_past_the_total_budget_is_stopped_during_its_download(
    dumb_http, make_origin, tmp_path, monkeypatch
):
    origin = make_origin(dumb_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    dumb_http.stall_after = 3 * _MIB
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES", _MIB)
    url = dumb_http.url("repo.git")
    clones = tmp_path / "clones"

    started = time.monotonic()
    with pytest.raises(LowDiskSpaceError, match="SCOPES_GIT_MAX_TOTAL_CLONE_BYTES"):
        await cli_clone(
            url, clones / "src", _source(url), remote="origin", timeout=_OP_TIMEOUT
        )
    seconds = time.monotonic() - started

    assert dumb_http.stalled.is_set(), "git was not stopped while it downloaded"
    assert seconds < _STOPPED_WITHIN + 1, seconds
    assert not (clones / "src").exists()
    assert [p.name for p in clones.iterdir() if p.is_dir()] == []


@pytest.mark.asyncio
async def test_a_clone_already_past_the_limit_is_removed_at_its_next_fetch(
    git_http, make_origin, monkeypatch, failures
):
    """A clone made while the limit was higher (or off), then lowered: its
    next fetch, held long enough for the watch to read it, counts too_large,
    removes the clone and backs the source off."""
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, 0)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert failures == [] and fetcher.callbacks.updates
    _limit(monkeypatch, _MIB)
    origin.commit("master")
    git_http.delay = 1.5

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_clone_past_the_limit_whose_fetch_times_out_is_removed(
    git_http, make_origin, monkeypatch, failures
):
    """A fetch that times out before the watch first reads the clone: the
    clone is measured all the same once git is stopped, and removed as one
    past the limit, not kept until its next fetch."""
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _limit(monkeypatch, 0)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert failures == [] and fetcher.callbacks.updates
    _limit(monkeypatch, _MIB)
    origin.commit("master")
    git_http.delay = _OP_TIMEOUT
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", git_cli._DISK_POLL_SECONDS / 2
    )

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


def _clone_at(path: Path, origin_url: str, url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    git_clone(origin_url, path)
    repo = pygit2.Repository(str(path))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


async def _write_pack_after_a_second(pack: Path, size: int) -> None:
    """What a download writes into the pack directory, as git would."""
    await asyncio.sleep(1)
    (pack / "tmp_pack_test").write_bytes(os.urandom(size))


@pytest.mark.asyncio
async def test_a_git_fetch_whose_download_passes_the_limit_is_stopped(
    git_origin, tmp_path, blackhole, monkeypatch
):
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    _limit(monkeypatch, _MIB)
    pack = clone / ".git" / "objects" / "pack"

    writing = asyncio.ensure_future(_write_pack_after_a_second(pack, 2 * _MIB))
    with pytest.raises(CloneTooLargeError, match="SCOPES_GIT_MAX_CLONE_BYTES"):
        await cli_fetch(
            clone, "origin", _source(git_origin.url), prune=False, timeout=_OP_TIMEOUT
        )
    await writing

    assert _partial_downloads(clone) == []
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None
    git_cli.drop_clone_lock(fd)


@pytest.mark.asyncio
async def test_a_git_fetch_whose_download_stays_under_the_limit_runs_on(
    git_origin, tmp_path, blackhole, monkeypatch
):
    """2 MiB downloaded into a clone that may take 64 MiB: git runs on, to its
    own timeout here."""
    clone = tmp_path / "clones" / "src"
    _clone_at(clone, git_origin.url, f"http://127.0.0.1:{blackhole}/{uuid.uuid4().hex}")
    _limit(monkeypatch, 64 * _MIB)
    pack = clone / ".git" / "objects" / "pack"

    writing = asyncio.ensure_future(_write_pack_after_a_second(pack, 2 * _MIB))
    with pytest.raises(GitCliTimeoutError):
        await cli_fetch(
            clone, "origin", _source(git_origin.url), prune=False, timeout=3
        )
    await writing
