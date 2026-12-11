"""The clone size limits hold for a source served over git's dumb HTTP
transport.

git falls back to that transport on its own when a server's info/refs is
not a smart answer: a static web server serving a bare repository. git then
writes every object it downloads as a loose object (objects/00 to ff), or a
whole pack of the server's (objects/pack, through a .temp file), never
through the pack a smart fetch writes. The watch that stops a download past
SCOPES_GIT_MAX_CLONE_BYTES or SCOPES_GIT_MAX_TOTAL_CLONE_BYTES while git runs
reads the whole objects directory, so it stops such a download as it does a
smart one. A stopped fetch leaves no partial object behind; the complete
objects it downloaded stay, counted in the clone's size, for its next fetch
to start from.
"""

import asyncio
import functools
import os
import shutil
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, List, cast

import pygit2
import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import LowDiskSpaceError, cli_clone
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_MIB = 1024 * 1024
# A clone or fetch that is not stopped runs to this.
_OP_TIMEOUT = 20.0
# The watch reads the objects directory every half second; git then gets
# SCOPES_GIT_CLI_KILL_GRACE (0.5 here) to exit on SIGTERM.
_STOPPED_WITHIN = 3.0


class _DumbHttpServer(ThreadingHTTPServer):
    """The files under ``root`` over HTTP on localhost, as a static web server
    serves them: no smart answer at info/refs. ``stall_after``: of a file
    larger than this, send this many bytes, then hold the connection until
    the server closes (its Content-Length is the whole file's, so the client
    waits for the rest)."""

    daemon_threads = True

    def __init__(self, root: Path) -> None:
        handler = functools.partial(_DumbHttpHandler, directory=str(root))
        super().__init__(("127.0.0.1", 0), handler)
        self.root = root
        self.stall_after: int = 0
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
        cast(_DumbHttpServer, self.server).paths.append(self.path)
        return super().send_head()

    def copyfile(self, source, outputfile) -> None:
        server = cast(_DumbHttpServer, self.server)
        size = os.fstat(source.fileno()).st_size
        if not server.stall_after or size <= server.stall_after:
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


def _served(origin) -> None:
    """What a dumb HTTP client reads of ``origin``, written again for its
    refs now (git update-server-info)."""
    subprocess.run(
        [shutil.which("git") or "git", "-C", str(origin.path), "update-server-info"],
        check=True,
        capture_output=True,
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


def _partial_objects(clone: Path) -> List[str]:
    """The files of a download not yet complete in the clone's objects: a loose
    object's or a pack's .temp (or the .prev git resumes one from), and
    git's tmp_ files."""
    objects = clone / ".git" / "objects"
    return sorted(
        str(path.relative_to(objects))
        for path in objects.rglob("*")
        if path.is_file()
        and (path.suffix in (".temp", ".prev") or path.name.startswith("tmp_"))
    )


def _partial_clones(fetcher: GitPolicyFetcher) -> list:
    """The directories a clone into the fetcher's clone path is made in."""
    path = fetcher._repo_path
    mark = f".{path.name}{git_cli._CLONE_DIR_MARK}"
    return [p.name for p in path.parent.iterdir() if p.name.startswith(mark)]


async def _seconds_after_the_stall(sync, server: _DumbHttpServer) -> float:
    """Run ``sync`` to its end: how long it took once ``server`` had sent the
    part of the object it sends."""
    running = asyncio.ensure_future(sync)
    stalled = await asyncio.to_thread(server.stalled.wait, _OP_TIMEOUT)
    assert stalled, "the server never sent the first part of the object"
    stalled_at = time.monotonic()
    await running
    return time.monotonic() - stalled_at


@pytest.mark.asyncio
async def test_git_takes_a_static_server_s_repository_over_the_dumb_transport(
    dumb_http, make_origin, failures
):
    """What the tests below stand on: git clones from this server, and writes
    what it downloads as loose objects."""
    origin = make_origin(dumb_http.root / "repo.git")
    head = origin.commit("master", {"big.bin": os.urandom(_MIB)})
    _served(origin)
    fetcher = _fetcher(dumb_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert fetcher.callbacks.updates[-1][1] == head
    assert any(p.startswith("/repo.git/objects/") for p in dumb_http.paths)
    assert not any("git-upload-pack" in p.partition("?")[0] for p in dumb_http.paths)


@pytest.mark.asyncio
async def test_a_dumb_http_clone_growing_past_the_limit_is_stopped_during_its_download(
    dumb_http, make_origin, monkeypatch, failures
):
    """The server sends 3 MiB of a 4 MiB object, then nothing: git, waiting for
    the rest, is stopped once those 3 MiB are on disk, not at its timeout,
    and nothing of the clone is left."""
    origin = make_origin(dumb_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _served(origin)
    dumb_http.stall_after = 3 * _MIB
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", _MIB)
    fetcher = _fetcher(dumb_http.url("repo.git"))

    with capture_records() as logs:
        seconds = await _seconds_after_the_stall(
            fetcher.fetch_and_notify_on_changes(force_fetch=True), dumb_http
        )

    assert failures == [{"op": "clone", "reason": "too_large"}]
    assert seconds < _STOPPED_WITHIN, seconds
    assert not fetcher._repo_path.exists()
    assert _partial_clones(fetcher) == []
    assert fetcher.callbacks.updates == []
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_dumb_http_fetch_growing_past_the_limit_is_stopped_and_the_clone_kept(
    dumb_http, make_origin, monkeypatch, failures
):
    """As for a clone; the clone the fetch was stopped in keeps its refs, the
    object git was downloading is removed, and the clone is still served."""
    origin = make_origin(dumb_http.root / "repo.git")
    _served(origin)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", _MIB)
    fetcher = _fetcher(dumb_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    first = list(fetcher.callbacks.updates)
    refs = _refs(fetcher._repo_path)
    assert failures == [] and first
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _served(origin)
    dumb_http.stall_after = 3 * _MIB

    with capture_records() as logs:
        seconds = await _seconds_after_the_stall(
            fetcher.fetch_and_notify_on_changes(force_fetch=True), dumb_http
        )

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert seconds < _STOPPED_WITHIN, seconds
    assert _refs(fetcher._repo_path) == refs
    assert _partial_objects(fetcher._repo_path) == []
    assert fetcher.callbacks.updates == first
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_dumb_http_clone_past_the_total_budget_is_stopped_during_its_download(
    dumb_http, make_origin, tmp_path, monkeypatch
):
    origin = make_origin(dumb_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * _MIB)})
    _served(origin)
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
