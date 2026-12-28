"""Stopping the client, or only its updaters, ends all that they started.

A stop can come while the client still starts, when the updaters were stopped before, as by turning
the server connection off, or after the connection to the server failed for good. The server here is
not reachable, so the pub/sub clients keep trying to connect, except in the test of an app that
starts again.
"""

import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from loguru import logger
from opal_client.callbacks.register import CallbacksRegister
from opal_client.client import _LONGEST_LAST_WRITES_SECONDS, OpalClient
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.engine.runner import _LONGEST_STOP_SECONDS
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.data import DataUpdateReport
from opal_common.tests.keyless_start import free_port

if TYPE_CHECKING:
    from aiofiles.threadpool.text import AsyncTextIOWrapper

START_SH = Path(__file__).resolve().parents[4] / "scripts" / "start.sh"
STUCK = 30
NO_SERVER = "ws://127.0.0.1:1/ws"


class _Store(MockPolicyStoreClient):
    """A store that can hold the start of its liveness probe, or the load of the backup."""

    def __init__(self) -> None:
        super().__init__()
        self.holds = ""
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.probes = False

    async def _hold(self, step: str) -> None:
        if self.holds == step:
            self.held.set()
            await self.release.wait()

    @override
    async def start_liveness_probe(self) -> None:
        await self._hold("probe")
        self.probes = True

    @override
    async def stop_liveness_probe(self) -> None:
        self.probes = False

    @override
    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        await self._hold("load")


def _updater(
    kind: type[PolicyUpdater | DataUpdater], register: CallbacksRegister | None = None
) -> PolicyUpdater | DataUpdater:
    return kind(
        token="client-token",
        pubsub_url=NO_SERVER,
        policy_store=MockPolicyStoreClient(),
        callbacks_register=register,
    )


def _policy_updater(client: OpalClient) -> PolicyUpdater:
    policy_updater = client.policy_updater or None
    assert policy_updater is not None
    return policy_updater


