"""The client API applies the server's token checks.

OPAL_AUTH_REQUIRE_EXP and OPAL_AUTH_REVOKED_TOKEN_IDS, the variables the
server reads, apply to the client API too: with the first on, a token
without an exp claim is refused (401); a token whose jti or sub is in
the second is refused, a UUID id in any of its forms. Both are off by
default, as on the server. The client reads the second as the server
does, comma-separated ids or a JSON list of strings, and does not start
with a value in another form.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import OpalClientConfig, opal_client_config
from opal_common.authentication.revoked_token_ids import parse_revoked_token_ids
from opal_common.authentication.types import JWTAlgorithm
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records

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


def _api(monkeypatch, require_exp=False, revoked="[]") -> TestClient:
    """The API of a client with these settings; ``revoked`` is
    OPAL_AUTH_REVOKED_TOKEN_IDS as the environment variable gives it."""
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", RSA_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", False)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm.RS256)
    monkeypatch.setattr(
        opal_client_config, "AUTH_REQUIRE_EXP", require_exp, raising=False
    )
    monkeypatch.setenv("OPAL_AUTH_REVOKED_TOKEN_IDS", revoked)
    monkeypatch.setattr(
        opal_client_config,
        "AUTH_REVOKED_TOKEN_IDS",
        OpalClientConfig(prefix="OPAL_").AUTH_REVOKED_TOKEN_IDS,
    )
    client = OpalClient(
        inline_opa_enabled=False, data_updater=False, policy_updater=False
    )
    return TestClient(client.app)


def _status(api: TestClient, token: str) -> int:
    return api.get(
        "/callbacks", headers={"Authorization": f"Bearer {token}"}
    ).status_code


def test_both_checks_are_off_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_AUTH_REVOKED_TOKEN_IDS", raising=False)
    config = OpalClientConfig(prefix="OPAL_")
    assert config.AUTH_REQUIRE_EXP is False
    assert parse_revoked_token_ids(config.AUTH_REVOKED_TOKEN_IDS) == []


def test_by_default_a_token_without_exp_is_accepted(monkeypatch):
    api = _api(monkeypatch)

    assert _status(api, _token(uuid4().hex, expires=False)) == 200


@pytest.mark.parametrize("expires, expected", [(False, 401), (True, 200)])
def test_with_require_exp_a_token_without_exp_is_refused(
    monkeypatch, expires, expected
):
    api = _api(monkeypatch, require_exp=True)

    assert _status(api, _token(uuid4().hex, expires=expires)) == expected


@pytest.mark.parametrize(
    "written",
    ["{revoked}", "{kept}, {revoked}", '["{revoked}"]', '["{kept}", "{revoked}"]'],
    ids=["one id", "comma-separated", "JSON list", "JSON list of two"],
)
def test_a_revoked_token_is_refused(monkeypatch, written):
    revoked, kept, other = uuid4().hex, uuid4().hex, uuid4().hex
    api = _api(monkeypatch, revoked=written.format(revoked=revoked, kept=kept))

    assert _status(api, _token(revoked)) == 401
    assert _status(api, _token(other)) == 200


def test_a_uuid_id_is_revoked_in_any_of_its_forms(monkeypatch):
    """A token's sub is 32 hex digits; POST /token reports the id
    hyphenated."""
    revoked = uuid4()
    api = _api(monkeypatch, revoked=str(revoked).upper())

    assert _status(api, _token(revoked.hex)) == 401


@pytest.mark.parametrize("written", ["abc123;def456", "abc123 def456", '["abc123"'])
def test_the_client_does_not_start_with_a_value_it_cannot_read(monkeypatch, written):
    # The client sets up its own log sinks, which would drop the capture's.
    monkeypatch.setattr("opal_client.client.configure_logs", lambda: None)
    with capture_records() as logs:
        with pytest.raises(ValueError, match="OPAL_AUTH_REVOKED_TOKEN_IDS"):
            _api(monkeypatch, revoked=written)
    [line] = [r for r in logs.emitted if r["level"].name == "ERROR"]
    assert "OPAL_AUTH_REVOKED_TOKEN_IDS" in line["message"]
    assert "abc123" not in line["message"]
