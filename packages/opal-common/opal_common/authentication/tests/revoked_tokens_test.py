"""A verifier may refuse revoked tokens, by their ``jti`` or ``sub``.

``POST /token`` gives every token a ``jti`` of its own, and its ``sub`` is
the request's ``id``. A verifier built with ``revoked_token_ids`` refuses a
token whose ``jti`` or ``sub`` is one of them with 401; by default none is.
"""

import time
from datetime import timedelta
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.authentication.verifier import JWTVerifier, Unauthorized

if TYPE_CHECKING:
    from collections.abc import Iterable

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(**claims: object) -> str:
    now = int(time.time())
    payload: dict[str, object] = {"sub": uuid4().hex, "aud": AUDIENCE, "iss": ISSUER, "iat": now}
    payload.update(claims)
    return jwt.encode(payload, PRIVATE_KEY, algorithm="RS256")


def _verifier(revoked: Iterable[str] = ()) -> JWTVerifier:
    return JWTVerifier(
        PRIVATE_KEY.public_key(),
        JWTAlgorithm.RS256,
        AUDIENCE,
        ISSUER,
        revoked_token_ids=revoked,
    )


@pytest.mark.parametrize("claim", ["jti", "sub"])
def test_a_token_whose_id_is_revoked_is_refused(claim: str) -> None:
    token = _token(**{claim: "revoked-id"})
    with pytest.raises(Unauthorized) as refused:
        _verifier(revoked=["revoked-id"]).verify(token)
    # Unauthorized's detail is a dict; starlette declares a str
    detail = cast("object", refused.value.detail)
    assert isinstance(detail, dict)
    assert detail["error"] == "Access token is revoked"


@pytest.mark.parametrize("claims", [{}, {"jti": "another-id"}], ids=["no jti", "another jti"])
def test_other_tokens_are_accepted(claims: dict[str, str]) -> None:
    assert _verifier(revoked=["revoked-id"]).verify(_token(**claims))


def test_by_default_no_token_is_revoked() -> None:
    assert _verifier().verify(_token(jti="revoked-id", sub="revoked-id"))


def test_a_signer_gives_each_token_a_jti_and_honours_revocation() -> None:
    signer = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    sub = uuid4()
    first = signer.verify(signer.sign(sub, token_lifetime=_minute()))
    second = signer.verify(signer.sign(sub, token_lifetime=_minute()))
    assert first["jti"] != second["jti"]
    assert len(first["jti"]) == 32

    revoking = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
        revoked_token_ids=[first["jti"]],
    )
    token = signer.sign(sub, token_lifetime=_minute(), jti=first["jti"])
    with pytest.raises(Unauthorized):
        revoking.verify(token)


def _minute() -> timedelta:
    return timedelta(minutes=1)


SUB = "3fa85f6457174562b3fc2c963f66afa6"
SUB_FORMS = [
    "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "3FA85F64-5717-4562-B3FC-2C963F66AFA6",
    "3FA85F6457174562B3FC2C963F66AFA6",
    SUB,
]


@pytest.mark.parametrize("revoked", SUB_FORMS)
@pytest.mark.parametrize("claim", ["jti", "sub"])
def test_a_uuid_id_is_revoked_in_any_of_its_forms(claim: str, revoked: str) -> None:
    """``POST /token`` writes ``sub`` as 32 hex digits.

    It reports the id it was issued for hyphenated; either form, in either case, revokes it.
    """
    with pytest.raises(Unauthorized):
        _verifier(revoked=[revoked]).verify(_token(**{claim: SUB}))
    with pytest.raises(Unauthorized):
        _verifier(revoked=[SUB]).verify(_token(**{claim: revoked}))


def test_another_uuid_is_not_revoked() -> None:
    other = "3fa85f64-5717-4562-b3fc-2c963f66afa7"
    assert _verifier(revoked=[other]).verify(_token(sub=SUB, jti=SUB))


@pytest.mark.parametrize("claim", ["jti", "sub"])
def test_an_id_that_is_not_a_uuid_is_compared_exactly(claim: str) -> None:
    assert _verifier(revoked=["Revoked-Id"]).verify(_token(**{claim: "revoked-id"}))
