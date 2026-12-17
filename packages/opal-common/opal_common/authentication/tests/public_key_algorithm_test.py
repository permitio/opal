"""A set public key that cannot verify tokens of the configured algorithm stops startup.

The error it stops with names both settings.

Only an unset public key turns token verification off. opal-client's
side of this is tested in opal_client/tests/client_api_auth_test.py.

An RSA public key shorter than 2048 bits still verifies tokens, so that a
deployment that starts with one keeps starting, with one WARNING that names
``OPAL_AUTH_PUBLIC_KEY``.
"""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm, PublicKey
from opal_common.authentication.verifier import JWTVerifier, Unauthorized
from opal_common.tests.redaction_fixtures import capture_logs

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())
ED_KEY = ed25519.Ed25519PrivateKey.generate()
#: Fixed public keys, not generated here: a P-192 key and a 1024-bit RSA key,
#: below the sizes OPAL warns about or refuses. Only their public halves are
#: needed.
P192_PUBLIC_KEY = serialization.load_pem_public_key(
    b"""-----BEGIN PUBLIC KEY-----
MEkwEwYHKoZIzj0CAQYIKoZIzj0DAQEDMgAEApVT2OkhiP1iruAz96iimcJHvXM4
Mr+t/WiSynfaGE7afr9UUuWiSjmL17f36FBM
-----END PUBLIC KEY-----
"""
)
SHORT_RSA_PUBLIC_KEY = serialization.load_pem_public_key(
    b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDUuswIWO2d9QxWJwLRpWzxmQKq
5chPpIVia97AknWBor5yNCUfNTXiviTw9+H/qrJ51InwPeADRgEb/pe48REJg0+v
EKlzSzQMhKQKRkB9xNq0p9IgVLp0XTI5ksCH2ZpUkhHxWIX5WOTt7mpWTGlVd9F6
urOgXZ+g+iuYqCRB+wIDAQAB
-----END PUBLIC KEY-----
"""
)

UNUSABLE = [
    (RSA_KEY.public_key(), JWTAlgorithm.ES256),
    (RSA_KEY.public_key(), JWTAlgorithm.EdDSA),
    (EC_KEY.public_key(), JWTAlgorithm.EdDSA),
    (ED_KEY.public_key(), JWTAlgorithm.ES256),
    (P192_PUBLIC_KEY, JWTAlgorithm.ES256),
    (EC_KEY.public_key(), JWTAlgorithm.RS256),
    (ED_KEY.public_key(), JWTAlgorithm.PS256),
    (RSA_KEY.public_key(), JWTAlgorithm.HS256),
]
UNUSABLE_IDS = [
    "RSA key, ES256",
    "RSA key, EdDSA",
    "EC key, EdDSA",
    "Ed25519 key, ES256",
    "P-192 key, ES256",
    "EC key, RS256",
    "Ed25519 key, PS256",
    "RSA key, HS256",
]


def _verifier(public_key: PublicKey | None, algorithm: JWTAlgorithm) -> JWTVerifier:
    return JWTVerifier(public_key=public_key, algorithm=algorithm, audience=AUDIENCE, issuer=ISSUER)


@pytest.mark.parametrize(("public_key", "algorithm"), UNUSABLE, ids=UNUSABLE_IDS)
def test_a_key_that_cannot_verify_the_algorithm_stops_startup(
    public_key: PublicKey, algorithm: JWTAlgorithm
) -> None:
    with capture_logs() as logs, pytest.raises(ValueError, match="OPAL_AUTH_PUBLIC_KEY") as raised:
        _verifier(public_key, algorithm)

    message = str(raised.value)
    assert "OPAL_AUTH_PUBLIC_KEY" in message
    assert "OPAL_AUTH_JWT_ALGORITHM" in message
    assert algorithm.value in message
    errors = [line for line in logs.text if "OPAL_AUTH_PUBLIC_KEY" in line]
    assert len(errors) == 1
    assert "ERROR" in errors[0]


def test_the_server_signer_stops_on_such_a_key_too() -> None:
    with pytest.raises(ValueError, match="OPAL_AUTH_PUBLIC_KEY"):
        JWTSigner(
            private_key=RSA_KEY,
            public_key=RSA_KEY.public_key(),
            algorithm=JWTAlgorithm.ES256,
            audience=AUDIENCE,
            issuer=ISSUER,
        )


@pytest.mark.parametrize(
    ("public_key", "algorithm"),
    [
        (RSA_KEY.public_key(), JWTAlgorithm.RS256),
        (RSA_KEY.public_key(), JWTAlgorithm.PS256),
        (EC_KEY.public_key(), JWTAlgorithm.ES256),
        (ED_KEY.public_key(), JWTAlgorithm.EdDSA),
    ],
    ids=["RSA key, RS256", "RSA key, PS256", "EC key, ES256", "Ed25519 key, EdDSA"],
)
def test_a_matching_key_turns_verification_on(
    public_key: PublicKey, algorithm: JWTAlgorithm
) -> None:
    verifier = _verifier(public_key, algorithm)

    assert verifier.enabled
    with pytest.raises(Unauthorized):
        JWTAuthenticator(verifier)(authorization=None)


def test_without_a_key_verification_is_off() -> None:
    verifier = _verifier(None, JWTAlgorithm.RS256)

    assert verifier.enabled is False
    assert JWTAuthenticator(verifier)(authorization=None) == {}


@pytest.mark.parametrize("algorithm", [JWTAlgorithm.RS256, JWTAlgorithm.PS256])
@pytest.mark.parametrize(
    ("key", "warnings"),
    [(SHORT_RSA_PUBLIC_KEY, 1), (RSA_KEY.public_key(), 0)],
    ids=["1024-bit RSA key", "2048-bit RSA key"],
)
def test_a_short_rsa_key_verifies_with_one_warning(
    key: PublicKey, warnings: int, algorithm: JWTAlgorithm
) -> None:
    with capture_logs() as logs:
        verifier = _verifier(key, algorithm)

    assert verifier.enabled
    warned = [line for line in logs.text if "is too short" in line]
    assert len(warned) == warnings
    for line in warned:
        assert "WARNING" in line
        assert "OPAL_AUTH_PUBLIC_KEY" in line
        assert "2048 bits" in line
