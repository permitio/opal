"""The HTTP fetch provider trusts the CA in OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE.

It does, with OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED on, with either HTTP client:
aiohttp takes the context per request, httpx per client.

The server here presents a self-signed certificate for 127.0.0.1, which no
default trust store holds: without the setting a fetch from it fails at once,
with FetchCertificateError naming the URL, why the certificate did not verify
and the two settings that trust a private CA. It is not retried, as the same
certificate would fail again; a connection that fails otherwise still is.
"""

import datetime as dt
import ipaddress
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Never

import aiohttp
import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from opal_common.config import opal_common_config
from opal_common.fetcher.tests.conftest import fetch_once
from opal_common.http_utils import FetchCertificateError, redact_url
from opal_common.tests.keyless_start import free_port
from yarl import URL

DATA = {"served": "over TLS"}


@dataclass
class _Tls:
    """A self-signed server certificate, and a server context that presents it.

    ``ca_file``: the server's self-signed certificate, for a client to trust;
    ``context``: a server context that presents it.
    """

    ca_file: Path
    context: ssl.SSLContext


def _self_signed(where: Path) -> _Tls:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = where / "ca.pem"
    key_path = where / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return _Tls(cert_path, context)


@pytest.fixture
def tls(tmp_path: Path) -> _Tls:
    return _self_signed(tmp_path)


def _count_handshakes(context: ssl.SSLContext) -> list[str | None]:
    """One entry per TLS handshake a client starts with the server.

    Each entry is the name it asks for: None, for an IP address.

    The callback can run twice in one handshake: OpenSSL 4 answers a
    client's first hello by asking it for another key share.
    """
    started: list[str | None] = []
    connections: list[ssl.SSLObject] = []

    def count(connection: ssl.SSLObject, name: str | None, _context: ssl.SSLContext) -> None:
        if not any(connection is seen for seen in connections):
            connections.append(connection)
            started.append(name)

    context.sni_callback = count
    return started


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


@pytest_asyncio.fixture
async def plain_http(server: TestServer) -> AsyncIterator[TestServer]:
    """A server without TLS whose /data redirects to the TLS server's."""

    async def redirect(_request: web.Request) -> Never:
        raise web.HTTPFound(str(server.make_url("/data")))

    app = web.Application()
    app.router.add_get("/data", redirect)
    test_server = TestServer(app)
    await test_server.start_server()
    try:
        yield test_server
    finally:
        await test_server.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_fetch_trusts_a_server_whose_certificate_the_custom_ca_signed(
    server: TestServer, tls: _Tls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: the httpx client built without the custom context fails the httpx case.

    Built without the custom context (no ``verify``), it fails with CERTIFICATE_VERIFY_FAILED.
    """
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", True)
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", str(tls.ca_file))

    assert await fetch_once(str(server.make_url("/data"))) == DATA


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_without_the_custom_ca_the_certificate_fails_the_fetch_at_once_by_name(
    server: TestServer, handshakes: list[str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The premise of the test above: the server's certificate is trusted only through the setting.

    The failure names the masked URL, the reason and both settings, and is not retried.

    Mutations: FetchCertificateError retried by BaseFetchProvider.fetch makes
    three handshakes; the httpx ConnectError not read for its cause raises it
    unnamed; the URL unmasked shows the password and token; the host:port
    aiohttp connected to named though it is the URL's repeats the server.
    """
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", False)
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", None)
    url = str(
        server.make_url("/data")
        .with_user("reader")
        .with_password("pa55word")
        .with_query(token="t0ken")
    )

    with pytest.raises(FetchCertificateError) as failure:
        await fetch_once(url, attempts=3)

    message = str(failure.value)
    assert redact_url(url) in message
    assert "pa55word" not in message
    assert "t0ken" not in message
    assert "the server's TLS certificate did not verify" in message
    assert "self-signed certificate" in message
    assert "OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE" in message
    assert "OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED" in message
    assert len(handshakes) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_with_another_ca_file_the_failure_says_only_that_file_is_trusted(
    server: TestServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE is in use, the system's CAs are not trusted.

    The failure says so, and names the file, rather than asking for the two settings, which
    are set already.

    Mutation: the one message for every case asks for them again.
    """
    other_ca = tmp_path / "other"
    other_ca.mkdir()
    ca_file = str(_self_signed(other_ca).ca_file)
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", True)
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", ca_file)

    with pytest.raises(FetchCertificateError) as failure:
        await fetch_once(str(server.make_url("/data")))

    message = str(failure.value)
    assert "To trust a private CA" not in message
    assert (
        f"OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE ({ca_file}) is in use: only the "
        "CA certificates in it are trusted, not the system's" in message
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_certificate_for_another_host_fails_the_fetch_at_once_by_its_reason(
    server: TestServer,
    tls: _Tls,
    handshakes: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the CA trusted, a certificate that does not name the host asked for fails too.

    It fails at once, and the message gives OpenSSL's reason.

    Mutation: the reason read from the error's ``reason`` rather than its
    ``verify_message`` gives only CERTIFICATE_VERIFY_FAILED.
    """
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", True)
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", str(tls.ca_file))
    url = f"https://localhost:{server.port}/data"

    attempts = 3
    with pytest.raises(FetchCertificateError) as failure:
        await fetch_once(url, attempts=attempts)

    assert "certificate is not valid for 'localhost'" in str(failure.value)
    assert set(handshakes) == {"localhost"}
    # Not always one: aiohttp tries each address of the name, and a container's localhost has two.
    assert len(handshakes) < attempts, "it was tried again"


@pytest.mark.asyncio
async def test_a_redirect_to_a_server_whose_certificate_does_not_verify_names_it(
    server: TestServer,
    plain_http: TestServer,
    handshakes: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aiohttp follows redirects (httpx, as OPAL builds it, does not).

    The certificate that failed is that of the server redirected to, and the message names it
    beside the URL fetched.

    Mutation: a message without the host:port aiohttp connected to names
    only the plain HTTP server, which has no certificate.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", False)
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", None)
    url = str(plain_http.make_url("/data"))

    with pytest.raises(FetchCertificateError) as failure:
        await fetch_once(url, attempts=3)

    message = str(failure.value)
    assert f"Fetching {url} failed" in message
    assert f"the TLS certificate of 127.0.0.1:{server.port} did not verify" in message
    assert len(handshakes) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_server_that_does_not_speak_tls_is_still_retried(plain_http: TestServer) -> None:
    """A TLS handshake with a server that answers in plain HTTP fails with an SSL error.

    That error is no verdict on a certificate: it is retried.

    Mutation: any SSL error in the chain taken for a certificate failure stops
    after the first attempt.
    """
    attempts: list[int] = []
    url = f"https://127.0.0.1:{plain_http.port}/data"

    with pytest.raises((aiohttp.ClientConnectorSSLError, httpx.ConnectError)):
        await fetch_once(
            url,
            attempts=3,
            on_attempt=lambda state: attempts.append(state.attempt_number),
        )

    assert attempts == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_refused_connection_is_still_retried() -> None:
    """Mutation: every connection error taken for a certificate failure stops after one attempt."""
    attempts: list[int] = []
    url = str(URL.build(scheme="https", host="127.0.0.1", port=free_port(), path="/"))

    with pytest.raises((aiohttp.ClientConnectorError, httpx.ConnectError)):
        await fetch_once(
            url,
            attempts=3,
            on_attempt=lambda state: attempts.append(state.attempt_number),
        )

    assert attempts == [1, 2, 3]
