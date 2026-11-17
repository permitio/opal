"""Authentication on the opal-client API.

opal-client verifies tokens on its API with OPAL_AUTH_PUBLIC_KEY. A set
key that cannot verify tokens of OPAL_AUTH_JWT_ALGORITHM stops the
client at startup; only an unset key runs the API without
authentication.

The tests build the real OpalClient app.
"""

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def _opal_client(**kwargs) -> OpalClient:
    return OpalClient(
        inline_opa_enabled=False, data_updater=False, policy_updater=False, **kwargs
    )


def _use_key(monkeypatch, public_key, algorithm: JWTAlgorithm):
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", public_key)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", algorithm)


@pytest.mark.parametrize(
    "public_key, algorithm",
    [
        (RSA_KEY.public_key(), JWTAlgorithm.ES256),
        (EC_KEY.public_key(), JWTAlgorithm.EdDSA),
        (EC_KEY.public_key(), JWTAlgorithm.RS256),
    ],
    ids=["RSA key, ES256", "EC key, EdDSA", "EC key, RS256"],
)
def test_a_key_that_cannot_verify_the_algorithm_stops_the_client(
    monkeypatch, public_key, algorithm
):
    _use_key(monkeypatch, public_key, algorithm)

    with pytest.raises(ValueError, match="OPAL_AUTH_PUBLIC_KEY"):
        _opal_client()


def test_with_a_matching_key_the_listener_routes_need_a_token(monkeypatch):
    _use_key(monkeypatch, RSA_KEY.public_key(), JWTAlgorithm.RS256)

    client = _opal_client()

    assert client.verifier.enabled
    api = TestClient(client.app)
    assert api.get("/callbacks").status_code == 401
    assert api.get("/policy-store/config").status_code == 401


def test_without_a_key_the_client_runs_without_api_authentication(monkeypatch):
    _use_key(monkeypatch, None, JWTAlgorithm.RS256)

    client = _opal_client()

    assert client.verifier.enabled is False
    assert TestClient(client.app).get("/callbacks").status_code == 200
