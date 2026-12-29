import asyncio
import json
import logging
import multiprocessing
import os
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from multiprocessing import Event, Process
from multiprocessing.synchronize import Event as EventType
from typing import Any
from unittest.mock import AsyncMock
from weakref import WeakKeyDictionary

import pytest
import uvicorn
from aiohttp import ClientSession
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_rpc import RpcChannel, rpc_channel
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from opal_client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data.rpc import TenantAwareRpcEventClientMethods
from opal_client.data.updater import DataSourceEntry, DataUpdate, DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.policy_store_client_factory import (
    PolicyStoreClientFactory,
)
from opal_client.policy_store.schemas import PolicyStoreTypes
from opal_common.config import opal_common_config
from opal_common.schemas.data import (
    DataSourceConfig,
    DataUpdateReport,
    ServerDataSourceConfig,
    UpdateCallback,
)
from opal_common.schemas.store import JSONPatchAction
from opal_common.tests.keyless_start import free_port
from opal_common.tests.test_utils import wait_for_server
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from pydantic_core import to_jsonable_python

logger = logging.getLogger(__name__)

# Above the sum of the 30-second waits of any test here (two for the server's start, one for the
# subscription, and one for each of two updates), so that a wait that runs out fails its test
# before pytest-timeout ends the whole run.
pytestmark = pytest.mark.timeout(180)

# A port of its own, so that another run's server cannot answer this one's.
# Kept in the environment so that the server process, which imports this module
# again (multiprocessing may spawn), uses the same one.
PORT = int(
    os.environ.get("PORT") or os.environ.setdefault("OPAL_DATA_UPDATER_TEST_PORT", str(free_port()))
)
UPDATES_URL = f"ws://localhost:{PORT}/ws"
DATA_ROUTE = "/fetchable_data"
DATA_URL = f"http://localhost:{PORT}{DATA_ROUTE}"
DATA_CONFIG_URL = f"http://localhost:{PORT}{opal_server_config.DATA_CONFIG_ROUTE}"
DATA_TOPICS = ["policy_data"]
TEST_DATA = {"hello": "world"}

DATA_UPDATE_CALLBACK_ROUTE = "/data/callback_report_for_test"
DATA_UPDATE_CALLBACK_URL = f"http://localhost:{PORT}{DATA_UPDATE_CALLBACK_ROUTE}"

CHECK_DATA_UPDATE_CALLBACK_ROUTE = "/callback_count"
CHECK_DATA_UPDATE_CALLBACK_URL = f"http://localhost:{PORT}{CHECK_DATA_UPDATE_CALLBACK_ROUTE}"

DATA_SOURCES_CONFIG = ServerDataSourceConfig(
    config=DataSourceConfig(entries=[{"url": DATA_URL, "topics": DATA_TOPICS}])
)
DATA_UPDATE_ROUTE = f"http://localhost:{PORT}/data/config"

PATCH_DATA_UPDATE = [JSONPatchAction(op="add", path="/", value=TEST_DATA)]

FETCHED_ENTRIES = [DataSourceEntry(url=DATA_URL, topics=DATA_TOPICS)]
PATCH_ENTRIES = [
    DataSourceEntry(
        url="",
        data=PATCH_DATA_UPDATE,
        dst_path="/",
        save_method="PATCH",
        topics=DATA_TOPICS,
    )
]

CLIENT_STORE_ROUTE = "/check_store"


