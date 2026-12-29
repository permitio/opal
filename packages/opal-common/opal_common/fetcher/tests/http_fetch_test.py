import asyncio
import os
from collections.abc import Iterator
from multiprocessing import Process
from typing import Any, override

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi_websocket_rpc import RpcMethodsBase, WebsocketRPCEndpoint
from fastapi_websocket_rpc.schemas import RpcResponse
from opal_common.config import opal_common_config
from opal_common.fetcher import FetchingEngine
from opal_common.fetcher.providers.fastapi_rpc_fetch_provider import (
    FastApiRpcFetchConfig,
    FastApiRpcFetchEvent,
    FastApiRpcFetchProvider,
)
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from opal_common.tests.test_utils import wait_for_server

# Configurable
PORT = int(os.environ.get("PORT") or "9110")
BASE_URL = f"http://localhost:{PORT}"
DATA_ROUTE = "/data"
AUTHORIZED_DATA_ROUTE = "/data_authz"
SECRET_TOKEN = "fake-super-secret-token"
DATA_KEY = "Hello"
DATA_VALUE = "World"
DATA_SECRET_VALUE = "SecretWorld"
RPC_ROUTE = "/rpc"
RPC_URL = f"ws://localhost:{PORT}{RPC_ROUTE}"
RPC_DATA_PREFIX = "I AM DATA - HEAR ME ROAR"
RPC_SUFFIX = " - Magic!"
# The engine's and the HTTP provider's time limits, and each wait for a fetch: only a fetch that
# never ends runs out of them.
GUARD_SECONDS = 30


@pytest.fixture(autouse=True)
def http_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The HTTP provider's time limit, which is 5 seconds by default."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", GUARD_SECONDS)


async def check_token_header(x_token: str = Header(None)) -> None:
    if x_token != SECRET_TOKEN:
        raise HTTPException(status_code=400, detail="X-Token header invalid")


class RpcData(RpcMethodsBase):
    async def get_data(self, suffix: str) -> str:
        return RPC_DATA_PREFIX + suffix


def setup_server() -> None:
    app = FastAPI()

    @app.get(DATA_ROUTE)
    def get_data() -> dict[str, str]:
        return {DATA_KEY: DATA_VALUE}

    @app.get(AUTHORIZED_DATA_ROUTE, dependencies=[Depends(check_token_header)])
    def get_authorized_data() -> dict[str, str]:
        return {DATA_KEY: DATA_SECRET_VALUE}

    WebsocketRPCEndpoint(RpcData()).register_route(app, RPC_ROUTE)

    uvicorn.run(app, port=PORT)


@pytest.fixture(scope="module")
def server() -> Iterator[Process]:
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
    ("route", "config", "expected"),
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
@pytest.mark.usefixtures("server")
async def test_http_get(
    route: str, config: HttpFetcherConfig | dict[str, Any] | None, expected: str
) -> None:
    """A queued URL is fetched, with its config's headers, and the callback gets the data."""
    got_data_event = asyncio.Event()
    async with FetchingEngine(callback_timeout=GUARD_SECONDS) as engine:

        async def callback(data: dict[str, str]) -> None:
            assert data[DATA_KEY] == expected
            got_data_event.set()

        await engine.queue_url(f"{BASE_URL}{route}", callback, config)
        await asyncio.wait_for(got_data_event.wait(), GUARD_SECONDS)
        assert got_data_event.is_set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("server")
async def test_simple_http_get_with_wait() -> None:
    """Simple http get - with 'queue_url_and_wait'."""
    async with FetchingEngine(callback_timeout=GUARD_SECONDS) as engine:
        data = await engine.handle_url(f"{BASE_URL}{DATA_ROUTE}")
        assert data[DATA_KEY] == DATA_VALUE


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["_config", "_open_session", "_response"])
@pytest.mark.usefixtures("server", "http_client")
async def test_a_subclass_can_keep_its_own_data_under_a_plain_name(name: str) -> None:
    """An outside provider's attribute neither fails nor changes how the fetch ends."""

    class Plugin(HttpFetchProvider):
        @override
        async def _process_(self, data: Any) -> object:
            setattr(self, name, await super()._process_(data))
            return getattr(self, name)

    async with Plugin(HttpFetchEvent(url=f"{BASE_URL}{DATA_ROUTE}")) as provider:
        data = await provider.process(await provider.fetch())

    assert data == {DATA_KEY: DATA_VALUE}


@pytest.mark.asyncio
@pytest.mark.usefixtures("server")
async def test_simple_rpc_fetch() -> None:
    """A queued RPC fetch event calls the method with its arguments, and the callback gets it."""
    got_data_event = asyncio.Event()
    async with FetchingEngine(callback_timeout=GUARD_SECONDS) as engine:
        engine.register.register_fetcher(FastApiRpcFetchProvider.__name__, FastApiRpcFetchProvider)
        fetch_event = FastApiRpcFetchEvent(
            url=RPC_URL,
            config=FastApiRpcFetchConfig(
                rpc_method_name="get_data", rpc_arguments={"suffix": RPC_SUFFIX}
            ),
        )

        async def callback(result: RpcResponse[Any]) -> None:
            assert result.result == RPC_DATA_PREFIX + RPC_SUFFIX
            got_data_event.set()

        await engine.queue_fetch_event(fetch_event, callback)
        await asyncio.wait_for(got_data_event.wait(), GUARD_SECONDS)
        assert got_data_event.is_set()
