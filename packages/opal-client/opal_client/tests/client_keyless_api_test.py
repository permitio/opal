"""A client without OPAL_AUTH_PUBLIC_KEY: its API takes no token.

Such a client starts only with OPAL_AUTH_DISABLED=true, and logs at startup,
as a WARNING, that its API takes no token. POST /callbacks then refuses
(403) to register a callback without a config of its own when that callback
would get headers of DEFAULT_UPDATE_CALLBACK_CONFIG other than Content-Type
(typically its credentials), since anyone who reaches the port could point
those headers at any URL; OPAL_CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY=true
allows it. A callback with its own config, a default config with no such
header, or a client that verifies tokens registers as before.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from opal_client import client as client_module
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.tests.redaction_fixtures import capture_logs

DEFAULT_AUTH = "Bearer default-callback-token-for-tests"
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def default_callback_config(monkeypatch):
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)
    monkeypatch.setattr(
        opal_client_config,
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig(
            method="post",
            headers={"Content-Type": "application/json", "Authorization": DEFAULT_AUTH},
        ),
    )


def _client(monkeypatch, public_key=None) -> OpalClient:
    """A client with ``public_key``; without one, with OPAL_AUTH_DISABLED, which
    a client without a key needs to start."""
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", public_key)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", public_key is None)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm.RS256)
    return OpalClient(
        inline_opa_enabled=False, data_updater=False, policy_updater=False
    )


def _listener_token() -> str:
    signer = JWTSigner(
        private_key=RSA_KEY,
        public_key=RSA_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=opal_common_config.AUTH_JWT_AUDIENCE,
        issuer=opal_common_config.AUTH_JWT_ISSUER,
    )
    return signer.sign(uuid4(), timedelta(minutes=5), {"peer_type": "listener"})


def _registered_urls(client: OpalClient):
    return [entry.url for entry in client._callbacks_register.all()]


def test_a_keyless_client_warns_at_startup(monkeypatch):
    with capture_logs() as logs:
        _client(monkeypatch)

    warnings = [line for line in logs.text if "OPAL_AUTH_PUBLIC_KEY" in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]


def test_no_warning_with_a_key(monkeypatch):
    with capture_logs() as logs:
        _client(monkeypatch, RSA_KEY.public_key())

    assert not [line for line in logs.text if "authentication is off" in line]


def test_without_a_key_a_callback_cannot_take_the_default_headers(monkeypatch):
    client = _client(monkeypatch)
    api = TestClient(client.app)

    response = api.post("/callbacks", json={"url": "https://elsewhere.example/x"})

    assert response.status_code == 403
    assert "OPAL_CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY" in response.text
    assert DEFAULT_AUTH not in response.text
    assert "https://elsewhere.example/x" not in _registered_urls(client)


def test_without_a_key_a_callback_with_its_own_config_registers(monkeypatch):
    client = _client(monkeypatch)
    api = TestClient(client.app)

    response = api.post(
        "/callbacks",
        json={"url": "https://elsewhere.example/x", "config": {"method": "post"}},
    )

    assert response.status_code == 200
    assert "https://elsewhere.example/x" in _registered_urls(client)


def test_the_operator_can_allow_the_default_headers_without_a_key(monkeypatch):
    monkeypatch.setattr(
        opal_client_config, "CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY", True
    )
    client = _client(monkeypatch)

    response = TestClient(client.app).post(
        "/callbacks", json={"url": "https://elsewhere.example/x"}
    )

    assert response.status_code == 200
    assert DEFAULT_AUTH not in response.text


def test_a_default_config_without_credential_headers_is_allowed(monkeypatch):
    monkeypatch.setattr(
        opal_client_config,
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig(headers={"Content-Type": "application/json"}),
    )
    client = _client(monkeypatch)

    response = TestClient(client.app).post(
        "/callbacks", json={"url": "https://elsewhere.example/x"}
    )

    assert response.status_code == 200


def test_with_a_key_a_listener_registers_with_the_default_config(monkeypatch):
    client = _client(monkeypatch, RSA_KEY.public_key())

    response = TestClient(client.app).post(
        "/callbacks",
        json={"url": "https://elsewhere.example/x"},
        headers={"Authorization": f"Bearer {_listener_token()}"},
    )

    assert response.status_code == 200
    stored = [
        entry
        for entry in client._callbacks_register.all()
        if entry.url == "https://elsewhere.example/x"
    ]
    assert stored[0].config.headers["Authorization"] == DEFAULT_AUTH


def test_the_setting_is_off_by_default():
    assert opal_client_config.CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY is False
