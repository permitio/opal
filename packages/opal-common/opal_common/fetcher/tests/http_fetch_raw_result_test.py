"""A raw result (``process_data=False``) holds no connection once its provider has exited.

The update callbacks fetch this way, and read only the status of a reply that succeeded.
"""

import asyncio
import gc
import warnings

import pytest
from aiohttp import ClientResponse, web
from aiohttp.test_utils import BaseTestServer, TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)


@pytest.fixture(autouse=True)
def _request_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fetch's own time limit only ends a wait for a reply that never comes."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", 30)


def _server(body_may_go: asyncio.Event) -> TestServer:
    """Sends the headers at once, and the body only once ``body_may_go`` is set."""

    async def reply(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Length": "2"})
        await response.prepare(request)
        await body_may_go.wait()
        await response.write(b"ok")
        return response

    app = web.Application()
    app.router.add_get("/callback", reply)
    return TestServer(app)


async def _fetch_raw(server: BaseTestServer, *, body_arrives: bool) -> ClientResponse:
    """The raw result, its provider kept open until the body came if ``body_arrives``."""
    event = HttpFetchEvent(
        url=str(server.make_url("/callback")),
        config=HttpFetcherConfig(process_data=False),
    )
    async with HttpFetchProvider(event) as provider:
        result = await provider.process(await provider.fetch())
        assert isinstance(result, ClientResponse)
        if body_arrives:
            async with asyncio.timeout(30):
                await result.content.wait_eof()
    return result


@pytest.mark.asyncio
async def test_a_body_that_has_not_arrived_leaves_no_connection_open() -> None:
    body_may_go = asyncio.Event()
    async with _server(body_may_go) as server:
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                status = (await _fetch_raw(server, body_arrives=False)).status
                gc.collect()
        finally:
            body_may_go.set()

    assert status == 200
    assert [str(w.message) for w in caught if "Unclosed connection" in str(w.message)] == []


@pytest.mark.asyncio
async def test_a_body_that_has_arrived_can_still_be_read() -> None:
    body_may_go = asyncio.Event()
    body_may_go.set()
    async with _server(body_may_go) as server:
        result = await _fetch_raw(server, body_arrives=True)
        body = await result.text()

    assert body == "ok"
