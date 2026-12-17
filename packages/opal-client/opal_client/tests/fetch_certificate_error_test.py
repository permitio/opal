"""An OPAL server whose TLS certificate does not verify fails the client's bundle fetch at once.

It fails the client's policy bundle fetch with FetchCertificateError, which names the
masked URL and OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE and
OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED, the settings that trust a
private CA. The fetch is not retried: the same certificate would fail again.

With the default retry settings (OPAL_POLICY_UPDATER_CONN_RETRY: five
attempts) such a server used to be tried five times, and the fetch then failed
with the HTTP client's own TLS error. A data source's fetch, which the HTTP
fetch provider makes, is covered by opal_common's http_fetch_custom_ca_test.

The server here presents a self-signed certificate for 127.0.0.1.
"""

import asyncio
from typing import TYPE_CHECKING

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy.options import ConnRetryOptions
from opal_common.config import opal_common_config
from opal_common.fetcher.tests.http_fetch_custom_ca_test import (
    _count_handshakes,
    _self_signed,
    _Tls,
)
from opal_common.http_utils import FetchCertificateError, redact_url

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

DATA = {"served": "over TLS"}
SETTINGS = (
    "OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE",
    "OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED",
)


@pytest.fixture
def tls(tmp_path: Path) -> _Tls:
    return _self_signed(tmp_path)


@pytest.fixture
def handshakes(tls: _Tls) -> list[str | None]:
    return _count_handshakes(tls.context)


async def _data(_request: web.Request) -> web.Response:
    return web.json_response(DATA)


@pytest_asyncio.fixture
async def server(tls: _Tls) -> AsyncIterator[TestServer]:
    app = web.Application()
    app.router.add_get("/data", _data)
    test_server = TestServer(app)
    await test_server.start_server(ssl=tls.context)
    try:
        yield test_server
    finally:
        await test_server.close()


@pytest.fixture
def untrusted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", False)
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("untrusted")
async def test_a_server_whose_certificate_does_not_verify_fails_the_bundle_at_once(
    server: TestServer, handshakes: list[str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: PolicyFetcher retrying a certificate failure waits an hour here.

    It waits before the second of its five attempts.
    """
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=5, wait_time=3600),
    )
    fetcher = PolicyFetcher(backend_url=f"https://{server.host}:{server.port}")

    with pytest.raises(FetchCertificateError) as failure:
        async with asyncio.timeout(30):
            await fetcher.fetch_policy_bundle()

    message = str(failure.value)
    assert redact_url(fetcher.policy_endpoint_url) in message
    assert "self-signed certificate" in message
    for setting in SETTINGS:
        assert setting in message
    assert len(handshakes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [b"", b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n"],
    ids=["closed", "plain-http"],
)
async def test_a_tls_handshake_that_fails_otherwise_is_still_retried(
    reply: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TLS handshake that fails without a verdict on the certificate is retried.

    A server that closes the connection during the TLS handshake, or answers it in plain
    HTTP, fails it without a verdict on its certificate: that is retried.

    Mutations: every TLS or connection error taken for a certificate failure,
    or any SSL error in the chain, stops after the first attempt.
    """
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=3, wait_time=0),
    )
    connections: list[object] = []

    async def answer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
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
