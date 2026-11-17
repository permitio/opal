"""A verifier may refuse revoked tokens, by their ``jti`` or ``sub``.

``POST /token`` gives every token a ``jti`` of its own, and its ``sub`` is
the request's ``id``. A verifier built with ``revoked_token_ids`` refuses a
token whose ``jti`` or ``sub`` is one of them with 401; by default none is.
"""

import time
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.authentication.verifier import JWTVerifier, Unauthorized

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(**claims) -> str:
    now = int(time.time())
    payload = {"sub": uuid4().hex, "aud": AUDIENCE, "iss": ISSUER, "iat": now}
    payload.update(claims)
    return jwt.encode(payload, PRIVATE_KEY, algorithm="RS256")


def _verifier(revoked=()) -> JWTVerifier:
    return JWTVerifier(
        PRIVATE_KEY.public_key(),
        JWTAlgorithm.RS256,
        AUDIENCE,
        ISSUER,
        revoked_token_ids=revoked,
    )


@pytest.mark.parametrize("claim", ["jti", "sub"])
def test_a_token_whose_id_is_revoked_is_refused(claim):
    token = _token(**{claim: "revoked-id"})
    with pytest.raises(Unauthorized) as refused:
        _verifier(revoked=["revoked-id"]).verify(token)
    assert refused.value.detail["error"] == "Access token is revoked"


@pytest.mark.parametrize(
    "claims", [{}, {"jti": "another-id"}], ids=["no jti", "another jti"]
)
def test_other_tokens_are_accepted(claims):
    assert _verifier(revoked=["revoked-id"]).verify(_token(**claims))


def test_by_default_no_token_is_revoked():
    assert _verifier().verify(_token(jti="revoked-id", sub="revoked-id"))


def test_a_signer_gives_each_token_a_jti_and_honours_revocation():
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


def _minute():
    from datetime import timedelta

    return timedelta(minutes=1)
