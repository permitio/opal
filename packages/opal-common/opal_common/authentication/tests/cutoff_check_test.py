"""A verifier may refuse a token for when it was issued: ``set_cutoff_check``.

Whoever holds the verifier gives it a check, which is told the claims of each token that is
otherwise accepted. Without one, as on a server without scopes and in opal-client, no token is
refused for when it was issued.
"""

import time
from typing import cast
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from opal_common.authentication.types import JWTAlgorithm, JWTClaims
from opal_common.authentication.verifier import JWTVerifier, Unauthorized
from opal_common.monitoring import metrics

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(**claims: object) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 3600,
        **claims,
    }
    return jwt.encode(payload, PRIVATE_KEY, algorithm="RS256")


def _verifier() -> JWTVerifier:
    return JWTVerifier(
        PRIVATE_KEY.public_key(),
        JWTAlgorithm.RS256,
        AUDIENCE,
        ISSUER,
        revoked_token_ids=["revoked"],
    )


@pytest.fixture
def results(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The ``result`` each verification is counted with."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "increment", lambda _name, tags: counted.append(tags["result"]))
    return counted


class _Check:
    """Refuses the tokens of ``tenant-a``, and keeps the claims it was told."""

    def __init__(self) -> None:
        self.asked: list[JWTClaims] = []

    def __call__(self, claims: JWTClaims) -> bool:
        self.asked.append(claims)
        return bool(claims.get("tenant") == "tenant-a")


def test_a_token_the_check_refuses_is_refused_and_counted_as_such(results: list[str]) -> None:
    verifier = _verifier()
    verifier.set_cutoff_check(_Check())

    with pytest.raises(Unauthorized) as refused:
        verifier.verify(_token(tenant="tenant-a"))

    # Unauthorized's detail is a dict; starlette declares a str
    detail = cast(object, refused.value.detail)
    assert isinstance(detail, dict)
    assert detail["error"] == "Access token was issued before its scope's cutoff"
    assert results == ["before_cutoff"]


def test_another_token_is_accepted(results: list[str]) -> None:
    verifier, check = _verifier(), _Check()
    verifier.set_cutoff_check(check)

    claims = verifier.verify(_token(tenant="tenant-b"))

    assert check.asked == [claims]
    assert results == ["ok"]


@pytest.mark.parametrize(
    ("claims", "result"),
    [({"jti": "revoked"}, "revoked"), ({"exp": 1}, "expired"), ({"aud": "other"}, "invalid")],
    ids=["revoked", "expired", "another audience"],
)
def test_a_token_refused_for_another_reason_is_not_checked(
    results: list[str], claims: dict[str, object], result: str
) -> None:
    verifier, check = _verifier(), _Check()
    verifier.set_cutoff_check(check)

    with pytest.raises(Unauthorized):
        verifier.verify(_token(tenant="tenant-a", **claims))

    assert check.asked == []
    assert results == [result]


def test_without_a_check_no_token_is_refused_for_when_it_was_issued(results: list[str]) -> None:
    verifier = _verifier()
    claims = verifier.verify(_token(tenant="tenant-a", iat=1))
    assert not verifier.is_before_cutoff(claims)
    assert results == ["ok"]


def test_the_claims_of_an_accepted_token_can_be_checked_again() -> None:
    verifier = _verifier()
    claims = verifier.verify(_token(tenant="tenant-a"))
    verifier.set_cutoff_check(_Check())
    assert verifier.is_before_cutoff(claims)
