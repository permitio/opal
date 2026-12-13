import os
import sys

# Add parent path to use local src as package for tests
root_dir = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__), os.path.pardir, os.path.pardir, os.path.pardir
    )
)
sys.path.append(root_dir)

import asyncio
from multiprocessing import Process

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi_websocket_rpc import RpcMethodsBase, WebsocketRPCEndpoint
from opal_common.fetcher import FetchingEngine
from opal_common.fetcher.providers.fastapi_rpc_fetch_provider import (
    FastApiRpcFetchConfig,
    FastApiRpcFetchEvent,
    FastApiRpcFetchProvider,
)
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.tests.test_utils import wait_for_server

# Configurable
PORT = int(os.environ.get("PORT") or "9110")
BASE_URL = f"http://localhost:{PORT}"
DATA_ROUTE = f"/data"
AUTHORIZED_DATA_ROUTE = f"/data_authz"
SECRET_TOKEN = "fake-super-secret-token"
DATA_KEY = "Hello"
DATA_VALUE = "World"
DATA_SECRET_VALUE = "SecretWorld"
RPC_ROUTE = "/rpc"
RPC_URL = f"ws://localhost:{PORT}{RPC_ROUTE}"
RPC_DATA_PREFIX = "I AM DATA - HEAR ME ROAR"
RPC_SUFFIX = " - Magic!"


async def check_token_header(x_token: str = Header(None)):
    if x_token != SECRET_TOKEN:
        raise HTTPException(status_code=400, detail="X-Token header invalid")
    return None


class RpcData(RpcMethodsBase):
    async def get_data(self, suffix: str) -> str:
        return RPC_DATA_PREFIX + suffix


def setup_server():
    app = FastAPI()

    @app.get(DATA_ROUTE)
    def get_data():
        return {DATA_KEY: DATA_VALUE}

    @app.get(AUTHORIZED_DATA_ROUTE)
    def get_authorized_data(token=Depends(check_token_header)):
        return {DATA_KEY: DATA_SECRET_VALUE}

    WebsocketRPCEndpoint(RpcData()).register_route(app, RPC_ROUTE)

    uvicorn.run(app, port=PORT)


@pytest.fixture(scope="module")
def server():
    # Run the server as a separate process
    proc = Process(target=setup_server, args=(), daemon=True)
    proc.start()
    # The server process imports everything afresh (forkserver on Linux, spawn
    # on macOS), which can take a while on a busy runner.
    wait_for_server(PORT, timeout=30)
    yield proc
    proc.kill()  # Cleanup after test


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route, config, expected",
    [
        pytest.param(DATA_ROUTE, None, DATA_VALUE, id="simple"),
        pytest.param(
            AUTHORIZED_DATA_ROUTE,
            HttpFetcherConfig(headers={"X-TOKEN": SECRET_TOKEN}),
            DATA_SECRET_VALUE,
            id="authorized",
        ),
        # the config as it comes from "the wire": the engine parses the dict
        pytest.param(
            AUTHORIZED_DATA_ROUTE,
            {"headers": {"X-TOKEN": SECRET_TOKEN}},
            DATA_SECRET_VALUE,
            id="authorized-from-dict",
        ),
    ],
)
async def test_http_get(server, route, config, expected):
    """A queued URL is fetched, with its config's headers, and the callback
    gets the data."""
    got_data_event = asyncio.Event()
    async with FetchingEngine() as engine:

        async def callback(data):
            assert data[DATA_KEY] == expected
            got_data_event.set()

        await engine.queue_url(f"{BASE_URL}{route}", callback, config)
        await asyncio.wait_for(got_data_event.wait(), 5)
        assert got_data_event.is_set()


@pytest.mark.asyncio
async def test_simple_http_get_with_wait(server):
    """
    Simple http get - with 'queue_url_and_wait'
    """
    async with FetchingEngine() as engine:
        data = await engine.handle_url(f"{BASE_URL}{DATA_ROUTE}")
        assert data[DATA_KEY] == DATA_VALUE


@pytest.mark.asyncio
async def test_simple_rpc_fetch(server):
    """A queued RPC fetch event calls the method with its arguments, and the
    callback gets the result."""
    got_data_event = asyncio.Event()
    async with FetchingEngine() as engine:
        engine.register.register_fetcher(
            FastApiRpcFetchProvider.__name__, FastApiRpcFetchProvider
        )
        fetch_event = FastApiRpcFetchEvent(
            url=RPC_URL,
            config=FastApiRpcFetchConfig(
                rpc_method_name="get_data", rpc_arguments={"suffix": RPC_SUFFIX}
            ),
        )

        async def callback(result):
            assert result.result == RPC_DATA_PREFIX + RPC_SUFFIX
            got_data_event.set()

        await engine.queue_fetch_event(fetch_event, callback)
        await asyncio.wait_for(got_data_event.wait(), 5)
        assert got_data_event.is_set()
