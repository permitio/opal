"""The client API applies the server's token checks.

OPAL_AUTH_REQUIRE_EXP and OPAL_AUTH_REVOKED_TOKEN_IDS, the variables the
server reads, apply to the client API too: with the first on, a token
without an exp claim is refused (401); a token whose jti or sub is in
the second is refused. Both are off by default, as on the server.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(subject: str, expires: bool = True) -> str:
    claims = {
        "sub": subject,
        "peer_type": "listener",
        "aud": opal_common_config.AUTH_JWT_AUDIENCE,
        "iss": opal_common_config.AUTH_JWT_ISSUER,
    }
    if expires:
        claims["exp"] = datetime.now(timezone.utc) + timedelta(minutes=5)
    return jwt.encode(claims, RSA_KEY, algorithm="RS256")


def _api(monkeypatch, require_exp=False, revoked=()) -> TestClient:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", RSA_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm.RS256)
    monkeypatch.setattr(
        opal_client_config, "AUTH_REQUIRE_EXP", require_exp, raising=False
    )
    monkeypatch.setattr(
        opal_client_config, "AUTH_REVOKED_TOKEN_IDS", list(revoked), raising=False
    )
    client = OpalClient(
        inline_opa_enabled=False, data_updater=False, policy_updater=False
    )
    return TestClient(client.app)


def _status(api: TestClient, token: str) -> int:
    return api.get(
        "/callbacks", headers={"Authorization": f"Bearer {token}"}
    ).status_code


def test_both_checks_are_off_by_default():
    assert opal_client_config.AUTH_REQUIRE_EXP is False
    assert opal_client_config.AUTH_REVOKED_TOKEN_IDS == []


def test_by_default_a_token_without_exp_is_accepted(monkeypatch):
    api = _api(monkeypatch)

    assert _status(api, _token(uuid4().hex, expires=False)) == 200


@pytest.mark.parametrize("expires, expected", [(False, 401), (True, 200)])
def test_with_require_exp_a_token_without_exp_is_refused(
    monkeypatch, expires, expected
):
    api = _api(monkeypatch, require_exp=True)

    assert _status(api, _token(uuid4().hex, expires=expires)) == expected


def test_a_revoked_token_is_refused(monkeypatch):
    revoked, kept = uuid4().hex, uuid4().hex
    api = _api(monkeypatch, revoked=[revoked])

    assert _status(api, _token(revoked)) == 401
    assert _status(api, _token(kept)) == 200
