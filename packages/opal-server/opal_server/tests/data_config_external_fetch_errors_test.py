"""When the server cannot fetch the external data config, its log says why.

With ``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`` unset (it is on by
default), a request the server cannot complete (the host does not answer,
TLS fails, no answer in time, a URL the client cannot use) is a 502 for the
caller, and the server's WARNING gives the reason: the error's type and
message, with the source's URL credentials masked. No log line holds the
caller's token. The caller's 502 says only that the source could not be
reached. An error that is not about the
request (a bug) is not turned into a 502: it propagates.
"""

import asyncio
import contextlib

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.data import external_source
from opal_server.tests.data_config_external_fetch_test import (
    _fetch_setting,
    _get,
    _opal,
    _token,
)

_FAILED = "Fetching the external data config"


@pytest.fixture(autouse=True)
def fetch_default(monkeypatch):
    _fetch_setting(monkeypatch, None)


async def _fetch_failure(url: str):
    token = _token()
    with capture_records() as logs:
        async with _opal(url) as opal:
            response = await _get(opal, token)
    [line] = starting_with(logs.emitted, _FAILED)
    assert not [record for record in logs.emitted if token in record["message"]]
    return response, line, token


@contextlib.asynccontextmanager
async def _tcp_server(handler, ssl=None):
    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=ssl)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_an_unreachable_host_is_logged_with_the_connect_error():
    response, line, token = await _fetch_failure("http://127.0.0.1:9/config")
    assert response.status_code == 502
    assert "ClientConnectorError" in line["message"]
    assert "127.0.0.1:9" in line["message"]
    assert line["level"].name == "WARNING"
    assert token not in line["message"]
    assert response.json()["detail"] == (
        "Could not get the data config: the external source could not be reached"
    )


@pytest.mark.asyncio
async def test_a_tls_failure_is_logged_with_its_reason(tls_cert):
    async def handler(reader, writer):
        await reader.read(100)
        writer.close()

    async with _tcp_server(handler, ssl=tls_cert.context) as port:
        response, line, _ = await _fetch_failure(f"https://127.0.0.1:{port}/config")
    assert response.status_code == 502
    assert "certificate verify failed" in line["message"].lower()


@pytest.mark.asyncio
async def test_no_answer_in_time_is_logged_with_the_limit(monkeypatch):
    monkeypatch.setattr(external_source, "EXTERNAL_SOURCE_TIMEOUT_SECONDS", 0.2)

    async def handler(reader, writer):
        await asyncio.sleep(2)
        writer.close()

    async with _tcp_server(handler) as port:
        response, line, _ = await _fetch_failure(f"http://127.0.0.1:{port}/config")
    assert response.status_code == 502
    assert "no answer within 0.2 s" in line["message"]


@pytest.mark.asyncio
async def test_a_url_with_credentials_is_logged_with_them_masked():
    response, line, token = await _fetch_failure(
        "http://user:s3cret-pw@127.0.0.1:9/config?token=s3cret-query"
    )
    assert response.status_code == 502
    assert "ValueError" in line["message"]
    for secret in ("s3cret-pw", "s3cret-query", token):
        assert secret not in line["message"]
        assert secret not in response.text


@pytest.mark.asyncio
async def test_a_bug_is_not_turned_into_a_502(monkeypatch):
    def broken(*args, **kwargs):
        raise TypeError("a bug in the fetch")

    monkeypatch.setattr(external_source.aiohttp, "ClientSession", broken)
    with pytest.raises(TypeError, match="a bug in the fetch"):
        async with _opal("http://127.0.0.1:9/config") as opal:
            await _get(opal, _token())
