"""The inline OPA's health check uses the policy store's TLS settings.

OPA can serve TLS with a certificate from a private CA, and ask its callers for a certificate. The
client's other requests to it use OPAL_POLICY_STORE_TLS_CA and the client certificate settings; a
health check that did not would fail for good, and the client would load nothing into OPA.
"""

import datetime as dt
import ipaddress
import ssl
from collections.abc import AsyncIterator
from pathlib import Path
from typing import NamedTuple

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from opal_client.config import opal_client_config
from opal_client.engine.runner import OpaRunner


class _Certificate(NamedTuple):
    cert: Path
    key: Path


def _self_signed(where: Path, name: str) -> _Certificate:
    """A certificate for 127.0.0.1 that only a party given its file trusts."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([address]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    paths = _Certificate(where / f"{name}.pem", where / f"{name}.key")
    paths.cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    paths.key.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return paths


async def _health(_request: web.Request) -> web.Response:
    return web.json_response({})


@pytest.fixture
def opa_certificate(tmp_path: Path) -> _Certificate:
    return _self_signed(tmp_path, "opa")


@pytest.fixture
def client_certificate(tmp_path: Path) -> _Certificate:
    return _self_signed(tmp_path, "client")


@pytest_asyncio.fixture(params=[False, True], ids=["private-ca", "client-certificate"])
async def asks_for_a_certificate(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    opa_certificate: _Certificate,
    client_certificate: _Certificate,
) -> AsyncIterator[bool]:
    """An OPA that serves TLS at OPAL_POLICY_STORE_URL; whether it asks for a certificate."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*opa_certificate)
    if request.param:
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(client_certificate.cert)
    app = web.Application()
    app.router.add_get("/health", _health)
    server = TestServer(app)
    await server.start_server(ssl=context)
    url = str(server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", url)
    yield bool(request.param)
    await server.close()


@pytest.mark.asyncio
async def test_an_opa_the_policy_store_settings_trust_is_healthy(
    monkeypatch: pytest.MonkeyPatch,
    opa_certificate: _Certificate,
    client_certificate: _Certificate,
    *,
    asks_for_a_certificate: bool,
) -> None:
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_TLS_CA", str(opa_certificate.cert))
    if asks_for_a_certificate:
        cert, key = client_certificate
        monkeypatch.setattr(opal_client_config, "POLICY_STORE_TLS_CLIENT_CERT", str(cert))
        monkeypatch.setattr(opal_client_config, "POLICY_STORE_TLS_CLIENT_KEY", str(key))

    assert await OpaRunner().health_check()


@pytest.mark.usefixtures("asks_for_a_certificate")
@pytest.mark.asyncio
async def test_an_opa_the_policy_store_settings_do_not_trust_is_not_healthy() -> None:
    assert not await OpaRunner().health_check()
