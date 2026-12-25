"""The HTTP fetch provider does not send ~/.netrc credentials.

A data source entry, or a callback a data update names, picks its URL,
so the provider (aiohttp) no longer applies the netrc file's credentials
for that URL's host, which aiohttp's trust_env did. Proxies from the
environment (HTTP_PROXY, HTTPS_PROXY, NO_PROXY) are still used, with the
netrc credentials of the proxy itself.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.tests.conftest import fetch_once


class Recorder:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._record)
        self.server = TestServer(app)

    async def _record(self, request: web.Request) -> web.Response:
        self.requests.append(
            {
                "target": str(request.url),
                "authorization": request.headers.get("Authorization"),
                "proxy-authorization": request.headers.get("Proxy-Authorization"),
            }
        )
        return web.json_response({"ok": True})


@pytest_asyncio.fixture
async def recorder(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Recorder]:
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


@pytest.mark.asyncio
async def test_netrc_credentials_are_not_sent(
    recorder: Recorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc-user password netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))

    assert await fetch_once(str(recorder.server.make_url("/data"))) == {"ok": True}
    assert recorder.requests[0]["authorization"] is None


@pytest.mark.asyncio
async def test_an_environment_proxy_is_still_used(
    recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", str(recorder.server.make_url("")))

    assert await fetch_once("http://data.example.invalid/data") == {"ok": True}
    assert recorder.requests[0]["target"].endswith("/data")


@pytest.mark.parametrize("proxy_credentials", ["url", "netrc"])
@pytest.mark.asyncio
async def test_an_environment_proxy_gets_its_own_credentials(
    recorder: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    proxy_credentials: str,
) -> None:
    """From the proxy's URL, else from the netrc file's entry for the proxy's host."""
    proxy = recorder.server.make_url("")
    if proxy_credentials == "url":
        proxy = proxy.with_user("proxy-user").with_password("proxy-password")
    else:
        netrc = tmp_path / "netrc"
        netrc.write_text("machine 127.0.0.1 login proxy-user password proxy-password\n")
        netrc.chmod(0o600)
        monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTP_PROXY", str(proxy))

    assert await fetch_once("http://data.example.invalid/data") == {"ok": True}
    [sent] = recorder.requests
    assert sent["proxy-authorization"] == encode_basic_auth("proxy-user", "proxy-password")
    assert sent["authorization"] is None


@pytest.mark.asyncio
async def test_no_proxy_is_honoured(recorder: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9/")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    assert await fetch_once(str(recorder.server.make_url("/data"))) == {"ok": True}
