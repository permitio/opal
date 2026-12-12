"""The HTTP fetch provider trusts the CA in OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE
(with OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED on) with either HTTP client:
aiohttp takes the context per request, httpx per client.

The server here presents a self-signed certificate for 127.0.0.1, which no
default trust store holds: without the setting a fetch from it fails.
"""

import datetime
import ipaddress
import ssl
from dataclasses import dataclass
from pathlib import Path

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
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from tenacity import stop_after_attempt

DATA = {"served": "over TLS"}


@dataclass
class _Tls:
    """``ca_file``: the server's self-signed certificate, for a client to trust;
    ``context``: a server context that presents it."""

    ca_file: Path
    context: ssl.SSLContext


def _self_signed(where: Path) -> _Tls:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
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
def tls(tmp_path) -> _Tls:
    return _self_signed(tmp_path)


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


async def _fetch(url: str):
    provider = HttpFetchProvider(
        HttpFetchEvent(url=url, config=HttpFetcherConfig(is_json=True))
    )
    provider.set_retry_config({"stop": stop_after_attempt(1), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


@pytest.mark.asyncio
async def test_a_fetch_trusts_a_server_whose_certificate_the_custom_ca_signed(
    server, tls, http_client, monkeypatch
):
    """Mutation: the httpx client built without the custom context (no
    ``verify``) fails the httpx case with CERTIFICATE_VERIFY_FAILED."""
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", True
    )
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", str(tls.ca_file)
    )

    assert await _fetch(str(server.make_url("/data"))) == DATA


@pytest.mark.asyncio
async def test_without_the_custom_ca_the_server_s_certificate_is_refused(
    server, http_client, monkeypatch
):
    """The premise of the test above: the server's certificate is trusted
    only through the setting."""
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", False
    )
    monkeypatch.setattr(opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", None)

    with pytest.raises(
        (httpx.ConnectError, aiohttp.ClientConnectorCertificateError),
        match="CERTIFICATE_VERIFY_FAILED",
    ):
        await _fetch(str(server.make_url("/data")))
