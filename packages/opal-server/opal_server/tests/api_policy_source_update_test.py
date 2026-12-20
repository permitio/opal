"""An API policy source keeps serving the last policy when a bundle is refused or not committed.

With ``POLICY_SOURCE_TYPE=API``, a bundle the server refuses, or fails to
commit, leaves the last policy served by ``GET /policy``; the next check
asks for the bundle again and applies it once it can be.
"""

import asyncio
import base64
import gzip
import hashlib
import io
import os
import re
import tarfile
import zlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from logging import WARNING
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from aiohttp import ClientConnectionError, web
from aiohttp.test_utils import BaseTestServer, TestServer
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from git import Repo
from git.objects.commit import Commit
from opal_common.git_utils.repo_cloner import RepoClonePathFinder
from opal_common.logger import logger
from opal_common.sources.api_policy_source import (
    ApiPolicySource,
    PolicyBundleRefusedError,
    PolicyBundleTooLargeError,
)
from opal_common.tests.log_capture import capture_records
from opal_common.topics.publisher import TopicPublisher
from opal_server.config import PolicyBundleServerType, opal_server_config
from opal_server.policy.bundles.api import router
from opal_server.policy.watcher.factory import setup_watcher_task
from opal_server.policy.watcher.task import PolicyWatcherTask
from opal_server.tests.scope_policy_clone_wait_test import until

if TYPE_CHECKING:
    from loguru import Message, Record


V1 = {"policy.rego": "package v1\n", "roles/data.json": '{"v": 1}'}
V2 = {"policy.rego": "package v2\n", "roles/data.json": '{"v": 2}'}
V3 = {"policy.rego": "package v3\n", "roles/data.json": '{"v": 3}'}


