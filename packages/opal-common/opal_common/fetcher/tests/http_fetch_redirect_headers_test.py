"""A data source entry's headers go only to the entry URL's origin.

The HTTP fetch provider (aiohttp) follows redirects itself: within the
entry URL's origin (scheme, host and port) it sends the entry's headers on
each hop, as before; from the first hop to another origin on, it sends none
of them, custom ones (X-Api-Key...) included, where aiohttp dropped only
Authorization and Cookie. Methods and bodies change on 301/302/303 as
aiohttp does, and more than 10 redirects fail the fetch.
"""

import pytest
import pytest_asyncio
from aiohttp import TooManyRedirects, web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from tenacity import stop_after_attempt

ENTRY_HEADERS = {"Authorization": "Bearer entry-token", "X-Api-Key": "entry-key"}


class Origin:
    """A test server that records what reaches /target."""

    def __init__(self):
        self.received = []
        self.redirects = {}
        self.server = TestServer(self._app())

    def _app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/target", self._target)
        app.router.add_route("*", "/{name}", self._redirect)
        return app

    async def _target(self, request):
        self.received.append(
            {
                "method": request.method,
                "headers": {name: request.headers.get(name) for name in ENTRY_HEADERS},
                "body": await request.text(),
            }
        )
        return web.json_response({"ok": True})

    async def _redirect(self, request):
        status, location = self.redirects[request.match_info["name"]]
        return web.Response(status=status, headers={"Location": location})

    def url(self, path: str) -> str:
        return str(self.server.make_url(path))


@pytest_asyncio.fixture
async def origins(monkeypatch):
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    first, second = Origin(), Origin()
    await first.server.start_server()
    await second.server.start_server()
    try:
        yield first, second
    finally:
        await first.server.close()
        await second.server.close()


async def _fetch(url: str, **config):
    provider = HttpFetchProvider(
        HttpFetchEvent(
            url=url, config=HttpFetcherConfig(headers=ENTRY_HEADERS, **config)
        )
    )
    provider.set_retry_config({"stop": stop_after_attempt(1), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


@pytest.mark.asyncio
async def test_a_same_origin_redirect_keeps_the_headers(origins):
    first, _ = origins
    first.redirects["same"] = (307, "/target")

    assert await _fetch(first.url("/same")) == {"ok": True}
    assert first.received[0]["headers"] == ENTRY_HEADERS


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_cross_origin_redirect_drops_the_headers(origins, status):
    first, second = origins
    first.redirects["cross"] = (status, second.url("/target"))

    assert await _fetch(first.url("/cross")) == {"ok": True}
    assert second.received[0]["headers"] == {"Authorization": None, "X-Api-Key": None}


@pytest.mark.asyncio
async def test_headers_stay_dropped_after_coming_back(origins):
    first, second = origins
    first.redirects["out"] = (307, second.url("/back"))
    second.redirects["back"] = (307, first.url("/target"))

    assert await _fetch(first.url("/out")) == {"ok": True}
    assert first.received[0]["headers"] == {"Authorization": None, "X-Api-Key": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, method, body",
    [(303, "GET", ""), (302, "GET", ""), (301, "GET", ""), (307, "POST", "payload")],
)
async def test_methods_change_on_redirect_as_aiohttp_does(
    origins, status, method, body
):
    first, _ = origins
    first.redirects["post"] = (status, "/target")

    await _fetch(first.url("/post"), method="post", data="payload")

    assert first.received[0]["method"] == method
    assert first.received[0]["body"] == body


@pytest.mark.asyncio
async def test_more_than_ten_redirects_fail(origins):
    first, _ = origins
    first.redirects["loop"] = (302, "/loop")

    with pytest.raises(TooManyRedirects):
        await _fetch(first.url("/loop"))
