"""In offline mode, a restarted inline engine gets the backup first, and then the newest state.

The engine comes back empty. The client loads its backup, which can be older than what the server
has, and fetches policy and data from the server. The backup replaces all data in the engine, so the
fetch has to come after it. Until the engine is refilled, the client does not replace the backup.

The engine here is a small HTTP server that answers as OPA does, that a request can crash, and
whose policy writes a test can hold. The OPAL server answers the policy and data requests, and
refuses the pub/sub connections: the client fetches from it only after a restart.
"""

import asyncio
import contextlib
import fcntl
import json
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.engine.options import OpaServerOptions
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.keyless_start import free_port
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import wait_none

FAKE_OPA = """#!{python}
import fcntl, json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOLD = {hold!r}
[addr] = [arg for arg in sys.argv if arg.startswith("--addr=")]
policies, data, written, imports = {{}}, {{}}, [], []


class Handler(BaseHTTPRequestHandler):
    def answer(self, status, body=None):
        content = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def body(self):
        return self.rfile.read(int(self.headers["Content-Length"])).decode()

    def do_GET(self):
        if self.path == "/crash":
            os._exit(2)
        elif self.path == "/v1/policies":
            listed = [{{"id": name, "raw": raw}} for name, raw in policies.items()]
            self.answer(200, {{"result": listed}})
        elif self.path == "/v1/data":
            self.answer(200, {{"result": data}})
        elif self.path == "/written":
            self.answer(200, {{"result": written}})
        elif self.path == "/imports":
            self.answer(200, {{"result": imports}})
        else:
            self.answer(200, {{}})

    def do_PUT(self):
        content = self.body()
        name = self.path.removeprefix("/v1/policies/")
        if name != self.path:
            for held in [HOLD] if name == {health_policy!r} else [HOLD, HOLD + ".backup"]:
                with open(held, "a") as hold:
                    fcntl.flock(hold, fcntl.LOCK_SH)  # waits while the test holds these writes
            if name in os.environ.get("REFUSED_POLICY", "").split():
                self.answer(500)
                return
            policies[name] = content
            written.append([name, content])
            self.answer(200, {{}})
            return
        if self.path.rstrip("/") == "/v1/data":
            data.clear()
            data.update(json.loads(content))
            imports.append(dict(data))
        else:
            data[self.path.removeprefix("/v1/data/")] = json.loads(content)
        self.answer(204)

    def do_DELETE(self):
        policies.pop(self.path.removeprefix("/v1/policies/"), None)
        self.answer(200, {{}})

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("127.0.0.1", int(addr.rpartition(":")[2])), Handler).serve_forever()
"""

OLD = {
    "policies": {f"rbac{number}.rego": f"package rbac{number}" for number in range(5)},
    "data": {"users": {"alice": "admin"}},
}
NEW_POLICIES = {"rbac0.rego": "package rbac0\n\nallow := false"}
NEW_DATA = {"users": {"alice": "viewer"}}
HEALTH_POLICY = opal_client_config.OPA_HEALTH_CHECK_POLICY_PATH


def _ready_rule(health_policy: str) -> bool:
    """What the rule ``ready`` of this health check policy says."""
    [answer] = re.findall(r"^default ready = (true|false)$", health_policy, re.MULTILINE)
    return bool(answer == "true")


@dataclass
class _Engine:
    """The fake OPA, as anyone who queries it sees it."""

    url: str
    hold: Path

    @contextlib.contextmanager
    def policy_writes_held(self) -> Generator[None]:
        """Each policy write that the engine gets waits until the block ends."""
        with self.hold.open("a") as hold:
            fcntl.flock(hold, fcntl.LOCK_EX)
            yield

    @contextlib.contextmanager
    def backup_policies_held(self) -> Generator[None]:
        """As policy_writes_held, except that the engine takes the health check policy."""
        with self.hold.with_name(f"{self.hold.name}.backup").open("a") as hold:
            fcntl.flock(hold, fcntl.LOCK_EX)
            yield

    async def _get(self, path: str) -> dict[str, Any]:
        async with aiohttp.ClientSession() as session, session.get(f"{self.url}{path}") as answer:
            body: dict[str, Any] = await answer.json()
            return body

    async def policies(self) -> dict[str, str]:
        listed = (await self._get("/v1/policies"))["result"]
        return {policy["id"]: policy["raw"] for policy in listed}

    async def data(self) -> dict[str, Any]:
        result: dict[str, Any] = (await self._get("/v1/data"))["result"]
        return result

    async def written_policies(self) -> list[tuple[str, str]]:
        """The policies written since it started, in order."""
        return [(name, raw) for name, raw in (await self._get("/written"))["result"]]

    async def says_ready(self) -> bool:
        """Whether it has the health check policy, and the rule ``ready`` in it is true."""
        health_policy = (await self.policies()).get(HEALTH_POLICY)
        return health_policy is not None and _ready_rule(health_policy)

    async def got_a_backup(self) -> bool:
        """Whether a backup was loaded since the engine started: only that replaces all data."""
        return bool((await self._get("/imports"))["result"])

    async def crash(self) -> None:
        with contextlib.suppress(aiohttp.ClientConnectionError):
            await self._get("/crash")