def setup_server(event: EventType) -> None:
    # Server without git watcher and with a test specific url for data, and without broadcasting
    server = OpalServer(
        init_policy_watcher=False,
        data_sources_config=DATA_SOURCES_CONFIG,
        enable_jwks_endpoint=False,
    )
    server_app = server.app

    callbacks = []

    # add a url to fetch data from
    @server_app.get(DATA_ROUTE, response_model=None)
    def fetchable_data() -> dict[str, str]:
        return TEST_DATA

    # route to report completion to
    @server_app.post(DATA_UPDATE_CALLBACK_ROUTE)
    def callback(report: DataUpdateReport) -> str:
        if len(callbacks) == 1:
            assert report.reports[0].hash == DataUpdater.calc_hash(PATCH_DATA_UPDATE)
        else:
            assert report.reports[0].hash == DataUpdater.calc_hash(TEST_DATA)
        callbacks.append(report)
        return "OKAY"

    # route to report completion to
    @server_app.get(CHECK_DATA_UPDATE_CALLBACK_ROUTE)
    def check() -> int:
        return len(callbacks)

    # The server starts its tasks in a lifespan, and FastAPI runs no startup event handler
    # beside one: signal from inside the server's own lifespan, once it has started.
    server_lifespan = server_app.router.lifespan_context

    @asynccontextmanager
    async def lifespan_then_signal(app: FastAPI) -> AsyncGenerator[None]:
        async with server_lifespan(app):
            event.set()
            yield

    server_app.router.lifespan_context = lifespan_then_signal

    uvicorn.run(server_app, port=PORT)


def setup_client(event: EventType, port: int) -> None:
    # the server, which serves the data, is on localhost
    opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES = True
    # a fetch from the server gets 30 seconds, not the default 10
    opal_common_config.FETCHING_CALLBACK_TIMEOUT = 30
    # config to use mock OPA
    policy_store = PolicyStoreClientFactory.create(store_type=PolicyStoreTypes.MOCK)
    data_updater = DataUpdater(
        pubsub_url=UPDATES_URL,
        data_sources_config_url=DATA_CONFIG_URL,
        policy_store=policy_store,
        fetch_on_connect=True,
        data_topics=DATA_TOPICS,
    )
    client = OpalClient(
        policy_store_type=PolicyStoreTypes.MOCK,
        policy_store=policy_store,
        data_updater=data_updater,
        policy_updater=False,
    )

    # route to read what the store holds
    @client.app.get(CLIENT_STORE_ROUTE, response_model=None)
    async def get_store_data() -> object:
        store = client.policy_store
        assert isinstance(store, MockPolicyStoreClient)
        return await store.get_data()

    async def startup_event() -> None:
        store = client.policy_store
        assert isinstance(store, MockPolicyStoreClient)
        await store.wait_for_data()
        # signal the client holds data
        event.set()

    client.app.router.add_event_handler("startup", startup_event)

    uvicorn.run(client.app, port=port)


@pytest.fixture(autouse=True)
def allow_local_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test server, which serves the data, is on localhost."""
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)


@pytest.fixture(autouse=True)
def fetch_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fetch from the test server, and a report to it, get 30 seconds, not the default 10.

    They end at once; the wait only turns one that never ends into a failure.
    """
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 30)


@pytest.fixture(scope="module")
def server() -> Iterator[EventType]:
    event = Event()
    # Run the server as a separate process
    proc = Process(target=setup_server, args=(event,), daemon=True)
    proc.start()
    assert event.wait(30)
    # the startup event fires before uvicorn binds: wait for the port itself
    wait_for_server(PORT, timeout=30)
    yield event
    proc.kill()  # Cleanup after test


@pytest.fixture(scope="module")
def client_store_url(request: pytest.FixtureRequest) -> Iterator[str]:
    """Runs a full OpalClient app as a separate process, with ``server`` running.

    Yields the url of its store route once its store holds data.
    """
    request.getfixturevalue("server")
    port = free_port()
    event = Event()
    proc = Process(target=setup_client, args=(event, port), daemon=True)
    proc.start()
    try:
        assert event.wait(30), "the client's store got no data"
        wait_for_server(port, timeout=30)
        yield f"http://localhost:{port}{CLIENT_STORE_ROUTE}"
    finally:
        # also when the store got no data: the client still waits for it, and
        # the test process would wait for the client when it exits
        proc.kill()


async def _wait_until_subscribed(updater: DataUpdater) -> None:
    """Waits until the updater's pub/sub client has subscribed.

    So that an update published next reaches it.
    """
    async with asyncio.timeout(30):
        while updater._client is None:  # noqa: ASYNC110  # the updater has no event for its client
            await asyncio.sleep(0.05)
        await updater._client.wait_until_ready()


