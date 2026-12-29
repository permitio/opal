"""The HTTP fetch provider reads at most OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES.

The limit counts the response body as decompressed, while it is read,
with either HTTP client (aiohttp or httpx). A bigger response is refused
with a WARNING that names the URL and the setting, before it is held in
memory or parsed; a Content-Length above the limit is refused before
reading. 0 sets no limit. Responses within the limit decode as before.

A response read whole that is over OPAL_HTTP_FETCHER_WARN_RESPONSE_BYTES,
counted the same way and in bytes, not characters, logs one WARNING with its
masked URL and its size, and is returned as is. A response refused for the
limit logs only its refusal, and an error reply, whose body is not read, logs
none. 0 turns the warning off.
"""

import asyncio
import gzip
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable

import aiohttp
import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import (
    FetchedResponseTooLargeError,
    HttpFetcherConfig,
)
from opal_common.fetcher.tests.conftest import fetch_once
from opal_common.http_utils import redact_url

LIMIT = 1000
AS_TEXT = HttpFetcherConfig(is_json=False)
SMALL = {"value": "x" * 100}
BIG = {"value": "x" * 5000}
EXPANDING = {"value": "0" * 200_000}
SMALL_BYTES = len(json.dumps(SMALL).encode())
EXPANDING_BYTES = len(json.dumps(EXPANDING).encode())
ACCENTED = "é" * 8
ACCENTED_JSON = {"k": ACCENTED}
ACCENTED_JSON_TEXT = json.dumps(ACCENTED_JSON, ensure_ascii=False)
WARN_SETTING = "OPAL_HTTP_FETCHER_WARN_RESPONSE_BYTES"
SECRET = "FAKE-KEY-123"


async def _chunked_big(request: web.Request) -> web.StreamResponse:
    response = web.StreamResponse(headers={"Content-Type": "application/json"})
    await response.prepare(request)
    body = json.dumps(BIG).encode()
    for start in range(0, len(body), 500):
        await response.write(body[start : start + 500])
    await response.write_eof()
    return response


async def _declared_big_then_silent(request: web.Request) -> web.StreamResponse:
    """Declare a body over the limit and send none of it.

    Hold the connection until the client goes.
    """
    response = web.StreamResponse(
        headers={"Content-Type": "application/json", "Content-Length": str(LIMIT + 1)}
    )
    await response.prepare(request)
    await asyncio.Event().wait()
    return response


def _respond_with(
    make_response: Callable[[], web.StreamResponse],
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    async def handler(_request: web.Request) -> web.StreamResponse:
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
        "/json-as-text": lambda: web.Response(text=json.dumps(SMALL), content_type="text/plain"),
        "/empty": lambda: web.Response(body=b"", content_type="application/json"),
        "/error-big": lambda: web.json_response(BIG, status=500),
        "/accented-text": lambda: web.Response(text=ACCENTED, content_type="text/plain"),
        "/accented-json": lambda: web.Response(
            text=ACCENTED_JSON_TEXT, content_type="application/json"
        ),
    }
    app = web.Application()
    for path, make_response in routes.items():
        app.router.add_get(path, _respond_with(make_response))
    app.router.add_get("/chunked-big", _chunked_big)
    app.router.add_get("/declared-big", _declared_big_then_silent)
    return app


@pytest_asyncio.fixture
async def server() -> AsyncIterator[TestServer]:
    test_server = TestServer(_app())
    await test_server.start_server()
    try:
        yield test_server
    finally:
        await test_server.close()