async def _until(condition: Callable[[], Awaitable[bool]]) -> None:
    """Waits until ``condition`` holds; an engine that does not answer does not hold it."""
    async with asyncio.timeout(30):
        while True:
            with contextlib.suppress(aiohttp.ClientConnectionError):
                if await condition():
                    return
            await asyncio.sleep(0.1)


_SERVER_ANSWERS = web.AppKey("server_answers", asyncio.Event)


async def _policy(request: web.Request) -> web.Response:
    await request.app[_SERVER_ANSWERS].wait()
    modules = [
        {"path": path, "package_name": "rbac0", "rego": rego} for path, rego in NEW_POLICIES.items()
    ]
    return web.json_response(
        {
            "manifest": list(NEW_POLICIES),
            "hash": "b" * 40,
            "data_modules": [],
            "policy_modules": modules,
        }
    )


async def _data_config(_request: web.Request) -> web.Response:
    entry = {"url": "", "dst_path": "/users", "data": NEW_DATA["users"], "topics": ["policy_data"]}
    return web.json_response({"entries": [entry]})


@pytest_asyncio.fixture
async def opal_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Event]:
    """Answers the policy requests while the event is set, as it is at first."""
    app = web.Application()
    app[_SERVER_ANSWERS] = answers = asyncio.Event()
    answers.set()
    app.router.add_get("/policy", _policy)
    app.router.add_get("/data/config", _data_config)
    async with TestServer(app) as server:
        url = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr(opal_client_config, "SERVER_URL", url)
        monkeypatch.setattr(opal_client_config, "SERVER_PUBSUB_URL", "ws://127.0.0.1:1/ws")
        monkeypatch.setattr(
            opal_client_config, "DEFAULT_DATA_SOURCES_CONFIG_URL", f"{url}/data/config"
        )
        yield answers
        answers.set()


@pytest.fixture
def backup(tmp_path: Path) -> Path:
    path = tmp_path / "backup" / "opa.json"
    path.parent.mkdir()
    path.write_text(json.dumps(OLD))
    return path


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Engine:
    script = tmp_path / "opa"
    hold = tmp_path / "hold"
    script.write_text(
        FAKE_OPA.format(python=sys.executable, hold=str(hold), health_policy=HEALTH_POLICY)
    )
    script.chmod(0o700)
    url = f"http://127.0.0.1:{free_port()}"
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_EXEC_PATH", str(script))
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", url)
    return _Engine(url, hold)


def _offline_client(engine: _Engine, backup: Path) -> OpalClient:
    return OpalClient(
        policy_store=OpaClient(
            cache_policy_data=True,
            policy_updater_enabled=opal_client_config.POLICY_UPDATER_ENABLED,
            data_updater_enabled=opal_client_config.DATA_UPDATER_ENABLED,
        ),
        inline_opa_enabled=True,
        inline_opa_options=OpaServerOptions(addr=engine.url.removeprefix("http://")),
        offline_mode_enabled=True,
        store_backup_path=str(backup),
    )


@pytest.fixture
def health_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", True)


@pytest_asyncio.fixture
async def client(
    opal_server: asyncio.Event,  # noqa: ARG001  # the server the client's settings name
    engine: _Engine,
    backup: Path,
) -> AsyncIterator[OpalClient]:
    """A client in offline mode whose engine is up and holds the backup."""
    client = _offline_client(engine, backup)
    running = asyncio.create_task(client.start_client_background_tasks())

    async def holds_the_backup() -> bool:
        policies = await engine.policies()
        policies.pop(HEALTH_POLICY, None)
        return await engine.data() == OLD["data"] and policies == OLD["policies"]

    await _until(holds_the_backup)
    yield client
    await client.stop_client_background_tasks()
    running.cancel()


async def _wait_for_the_servers_state(engine: _Engine) -> None:
    """Waits until the engine holds the server's policy and data."""

    async def refilled() -> bool:
        return (await engine.policies(), await engine.data()) == (NEW_POLICIES, NEW_DATA)

    await _until(refilled)


@pytest.mark.usefixtures("client")
@pytest.mark.asyncio
async def test_after_a_restart_the_servers_policy_and_data_replace_the_backups(
    engine: _Engine,
) -> None:
    await engine.crash()
    # All of the backup goes in before anything is fetched, so nothing of it comes after that
    await _until(engine.got_a_backup)
    await _wait_for_the_servers_state(engine)


