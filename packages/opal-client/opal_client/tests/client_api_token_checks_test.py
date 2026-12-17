"""The client API applies the server's token checks.

OPAL_AUTH_REQUIRE_EXP and OPAL_AUTH_REVOKED_TOKEN_IDS, the variables the
server reads, apply to the client API too: with the first on, the
default as on the server, a token without an exp claim is refused (401),
and false accepts it; a token whose jti or sub is in the second is
refused, a UUID id in any of its forms, and by default none is. The
client reads the second as the server does, comma-separated ids or a
JSON list of strings, and does not start with a value in another form.
"""

from datetime import UTC, datetime, timedelta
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


def _token(subject: str, *, expires: bool = True) -> str:
    claims: dict[str, object] = {
        "sub": subject,
        "peer_type": "listener",
        "aud": opal_common_config.AUTH_JWT_AUDIENCE,
        "iss": opal_common_config.AUTH_JWT_ISSUER,
    }
    if expires:
        claims["exp"] = datetime.now(UTC) + timedelta(minutes=5)
    return jwt.encode(claims, RSA_KEY, algorithm="RS256")


def _api(
    monkeypatch: pytest.MonkeyPatch, require_exp: str | None = None, revoked: str = "[]"
) -> TestClient:
    """The API of a client with these settings, as the environment variables give them.

    ``require_exp`` is OPAL_AUTH_REQUIRE_EXP, ``None`` for unset; ``revoked`` is
    OPAL_AUTH_REVOKED_TOKEN_IDS.
    """
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", RSA_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", False)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm.RS256)
    if require_exp is None:
        monkeypatch.delenv("OPAL_AUTH_REQUIRE_EXP", raising=False)
    else:
        monkeypatch.setenv("OPAL_AUTH_REQUIRE_EXP", require_exp)
    monkeypatch.setenv("OPAL_AUTH_REVOKED_TOKEN_IDS", revoked)
    fresh = OpalClientConfig(prefix="OPAL_")
    monkeypatch.setattr(opal_client_config, "AUTH_REQUIRE_EXP", fresh.AUTH_REQUIRE_EXP)
    monkeypatch.setattr(opal_client_config, "AUTH_REVOKED_TOKEN_IDS", fresh.AUTH_REVOKED_TOKEN_IDS)
    client = OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False)  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it
    return TestClient(client.app)


def _status(api: TestClient, token: str) -> int:
    # starlette types its responses with httpx2, which is not installed, so ty sees no int here
    return int(api.get("/callbacks", headers={"Authorization": f"Bearer {token}"}).status_code)


def test_by_default_exp_is_required_and_no_token_is_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPAL_AUTH_REQUIRE_EXP", raising=False)
    monkeypatch.delenv("OPAL_AUTH_REVOKED_TOKEN_IDS", raising=False)
    config = OpalClientConfig(prefix="OPAL_")
    assert config.AUTH_REQUIRE_EXP is True
    assert parse_revoked_token_ids(config.AUTH_REVOKED_TOKEN_IDS) == []


@pytest.mark.parametrize("written", [None, "true"], ids=["unset", "true"])
@pytest.mark.parametrize(("expires", "expected"), [(False, 401), (True, 200)])
def test_a_token_without_exp_is_refused_by_default_and_with_true(
    monkeypatch: pytest.MonkeyPatch, written: str | None, *, expires: bool, expected: int
) -> None:
    api = _api(monkeypatch, require_exp=written)

    assert _status(api, _token(uuid4().hex, expires=expires)) == expected


@pytest.mark.parametrize("expires", [False, True])
def test_with_false_a_token_without_exp_is_accepted(
    monkeypatch: pytest.MonkeyPatch, *, expires: bool
) -> None:
    api = _api(monkeypatch, require_exp="false")

    assert _status(api, _token(uuid4().hex, expires=expires)) == 200


@pytest.mark.parametrize(
    "written",
    ["{revoked}", "{kept}, {revoked}", '["{revoked}"]', '["{kept}", "{revoked}"]'],
    ids=["one id", "comma-separated", "JSON list", "JSON list of two"],
)
def test_a_revoked_token_is_refused(monkeypatch: pytest.MonkeyPatch, written: str) -> None:
    revoked, kept, other = uuid4().hex, uuid4().hex, uuid4().hex
    api = _api(monkeypatch, revoked=written.format(revoked=revoked, kept=kept))

    assert _status(api, _token(revoked)) == 401
    assert _status(api, _token(other)) == 200


def test_a_uuid_id_is_revoked_in_any_of_its_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token's sub is 32 hex digits; POST /token reports the id hyphenated."""
    revoked = uuid4()
    api = _api(monkeypatch, revoked=str(revoked).upper())

    assert _status(api, _token(revoked.hex)) == 401


@pytest.mark.parametrize("written", ["abc123;def456", "abc123 def456", '["abc123"'])
def test_the_client_does_not_start_with_a_value_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    # The client sets up its own log sinks, which would drop the capture's.
    monkeypatch.setattr("opal_client.client.configure_logs", lambda: None)
    with (
        capture_records() as logs,
        pytest.raises(ValueError, match="OPAL_AUTH_REVOKED_TOKEN_IDS"),
    ):
        _api(monkeypatch, revoked=written)
    [line] = [r for r in logs.emitted if r["level"].name == "ERROR"]
    assert "OPAL_AUTH_REVOKED_TOKEN_IDS" in line["message"]
    assert "abc123" not in line["message"]