def _bundle(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class BundleServer:
    """Serves ``self.bundle``, with an ETag (and 304 on a match) or without.

    A request gets the bundle served when it arrives; ``self.holds`` has
    the event each next request waits for before the answer.
    """

    def __init__(self, *, with_etag: bool) -> None:
        self.with_etag = with_etag
        self.bundle = _bundle(V1)
        self.holds: list[asyncio.Event] = []
        self.requests = 0
        # Send the bundle in chunks with no Content-Length.
        self.chunked = False
        self.status = 200

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.requests += 1
        bundle = self.bundle
        if self.holds:
            await self.holds.pop(0).wait()
        if self.status != 200:
            return web.Response(status=self.status, text="<html>no bundle here</html>")
        etag = f'"{hashlib.sha256(bundle).hexdigest()}"'
        headers = {"ETag": etag} if self.with_etag else {}
        if self.with_etag and request.headers.get("If-None-Match") == etag:
            return web.Response(status=304)
        if not self.chunked:
            return web.Response(body=bundle, headers=headers)
        response = web.StreamResponse(headers=headers)
        response.enable_chunked_encoding()
        await response.prepare(request)
        for start in range(0, len(bundle), 4096):
            await response.write(bundle[start : start + 4096])
        await response.write_eof()
        return response

    def test_server(self) -> TestServer:
        app = web.Application()
        app.router.add_get("/bundle.tar.gz", self.handle)
        return TestServer(app)


@pytest.fixture(params=["fixed path", "random suffix"])
def clone_path(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> str:
    """Where the server's configuration places the clone, which ``GET /policy`` serves."""
    fixed = request.param == "fixed path"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(tmp_path / "regoclone"))
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", "opal_repo_clone")
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", fixed)
    return RepoClonePathFinder(
        base_clone_path=str(tmp_path / "regoclone"),
        clone_subdirectory_prefix="opal_repo_clone",
        use_fixed_path=fixed,
    ).create_new_clone_path()


@pytest.fixture(params=["etag", "no etag"])
def bundle_server(request: pytest.FixtureRequest) -> BundleServer:
    return BundleServer(with_etag=request.param == "etag")


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def _served(client: TestClient) -> tuple[str, dict[str, str]]:
    response = client.get("/policy")
    assert response.status_code == 200, response.text
    bundle = response.json()
    modules = {module["path"]: module["rego"] for module in bundle["policy_modules"]}
    return cast(tuple[str, dict[str, str]], (bundle["hash"], modules))


def _source(
    server: BaseTestServer, clone_path: str, tmp_path: Path, **options: Any
) -> ApiPolicySource:
    return ApiPolicySource(
        remote_source_url=str(server.make_url("")).rstrip("/"),
        local_clone_path=clone_path,
        bundle_server_type=PolicyBundleServerType.HTTP,
        policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
        **options,
    )


def _big_bundle() -> bytes:
    """V2 with a file that does not compress: about 200 KB."""
    noise = base64.b64encode(os.urandom(150_000)).decode()
    return _bundle({**V2, "noise.json": f'"{noise}"'})


async def _check(source: ApiPolicySource) -> None:
    """One check.

    A refused bundle stays refused, so a check that went on trying it would never end: the timeout
    turns that into a failure.
    """
    await asyncio.wait_for(source.check_for_changes(), 30)


def _changed_paths(old: Commit, new: Commit) -> list[str]:
    """The paths of the files that differ between ``old`` and ``new``, sorted."""
    changed: list[str] = []
    for diff in old.diff(new):
        assert diff.b_path is not None, diff
        changed.append(diff.b_path)
    return sorted(changed)


def _record_updates(source: ApiPolicySource) -> list[tuple[str, str]]:
    """The old and new commit of each update the source tells the clients."""
    updates: list[tuple[str, str]] = []

    async def on_new_policy(old: Commit, new: Commit) -> None:
        updates.append((old.hexsha, new.hexsha))

    source.add_on_new_policy_callback(on_new_policy)
    return updates


@pytest.mark.asyncio
async def test_a_refused_bundle_keeps_the_last_policy_served(
    bundle_server: BundleServer,
    clone_path: str,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[tuple[str, str, list[str]]] = []

    async def on_new_policy(old: Commit, new: Commit) -> None:
        updates.append((old.hexsha, new.hexsha, _changed_paths(old, new)))

    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        source.add_on_new_policy_callback(on_new_policy)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1 = _served(client)
        assert v1[1] == {"policy.rego": V1["policy.rego"]}

        bundle_server.bundle = _bundle({**V2, "../outside.rego": "package out\n"})
        with pytest.raises(PolicyBundleRefusedError, match="directory traversal"):
            await _check(source)
        assert _served(client) == v1
        with pytest.raises(PolicyBundleRefusedError, match="directory traversal"):
            await _check(source)
        assert _served(client) == v1
        assert bundle_server.requests == 3, "a check retried a refused bundle"

        served_during_update = []
        extract = source.tar_to_git.extract_bundle_tar

        def extract_and_serve(*args: Any, **kwargs: Any) -> None:
            extract(*args, **kwargs)
            served_during_update.append(_served(client))

        monkeypatch.setattr(source.tar_to_git, "extract_bundle_tar", extract_and_serve)
        bundle_server.bundle = _bundle(V2)
        await _check(source)

    assert served_during_update == [v1]
    v2_hash, v2_modules = _served(client)
    assert v2_modules == {"policy.rego": V2["policy.rego"]}
    assert v2_hash == Repo(clone_path).head.commit.hexsha != v1[0]
    assert updates == [(v1[0], v2_hash, ["policy.rego", "roles/data.json"])]
    assert not (tmp_path / "regoclone" / "outside.rego").exists()
    assert not (tmp_path / "outside.rego").exists()


@pytest.mark.asyncio
async def test_a_bundle_whose_commit_failed_is_applied_by_the_next_check(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1 = _served(client)
        repo = Repo(clone_path)
        lock = Path(repo.git_dir) / f"{repo.head.reference.path}.lock"
        lock.write_text("")
        bundle_server.bundle = _bundle(V2)

        with pytest.raises(OSError, match="could not be obtained"):
            await _check(source)
        assert _served(client) == v1
        assert bundle_server.requests == 2, "the check retried the bundle"

        lock.unlink()
        await _check(source)

        v2_hash, v2_modules = _served(client)
        assert v2_modules == {"policy.rego": V2["policy.rego"]}
        assert v2_hash != v1[0]
        await _check(source)
        assert _served(client)[0] == v2_hash


@pytest.mark.asyncio
async def test_a_file_removed_from_the_bundle_is_no_longer_served(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    kept = {"policy.rego": "package kept\n"}
    bundle_server.bundle = _bundle({**kept, "sub/removed.rego": "package removed\n"})
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1_hash, v1_modules = _served(client)
        assert set(v1_modules) == {"policy.rego", "sub/removed.rego"}

        bundle_server.bundle = _bundle(kept)
        await _check(source)

    v2_hash, v2_modules = _served(client)
    assert v2_hash != v1_hash
    assert v2_modules == kept
    diff = client.get("/policy", params={"base_hash": v1_hash})
    assert diff.status_code == 200, diff.text
    assert diff.json()["deleted_files"]["policy_modules"] == ["sub/removed.rego"]


@pytest.mark.asyncio
async def test_a_restart_serves_the_bundle_that_changed_while_it_was_down(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1_hash, _ = _served(client)

        bundle_server.bundle = _bundle(V2)
        restarted = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(restarted.get_initial_policy_state_from_remote(), 30)

        v2_hash, v2_modules = _served(client)
        assert v2_modules == {"policy.rego": V2["policy.rego"]}
        assert Repo(clone_path).head.commit.parents[0].hexsha == v1_hash
        await _check(restarted)
        assert _served(client)[0] == v2_hash

        restarted_again = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(restarted_again.get_initial_policy_state_from_remote(), 30)
        assert _served(client)[0] == v2_hash


@pytest.mark.asyncio
async def test_a_slow_check_never_replaces_the_bundle_a_later_check_applied(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    """A webhook's check and a poll, which share the bundle's download file, run one at a time.

    A webhook's check and a poll share the file the bundle is downloaded
    to: they run one at a time, each from download to commit.
    """
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        bundle_server.bundle = _bundle(V2)
        answer = asyncio.Event()
        bundle_server.holds = [answer]
        slow = asyncio.create_task(_check(source))
        await until(lambda: bundle_server.requests == 2)

        bundle_server.bundle = _bundle(V3)
        later = asyncio.create_task(_check(source))
        # The slow check gets its answer once the later one waits for it, or is
        # done, as it would be if nothing made it wait.
        await until(lambda: later.done() or source._update_lock._waiters)
        answer.set()
        await slow
        await later

    _hash, modules = _served(client)
    assert modules == {"policy.rego": V3["policy.rego"]}


@pytest.mark.asyncio
async def test_a_bundle_is_applied_when_the_server_starts_or_stops_sending_an_etag(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    """The check in which the ETag comes or goes and the bundle changes applies the bundle.

    It applies the new bundle and tells the clients.
    """
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        updates = _record_updates(source)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1_hash, _ = _served(client)
        bundle_server.with_etag = not bundle_server.with_etag
        bundle_server.bundle = _bundle(V2)

        await _check(source)

    v2_hash, v2_modules = _served(client)
    assert v2_modules == {"policy.rego": V2["policy.rego"]}
    assert updates == [(v1_hash, v2_hash)]


@pytest.mark.asyncio
async def test_the_first_bundle_is_applied_again_when_the_etag_flips_back(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    """The ETag or hash of a bundle from before the server switched is not taken for a later one.

    The ETag or hash of a bundle applied before the server switched is not
    taken for that of the bundle applied since.
    """
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        first = bundle_server.bundle
        bundle_server.with_etag = not bundle_server.with_etag
        bundle_server.bundle = _bundle(V2)
        await _check(source)
        assert _served(client)[1] == {"policy.rego": V2["policy.rego"]}
        bundle_server.with_etag = not bundle_server.with_etag
        bundle_server.bundle = first

        await _check(source)

    assert _served(client)[1] == {"policy.rego": V1["policy.rego"]}


@pytest.mark.asyncio
async def test_the_same_bundle_with_and_without_an_etag_makes_no_update(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        updates = _record_updates(source)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1 = _served(client)
        for _ in range(2):
            bundle_server.with_etag = not bundle_server.with_etag
            await _check(source)
            assert _served(client) == v1

    assert updates == []
    assert Repo(clone_path).head.commit.hexsha == v1[0]


LIMIT = 100_000  # bytes: above V1's and V2's bundles, below _big_bundle()'s


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
async def test_a_bundle_over_the_size_limit_is_refused_and_the_policy_kept(
    bundle_server: BundleServer,
    clone_path: str,
    client: TestClient,
    tmp_path: Path,
    *,
    chunked: bool,
) -> None:
    """A bundle over the limit is not read past it, and is refused as any refused bundle.

    The bundle is not read past the limit, and is refused as any bundle the
    server refuses: no retry, the last policy stays served, and the next check
    fetches it again.
    """
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path, max_bundle_bytes=LIMIT)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1 = _served(client)
        bundle_server.chunked = chunked
        bundle_server.bundle = _big_bundle()
        assert len(bundle_server.bundle) > LIMIT

        with pytest.raises(PolicyBundleTooLargeError, match=f"over {LIMIT} bytes"):
            await _check(source)
        assert _served(client) == v1
        downloaded = tmp_path / "bundle.tar.gz"
        assert not downloaded.exists() or downloaded.stat().st_size <= LIMIT
        requests = bundle_server.requests
        with pytest.raises(PolicyBundleTooLargeError):
            await _check(source)
        assert bundle_server.requests == requests + 1

        bundle_server.bundle = _bundle(V2)
        await _check(source)

    assert _served(client)[1] == {"policy.rego": V2["policy.rego"]}


# Each limit on what a bundle unpacks to, with a bundle over it that is a small download, and what
# the log says of that bundle.
OVER_UNPACKED_LIMITS = {
    "unpacked size": (
        {"max_unpacked_bytes": LIMIT},
        _bundle({**V2, "zeros.json": "0" * (10 * LIMIT)}),
        f"unpacks to over {LIMIT} bytes (POLICY_BUNDLE_MAX_UNPACKED_BYTES)",
    ),
    "files": (
        {"max_files": 4},
        _bundle({**V2, "a.json": "{}", "b.json": "{}"}),
        "holds over 4 files, folders and links (POLICY_BUNDLE_MAX_FILES)",
    ),
}


def _names_in(folder: str) -> list[str]:
    return sorted(path.name for path in Path(folder).iterdir())


@contextmanager
def _error_records() -> Generator[list[Record]]:
    """The records logged at ERROR and above meanwhile."""
    records: list[Record] = []

    def keep(message: Message) -> None:
        records.append(message.record)

    sink = logger.add(keep, level="ERROR")
    try:
        yield records
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "bundle", "reason"), OVER_UNPACKED_LIMITS.values(), ids=OVER_UNPACKED_LIMITS
)
async def test_a_bundle_that_unpacks_to_too_much_is_refused_and_the_policy_kept(
    bundle_server: BundleServer,
    clone_path: str,
    client: TestClient,
    tmp_path: Path,
    *,
    limits: dict[str, int],
    bundle: bytes,
    reason: str,
) -> None:
    """It is refused as a download over its limit is.

    The log says why once, on one line, and the last policy stays served.
    """
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path, **limits)
        updates = _record_updates(source)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1 = _served(client)
        files = _names_in(clone_path)
        assert len(bundle) < LIMIT
        bundle_server.bundle = bundle

        with _error_records() as records:
            for _ in range(2):
                requests = bundle_server.requests
                with pytest.raises(PolicyBundleTooLargeError, match=re.escape(reason)):
                    await _check(source)
                assert bundle_server.requests == requests + 1
                assert _served(client) == v1
                assert _names_in(clone_path) == files
        (record,) = records
        assert reason in record["message"]
        assert record["exception"] is None
        assert updates == []

        bundle_server.bundle = _bundle(V2)
        await _check(source)

    v2_hash, v2_modules = _served(client)
    assert v2_modules == {"policy.rego": V2["policy.rego"]}
    assert updates == [(v1[0], v2_hash)]


def _damaged_bundle() -> bytes:
    """A bundle that cannot be read past 150 KB, in a file's content.

    That is past the 128 KiB that gzip reads ahead with the first header.
    """
    compress = zlib.compressobj(wbits=31)  # gzip
    readable = compress.compress(gzip.decompress(_big_bundle())[:150_000])
    return readable + compress.flush(zlib.Z_FULL_FLUSH) + b"\xff" * 100


# Bundles that are refused for what they hold, and the options of the source that refuses them.
REFUSED_BUNDLES: dict[str, tuple[bytes, dict[str, Any]]] = {
    "over the size limit": (_big_bundle(), {"max_bundle_bytes": LIMIT}),
    "over the files limit": (OVER_UNPACKED_LIMITS["files"][1], {"max_files": 3}),
    "no gzip": (b"<html>a proxy's page</html>", {}),
    "damaged gzip": (_bundle(V2)[:10] + b"\xff" * 100, {}),
    "damaged in a file": (_damaged_bundle(), {}),
    "cut short": (_big_bundle()[:LIMIT], {}),
    "no tar": (gzip.compress(b"no tar archive" * 100), {}),
    "unsafe path": (_bundle({**V2, "../outside.rego": "package out\n"}), {}),
    "only a .git folder": (_bundle({".git/config": ""}), {}),
    "nothing to add": (_bundle({"data.json": "{}"}), {"policy_bundle_git_add_pattern": "*.rego"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("refused", "options"), REFUSED_BUNDLES.values(), ids=REFUSED_BUNDLES)
async def test_a_refused_bundle_is_not_downloaded_again_while_its_etag_is_the_same(
    bundle_server: BundleServer, tmp_path: Path, *, refused: bytes, options: dict[str, Any]
) -> None:
    """Without an ETag, only the whole bundle tells a check whether it is another one."""
    bundle_server.chunked = True
    download = tmp_path / "bundle.tar.gz"
    downloaded = []
    async with bundle_server.test_server() as server:
        source = _source(server, str(tmp_path / "clone"), tmp_path, **options)
        updates = _record_updates(source)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        bundle_server.bundle = refused
        with _error_records() as records:
            for _ in range(3):
                download.write_text("untouched")
                with pytest.raises(PolicyBundleRefusedError):
                    await _check(source)
                downloaded.append(not download.exists() or download.read_bytes() != b"untouched")
        bundle_server.bundle = _bundle(V2)
        await _check(source)

    each_time = not bundle_server.with_etag
    assert downloaded == [True, each_time, each_time]
    (record,) = records
    assert "the last policy stays served" in record["message"]
    assert record["exception"] is None
    assert len(updates) == 1


@pytest.mark.asyncio
async def test_an_applied_bundle_leaves_no_git_running(
    tmp_path: Path, process_table: Callable[[], list[tuple[int, int, int, str]]]
) -> None:
    """GitPython keeps a git cat-file for each repo it has open."""

    def _kept() -> set[int]:
        return {
            pid
            for pid, parent, _group, command in process_table()
            if parent == os.getpid() and "cat-file" in command
        }

    bundle_server = BundleServer(with_etag=True)
    async with bundle_server.test_server() as server:
        source = _source(server, str(tmp_path / "clone"), tmp_path)
        before = _kept()
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        after_the_first = _kept() - before
        bundle_server.bundle = _bundle(V2)
        await _check(source)

    assert after_the_first == set()
    assert _kept() - before == set()


@pytest.mark.asyncio
async def test_a_check_asks_a_bundle_server_that_fails_once_and_logs_one_line(
    tmp_path: Path,
) -> None:
    """One for each reason; the checks after it make up for what it missed."""
    bundle_server = BundleServer(with_etag=True)
    with capture_records() as logs:
        async with bundle_server.test_server() as server:
            source = _source(server, str(tmp_path / "clone"), tmp_path)
            await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
            for bundle_server.status in (503, 503, 404, 404):
                requests = bundle_server.requests
                with pytest.raises((ValueError, HTTPException)):
                    await _check(source)
                assert bundle_server.requests == requests + 1
        for _ in range(2):
            with pytest.raises(ClientConnectionError):
                await _check(source)

    lines = [record for record in logs.deployed if record["level"].no >= WARNING]
    assert [record["exception"] for record in lines] == [None] * 3
    for record, reason in zip(lines, ("503", "404", "Cannot connect"), strict=True):
        assert reason in record["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "big", "reason"),
    [
        ({"max_bundle_bytes": LIMIT}, _big_bundle(), f"is over {LIMIT} bytes"),
        *OVER_UNPACKED_LIMITS.values(),
    ],
    ids=["download", *OVER_UNPACKED_LIMITS],
)
async def test_an_initial_bundle_over_a_limit_is_fetched_again_ever_later(
    bundle_server: BundleServer,
    clone_path: str,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    limits: dict[str, int],
    big: bytes,
    reason: str,
) -> None:
    """At startup, each refusal of a bundle over the limit waits twice as long as the one before.

    At startup, each refusal of a bundle over the limit waits twice as long
    as the one before, up to 5 minutes, and says why; another failure waits 5
    seconds. The bundle is loaded once it fits.
    """
    refused = _bundle({**V1, "../outside.rego": "package out\n"})
    served = [big] * 8 + [refused, big, _bundle(V1)]
    bundle_server.bundle = served[0]
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float, *_args: object, **_kwargs: object) -> None:
        if delay:
            waits.append(delay)
            bundle_server.bundle = served[len(waits)]
        await real_sleep(0)

    with _error_records() as records:
        async with bundle_server.test_server() as server:
            source = _source(server, clone_path, tmp_path, **limits)
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "sleep", fake_sleep)
                await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)

    assert waits == [5, 10, 20, 40, 80, 160, 300, 300, 5, 300]
    assert _served(client)[1] == {"policy.rego": V1["policy.rego"]}
    too_large = [record for record in records if reason in record["message"]]
    assert len(too_large) == 9
    assert all(record["exception"] is None for record in too_large)
    assert "again in 5 seconds" in too_large[0]["message"]
    assert "again in 300 seconds" in too_large[-1]["message"]


@pytest.mark.asyncio
async def test_a_limit_of_zero_takes_a_bundle_of_any_size(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path, max_bundle_bytes=0)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        bundle_server.chunked = True
        bundle_server.bundle = _big_bundle()
        await _check(source)

    assert _served(client)[1] == {"policy.rego": V2["policy.rego"]}


def test_the_source_has_the_limits_of_the_servers_defaults(tmp_path: Path) -> None:
    source = ApiPolicySource(
        remote_source_url="http://bundles.example.com",
        local_clone_path=str(tmp_path / "clone"),
        policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
    )

    assert source.max_bundle_bytes == 1024**3
    assert opal_server_config.POLICY_BUNDLE_MAX_BYTES == 1024**3
    assert source.tar_to_git.max_unpacked_bytes == 4 * 1024**3
    assert opal_server_config.POLICY_BUNDLE_MAX_UNPACKED_BYTES == 4 * 1024**3
    assert source.tar_to_git.max_files == 100_000
    assert opal_server_config.POLICY_BUNDLE_MAX_FILES == 100_000


def test_the_server_gives_the_source_its_configured_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "POLICY_BUNDLE_MAX_BYTES", 12345)
    monkeypatch.setattr(opal_server_config, "POLICY_BUNDLE_MAX_UNPACKED_BYTES", 67890)
    monkeypatch.setattr(opal_server_config, "POLICY_BUNDLE_MAX_FILES", 42)
    task = setup_watcher_task(
        publisher=TopicPublisher(),
        pubsub_endpoint=PubSubEndpoint(),
        source_type="API",
        remote_source_url="http://bundles.example.com",
        clone_path_finder=RepoClonePathFinder(
            base_clone_path=str(tmp_path),
            clone_subdirectory_prefix="opal_repo_clone",
            use_fixed_path=True,
        ),
    )

    assert isinstance(task, PolicyWatcherTask)
    assert isinstance(task._watcher, ApiPolicySource)
    assert task._watcher.max_bundle_bytes == 12345
    assert task._watcher.tar_to_git.max_unpacked_bytes == 67890
    assert task._watcher.tar_to_git.max_files == 42


@pytest.mark.asyncio
async def test_a_bundle_committed_with_an_index_left_unwritten_reaches_clients(
    bundle_server: BundleServer, clone_path: str, client: TestClient, tmp_path: Path
) -> None:
    """Once the commit is made the update is applied, though the index was left unwritten.

    Once the commit is made the update is applied: the clients are told,
    and the bundle is not fetched and committed again.
    """
    updates: list[tuple[str, str, list[str]]] = []

    async def on_new_policy(old: Commit, new: Commit) -> None:
        updates.append((old.hexsha, new.hexsha, _changed_paths(old, new)))

    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        source.add_on_new_policy_callback(on_new_policy)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 30)
        v1_hash, _ = _served(client)
        (Path(Repo(clone_path).git_dir) / "index.lock").write_text("")
        bundle_server.bundle = _bundle(V2)

        await _check(source)
        v2_hash, v2_modules = _served(client)
        await _check(source)

    assert v2_modules == {"policy.rego": V2["policy.rego"]}
    assert updates == [(v1_hash, v2_hash, ["policy.rego", "roles/data.json"])]
    assert Repo(clone_path).head.commit.hexsha == v2_hash