@pytest.mark.asyncio
async def test_a_stop_during_a_commit_backs_up_the_whole_commit(
    client: OpalClient, engine: _Engine, backup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine is stopped last, so that it takes the commit and is exported with it."""
    # The stop waits for the commit for as long as the test holds it.
    monkeypatch.setattr("opal_client.client._LONGEST_LAST_WRITES_SECONDS", 3600)
    policy_updater = client.policy_updater or None
    assert policy_updater is not None

    async def is_written() -> bool:
        return policy_updater.has_half_stored_bundle

    with engine.policy_writes_held():
        await policy_updater.trigger_update_policy(force_full_update=True)
        await _until(is_written)
        updates = policy_updater._policy_update_task
        assert updates is not None
        stopping = asyncio.create_task(client.stop_client_background_tasks())

        async def the_stop_waits_for_it() -> bool:
            return updates.cancelling() > 0

        await _until(the_stop_waits_for_it)
    async with asyncio.timeout(30):
        await stopping

    assert json.loads(backup.read_text()) == {"policies": NEW_POLICIES, "data": OLD["data"]}  # noqa: ASYNC240  # a small local file


@pytest.mark.usefixtures("client")
@pytest.mark.asyncio
async def test_a_backup_that_cannot_be_loaded_does_not_stop_the_refetch(
    engine: _Engine, backup: Path
) -> None:
    backup.write_text("{")  # noqa: ASYNC240  # a small local file

    await engine.crash()
    await _wait_for_the_servers_state(engine)


@pytest.mark.asyncio
async def test_a_backup_taken_before_the_engine_is_refilled_keeps_the_last_one(
    client: OpalClient, engine: _Engine, backup: Path
) -> None:
    async def up_and_empty() -> bool:
        return await engine.policies() == {}

    with engine.policy_writes_held():
        await engine.crash()
        await _until(up_and_empty)
        await client.backup_store()
        kept = json.loads(backup.read_text())  # noqa: ASYNC240  # a small local file
    await _wait_for_the_servers_state(engine)
    await client.backup_store()

    assert kept == OLD
    assert json.loads(backup.read_text()) == {  # noqa: ASYNC240  # a small local file
        "policies": NEW_POLICIES,
        "data": NEW_DATA,
    }


@pytest.mark.usefixtures("opal_server")
@pytest.mark.asyncio
async def test_a_client_stopped_while_it_loads_the_backup_keeps_it(
    engine: _Engine, backup: Path
) -> None:
    client = _offline_client(engine, backup)

    with engine.policy_writes_held():
        async with client.app.router.lifespan_context(client.app):
            await _until(engine.got_a_backup)  # its data is in, and its policies wait

    assert json.loads(backup.read_text()) == OLD  # noqa: ASYNC240  # a small local file


@pytest.mark.usefixtures("opal_server")
@pytest.mark.asyncio
async def test_an_engine_that_never_got_a_policy_is_not_backed_up(
    engine: _Engine, backup: Path
) -> None:
    """The next start would take an empty backup for a policy, and say that it is ready."""
    backup.unlink()  # noqa: ASYNC240  # a small local file
    client = _offline_client(engine, backup)

    async def up() -> bool:
        return await engine.policies() == {}

    async with client.app.router.lifespan_context(client.app):
        await _until(up)

    assert not backup.exists()  # noqa: ASYNC240  # a small local file


@pytest.mark.asyncio
async def test_a_restarted_engine_that_has_no_policy_back_yet_is_not_ready(
    client: OpalClient, opal_server: asyncio.Event, engine: _Engine, backup: Path
) -> None:
    """/healthy still answers 200: a liveness probe would otherwise restart the client for good."""

    async def up_and_empty() -> bool:
        return await engine.policies() == {}

    async def ready() -> bool:
        return (await api.get("/ready")).status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://opal-client"
    ) as api:
        assert await ready()
        opal_server.clear()
        backup.write_text("{")  # noqa: ASYNC240  # a small local file
        await engine.crash()
        await _until(up_and_empty)
        assert not await ready()
        assert (await api.get("/healthy")).status_code == 200

        opal_server.set()
        await _until(ready)
        assert await engine.policies() == NEW_POLICIES
        assert await engine.data() == NEW_DATA


@pytest.mark.usefixtures("health_policy", "client")
@pytest.mark.asyncio
async def test_a_restarted_engine_says_that_it_is_not_ready_before_it_gets_anything_else(
    engine: _Engine,
) -> None:
    """Without the rule, OPA answers 200 to a query of it, which a probe can take for ready."""
    await _until(engine.says_ready)  # so that no write is under way, to be repeated later
    await engine.crash()
    await _until(engine.says_ready)

    name, health_policy = (await engine.written_policies())[0]
    assert name == HEALTH_POLICY
    assert not _ready_rule(health_policy)


@pytest.mark.usefixtures("health_policy")
@pytest.mark.asyncio
async def test_with_the_backup_in_the_engine_its_ready_rule_agrees_with_ready(
    client: OpalClient, opal_server: asyncio.Event, engine: _Engine
) -> None:
    """After the client's start and after a restart of the engine, while the server is away."""

    async def ready() -> bool:
        return (await api.get("/ready")).status_code == 200

    opal_server.clear()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://opal-client"
    ) as api:
        await _until(engine.says_ready)
        await _until(ready)

        await engine.crash()
        await _until(engine.says_ready)
        await _until(ready)

    before_it_was_ready = {}
    for name, raw in await engine.written_policies():
        if name == HEALTH_POLICY and _ready_rule(raw):
            break
        before_it_was_ready[name] = raw
    assert OLD["policies"].items() <= before_it_was_ready.items()


