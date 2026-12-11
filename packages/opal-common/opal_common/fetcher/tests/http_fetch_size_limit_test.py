"""The HTTP fetch provider reads at most OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES.

The limit counts the response body as decompressed, while it is read,
with either HTTP client (aiohttp or httpx). A bigger response is refused
with a WARNING that names the URL and the setting, before it is held in
memory or parsed; a Content-Length above the limit is refused before
reading. 0 sets no limit. Responses within the limit decode as before.
"""

import asyncio
import gzip
import json
import logging

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import (
    FetchedResponseTooLargeError,
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from tenacity import stop_after_attempt

LIMIT = 1000
SMALL = {"value": "x" * 100}
BIG = {"value": "x" * 5000}
EXPANDING = {"value": "0" * 200_000}


async def _chunked_big(request):
    response = web.StreamResponse(headers={"Content-Type": "application/json"})
    await response.prepare(request)
    body = json.dumps(BIG).encode()
    for start in range(0, len(body), 500):
        await response.write(body[start : start + 500])
    await response.write_eof()
    return response


async def _declared_big_then_silent(request):
    """Declare a body over the limit, send none of it, and hold the connection
    until the client goes."""
    response = web.StreamResponse(
        headers={"Content-Type": "application/json", "Content-Length": str(LIMIT + 1)}
    )
    await response.prepare(request)
    await asyncio.Event().wait()


def _respond_with(make_response):
    async def handler(request):
        return make_response()

    return handler


def _app() -> web.Application:
    routes = {
        "/small": lambda: web.json_response(SMALL),
        "/big": lambda: web.json_response(BIG),
        "/expanding": lambda: web.Response(
            body=gzip.compress(json.dumps(EXPANDING).encode()),
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        ),
        "/text": lambda: web.Response(text="plain text", content_type="text/plain"),
        "/json-as-text": lambda: web.Response(
            text=json.dumps(SMALL), content_type="text/plain"
        ),
        "/empty": lambda: web.Response(body=b"", content_type="application/json"),
    }
    app = web.Application()
    for path, make_response in routes.items():
        app.router.add_get(path, _respond_with(make_response))
    app.router.add_get("/chunked-big", _chunked_big)
    app.router.add_get("/declared-big", _declared_big_then_silent)
    return app


@pytest_asyncio.fixture
async def server():
    test_server = TestServer(_app())
    await test_server.start_server()
    try:
        yield test_server
    finally:
        await test_server.close()


@pytest.fixture(params=["aiohttp", "httpx"])
def http_client(request, monkeypatch):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param
    )
    return request.param


@pytest.fixture
def limit(monkeypatch):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", LIMIT, raising=False
    )
    return LIMIT


async def _fetch(url: str, is_json: bool = True):
    provider = HttpFetchProvider(
        HttpFetchEvent(url=url, config=HttpFetcherConfig(is_json=is_json))
    )
    provider.set_retry_config({"stop": stop_after_attempt(1), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/big", "/chunked-big", "/expanding"])
async def test_a_response_over_the_limit_is_refused(
    server, http_client, limit, route, caplog
):
    url = str(server.make_url(route))

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        with pytest.raises(FetchedResponseTooLargeError):
            await _fetch(url)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        url in message and "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES" in message
        for message in warnings
    )


@pytest.mark.asyncio
async def test_a_content_length_over_the_limit_is_refused_before_any_body_comes(
    server, http_client, limit
):
    """The server declares a body over the limit and sends none of it: the
    fetch is refused at once, not held until the body would come."""
    with pytest.raises(FetchedResponseTooLargeError, match="Content-Length"):
        await asyncio.wait_for(_fetch(str(server.make_url("/declared-big"))), 2)


@pytest.mark.asyncio
async def test_responses_within_the_limit_decode_as_before(server, http_client, limit):
    assert await _fetch(str(server.make_url("/small"))) == SMALL
    assert await _fetch(str(server.make_url("/text")), is_json=False) == "plain text"


@pytest.mark.asyncio
async def test_aiohttp_still_refuses_json_with_another_content_type(
    server, monkeypatch, limit
):
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")

    with pytest.raises(aiohttp.ContentTypeError):
        await _fetch(str(server.make_url("/json-as-text")))
    assert await _fetch(str(server.make_url("/empty"))) is None


@pytest.mark.asyncio
async def test_zero_sets_no_limit(server, http_client, monkeypatch):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", 0, raising=False
    )

    assert await _fetch(str(server.make_url("/expanding"))) == EXPANDING


def test_the_default_limit_is_one_gibibyte():
    assert opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES == 1024**3
