"""A rejected bearer token is never echoed back in the 401 body nor written to the server's logs.

Clients log the 401 body.
"""

import time
from typing import TYPE_CHECKING
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator, StaticBearerAuthenticator
from opal_common.authentication.types import JWTAlgorithm
from opal_common.authentication.verifier import JWTVerifier
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from collections.abc import Callable

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _signed(**claims: object) -> str:
    now = int(time.time())
    payload = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 60,
        **claims,
    }
    return jwt.encode(payload, PRIVATE_KEY, algorithm="RS256")


def _client() -> TestClient:
    app = FastAPI()
    verifier = JWTVerifier(PRIVATE_KEY.public_key(), JWTAlgorithm.RS256, AUDIENCE, ISSUER)
    assert verifier.enabled
    jwt_auth = JWTAuthenticator(verifier)
    static_auth = StaticBearerAuthenticator("expected-master-token")

    @app.get("/jwt", dependencies=[Depends(jwt_auth)])
    async def jwt_protected() -> dict[str, str]:  # pragma: no cover - never reached on 401
        return {}

    @app.get("/static", dependencies=[Depends(static_auth)])
    async def static_protected() -> dict[str, str]:  # pragma: no cover - never reached on 401
        return {}

    return TestClient(app)


# Tokens are signed when the test runs: one signed at collection time can
# expire before a long suite reaches it, and fail on "expired" instead.
@pytest.mark.parametrize(
    ("path", "make_token", "error"),
    [
        ("/jwt", lambda: "FAKE-KEY-123", "Could not decode access token"),
        (
            "/jwt",
            lambda: _signed(exp=int(time.time()) - 60),
            "Access token is expired",
        ),
        (
            "/jwt",
            lambda: _signed(aud="https://other.example/"),
            "invalid audience claim",
        ),
        (
            "/jwt",
            lambda: _signed(iss="https://other.example/"),
            "invalid issuer claim",
        ),
        ("/jwt", lambda: _signed(nbf=int(time.time()) + 3600), "Unknown JWT error"),
        ("/static", lambda: "FAKE-KEY-123", "unauthorized to access this endpoint!"),
    ],
    ids=["undecodable", "expired", "audience", "issuer", "not-yet-valid", "static"],
)
def test_rejected_token_is_not_echoed(path: str, make_token: Callable[[], str], error: str) -> None:
    token = make_token()
    with capture_logs() as logs:
        response = _client().get(path, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert error in response.json()["detail"]["error"]
    assert token not in response.text
    assert token not in logs.combined
