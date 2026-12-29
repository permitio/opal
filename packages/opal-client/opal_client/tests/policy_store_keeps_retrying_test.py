"""A policy that was fetched but not stored is fetched again until the engine has it.

The server tells a client of each commit once. A client whose engine did not take the bundle (it was
restarting, or answered 503) kept the old policy until the next commit. The client now fetches the
policy again, with the waits of a failed fetch. It does not for a policy the engine refuses, such as
Rego that does not compile: only another commit changes that.

The engine takes a bundle file by file, so it may hold a part of one that failed. The next bundle
must then also bring the files that the failed one changed and that the newest commit has as they
were, which a diff from the last whole bundle does not name. Data updates stay as they are.

The engine here is a small HTTP server that answers as OPA does, with the real client for it, and
the OPAL server one that serves its newest commit whole or as a diff.
"""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Literal, override

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.fake_opa_data import FakeOpaData
from opal_common import retry_waits
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import wait_none

type _Files = dict[str, str]

STUCK = 30
BROKEN = "package app\n\ndefault allow :=\n"
#: The engine is sent the files in this order, so rbac.rego is in it when app.rego fails.
BASE: _Files = {
    "rbac.rego": "package rbac\n",
    "app.rego": "package app\n",
    "utils.rego": "package utils\n",
    "roles/data.json": '{"admin": ["alice"]}',
}
NEXT: _Files = {
    "rbac.rego": "package rbac\n\n# next\n",
    "app.rego": "package app\n\n# next\n",
    "extra.rego": "package extra\n",
    "roles/data.json": '{"admin": ["bob"]}',
    "teams/data.json": '{"red": ["bob"]}',
}
BASE_DATA = {"roles": {"admin": ["alice"]}}
NEXT_DATA = {"roles": {"admin": ["bob"]}, "teams": {"red": ["bob"]}}


def _is_data(path: str) -> bool:
    return path.endswith("data.json")


def _folder(path: str) -> str:
    return str(PurePosixPath(path).parent)


def _policies(files: _Files) -> _Files:
    return {path: text for path, text in files.items() if not _is_data(path)}


class _PolicyServer:
    """Serves the newest of ``commits``, whole or as a diff from a base hash it has.

    It records the directories and the base hash of each request.
    """

    def __init__(self) -> None:
        self.commits: dict[str, _Files] = {}
        self.asked: list[tuple[list[str], str | None]] = []
        #: A commit that is pushed right after the next answer.
        self.pushed_next: tuple[str, _Files] | None = None
        app = web.Application()
        app.router.add_get("/policy", self._policy)
        self.server = TestServer(app)

    async def _policy(self, request: web.Request) -> web.Response:
        base_hash = request.query.get("base_hash")
        self.asked.append((sorted(request.query.getall("path", [])), base_hash))
        bundle = self._bundle(base_hash)
        if self.pushed_next is not None:
            name, files = self.pushed_next
            self.commits[name] = files
            self.pushed_next = None
        return web.json_response(bundle)

    def _bundle(self, base_hash: str | None) -> dict[str, Any]:
        newest, files = list(self.commits.items())[-1]
        old = None if base_hash is None else self.commits.get(base_hash)
        changed = [path for path, text in files.items() if old is None or old.get(path) != text]
        deleted = [path for path in old or {} if path not in files]
        return {
            "manifest": changed,
            "hash": newest,
            "old_hash": None if old is None else base_hash,
            "data_modules": [
                {"path": _folder(path), "data": files[path]} for path in changed if _is_data(path)
            ],
            "policy_modules": [
                {"path": path, "package_name": "", "rego": files[path]}
                for path in changed
                if not _is_data(path)
            ],
            "deleted_files": {
                "data_modules": [_folder(path) for path in deleted if _is_data(path)],
                "policy_modules": [path for path in deleted if not _is_data(path)],
            },
        }


