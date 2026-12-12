"""Bundle server error handling: a non-JSON error page fails with the intended
error, and the auth header sent to the server never reaches the logs.

An error reply's body is read and logged up to 64 KiB, or up to
OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES when that is smaller, counted after
decompression; a longer one is logged without its body, and is never held
whole in memory.
"""

import gzip
import tracemalloc
from contextlib import contextmanager
from typing import Iterator, List

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from loguru import logger
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import throw_if_bad_status_code

FAKE_KEY = "FAKE-KEY-123"
ERROR_BODY_CAP = 64 * 1024
HUGE_ERROR_BODY = b"x" * (2 * 1024 * 1024)
HUGE_ERROR_BODY_GZIP = gzip.compress(HUGE_ERROR_BODY)


async def _html_bad_gateway(request: web.Request) -> web.Response:
    return web.Response(
        status=502, text="<html>502 Bad Gateway</html>", content_type="text/html"
    )


async def _json_error(request: web.Request) -> web.Response:
    return web.json_response({"error": "no such bundle"}, status=500)


async def _redirect_loop(request: web.Request) -> web.Response:
    raise web.HTTPFound("/bundle.tar.gz")


def _gzip_error(compressed: bytes):
    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            status=500,
            body=compressed,
            headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"},
        )

    return handler


def _text_error(body: bytes, content_type: str = "text/plain; charset=utf-8"):
    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            status=500, body=body, headers={"Content-Type": content_type}
        )

    return handler


def _server(handler) -> TestServer:
    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    return TestServer(app)


@contextmanager
def _peak_memory() -> Iterator[List[int]]:
    """Yields a list that holds, on exit, the peak traced memory in bytes."""
    peak: List[int] = []
    tracemalloc.start()
    try:
        yield peak
        peak.append(tracemalloc.get_traced_memory()[1])
    finally:
        tracemalloc.stop()


async def _log_bad_status(server: TestServer) -> List[str]:
    async with aiohttp.ClientSession() as session:
        async with session.get(server.make_url("/bundle.tar.gz")) as response:
            with capture_logs() as logs:
                with pytest.raises(ValueError, match="unexpected response code"):
                    await throw_if_bad_status_code(
                        response, expected=[200], logger=logger
                    )
    return logs.text


@pytest.mark.asyncio
async def test_bad_status_with_html_body_raises_value_error():
    async with _server(_html_bad_gateway) as server, aiohttp.ClientSession() as session:
        async with session.get(server.make_url("/bundle.tar.gz")) as response:
            with capture_logs() as logs:
                with pytest.raises(ValueError, match="unexpected response code"):
                    await throw_if_bad_status_code(
                        response, expected=[200], logger=logger
                    )

    assert "Unexpected response code 502: <html>502 Bad Gateway</html>" in logs.text[0]


@pytest.mark.asyncio
async def test_bad_status_with_json_body_logs_the_parsed_details():
    async with _server(_json_error) as server, aiohttp.ClientSession() as session:
        async with session.get(server.make_url("/bundle.tar.gz")) as response:
            with capture_logs() as logs:
                with pytest.raises(ValueError, match="500"):
                    await throw_if_bad_status_code(
                        response, expected=[200], logger=logger
                    )

    assert "Unexpected response code 500: {'error': 'no such bundle'}" in logs.text[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("max_response_bytes", [0, 1024**3])
async def test_bad_status_with_a_huge_body_reads_and_logs_at_most_64_kib(
    monkeypatch, max_response_bytes
):
    monkeypatch.setattr(
        opal_common_config,
        "HTTP_FETCHER_MAX_RESPONSE_BYTES",
        max_response_bytes,
        raising=False,
    )
    async with (
        _server(_gzip_error(HUGE_ERROR_BODY_GZIP)) as server,
        aiohttp.ClientSession() as session,
    ):
        async with session.get(server.make_url("/bundle.tar.gz")) as response:
            with capture_logs() as logs, _peak_memory() as peak:
                with pytest.raises(ValueError, match="unexpected response code"):
                    await throw_if_bad_status_code(
                        response, expected=[200], logger=logger
                    )

    # a whole read holds the 2 MiB body at least twice: as bytes and as text
    assert peak[0] < len(HUGE_ERROR_BODY) // 4
    [warning] = logs.text
    assert "Unexpected response code 500" in warning
    assert f"over {ERROR_BODY_CAP} bytes" in warning
    assert len(warning) <= ERROR_BODY_CAP


@pytest.mark.asyncio
async def test_bad_status_body_up_to_a_smaller_response_limit_is_logged_whole(
    monkeypatch,
):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", 100, raising=False
    )
    async with _server(_text_error(b"y" * 100)) as server:
        [warning] = await _log_bad_status(server)

    assert f"Unexpected response code 500: {'y' * 100}" in warning