async def _wait_for_data(policy_store: MockPolicyStoreClient) -> None:
    """Waits for the next write to the mock store, then clears its event.

    So that the following wait waits for the following write.
    """
    await policy_store.wait_for_data()
    policy_store.has_data_event.clear()


async def _callback_count() -> int:
    async with ClientSession() as session:
        res = await session.get(CHECK_DATA_UPDATE_CALLBACK_URL)
        count = await res.json()
        assert isinstance(count, int)
        return count


def trigger_update(entries: list[DataSourceEntry]) -> None:
    """Publishes a data update of ``entries`` whose callback is the server's report route."""

    async def run() -> None:
        callback = UpdateCallback(callbacks=[DATA_UPDATE_CALLBACK_URL])
        update = DataUpdate(reason="Test", entries=entries, callback=callback)
        async with PubSubClient(
            server_uri=UPDATES_URL,
            methods_class=TenantAwareRpcEventClientMethods,
            additional_headers=[get_authorization_header(opal_client_config.CLIENT_TOKEN)],
        ) as client:
            # Channel must be ready before we can publish on it
            await asyncio.wait_for(client.wait_until_ready(), 30)
            logger.info("Publishing data event")
            await client.publish(DATA_TOPICS, data=update)

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed_results", "result_type"),
    [
        pytest.param(False, "str", id="a-server-before-0.10.1"),
        pytest.param(True, "Any", id="a-server-of-0.10.1"),
    ],
)
async def test_the_client_acknowledges_an_event_with_a_text_result(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    typed_results: bool,
    result_type: str,
) -> None:
    """The frame the client answers each event with is part of the protocol with the server.

    The RPC library makes its result and result_type from notify's return annotation, and from
    whether the server asks for typed results, which servers before 0.10.1 do not. Either way
    the result is the text "None", as from the library's own notify, and nothing is logged.
    """
    # The library warns once a process about a method's result: start as a new process.
    monkeypatch.setattr(rpc_channel, "_return_types", WeakKeyDictionary())
    caplog.set_level(logging.WARNING, logger="fastapi_ws_rpc")
    pubsub_client, socket = AsyncMock(), AsyncMock()
    channel = RpcChannel(
        TenantAwareRpcEventClientMethods(pubsub_client), JsonSerializingWebSocket(socket)
    )
    event = {"subscription": {"topic": "policy_data"}, "data": TEST_DATA}
    request = {
        "method": "notify",
        "arguments": event,
        "call_id": "event-1",
        "typed_results": typed_results,
    }

    await channel.on_message({"request": request})

    pubsub_client.trigger_topic.assert_awaited_once_with(topic="policy_data", data=TEST_DATA)
    ((frame,), _) = socket.send.await_args
    assert json.loads(frame) == {
        "request": None,
        "response": {"result": "None", "result_type": result_type, "call_id": "event-1"},
    }
    assert [r.getMessage() for r in caplog.records] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("server")
async def test_data_updater() -> None:
    """Disable auto-update on connect (fetch_on_connect=False).

    Connect to OPAL-server trigger a Data-update and check our policy store gets the update.
    """
    # config to use mock OPA
    policy_store = PolicyStoreClientFactory.create(store_type=PolicyStoreTypes.MOCK)
    assert isinstance(policy_store, MockPolicyStoreClient)
    updater = DataUpdater(
        pubsub_url=UPDATES_URL,
        policy_store=policy_store,
        fetch_on_connect=False,
        data_topics=DATA_TOPICS,
        should_send_reports=False,
    )
    # start the updater (terminate on exit)
    await updater.start()
    procs = []
    try:
        await _wait_until_subscribed(updater)
        for entries in (FETCHED_ENTRIES, PATCH_ENTRIES):
            proc = multiprocessing.Process(target=trigger_update, args=(entries,), daemon=True)
            procs.append(proc)
            proc.start()
            # wait until new data arrives into the store via the updater
            async with asyncio.timeout(30):
                await _wait_for_data(policy_store)
    # cleanup
    finally:
        await updater.stop()
        for proc in procs:
            proc.terminate()

    # test PATCH update event via API
    update = DataUpdate(
        reason="Test_Patch",
        entries=[
            DataSourceEntry(
                url="",
                data=PATCH_DATA_UPDATE,
                dst_path="/",
                topics=DATA_TOPICS,
                save_method="PATCH",
            )
        ],
        callback=UpdateCallback(callbacks=[]),
    )

    headers = {"content-type": "application/json"}
    async with ClientSession() as session:
        # trigger an update
        async with session.post(
            DATA_UPDATE_ROUTE,
            data=json.dumps(update, default=to_jsonable_python),
            headers=headers,
        ) as res:
            assert res.status == 200
        # value field is not specified for add operation should fail
        async with session.post(
            DATA_UPDATE_ROUTE,
            data=json.dumps(
                {
                    "reason": "Test_Patch",
                    "entries": [
                        {
                            "url": "",
                            "data": [{"op": "add", "path": "/"}],
                            "dst_path": "/",
                            "topics": DATA_TOPICS,
                            "save_method": "PATCH",
                        }
                    ],
                },
                default=to_jsonable_python,
            ),
            headers=headers,
        ) as res:
            assert res.status == 422, await res.text()