@pytest_asyncio.fixture
async def client_without_updates(
    health_policy: None,  # noqa: ARG001  # a setting the client reads
    engine: _Engine,
    backup: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> OpalClient:
    """A client in offline mode, not started, that serves the backup and nothing else."""
    monkeypatch.setattr(opal_client_config, "POLICY_UPDATER_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_ENABLED", False)
    return _offline_client(engine, backup)


async def _says_ready(client: OpalClient, engine: _Engine) -> tuple[bool, bool]:
    """Whether /ready answers 200, and what the engine's own rule says."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://opal-client"
    ) as api:
        return (await api.get("/ready")).status_code == 200, await engine.says_ready()


@pytest.mark.asyncio
async def test_with_all_updates_off_the_client_is_ready_once_the_backup_is_loaded(
    client_without_updates: OpalClient, engine: _Engine
) -> None:
    """After the client's start and after a restart of the engine."""
    client = client_without_updates

    with engine.backup_policies_held():
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(client.app.router.lifespan_context(client.app))
            await _until(engine.got_a_backup)  # its data is in, and its policies wait
            assert await _says_ready(client, engine) == (False, False)
            running = stack.pop_all()
    async with running:
        await _until(engine.says_ready)
        assert await _says_ready(client, engine) == (True, True)

        with engine.backup_policies_held():
            await engine.crash()
            await _until(engine.got_a_backup)
            assert await _says_ready(client, engine) == (False, False)
        await _until(engine.says_ready)
        assert await _says_ready(client, engine) == (True, True)
        assert OLD["policies"].items() <= (await engine.policies()).items()


@pytest.mark.asyncio
async def test_with_all_updates_off_and_no_backup_the_client_is_ready(
    client_without_updates: OpalClient, engine: _Engine, tmp_path: Path
) -> None:
    """Nothing is to come then: the engine may have its policies from elsewhere."""
    client = client_without_updates
    client.store_backup_path = str(tmp_path / "none" / "opa.json")

    async with client.app.router.lifespan_context(client.app):
        await _until(engine.says_ready)
        assert await _says_ready(client, engine) == (True, True)


@pytest.mark.parametrize("data_updates", [False, True], ids=["data off", "data on"])
@pytest.mark.asyncio
async def test_without_policy_updates_a_backup_that_cannot_be_loaded_leaves_the_data_to_wait_for(
    engine: _Engine, backup: Path, monkeypatch: pytest.MonkeyPatch, *, data_updates: bool
) -> None:
    """With data updates off too, nothing fills the engine, so the client is never ready."""
    monkeypatch.setattr(opal_client_config, "POLICY_UPDATER_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_ENABLED", data_updates)
    backup.write_text("{")  # noqa: ASYNC240  # a small local file
    client = _offline_client(engine, backup)

    assert not await client.load_store_from_backup()
    assert not await client._answers_ready()

    saved = StoreTransaction(
        id="1", actions=["set"], transaction_type=TransactionType.data, success=True
    )
    await client.policy_store.log_transaction(saved)
    assert await client._answers_ready() is data_updates


@pytest.mark.usefixtures("health_policy", "client")
@pytest.mark.asyncio
async def test_a_health_policy_the_restarted_engine_does_not_take_does_not_stop_the_refill(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(OpaClient._write_transaction_state.retry, "wait", wait_none())
    monkeypatch.setattr(OpaClient.init_healthcheck_policy.retry, "wait", wait_none())
    monkeypatch.setenv("REFUSED_POLICY", HEALTH_POLICY)

    with capture_logs() as logs:
        await engine.crash()
        await _wait_for_the_servers_state(engine)

    assert "Could not write the health check policy after the policy engine" in logs.combined
