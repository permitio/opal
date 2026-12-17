"""A verifier may require tokens to carry ``exp``.

A token without ``exp`` never expires. By default the verifier accepts one,
as it always has; built with ``require_exp`` it refuses one with 401.
"""

import time
from typing import Any, cast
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


def _token(*, with_exp: bool) -> str:
    now = int(time.time())
    claims: dict[str, object] = {"sub": uuid4().hex, "aud": AUDIENCE, "iss": ISSUER, "iat": now}
    if with_exp:
        claims["exp"] = now + 60
    return jwt.encode(claims, PRIVATE_KEY, algorithm="RS256")


def _verifier(**kwargs: Any) -> JWTVerifier:
    return JWTVerifier(PRIVATE_KEY.public_key(), JWTAlgorithm.RS256, AUDIENCE, ISSUER, **kwargs)


def test_by_default_a_token_without_exp_is_accepted() -> None:
    verifier = _verifier()
    assert verifier.requires_exp is False
    assert "exp" not in verifier.verify(_token(with_exp=False))


def test_a_verifier_that_requires_exp_refuses_a_token_without_it() -> None:
    verifier = _verifier(require_exp=True)
    with pytest.raises(Unauthorized) as refused:
        verifier.verify(_token(with_exp=False))
    assert refused.value.status_code == 401
    # Unauthorized's detail is a dict; starlette declares a str
    detail = cast("object", refused.value.detail)
    assert isinstance(detail, dict)
    assert detail["error"] == "Access token has no exp claim"


def test_a_verifier_that_requires_exp_accepts_a_token_with_it() -> None:
    assert "exp" in _verifier(require_exp=True).verify(_token(with_exp=True))


def test_a_signer_passes_require_exp_to_its_verification() -> None:
    signer = JWTSigner(
        private_key=PRIVATE_KEY,
        public_key=PRIVATE_KEY.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
        require_exp=True,
    )
    assert signer.requires_exp is True
    with pytest.raises(Unauthorized):
        signer.verify(_token(with_exp=False))