class _Opa:
    """Keeps policies and data as OPA does. It refuses BROKEN."""

    def __init__(self) -> None:
        self.policies: _Files = {}
        self._data_api = FakeOpaData()
        #: What the write of a policy file meets, by the file's id. One that is held is written
        #: once ``release`` is set, unless it is still here.
        self.failures: dict[str, Literal["503", "disconnect", "hold"]] = {}
        self.holding = asyncio.Event()
        self.release = asyncio.Event()
        self.listed = asyncio.Event()
        #: Set unless the list of the policies is to be sent later.
        self.send_list = asyncio.Event()
        self.send_list.set()
        app = web.Application()
        app.router.add_get("/v1/policies", self._list)
        app.router.add_put("/v1/policies/{id}", self._put_policy)
        app.router.add_delete("/v1/policies/{id}", self._delete_policy)
        self._data_api.add_routes(app)
        self.server = TestServer(app)

    @property
    def data(self) -> dict[str, Any]:
        return self._data_api.data

    async def _list(self, _request: web.Request) -> web.Response:
        listed = [{"id": name, "raw": raw} for name, raw in self.policies.items()]
        self.listed.set()
        await self.send_list.wait()
        return web.json_response({"result": listed})

    async def _put_policy(self, request: web.Request) -> web.Response:
        name, raw = request.match_info["id"], await request.text()
        failure = self.failures.get(name)
        if failure is not None:
            if failure == "hold":
                self.holding.set()
                await self.release.wait()
            elif failure == "disconnect":
                assert request.transport is not None
                request.transport.abort()
        if name in self.failures:
            return web.json_response({}, status=503)
        if raw == BROKEN:
            return web.json_response({"code": "invalid_parameter"}, status=400)
        self.policies[name] = raw
        return web.json_response({})

    async def _delete_policy(self, request: web.Request) -> web.Response:
        if self.policies.pop(request.match_info["id"], None) is None:
            return web.json_response({"code": "resource_not_found"}, status=404)
        return web.json_response({})


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(0.005)


class _Client:
    """A policy updater that writes to the engine, with no pub/sub connection to a server."""

    def __init__(self, opa: _Opa, *, offline_copy: bool = False) -> None:
        self.store = OpaClient(
            str(opa.server.make_url("")).rstrip("/"), cache_policy_data=offline_copy
        )
        self.updater = PolicyUpdater(
            token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=self.store
        )

    def count(self, outcome: Literal["successful", "failed"]) -> int:
        """How many policy transactions of the store ended so."""
        return self.store._transaction_state.transaction_policy_statistics[outcome]

    async def update(self, directories: list[str] | None = None) -> None:
        """Has the updater fetch the newest commit, and waits until it is stored or failed."""
        before = self.count("successful") + self.count("failed")
        await self.updater.trigger_update_policy(directories)
        await _until(lambda: self.count("successful") + self.count("failed") > before)

    @asynccontextmanager
    async def handling_updates(self) -> AsyncGenerator[None]:
        """Runs the updates queued, as the started updater does, and stops it at the end."""
        self.updater._policy_update_task = asyncio.create_task(self.updater.handle_policy_updates())
        try:
            yield
        finally:
            async with asyncio.timeout(STUCK):
                await self.updater.stop()


@pytest_asyncio.fixture
async def policy_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_PolicyServer]:
    stand_in = _PolicyServer()
    await stand_in.server.start_server()
    base_url = str(stand_in.server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "SERVER_URL", base_url)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=1, wait_time=0),
    )
    stand_in.commits["base"] = BASE
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest_asyncio.fixture
async def opa(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Opa]:
    # the store's own attempts, whose waits are set when its module is imported
    monkeypatch.setattr(OpaClient.set_policy.retry, "wait", wait_none())
    stand_in = _Opa()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        stand_in.release.set()
        await stand_in.server.close()


def _retry_after(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", seconds)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", seconds)


@pytest.fixture
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    _retry_after(monkeypatch, 0.01)


@pytest.fixture
def no_retry_comes_due(monkeypatch: pytest.MonkeyPatch) -> None:
    _retry_after(monkeypatch, 3600)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("failure", ["503", "disconnect"])
