"""With ``POLICY_SOURCE_TYPE=API``, a bundle the server refuses, or fails to
commit, leaves the last policy served by ``GET /policy``; the next check
fetches the bundle again and applies it once it can be."""

import asyncio
import hashlib
import io
import tarfile
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from git import Repo
from opal_common.git_utils.repo_cloner import RepoClonePathFinder
from opal_common.security.tarsafe import TarSafeException
from opal_common.sources.api_policy_source import ApiPolicySource
from opal_server.config import PolicyBundleServerType, opal_server_config
from opal_server.policy.bundles.api import router

V1 = {"policy.rego": "package v1\n", "roles/data.json": '{"v": 1}'}
V2 = {"policy.rego": "package v2\n", "roles/data.json": '{"v": 2}'}
V3 = {"policy.rego": "package v3\n", "roles/data.json": '{"v": 3}'}
CHECK_TIMEOUT = 3  # seconds; a check never waits to retry a refused bundle


def _bundle(files: Dict[str, str]) -> bytes:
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

    A request gets the bundle served when it arrives; ``self.delays`` holds
    how many seconds each next request waits before the answer.
    """

    def __init__(self, with_etag: bool):
        self.with_etag = with_etag
        self.bundle = _bundle(V1)
        self.delays: List[float] = []
        self.requests = 0

    async def handle(self, request: web.Request) -> web.Response:
        self.requests += 1
        bundle = self.bundle
        if self.delays:
            await asyncio.sleep(self.delays.pop(0))
        etag = f'"{hashlib.sha256(bundle).hexdigest()}"'
        if not self.with_etag:
            return web.Response(body=bundle)
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304)
        return web.Response(body=bundle, headers={"ETag": etag})

    def test_server(self) -> TestServer:
        app = web.Application()
        app.router.add_get("/bundle.tar.gz", self.handle)
        return TestServer(app)


@pytest.fixture(params=["fixed path", "random suffix"])
def clone_path(request, monkeypatch, tmp_path) -> str:
    """Where the server's configuration places the clone, which ``GET /policy``
    serves."""
    fixed = request.param == "fixed path"
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_PATH", str(tmp_path / "regoclone")
    )
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", "opal_repo_clone"
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", fixed)
    return RepoClonePathFinder(
        base_clone_path=str(tmp_path / "regoclone"),
        clone_subdirectory_prefix="opal_repo_clone",
        use_fixed_path=fixed,
    ).create_new_clone_path()


@pytest.fixture(params=["etag", "no etag"])
def bundle_server(request) -> BundleServer:
    return BundleServer(with_etag=request.param == "etag")


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def _served(client: TestClient) -> Tuple[str, Dict[str, str]]:
    response = client.get("/policy")
    assert response.status_code == 200, response.text
    bundle = response.json()
    modules = {module["path"]: module["rego"] for module in bundle["policy_modules"]}
    return bundle["hash"], modules


def _source(server: TestServer, clone_path: str, tmp_path: Path) -> ApiPolicySource:
    return ApiPolicySource(
        remote_source_url=str(server.make_url("")).rstrip("/"),
        local_clone_path=clone_path,
        bundle_server_type=PolicyBundleServerType.HTTP,
        policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
    )


async def _check(source: ApiPolicySource):
    await asyncio.wait_for(source.check_for_changes(), CHECK_TIMEOUT)


@pytest.mark.asyncio
async def test_a_refused_bundle_keeps_the_last_policy_served(
    bundle_server, clone_path, client, tmp_path, monkeypatch
):
    updates: List[Tuple[str, str, List[str]]] = []

    async def on_new_policy(old, new):
        changed = sorted(diff.b_path for diff in old.diff(new))
        updates.append((old.hexsha, new.hexsha, changed))

    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        source.add_on_new_policy_callback(on_new_policy)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 10)
        v1 = _served(client)
        assert v1[1] == {"policy.rego": V1["policy.rego"]}

        bundle_server.bundle = _bundle({**V2, "../outside.rego": "package out\n"})
        with pytest.raises(TarSafeException):
            await _check(source)
        assert _served(client) == v1
        with pytest.raises(TarSafeException):
            await _check(source)
        assert _served(client) == v1

        served_during_update = []
        extract = source.tar_to_git.extract_bundle_tar

        def extract_and_serve(*args, **kwargs):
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
    bundle_server, clone_path, client, tmp_path
):
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 10)
        v1 = _served(client)
        repo = Repo(clone_path)
        lock = Path(repo.git_dir) / f"{repo.head.reference.path}.lock"
        lock.write_text("")
        bundle_server.bundle = _bundle(V2)

        with pytest.raises(OSError, match="could not be obtained"):
            await _check(source)
        assert _served(client) == v1

        lock.unlink()
        await _check(source)

        v2_hash, v2_modules = _served(client)
        assert v2_modules == {"policy.rego": V2["policy.rego"]}
        assert v2_hash != v1[0]
        await _check(source)
        assert _served(client)[0] == v2_hash


@pytest.mark.asyncio
async def test_a_file_removed_from_the_bundle_is_no_longer_served(
    bundle_server, clone_path, client, tmp_path
):
    kept = {"policy.rego": "package kept\n"}
    bundle_server.bundle = _bundle({**kept, "sub/removed.rego": "package removed\n"})
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 10)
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
    bundle_server, clone_path, client, tmp_path
):
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 10)
        v1_hash, _ = _served(client)

        bundle_server.bundle = _bundle(V2)
        restarted = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(restarted.get_initial_policy_state_from_remote(), 10)

        v2_hash, v2_modules = _served(client)
        assert v2_modules == {"policy.rego": V2["policy.rego"]}
        assert Repo(clone_path).head.commit.parents[0].hexsha == v1_hash
        await _check(restarted)
        assert _served(client)[0] == v2_hash

        restarted_again = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(
            restarted_again.get_initial_policy_state_from_remote(), 10
        )
        assert _served(client)[0] == v2_hash


@pytest.mark.asyncio
async def test_a_slow_check_never_replaces_the_bundle_a_later_check_applied(
    bundle_server, clone_path, client, tmp_path
):
    """A webhook's check and a poll share the file the bundle is downloaded
    to: they run one at a time, each from download to commit."""
    async with bundle_server.test_server() as server:
        source = _source(server, clone_path, tmp_path)
        await asyncio.wait_for(source.get_initial_policy_state_from_remote(), 10)
        bundle_server.bundle = _bundle(V2)
        bundle_server.delays = [1]
        slow = asyncio.create_task(_check(source))
        while bundle_server.requests < 2:
            await asyncio.sleep(0.01)

        bundle_server.bundle = _bundle(V3)
        await _check(source)
        await slow

    _hash, modules = _served(client)
    assert modules == {"policy.rego": V3["policy.rego"]}
