"""The HTTP fetch provider (aiohttp) follows redirects itself.

A data source entry's headers go only to the entry URL's origin: within it
(scheme, host and port) the provider sends the entry's headers on each hop, as
before; from the first hop to another origin on, it sends none of them, custom
ones (X-Api-Key...) included, where aiohttp dropped only Authorization and
Cookie. Methods and bodies change on 301/302/303 as aiohttp does, and more
than 10 redirects fail the fetch.

With OPAL_DATA_UPDATE_ALLOWED_HOSTS set, a redirect is followed only to a host
in the list. A redirect to another host fails the fetch with a WARNING, before
any request reaches that host. Redirects within the listed hosts are followed
as before, and with the list empty (the default) every redirect is.
"""

import logging
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from aiohttp import TooManyRedirects, web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.fetcher.tests.conftest import fetch_once

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ENTRY_HEADERS = {"Authorization": "Bearer entry-token", "X-Api-Key": "entry-key"}


class Origin:
    """A test server that records what reaches /target."""

    def __init__(self) -> None:
        self.received: list[dict[str, object]] = []
        self.redirects: dict[str, tuple[int, str]] = {}
        self.server = TestServer(self._app())

    def _app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/target", self._target)
        app.router.add_route("*", "/{name}", self._redirect)
        return app

    async def _target(self, request: web.Request) -> web.Response:
        self.received.append(
            {
                "method": request.method,
                "headers": {name: request.headers.get(name) for name in ENTRY_HEADERS},
                "body": await request.text(),
            }
        )
        return web.json_response({"ok": True})

    async def _redirect(self, request: web.Request) -> web.Response:
        status, location = self.redirects[request.match_info["name"]]
        return web.Response(status=status, headers={"Location": location})

    def url(self, path: str) -> str:
        return str(self.server.make_url(path))


@pytest_asyncio.fixture
async def origins(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Origin, Origin]]:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    first, second = Origin(), Origin()
    await first.server.start_server()
    await second.server.start_server()
    try:
        yield first, second
    finally:
        await first.server.close()
        await second.server.close()


def _entry() -> HttpFetcherConfig:
    return HttpFetcherConfig(headers=ENTRY_HEADERS)


@pytest.mark.asyncio
async def test_a_same_origin_redirect_keeps_the_headers(origins: tuple[Origin, Origin]) -> None:
    first, _ = origins
    first.redirects["same"] = (307, "/target")

    assert await fetch_once(first.url("/same"), _entry()) == {"ok": True}
    assert first.received[0]["headers"] == ENTRY_HEADERS


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_cross_origin_redirect_drops_the_headers(
    origins: tuple[Origin, Origin], status: int
) -> None:
    first, second = origins
    first.redirects["cross"] = (status, second.url("/target"))

    assert await fetch_once(first.url("/cross"), _entry()) == {"ok": True}
    assert second.received[0]["headers"] == {"Authorization": None, "X-Api-Key": None}


@pytest.mark.asyncio
async def test_headers_stay_dropped_after_coming_back(origins: tuple[Origin, Origin]) -> None:
    first, second = origins
    first.redirects["out"] = (307, second.url("/back"))
    second.redirects["back"] = (307, first.url("/target"))

    assert await fetch_once(first.url("/out"), _entry()) == {"ok": True}
    assert first.received[0]["headers"] == {"Authorization": None, "X-Api-Key": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "method", "body"),
    [(303, "GET", ""), (302, "GET", ""), (301, "GET", ""), (307, "POST", "payload")],
)
async def test_methods_change_on_redirect_as_aiohttp_does(
    origins: tuple[Origin, Origin], status: int, method: str, body: str
) -> None:
    first, _ = origins
    first.redirects["post"] = (status, "/target")

    await fetch_once(
        first.url("/post"),
        HttpFetcherConfig(headers=ENTRY_HEADERS, method="post", data="payload"),
    )

    assert first.received[0]["method"] == method
    assert first.received[0]["body"] == body


@pytest.mark.asyncio
async def test_more_than_ten_redirects_fail(origins: tuple[Origin, Origin]) -> None:
    first, _ = origins
    first.redirects["loop"] = (302, "/loop")

    with pytest.raises(TooManyRedirects):
        await fetch_once(first.url("/loop"), _entry())


@pytest.fixture
def redirect_to_localhost(origins: tuple[Origin, Origin]) -> tuple[str, Origin]:
    """The URL on 127.0.0.1 that redirects to the second server, and that server.

    The second server is named localhost.
    """
    first, second = origins
    target = f"http://localhost:{second.server.port}/target"
    first.redirects["start"] = (302, target)
    return first.url("/start"), second


def _allow_hosts(monkeypatch: pytest.MonkeyPatch, hosts: list[str]) -> None:
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOWED_HOSTS", hosts, raising=False)


@pytest.mark.asyncio
async def test_a_redirect_to_a_host_not_listed_is_not_followed(
    redirect_to_localhost: tuple[str, Origin],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    url, target = redirect_to_localhost
    _allow_hosts(monkeypatch, ["127.0.0.1"])

    with (
        caplog.at_level(logging.WARNING, logger="opal.fetcher"),
        pytest.raises(ValueError, match="OPAL_DATA_UPDATE_ALLOWED_HOSTS"),
    ):
        await fetch_once(url)

    assert target.received == []
    assert any(
        "localhost" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hosts", [["127.0.0.1", "LOCALHOST"], []])
async def test_a_redirect_to_a_listed_host_is_followed(
    redirect_to_localhost: tuple[str, Origin], monkeypatch: pytest.MonkeyPatch, hosts: list[str]
) -> None:
    url, target = redirect_to_localhost
    _allow_hosts(monkeypatch, hosts)

    assert await fetch_once(url) == {"ok": True}
    assert len(target.received) == 1