@pytest.mark.asyncio
async def test_bad_status_body_over_a_smaller_response_limit_is_not_logged(
    monkeypatch,
):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", 100, raising=False
    )
    async with _server(_text_error(b"y" * 101)) as server:
        [warning] = await _log_bad_status(server)

    assert "Unexpected response code 500" in warning
    assert "over 100 bytes" in warning
    assert "y" * 100 not in warning


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, content_type, logged",
    [
        (b"bad \xff byte", "text/plain; charset=utf-8", "bad \ufffd byte"),
        ("café".encode("latin-1"), "text/plain; charset=latin-1", "café"),
        ("café".encode(), "text/html", "café"),
    ],
)
async def test_bad_status_body_is_decoded_with_its_charset(body, content_type, logged):
    async with _server(_text_error(body, content_type)) as server:
        [warning] = await _log_bad_status(server)

    assert f"Unexpected response code 500: {logged}" in warning


def _bundle_source(server: TestServer, tmp_path):
    # ApiPolicySource imports opal-server's config, which a client-only install lacks
    api_policy_source = pytest.importorskip("opal_common.sources.api_policy_source")
    return api_policy_source.ApiPolicySource(
        remote_source_url=str(server.make_url("")),
        local_clone_path=str(tmp_path / "clone"),
        token=FAKE_KEY,
        bundle_server_type=api_policy_source.PolicyBundleServerType.HTTP,
        policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
    )


@pytest.mark.asyncio
async def test_bundle_fetch_connection_error_log_omits_auth_header(tmp_path):
    """A redirect loop fails with TooManyRedirects carrying the first request,
    whose repr renders the Authorization header sent to the bundle server."""
    async with _server(_redirect_loop) as server:
        source = _bundle_source(server, tmp_path)
        with capture_logs() as logs:
            with pytest.raises(aiohttp.TooManyRedirects) as exc_info:
                await source.fetch_policy_bundle_from_api_source(
                    str(server.make_url("")).rstrip("/"), FAKE_KEY
                )

    assert FAKE_KEY in repr(exc_info.value)  # what the log line must not render
    assert "server connection error: TooManyRedirects" in logs.combined
    assert FAKE_KEY not in logs.combined


@pytest.mark.asyncio
async def test_bundle_fetch_unexpected_error_log_omits_auth_header(tmp_path):
    async with _server(_html_bad_gateway) as server:
        source = _bundle_source(server, tmp_path)
        with capture_logs() as logs:
            with pytest.raises(ValueError):
                await source.fetch_policy_bundle_from_api_source(
                    str(server.make_url("")).rstrip("/"), FAKE_KEY
                )

    assert "unexpected server connection error: ValueError" in logs.combined
    assert FAKE_KEY not in logs.combined


@pytest.mark.asyncio
async def test_bundle_fetch_error_body_is_read_only_up_to_the_response_limit(
    tmp_path, monkeypatch
):
    limit = 2000
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", limit, raising=False
    )
    inflated = b"z" * (50 * limit)
    async with _server(_gzip_error(gzip.compress(inflated))) as server:
        source = _bundle_source(server, tmp_path)
        with capture_logs() as logs:
            with pytest.raises(ValueError, match="unexpected response code"):
                await source.fetch_policy_bundle_from_api_source(
                    str(server.make_url("")).rstrip("/"), FAKE_KEY
                )

    warnings = [line for line in logs.text if "Unexpected response code 500" in line]
    assert len(warnings) == 1
    assert f"over {limit} bytes" in warnings[0]
    assert "z" * limit not in logs.combined