@pytest.fixture(autouse=True)
def _request_timeout_of_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """The requests' own timeout (OPAL_HTTP_FETCHER_TIMEOUT, 5 s) an hour away.

    A slow runner then never reaches it, and a fetch that waits for a body that never comes
    does not end.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", 3600.0)


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", LIMIT, raising=False)
    return LIMIT


@pytest.fixture
def warn_at(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    def set_warning_size(size: int) -> None:
        monkeypatch.setattr(
            opal_common_config, "HTTP_FETCHER_WARN_RESPONSE_BYTES", size, raising=False
        )

    return set_warning_size


def _size_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and WARN_SETTING in record.getMessage()
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client", "limit")
async def test_a_content_length_over_the_limit_is_refused_before_any_body_comes(
    server: TestServer,
) -> None:
    """The server declares a body over the limit and sends none of it.

    The fetch is refused at once, not held until the body would come: the body never comes, so a
    fetch that waited for it would not end at all.
    """
    with pytest.raises(FetchedResponseTooLargeError, match="Content-Length"):
        await asyncio.wait_for(fetch_once(str(server.make_url("/declared-big"))), 30)


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client", "limit")
async def test_responses_within_the_limit_decode_as_before(server: TestServer) -> None:
    assert await fetch_once(str(server.make_url("/small"))) == SMALL
    assert await fetch_once(str(server.make_url("/text")), AS_TEXT) == "plain text"


@pytest.mark.asyncio
@pytest.mark.usefixtures("limit")
async def test_aiohttp_still_refuses_json_with_another_content_type(
    server: TestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")

    with pytest.raises(aiohttp.ContentTypeError):
        await fetch_once(str(server.make_url("/json-as-text")))
    assert await fetch_once(str(server.make_url("/empty"))) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_zero_sets_no_limit(server: TestServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", 0, raising=False)

    assert await fetch_once(str(server.make_url("/expanding"))) == EXPANDING


def test_the_default_limit_is_one_gibibyte() -> None:
    assert opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES == 1024**3


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_response_over_the_warning_size_logs_one_warning_and_is_returned(
    server: TestServer, warn_at: Callable[[int], None], caplog: pytest.LogCaptureFixture
) -> None:
    warn_at(SMALL_BYTES - 1)
    url = (
        str(server.make_url("/small")).replace("://", f"://user:{SECRET}@", 1) + f"?token={SECRET}"
    )

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        assert await fetch_once(url) == SMALL

    [warning] = _size_warnings(caplog)
    assert f"{SMALL_BYTES} bytes" in warning
    assert f"{WARN_SETTING} ({SMALL_BYTES - 1} bytes)" in warning
    assert redact_url(url) in warning
    assert SECRET not in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("headroom", [0, 1])
@pytest.mark.usefixtures("http_client")
async def test_a_response_at_or_under_the_warning_size_logs_none(
    server: TestServer,
    warn_at: Callable[[int], None],
    caplog: pytest.LogCaptureFixture,
    headroom: int,
) -> None:
    warn_at(SMALL_BYTES + headroom)

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        assert await fetch_once(str(server.make_url("/small"))) == SMALL

    assert _size_warnings(caplog) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_warning_counts_the_body_after_decompression(
    server: TestServer,
    monkeypatch: pytest.MonkeyPatch,
    warn_at: Callable[[int], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", 0, raising=False)
    warn_at(EXPANDING_BYTES - 1)

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        assert await fetch_once(str(server.make_url("/expanding"))) == EXPANDING

    [warning] = _size_warnings(caplog)
    assert f"{EXPANDING_BYTES} bytes" in warning


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_text_body_is_counted_in_bytes_not_characters(
    server: TestServer, warn_at: Callable[[int], None], caplog: pytest.LogCaptureFixture
) -> None:
    warn_at(len(ACCENTED))

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        fetched = await fetch_once(str(server.make_url("/accented-text")), AS_TEXT)

    assert fetched == ACCENTED
    [warning] = _size_warnings(caplog)
    assert "is 16 bytes" in warning


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_non_ascii_json_body_is_counted_in_utf8_bytes(
    server: TestServer, warn_at: Callable[[int], None], caplog: pytest.LogCaptureFixture
) -> None:
    warn_at(len(ACCENTED_JSON_TEXT))

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        assert await fetch_once(str(server.make_url("/accented-json"))) == ACCENTED_JSON

    [warning] = _size_warnings(caplog)
    assert "is 25 bytes" in warning


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_zero_turns_the_warning_off(
    server: TestServer, warn_at: Callable[[int], None], caplog: pytest.LogCaptureFixture
) -> None:
    warn_at(0)

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        assert await fetch_once(str(server.make_url("/small"))) == SMALL

    assert _size_warnings(caplog) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_error_reply_logs_no_size_warning(
    server: TestServer, warn_at: Callable[[int], None], caplog: pytest.LogCaptureFixture
) -> None:
    warn_at(1)

    with (
        caplog.at_level(logging.WARNING, logger="opal.fetcher"),
        pytest.raises((aiohttp.ClientResponseError, httpx.HTTPStatusError)),
    ):
        await fetch_once(str(server.make_url("/error-big")))

    assert _size_warnings(caplog) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/big", "/chunked-big", "/expanding"])
@pytest.mark.usefixtures("http_client", "limit")
async def test_a_response_over_the_limit_logs_only_its_refusal(
    server: TestServer,
    warn_at: Callable[[int], None],
    caplog: pytest.LogCaptureFixture,
    route: str,
) -> None:
    warn_at(1)
    url = str(server.make_url(route))

    with (
        caplog.at_level(logging.WARNING, logger="opal.fetcher"),
        pytest.raises(FetchedResponseTooLargeError),
    ):
        await fetch_once(url)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        url in message and "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES" in message for message in warnings
    )
    assert _size_warnings(caplog) == []


def test_the_default_warning_size_is_ten_mebibytes() -> None:
    assert opal_common_config.HTTP_FETCHER_WARN_RESPONSE_BYTES == 10 * 1024**2
