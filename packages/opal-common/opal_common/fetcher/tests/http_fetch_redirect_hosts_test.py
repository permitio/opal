"""With OPAL_DATA_UPDATE_ALLOWED_HOSTS set, the HTTP fetch provider follows a
redirect only to a host in the list.

A redirect to another host fails the fetch with a WARNING, before any
request reaches that host. Redirects within the listed hosts are
followed as before, and with the list empty (the default) every redirect
is.
"""

import logging

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from tenacity import stop_after_attempt


class Target:
    def __init__(self):
        self.hits = 0
        self.server = TestServer(self._app())

    def _app(self):
        app = web.Application()
        app.router.add_get("/target", self._target)
        return app

    async def _target(self, request):
        self.hits += 1
        return web.json_response({"ok": True})


@pytest_asyncio.fixture
async def redirect_to_localhost(monkeypatch):
    """A server on 127.0.0.1 that redirects to another server named
    localhost."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    target = Target()
    await target.server.start_server()
    location = f"http://localhost:{target.server.port}/target"

    async def redirect(request):
        return web.Response(status=302, headers={"Location": location})

    app = web.Application()
    app.router.add_get("/start", redirect)
    origin = TestServer(app)
    await origin.start_server()
    try:
        yield str(origin.make_url("/start")), target
    finally:
        await origin.close()
        await target.server.close()


def _allow_hosts(monkeypatch, hosts):
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOWED_HOSTS", hosts, raising=False
    )


async def _fetch(url: str):
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=HttpFetcherConfig()))
    provider.set_retry_config({"stop": stop_after_attempt(1), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


@pytest.mark.asyncio
async def test_a_redirect_to_a_host_not_listed_is_not_followed(
    redirect_to_localhost, monkeypatch, caplog
):
    url, target = redirect_to_localhost
    _allow_hosts(monkeypatch, ["127.0.0.1"])

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        with pytest.raises(ValueError, match="OPAL_DATA_UPDATE_ALLOWED_HOSTS"):
            await _fetch(url)

    assert target.hits == 0
    assert any(
        "localhost" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hosts", [["127.0.0.1", "LOCALHOST"], []])
async def test_a_redirect_to_a_listed_host_is_followed(
    redirect_to_localhost, monkeypatch, hosts
):
    url, target = redirect_to_localhost
    _allow_hosts(monkeypatch, hosts)

    assert await _fetch(url) == {"ok": True}
    assert target.hits == 1
