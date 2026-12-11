"""The HTTP fetch provider does not send ~/.netrc credentials.

A data source entry, or a callback a data update names, picks its URL,
so the provider (aiohttp) no longer applies the netrc file's credentials
for that URL's host, which aiohttp's trust_env did. Proxies from the
environment (HTTP_PROXY, HTTPS_PROXY, NO_PROXY) are still used, with the
netrc credentials of the proxy itself.
"""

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


class Recorder:
    def __init__(self):
        self.requests = []
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._record)
        self.server = TestServer(app)

    async def _record(self, request):
        self.requests.append(
            {
                "target": str(request.url),
                "authorization": request.headers.get("Authorization"),
            }
        )
        return web.json_response({"ok": True})


@pytest_asyncio.fixture
async def recorder(monkeypatch):
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = Recorder()
    await server.server.start_server()
    try:
        yield server
    finally:
        await server.server.close()


async def _fetch(url: str):
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=HttpFetcherConfig()))
    provider.set_retry_config({"stop": stop_after_attempt(1), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


@pytest.mark.asyncio
async def test_netrc_credentials_are_not_sent(recorder, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc-user password netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))

    assert await _fetch(str(recorder.server.make_url("/data"))) == {"ok": True}
    assert recorder.requests[0]["authorization"] is None


@pytest.mark.asyncio
async def test_an_environment_proxy_is_still_used(recorder, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", str(recorder.server.make_url("")))

    assert await _fetch("http://data.example.invalid/data") == {"ok": True}
    assert recorder.requests[0]["target"].endswith("/data")


@pytest.mark.asyncio
async def test_no_proxy_is_honoured(recorder, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9/")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    assert await _fetch(str(recorder.server.make_url("/data"))) == {"ok": True}