@pytest.mark.asyncio
@pytest.mark.usefixtures("server")
async def test_data_updater_with_report_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable auto-update on connect (fetch_on_connect=False).

    Connect to OPAL-server trigger a Data-update and check our policy store gets the update.
    """
    # config to use mock OPA
    policy_store = PolicyStoreClientFactory.create(store_type=PolicyStoreTypes.MOCK)
    assert isinstance(policy_store, MockPolicyStoreClient)
    updater = DataUpdater(
        pubsub_url=UPDATES_URL,
        policy_store=policy_store,
        fetch_on_connect=False,
        data_topics=DATA_TOPICS,
        should_send_reports=True,
    )
    reporter = updater.callbacks_reporter
    report = reporter.report_update_results
    reported: asyncio.Queue[None] = asyncio.Queue()

    async def report_then_tell(*args: Any, **kwargs: Any) -> None:
        await report(*args, **kwargs)
        reported.put_nowait(None)

    monkeypatch.setattr(reporter, "report_update_results", report_then_tell)
    # start the updater (terminate on exit)
    await updater.start()
    procs = []
    try:
        await _wait_until_subscribed(updater)
        for entries in (FETCHED_ENTRIES, PATCH_ENTRIES):
            count_before = await _callback_count()
            proc = multiprocessing.Process(target=trigger_update, args=(entries,), daemon=True)
            procs.append(proc)
            proc.start()
            # wait until new data arrives into the store via the updater, and its report is sent
            async with asyncio.timeout(30):
                await _wait_for_data(policy_store)
                await reported.get()
            # we get one callback per update
            assert await _callback_count() == count_before + 1
    # cleanup
    finally:
        await updater.stop()
        for proc in procs:
            proc.terminate()


@pytest.mark.asyncio
@pytest.mark.usefixtures("server")
async def test_client_get_initial_data() -> None:
    """Connect to OPAL-server and make sure data is fetched on-connect."""
    # config to use mock OPA
    policy_store = PolicyStoreClientFactory.create(store_type=PolicyStoreTypes.MOCK)
    assert isinstance(policy_store, MockPolicyStoreClient)
    updater = DataUpdater(
        pubsub_url=UPDATES_URL,
        data_sources_config_url=DATA_CONFIG_URL,
        policy_store=policy_store,
        fetch_on_connect=True,
        data_topics=DATA_TOPICS,
        should_send_reports=False,
    )
    # start the updater (terminate on exit)
    await updater.start()
    try:
        # wait until new data arrives into the store via the updater
        await asyncio.wait_for(policy_store.wait_for_data(), 30)
    # cleanup
    finally:
        await updater.stop()


@pytest.mark.asyncio
async def test_client_connect_to_server_data_updates(client_store_url: str) -> None:
    """A full OpalClient app starts its data updater in its startup event.

    It connects to a real OPAL-server and loads the server's data sources.
    """
    async with ClientSession() as session:
        res = await session.get(client_store_url)
        data = await res.json()
        assert len(data) > 0