def _runs_nothing(client: OpalClient) -> bool:
    policy_updater, data_updater = _policy_updater(client), client.data_updater or None
    assert data_updater is not None
    return (
        policy_updater._subscriber_task is None
        and policy_updater._policy_update_task is None
        and data_updater._subscriber_task is None
        and not client._background_tasks
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> OpalClient:
    monkeypatch.setattr(opal_client_config, "SERVER_PUBSUB_URL", NO_SERVER)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_ENABLED", False)
    return OpalClient(policy_store=_Store())


def test_a_stop_ends_before_gunicorn_kills_the_client() -> None:
    """The image's gunicorn kills a worker that takes longer, and the engine would run on."""
    [graceful_timeout] = re.findall(r"GUNICORN_GRACEFUL_TIMEOUT:-(\d+)", START_SH.read_text())

    longest_stop = _LONGEST_LAST_WRITES_SECONDS + _LONGEST_STOP_SECONDS
    assert longest_stop <= int(graceful_timeout) - 2


@pytest.mark.asyncio
async def test_a_stop_while_the_client_waits_to_start_ends_the_start(
    client: OpalClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_startup_wait", asyncio.Event().wait)

    async with client.app.router.lifespan_context(client.app):
        assert client._background_tasks

    assert _runs_nothing(client)


@pytest.mark.parametrize("held_step", ["probe", "load"])
@pytest.mark.asyncio
async def test_a_stop_before_the_updaters_start_keeps_them_from_starting(
    client: OpalClient, tmp_path: Path, held_step: str
) -> None:
    """With an inline engine, its runner runs this step, in a task that the stop does not end."""
    backup = tmp_path / "backup.json"
    backup.write_text("{}")
    client.offline_mode_enabled = True
    client.store_backup_path = str(backup)
    store = client.policy_store
    assert isinstance(store, _Store)
    store.holds = held_step
    starting = asyncio.create_task(client.launch_policy_store_dependent_tasks())
    async with asyncio.timeout(STUCK):
        await store.held.wait()

        await client.stop_client_background_tasks()
        store.release.set()
        await asyncio.wait({starting})

    assert not store.probes
    assert _runs_nothing(client)


@asynccontextmanager
async def _server(port: int) -> AsyncGenerator[asyncio.Queue[str]]:
    """An OPAL server without policy and data, and the paths it is asked for."""
    asked: asyncio.Queue[str] = asyncio.Queue()

    async def pubsub(request: web.Request) -> web.WebSocketResponse:
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        async for message in websocket:
            if call := message.json().get("request"):
                answer = {"call_id": call["call_id"], "result": True, "result_type": "bool"}
                await websocket.send_json({"response": answer})
        return websocket

    async def policy(request: web.Request) -> web.Response:
        asked.put_nowait(request.path)
        return web.json_response(
            {"manifest": [], "hash": "b" * 40, "data_modules": [], "policy_modules": []}
        )

    async def data_config(request: web.Request) -> web.Response:
        asked.put_nowait(request.path)
        return web.json_response({"entries": []})

    app = web.Application()
    app.router.add_get("/ws", pubsub)
    app.router.add_get("/policy", policy)
    app.router.add_get("/data/config", data_config)
    async with TestServer(app, port=port):
        yield asked


def test_an_app_that_starts_again_loads_policy_and_data_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In an event loop of its own each time, as Starlette's TestClient runs the app.

    Nothing logs an ERROR. One raises where it is logged, which ends an updater that would log it
    again and again without a pause.
    """
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(opal_client_config, "SERVER_URL", url)
    monkeypatch.setattr(opal_client_config, "SERVER_PUBSUB_URL", f"ws://127.0.0.1:{port}/ws")
    monkeypatch.setattr(opal_client_config, "DEFAULT_DATA_SOURCES_CONFIG_URL", f"{url}/data/config")
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_ENABLED", False)
    client = OpalClient(policy_store=MockPolicyStoreClient())

    def fail(message: str) -> None:
        raise AssertionError(message)

    async def start_and_stop() -> None:
        missing = {"/policy", "/data/config"}
        async with (
            _server(port) as asked,
            asyncio.timeout(STUCK),
            client.app.router.lifespan_context(client.app),
        ):
            while missing:
                missing.discard(await asked.get())
        assert _runs_nothing(client)

    sink = logger.add(fail, level="ERROR", catch=False)
    try:
        for _ in range(2):
            asyncio.run(start_and_stop())
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
async def test_the_connection_turned_off_while_it_is_turned_on_stops_the_updaters(
    client: OpalClient,
) -> None:
    client.opal_server_connectivity_disabled = True
    policy_updater = _policy_updater(client)
    async with asyncio.timeout(STUCK):
        await client.enable_opal_server_connectivity()
        while policy_updater._client is None:  # noqa: ASYNC110  # the updater sets no event
            await asyncio.sleep(0.005)

        await client.disable_opal_server_connectivity()
        assert _runs_nothing(client)

        await client.stop_client_background_tasks()
    assert _runs_nothing(client)


@pytest.mark.parametrize("kind", [PolicyUpdater, DataUpdater])
@pytest.mark.asyncio
async def test_a_subscriber_that_failed_does_not_cut_the_stop_short(
    monkeypatch: pytest.MonkeyPatch, kind: type[PolicyUpdater | DataUpdater]
) -> None:
    updater = _updater(kind)

    async def failing() -> None:
        msg = "the server cannot be used"
        raise RuntimeError(msg)

    monkeypatch.setattr(updater, "_subscriber", failing)
    await updater.start()
    with pytest.raises(RuntimeError, match="cannot be used"):
        await updater.wait_until_done()

    await updater.stop()

    assert updater._subscriber_task is None
    assert not updater._tasks._running
    if isinstance(updater, PolicyUpdater):
        assert updater._policy_update_task is None


@pytest_asyncio.fixture
async def receiver() -> AsyncIterator[tuple[str, list[dict[str, Any]]]]:
    """The url of a callback receiver, and the reports it got."""
    reports: list[dict[str, Any]] = []

    async def receive(request: web.Request) -> web.Response:
        reports.append(await request.json())
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/report", receive)
    async with TestServer(app) as server:
        yield str(server.make_url("/report")), reports


@pytest.mark.parametrize("kind", [PolicyUpdater, DataUpdater])
@pytest.mark.asyncio
async def test_a_stop_waits_for_the_reports_that_are_sent(
    kind: type[PolicyUpdater | DataUpdater],
    receiver: tuple[str, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, reports = receiver
    updater = _updater(kind, CallbacksRegister([url]))
    preparing, release, shutting_down = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def user_data(_report: DataUpdateReport) -> dict[str, Any]:
        preparing.set()
        await release.wait()
        return {}

    shutdown = updater._tasks.shutdown

    async def shutdown_seen(*, force: bool = False) -> None:
        shutting_down.set()
        await shutdown(force=force)

    monkeypatch.setattr(updater._tasks, "shutdown", shutdown_seen)
    monkeypatch.setattr("opal_client.data.updater._STOP_SECONDS", 3600)
    updater.callbacks_reporter.set_user_data_handler(user_data)
    await updater.callbacks_reporter.start()
    updater._tasks.add_task(
        updater.callbacks_reporter.report_update_results(
            DataUpdateReport(policy_hash="b" * 40, reports=[])
        )
    )
    async with asyncio.timeout(STUCK):
        await preparing.wait()
        stop = asyncio.create_task(updater.stop())
        await shutting_down.wait()
        release.set()
        await stop

    assert [report["policy_hash"] for report in reports] == ["b" * 40]
