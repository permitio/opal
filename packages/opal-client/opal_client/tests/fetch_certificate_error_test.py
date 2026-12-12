"""A data source, or the OPAL server, whose TLS certificate does not verify
fails the client's fetch at once with FetchCertificateError, which names the
masked URL and OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE and
OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED, the settings that trust a
private CA. The fetch is not retried: the same certificate would fail again.

With the default retry settings (OPAL_DATA_UPDATER_CONN_RETRY,
OPAL_POLICY_UPDATER_CONN_RETRY: five attempts) such a source used to be tried
five times, and the fetch then failed with the HTTP client's own TLS error, or,
for a data fetch whose attempts outlasted OPAL_FETCHING_CALLBACK_TIMEOUT, with
a timeout.

The server here presents a self-signed certificate for 127.0.0.1.
"""

import asyncio
import time
from typing import List, Optional

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy.options import ConnRetryOptions
from opal_common.config import opal_common_config
from opal_common.fetcher.tests.http_fetch_custom_ca_test import _self_signed, _Tls
from opal_common.http_utils import FetchCertificateError, redact_url

DATA = {"served": "over TLS"}
#: A local TLS failure takes milliseconds; five attempts with the default
#: waits between them take seconds.
AT_ONCE_SECONDS = 2
SETTINGS = (
    "OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE",
    "OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED",
)


@pytest.fixture
def tls(tmp_path) -> _Tls:
    return _self_signed(tmp_path)


@pytest.fixture
def handshakes(tls) -> List[Optional[str]]:
    """One entry per TLS handshake a client starts with the server."""
    started = []
    tls.context.sni_callback = lambda _conn, name, _context: started.append(name)
    return started


async def _data(request):
    return web.json_response(DATA)


@pytest_asyncio.fixture
async def server(tls):
    app = web.Application()
    app.router.add_get("/data", _data)
    test_server = TestServer(app)
    await test_server.start_server(ssl=tls.context)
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
def untrusted(monkeypatch):
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", False
    )
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", None)


def _assert_names_the_failure(error: FetchCertificateError, url: str) -> None:
    message = str(error)
    assert redact_url(url) in message
    assert "secret-token" not in message
    assert "self-signed certificate" in message
    for setting in SETTINGS:
        assert setting in message


@pytest.mark.asyncio
async def test_a_data_source_whose_certificate_does_not_verify_fails_at_once(
    server, handshakes, http_client, untrusted
):
    """Mutation: FetchCertificateError retried by BaseFetchProvider.fetch makes
    five handshakes, and the fetch ends in TimeoutError after 10 s."""
    url = str(server.make_url("/data").with_query(token="secret-token"))

    started = time.monotonic()
    async with DataFetcher() as fetcher:
        with pytest.raises(FetchCertificateError) as failure:
            await fetcher.handle_url(url, config=None, data=None)
    elapsed = time.monotonic() - started

    _assert_names_the_failure(failure.value, url)
    assert len(handshakes) == 1
    assert elapsed < AT_ONCE_SECONDS


@pytest.mark.asyncio
async def test_with_the_ca_file_set_the_data_source_is_fetched(
    server, tls, http_client, monkeypatch
):
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", True
    )
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", str(tls.ca_file)
    )

    async with DataFetcher() as fetcher:
        result = await fetcher.handle_url(
            str(server.make_url("/data")), config=None, data=None
        )

    assert result == DATA


@pytest.mark.asyncio
async def test_a_server_whose_certificate_does_not_verify_fails_the_bundle_at_once(
    server, handshakes, untrusted
):
    """Mutation: PolicyFetcher retrying a certificate failure makes five
    handshakes."""
    fetcher = PolicyFetcher(backend_url=f"https://{server.host}:{server.port}")

    started = time.monotonic()
    with pytest.raises(FetchCertificateError) as failure:
        await fetcher.fetch_policy_bundle()
    elapsed = time.monotonic() - started

    _assert_names_the_failure(failure.value, fetcher.policy_endpoint_url)
    assert len(handshakes) == 1
    assert elapsed < AT_ONCE_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [b"", b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n"],
    ids=["closed", "plain-http"],
)
async def test_a_tls_handshake_that_fails_otherwise_is_still_retried(
    reply, monkeypatch
):
    """A server that closes the connection during the TLS handshake, or
    answers it in plain HTTP, fails it without a verdict on its certificate:
    that is retried.

    Mutations: every TLS or connection error taken for a certificate failure,
    or any SSL error in the chain, stops after the first attempt."""
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=3, wait_time=0),
    )
    connections = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        connections.append(writer.get_extra_info("peername"))
        writer.write(reply)
        await writer.drain()
        writer.close()

    not_tls = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = not_tls.sockets[0].getsockname()[1]
    try:
        fetcher = PolicyFetcher(backend_url=f"https://127.0.0.1:{port}")
        with pytest.raises(aiohttp.ClientError):
            await fetcher.fetch_policy_bundle()
    finally:
        not_tls.close()
        await not_tls.wait_closed()

    assert len(connections) == 3
