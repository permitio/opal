"""A raw result (``process_data=False``) holds no connection once its provider has exited.

The update callbacks fetch this way, and read only the status of a reply that succeeded.
"""

import asyncio
import gc
import warnings

import pytest
from aiohttp import ClientResponse, web
from aiohttp.test_utils import TestServer
from opal_common.fetcher.events import FetchEvent
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig, HttpFetchProvider


async def _reply(request: web.Request) -> web.StreamResponse:
    """Sends the headers, and the body ``late`` seconds after them."""
    response = web.StreamResponse(headers={"Content-Length": "2"})
    await response.prepare(request)
    await asyncio.sleep(float(request.query["late"]))
    await response.write(b"ok")
    return response


async def _fetch_raw(server: TestServer, late: str, stay: float) -> ClientResponse:
    """The raw result, its provider kept open ``stay`` seconds after the headers came."""
    event = FetchEvent(
        url=str(server.make_url("/callback").with_query(late=late)),
        fetcher="HttpFetchProvider",
        config=HttpFetcherConfig(process_data=False).model_dump(),
    )
    async with HttpFetchProvider(event) as provider:
        result = await provider.process(await provider.fetch())
        await asyncio.sleep(stay)
    assert isinstance(result, ClientResponse)
    return result


def _server() -> TestServer:
    app = web.Application()
    app.router.add_get("/callback", _reply)
    return TestServer(app)


@pytest.mark.asyncio
async def test_a_body_that_has_not_arrived_leaves_no_connection_open() -> None:
    async with _server() as server:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            status = (await _fetch_raw(server, late="0.3", stay=0)).status
            gc.collect()

    assert status == 200
    assert [str(w.message) for w in caught if "Unclosed connection" in str(w.message)] == []


@pytest.mark.asyncio
async def test_a_body_that_has_arrived_can_still_be_read() -> None:
    async with _server() as server:
        result = await _fetch_raw(server, late="0", stay=0.2)
        body = await result.text()

    assert body == "ok"