async def test_the_engine_gets_the_policy_once_it_recovers(
    policy_server: _PolicyServer, opa: _Opa, failure: Literal["503", "disconnect"]
) -> None:
    """The server sends no update after the one whose bundle the engine did not take."""
    client = _Client(opa)
    opa.failures["app.rego"] = failure
    with capture_logs() as logs:
        async with client.handling_updates():
            await client.update()
            await _until(lambda: len(policy_server.asked) >= 3)
            assert not await client.store.is_policy_ready()

            opa.failures.clear()
            await _until(lambda: client.count("successful") == 1)
            assert client.updater._missed_fetch is None

    assert opa.policies == _policies(BASE)
    assert opa.data == BASE_DATA
    assert await client.store.is_policy_ready()
    warnings = [line for line in logs.text if "| WARNING" in line]
    assert len([line for line in warnings if "not stored: fetching it again" in line]) == 1
    assert len([line for line in logs.text if "| INFO" in line and "at last" in line]) == 1
    assert len([line for line in logs.text if "Failed to update policy" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_retry_brings_a_commit_that_was_pushed_since(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    """The newest commit has rbac.rego as the base had it, and the engine as the one between."""
    newest = {**BASE, "app.rego": "package app\n\n# newest\n"}
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        opa.failures["app.rego"] = "503"
        policy_server.commits["next"] = NEXT
        await client.update()
        assert opa.policies["rbac.rego"] == NEXT["rbac.rego"]

        policy_server.commits["newest"] = newest
        asked = len(policy_server.asked)
        await _until(lambda: len(policy_server.asked) > asked)
        opa.failures.clear()
        await _until(lambda: client.count("successful") == 2)

    assert opa.policies == _policies(newest)
    assert opa.data == BASE_DATA
    assert await client.store.get_policy_version() == "newest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_newer_update_replaces_the_one_that_was_not_stored(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    client = _Client(opa)
    async with client.handling_updates():
        opa.failures["app.rego"] = "503"
        await client.update()
        assert client.updater._missed_fetch is not None

        opa.failures.clear()
        policy_server.commits["next"] = NEXT
        await client.update()
        assert client.updater._missed_fetch is None

    assert opa.policies == _policies(NEXT)
    assert opa.data == NEXT_DATA


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_policy_the_engine_refuses_waits_for_the_commit_that_fixes_it(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        policy_server.commits["broken"] = {**BASE, "app.rego": BROKEN}
        with capture_logs() as logs:
            await client.update()
        assert client.updater._missed_fetch is None
        assert opa.policies == _policies(BASE)

        policy_server.commits["fixed"] = NEXT
        await client.update()

    assert opa.policies == _policies(NEXT)
    assert opa.data == NEXT_DATA
    assert [base_hash for _, base_hash in policy_server.asked] == [None, "base", "base"]
    [refusal] = [line for line in logs.text if "| WARNING" in line]
    assert "did not take the whole policy of commit broken" in refusal
    assert "invalid_parameter" in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_the_revert_of_a_commit_the_engine_refused_undoes_the_rest_of_it(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    """The diff from the base to its revert is empty, and the engine took half of the commit."""
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        policy_server.commits["broken"] = {**NEXT, "app.rego": BROKEN}
        await client.update()
        assert opa.policies == {**_policies(NEXT), "app.rego": BASE["app.rego"]}
        assert opa.data == NEXT_DATA

        policy_server.commits["reverted"] = BASE
        await client.update()

        assert opa.policies == _policies(BASE)
        assert opa.data == BASE_DATA
        assert await client.store.get_policy_version() == "reverted"

        policy_server.commits["next"] = NEXT
        await client.update()

    assert opa.policies == _policies(NEXT)
    assert policy_server.asked[-1][1] == "reverted"


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_revert_leaves_the_data_updates_under_an_unchanged_data_file(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    """Writing the data file of the repo's root again would replace all data in the engine."""
    base = {"data.json": '{"region": "US"}', **BASE}
    policy_server.commits["base"] = base
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        await client.store.set_policy_data({"bob": "viewer"}, path="/users")
        broken = {**base, "rbac.rego": NEXT["rbac.rego"], "app.rego": BROKEN}
        policy_server.commits["broken"] = broken
        await client.update()

        policy_server.commits["reverted"] = base
        await client.update()

    assert opa.policies == _policies(BASE)
    assert opa.data == {"region": "US", **BASE_DATA, "users": {"bob": "viewer"}}


async def _hold_the_store_of_the_next_commit(
    client: _Client, policy_server: _PolicyServer, opa: _Opa
) -> None:
    """Returns when the engine has one file of the commit, and app.rego is being written."""
    opa.failures["app.rego"] = "hold"
    policy_server.commits["next"] = NEXT
    await client.updater.trigger_update_policy()
    async with asyncio.timeout(STUCK):
        await opa.holding.wait()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_stop_waits_for_the_commit_that_is_written(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        await _hold_the_store_of_the_next_commit(client, policy_server, opa)
        updates = client.updater._policy_update_task
        assert updates is not None
        stop = asyncio.create_task(client.updater.stop())
        await _until(lambda: updates.cancelling() > 0)
        opa.failures.clear()
        opa.release.set()
        async with asyncio.timeout(STUCK):
            await stop

    assert opa.policies == _policies(NEXT)
    assert opa.data == NEXT_DATA
    assert client.count("successful") == 2
    assert not client.updater.has_half_stored_bundle


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_client_that_was_stopped_while_it_stored_a_policy_undoes_it_too(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    """The engine does not answer, and the client no longer waits for the stop."""
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        await _hold_the_store_of_the_next_commit(client, policy_server, opa)
        updates = client.updater._policy_update_task
        assert updates is not None
        stop = asyncio.create_task(client.updater.stop())
        await _until(lambda: updates.cancelling() > 0)
        stop.cancel()
        async with asyncio.timeout(STUCK):
            await asyncio.wait({stop})
        assert stop.cancelled()
        assert updates.done()
    assert opa.policies["rbac.rego"] == NEXT["rbac.rego"]
    assert client.updater.has_half_stored_bundle

    opa.failures.clear()
    policy_server.commits["reverted"] = BASE
    client.updater.reset()
    async with client.handling_updates():
        await client.update()

    assert opa.policies == _policies(BASE)
    assert opa.data == BASE_DATA


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_after_a_full_bundle_that_was_not_stored_the_next_one_is_full(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    """A server that does not know the client's commit (a force push took it) sends all files."""
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        opa.failures["app.rego"] = "503"
        policy_server.commits = {"rewritten": NEXT}
        await client.update()

        opa.failures.clear()
        policy_server.commits = {"base": BASE, "rewritten": NEXT}
        await client.update()

    assert [base_hash for _, base_hash in policy_server.asked] == [None, "base", None]
    assert opa.policies == _policies(NEXT)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_commit_pushed_between_the_two_requests_of_an_update_is_not_mixed_in(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        policy_server.commits["broken"] = {**NEXT, "app.rego": BROKEN}
        await client.update()
        stored = client.count("successful")

        policy_server.commits["reverted"] = BASE
        policy_server.pushed_next = ("newest", NEXT)
        await client.update()
        await _until(lambda: client.count("successful") > stored)

    assert opa.policies == _policies(NEXT)
    assert opa.data == NEXT_DATA
    assert await client.store.get_policy_version() == "newest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_with_an_offline_copy_a_retry_deletes_data_that_is_deleted_already(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    client = _Client(opa, offline_copy=True)
    without_data = {**_policies(BASE), "app.rego": NEXT["app.rego"]}
    async with client.handling_updates():
        await client.update()
        opa.failures["app.rego"] = "503"
        policy_server.commits["next"] = without_data
        await client.update()
        assert opa.data == {}

        opa.failures.clear()
        await _until(lambda: client.count("successful") == 2)

    assert opa.policies == without_data
    assert opa.data == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_the_next_update_covers_the_directories_of_the_one_that_was_refused(
    policy_server: _PolicyServer, opa: _Opa
) -> None:
    client = _Client(opa)
    async with client.handling_updates():
        await client.update()
        policy_server.commits["broken"] = {**BASE, "app.rego": BROKEN}
        await client.update(["service-a"])
        policy_server.commits["fixed"] = NEXT
        await client.update(["service-b"])
        await client.updater.trigger_update_policy(["service-b"])
        await _until(lambda: client.count("successful") == 3)

    asked = [directories for directories, _ in policy_server.asked]
    assert asked[1:] == [["service-a"], ["service-a", "service-b"], ["service-b"]]


class _ContendedLock(asyncio.Lock):
    """A lock that tells when a task has to wait for it."""

    def __init__(self) -> None:
        super().__init__()
        self.waited_for = asyncio.Event()

    @override
    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.waited_for.set()
        return await super().acquire()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_commit_that_comes_during_an_export_is_stored_after_it(
    policy_server: _PolicyServer, opa: _Opa, tmp_path: Path
) -> None:
    """The export would have the policies of one commit and the data of the other."""
    client = _Client(opa, offline_copy=True)
    lock = _ContendedLock()
    client.store._lock = lock
    backup = tmp_path / "opa.json"
    async with client.handling_updates(), aiofiles.open(backup, "w") as writer:
        await client.update()
        opa.listed.clear()
        opa.send_list.clear()
        export = asyncio.create_task(client.store.full_export(writer))
        async with asyncio.timeout(STUCK):
            await opa.listed.wait()
        policy_server.commits["next"] = NEXT
        update = asyncio.create_task(client.update())
        waits = asyncio.ensure_future(lock.waited_for.wait())
        async with asyncio.timeout(STUCK):
            await asyncio.wait({update, waits}, return_when=asyncio.FIRST_COMPLETED)
        waits.cancel()
        assert not update.done(), "the commit was stored during the export"

        opa.send_list.set()
        await export
        await update

    assert json.loads(backup.read_text()) == {
        "policies": _policies(BASE),
        "data": BASE_DATA,
    }
    assert opa.policies == _policies(NEXT)
