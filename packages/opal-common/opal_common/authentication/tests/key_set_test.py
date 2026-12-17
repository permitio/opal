"""Further verification keys and the signing key id.

A verifier may hold further public keys, each with its key id (``kid``)
and its one algorithm (``OPAL_AUTH_VERIFICATION_KEYS``), and may name the
key id of its own key pair (``OPAL_AUTH_SIGNING_KID``).

With either set, a token with a kid is checked with the key of that kid, and
only with that key's algorithm; an unknown kid is refused; a token without a
kid is checked with ``OPAL_AUTH_PUBLIC_KEY`` alone. With neither set, a kid
in a token is ignored and a signed token carries none, its header byte for
byte as before. A key that a token's header carries (``jwk``, ``x5c``) or
points to (``jku``, ``x5u``) is never used, nor fetched.

The start check of ``opal-server run``, ``opal-client run``, the scope
preload and each worker (``public_key_refusal``) refuses what the verifier
refuses, with the same text, before a worker starts.
"""

import base64
import contextlib
import hashlib
import hmac
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, cast, override
from uuid import uuid4

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import NameOID
from jwt.algorithms import AllowedPrivateKeys, get_default_algorithms
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.startup_check import (
    public_key_refusal,
    refuse_to_start_on_public_key,
)
from opal_common.authentication.types import JWTAlgorithm, PublicKey
from opal_common.authentication.verifier import JWTVerifier, Unauthorized
from opal_common.config import opal_common_config
from opal_common.monitoring import metrics
from opal_common.start_refusal import StartRefused
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from collections.abc import Iterator

AUDIENCE = "https://api.opal.example/v1/"
ISSUER = "https://opal.example/"

#: The key pair of OPAL_AUTH_PUBLIC_KEY (and the server's private key).
KEY_A = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_KEY_A = KEY_A.public_key()
#: Further keys, in OPAL_AUTH_VERIFICATION_KEYS.
KEY_B = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_C = ec.generate_private_key(ec.SECP256R1())
KEY_P384 = ec.generate_private_key(ec.SECP384R1())
KEY_ED = ed25519.Ed25519PrivateKey.generate()
#: A key no setting names: a token it signed is never valid, whatever its
#: header says.
OUTSIDE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
#: The public half of an RSA key shorter than the 2048 bits PyJWT recommends.
#: A fixed key, not one generated here: only its public half is needed.
SHORT_PUBLIC_KEY = serialization.load_pem_public_key(
    b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDUuswIWO2d9QxWJwLRpWzxmQKq
5chPpIVia97AknWBor5yNCUfNTXiviTw9+H/qrJ51InwPeADRgEb/pe48REJg0+v
EKlzSzQMhKQKRkB9xNq0p9IgVLp0XTI5ksCH2ZpUkhHxWIX5WOTt7mpWTGlVd9F6
urOgXZ+g+iuYqCRB+wIDAQAB
-----END PUBLIC KEY-----
"""
)


def _public_jwk(
    key: AllowedPrivateKeys | PublicKey, algorithm: str, kid: str | None
) -> dict[str, Any]:
    public_key = key.public_key() if isinstance(key, AllowedPrivateKeys) else key
    jwk: dict[str, Any] = json.loads(get_default_algorithms()[algorithm].to_jwk(public_key))
    if kid is not None:
        jwk["kid"] = kid
    jwk["alg"] = algorithm
    return jwk


def _jwks(*keys: object) -> str:
    return json.dumps({"keys": list(keys)})


JWK_B = _public_jwk(KEY_B, "RS256", "b")
JWK_C = _public_jwk(KEY_C, "ES256", "c")
VERIFICATION_KEYS = _jwks(JWK_B, JWK_C)


def _claims() -> dict[str, Any]:
    now = int(time.time())
    return {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 600,
    }


def _token(
    private_key: AllowedPrivateKeys, algorithm: str, kid: str | None = None, **claims: object
) -> str:
    payload = _claims()
    payload.update(claims)
    headers = {"kid": kid} if kid is not None else None
    return jwt.encode(payload, private_key, algorithm=algorithm, headers=headers)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _forged(header: dict[str, Any], hmac_secret: bytes | None) -> str:
    """A token with ``header``, signed with HMAC-SHA256 over ``hmac_secret`` or not at all.

    pyjwt refuses to make either with a public key.
    """
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(_claims()).encode())}"
    signature = b""
    if hmac_secret is not None:
        signature = hmac.new(hmac_secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def _pem(private_key: AllowedPrivateKeys) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _verifier(
    signing_kid: str | None = "a",
    verification_keys: str | None = VERIFICATION_KEYS,
    public_key: PublicKey | None = PUBLIC_KEY_A,
) -> JWTVerifier:
    return JWTVerifier(
        public_key,
        JWTAlgorithm.RS256,
        AUDIENCE,
        ISSUER,
        signing_kid=signing_kid,
        verification_keys=verification_keys,
    )


def _signer(signing_kid: str | None, verification_keys: str | None) -> JWTSigner:
    return JWTSigner(
        private_key=KEY_A,
        public_key=KEY_A.public_key(),
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
        signing_kid=signing_kid,
        verification_keys=verification_keys,
    )


def _refusal(token: str, verifier: JWTVerifier) -> str:
    with pytest.raises(Unauthorized) as refused:
        verifier.verify(token)
    # Unauthorized's detail is a dict; starlette declares a str
    detail = cast("object", refused.value.detail)
    assert isinstance(detail, dict)
    error = detail["error"]
    assert isinstance(error, str)
    return error


@pytest.mark.parametrize(
    ("private_key", "algorithm", "kid"),
    [(KEY_A, "RS256", "a"), (KEY_B, "RS256", "b"), (KEY_C, "ES256", "c")],
    ids=["the signing key", "a further RS256 key", "a further ES256 key"],
)
def test_a_token_is_checked_with_the_key_its_kid_names(
    private_key: AllowedPrivateKeys, algorithm: str, kid: str
) -> None:
    token = _token(private_key, algorithm, kid=kid)
    assert _verifier().verify(token)["aud"] == AUDIENCE


@pytest.mark.parametrize(
    "kid",
    ["z", "", "A", " a", "a ", "B"],
    ids=["another", "empty", "upper case", "leading space", "trailing space", "B"],
)
def test_an_unknown_kid_is_refused(kid: str) -> None:
    """A kid names a key only when it is the very same string."""
    token = _token(KEY_A, "RS256", kid=kid)
    assert _refusal(token, _verifier()) == "Access token names an unknown key id"


def test_the_refusal_does_not_repeat_the_kid() -> None:
    kid = "kid-" + uuid4().hex
    with pytest.raises(Unauthorized) as refused:
        _verifier().verify(_token(KEY_A, "RS256", kid=kid))
    assert kid not in json.dumps(refused.value.detail)


@pytest.mark.parametrize(
    ("private_key", "algorithm", "kid"),
    [(KEY_B, "RS256", "a"), (KEY_A, "RS256", "b"), (KEY_C, "ES256", "b")],
    ids=["b's signature, kid a", "a's signature, kid b", "c's signature, kid b"],
)
def test_a_token_signed_by_another_key_than_its_kid_names_is_refused(
    private_key: AllowedPrivateKeys, algorithm: str, kid: str
) -> None:
    with pytest.raises(Unauthorized):
        _verifier().verify(_token(private_key, algorithm, kid=kid))


def test_a_token_without_kid_is_checked_with_the_public_key_alone() -> None:
    assert _verifier().verify(_token(KEY_A, "RS256"))
    with pytest.raises(Unauthorized):
        _verifier().verify(_token(KEY_B, "RS256"))
    with pytest.raises(Unauthorized):
        _verifier().verify(_token(KEY_C, "ES256"))


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_token(KEY_B, "PS256", kid="b"), id="PS256 by b's key"),
        pytest.param(
            _forged({"alg": "HS256", "typ": "JWT", "kid": "b"}, _pem(KEY_B)),
            id="HS256 over b's public key",
        ),
        pytest.param(
            _forged({"alg": "HS256", "typ": "JWT", "kid": "b"}, json.dumps(JWK_B).encode()),
            id="HS256 over b's JWK",
        ),
        pytest.param(_forged({"alg": "none", "typ": "JWT", "kid": "b"}, None), id="none"),
        pytest.param(_forged({"alg": "none", "typ": "JWT"}, None), id="none, no kid"),
        pytest.param(
            _forged({"alg": "HS256", "typ": "JWT"}, _pem(KEY_A)),
            id="HS256 over the public key, no kid",
        ),
        pytest.param(
            _forged({"alg": "HS256", "typ": "JWT", "kid": "a"}, _pem(KEY_A)),
            id="HS256 over the public key, kid a",
        ),
        pytest.param(
            _forged({"alg": "HS256", "typ": "JWT", "kid": "c"}, _pem(KEY_C)),
            id="HS256 over c's public key",
        ),
        pytest.param(_token(KEY_A, "PS256", kid="a"), id="PS256 by the key of kid a"),
        pytest.param(_token(KEY_A, "PS256"), id="PS256 by the public key, no kid"),
        pytest.param(_token(KEY_B, "RS256", kid="c"), id="RS256, kid of the EC key c"),
        pytest.param(_token(KEY_P384, "ES384", kid="c"), id="ES384, kid c"),
        pytest.param(_token(KEY_C, "ES256", kid="a"), id="ES256, kid of the RSA key a"),
        pytest.param(_token(KEY_ED, "EdDSA", kid="b"), id="EdDSA, kid b"),
        pytest.param(_forged({"alg": "None", "typ": "JWT", "kid": "b"}, None), id="None"),
        pytest.param(_forged({"alg": "NONE", "typ": "JWT", "kid": "b"}, None), id="NONE"),
        pytest.param(_forged({"alg": "none", "typ": "JWT", "kid": "a"}, None), id="none, kid a"),
    ],
)
@pytest.mark.parametrize(
    ("signing_kid", "verification_keys"),
    [("a", VERIFICATION_KEYS), (None, VERIFICATION_KEYS), (None, None)],
    ids=["signing kid and further keys", "further keys", "neither setting"],
)
def test_a_token_naming_another_algorithm_than_its_key_is_refused(
    token: str, signing_kid: str | None, verification_keys: str | None
) -> None:
    with pytest.raises(Unauthorized):
        _verifier(signing_kid, verification_keys).verify(token)


def _key_route_handler(requested: list[str]) -> type[BaseHTTPRequestHandler]:
    body = _jwks(_public_jwk(OUTSIDE_KEY, "RS256", "outside")).encode()

    class _KeyRoute(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    return _KeyRoute


@pytest.fixture
def key_url() -> Iterator[tuple[str, list[str]]]:
    """The URL of a route that serves OUTSIDE_KEY as a JWKS, and the paths requested from it.

    The JWKS's key has the kid ``outside``.
    """
    requested: list[str] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _key_route_handler(requested))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", requested
    finally:
        server.shutdown()
        server.server_close()


def _certificate(private_key: rsa.RSAPrivateKey) -> str:
    """A self-signed certificate of ``private_key``, as ``x5c`` holds it."""
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "opal.example")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(private_key, hashes.SHA256())
    )
    return base64.b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()


OUTSIDE_JWK = _public_jwk(OUTSIDE_KEY, "RS256", None)
OUTSIDE_CERTIFICATE = _certificate(OUTSIDE_KEY)


def _header_trick(trick: str, url: str) -> dict[str, object]:
    """The header fields of a token OUTSIDE_KEY signed that carry its key.

    Or that point to it at ``url``.
    """
    tricks: dict[str, dict[str, object]] = {
        "jwk, kid b": {"kid": "b", "jwk": OUTSIDE_JWK | {"kid": "b"}},
        "jwk, kid a": {"kid": "a", "jwk": OUTSIDE_JWK | {"kid": "a"}},
        "jwk, no kid": {"jwk": OUTSIDE_JWK},
        "jku, a kid it lists": {"kid": "outside", "jku": f"{url}/jwks.json"},
        "jku, kid b": {"kid": "b", "jku": f"{url}/jwks.json"},
        "jku, no kid": {"jku": f"{url}/jwks.json"},
        "x5u, kid b": {"kid": "b", "x5u": f"{url}/key.pem"},
        "x5u, no kid": {"x5u": f"{url}/key.pem"},
        "x5c, kid b": {"kid": "b", "x5c": [OUTSIDE_CERTIFICATE]},
        "x5c, no kid": {"x5c": [OUTSIDE_CERTIFICATE]},
    }
    return tricks[trick]


@pytest.mark.parametrize(
    "trick",
    [
        "jwk, kid b",
        "jwk, kid a",
        "jwk, no kid",
        "jku, a kid it lists",
        "jku, kid b",
        "jku, no kid",
        "x5u, kid b",
        "x5u, no kid",
        "x5c, kid b",
        "x5c, no kid",
    ],
)
@pytest.mark.parametrize(
    ("signing_kid", "verification_keys"),
    [("a", VERIFICATION_KEYS), (None, None)],
    ids=["key set", "neither setting"],
)
def test_a_key_the_token_header_carries_or_points_to_is_never_used(
    key_url: tuple[str, list[str]],
    trick: str,
    signing_kid: str | None,
    verification_keys: str | None,
) -> None:
    """Only the configured keys verify.

    A key in the header, or at a URL it gives, is neither trusted nor fetched.
    """
    url, requested = key_url
    token = jwt.encode(_claims(), OUTSIDE_KEY, algorithm="RS256", headers=_header_trick(trick, url))

    with pytest.raises(Unauthorized):
        _verifier(signing_kid, verification_keys).verify(token)
    assert requested == []


@pytest.mark.parametrize("kid", [123, ["b"], {"kid": "b"}, None])
def test_a_kid_that_is_not_a_string_is_refused(kid: object) -> None:
    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(_claims()).encode())}"
    signature = get_default_algorithms()["RS256"].sign(signing_input.encode(), KEY_A)
    token = f"{signing_input}.{_b64(signature)}"
    with pytest.raises(Unauthorized):
        _verifier().verify(token)


def test_with_only_the_signing_kid_other_kids_are_unknown() -> None:
    verifier = _verifier(verification_keys=None)
    assert verifier.verify(_token(KEY_A, "RS256", kid="a"))
    assert verifier.verify(_token(KEY_A, "RS256"))
    with pytest.raises(Unauthorized):
        verifier.verify(_token(KEY_B, "RS256", kid="b"))


def test_with_only_further_keys_the_public_key_has_no_kid() -> None:
    verifier = _verifier(signing_kid=None)
    assert verifier.verify(_token(KEY_B, "RS256", kid="b"))
    assert verifier.verify(_token(KEY_A, "RS256"))
    with pytest.raises(Unauthorized):
        verifier.verify(_token(KEY_A, "RS256", kid="a"))


def test_with_neither_setting_a_kid_in_a_token_is_ignored() -> None:
    verifier = _verifier(signing_kid=None, verification_keys=None)
    assert verifier.verify(_token(KEY_A, "RS256", kid="anything"))
    with pytest.raises(Unauthorized):
        verifier.verify(_token(KEY_B, "RS256", kid="b"))


@pytest.mark.parametrize("empty", ["", '{"keys": []}'], ids=["empty text", "no keys"])
def test_an_empty_key_set_is_as_if_unset(empty: str) -> None:
    verifier = _verifier(signing_kid=None, verification_keys=empty)
    assert verifier.verify(_token(KEY_A, "RS256", kid="anything"))


def test_sign_writes_the_signing_kid() -> None:
    signer = _signer(signing_kid="a", verification_keys=VERIFICATION_KEYS)
    token = signer.sign(uuid4(), token_lifetime=timedelta(minutes=1))
    assert jwt.get_unverified_header(token) == {
        "alg": "RS256",
        "kid": "a",
        "typ": "JWT",
    }
    assert _verifier(verification_keys=None).verify(token)


@pytest.mark.parametrize(
    "verification_keys", [None, VERIFICATION_KEYS], ids=["alone", "with further keys"]
)
def test_sign_writes_no_kid_without_a_signing_kid(verification_keys: str | None) -> None:
    signer = _signer(signing_kid=None, verification_keys=verification_keys)
    token = signer.sign(uuid4(), token_lifetime=timedelta(minutes=1))
    assert jwt.get_unverified_header(token) == {"alg": "RS256", "typ": "JWT"}


@pytest.mark.parametrize(
    ("private_key", "algorithm", "header"),
    [
        (KEY_A, JWTAlgorithm.RS256, "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9"),
        (KEY_C, JWTAlgorithm.ES256, "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9"),
        (KEY_ED, JWTAlgorithm.EdDSA, "eyJhbGciOiJFZERTQSIsInR5cCI6IkpXVCJ9"),
    ],
    ids=["RS256", "ES256", "EdDSA"],
)
@pytest.mark.parametrize("unset", [None, ""], ids=["unset", "empty"])
def test_with_neither_setting_a_signed_header_is_byte_for_byte_as_before(
    private_key: AllowedPrivateKeys, algorithm: JWTAlgorithm, header: str, unset: str | None
) -> None:
    """The header segments OPAL signed before these settings existed."""
    signer = JWTSigner(
        private_key=private_key,
        public_key=private_key.public_key(),
        algorithm=algorithm,
        audience=AUDIENCE,
        issuer=ISSUER,
        signing_kid=unset,
        verification_keys=unset,
    )
    token = signer.sign(uuid4(), token_lifetime=timedelta(minutes=1))
    assert token.split(".")[0] == header
    assert signer.verify(token)["aud"] == AUDIENCE


def test_the_jwks_lists_every_public_key_with_its_kid_and_alg() -> None:
    keys = _verifier().get_jwks()["keys"]
    assert [(key["kid"], key["alg"], key["kty"]) for key in keys] == [
        ("a", "RS256", "RSA"),
        ("b", "RS256", "RSA"),
        ("c", "ES256", "EC"),
    ]
    assert keys[0]["n"] == _public_jwk(KEY_A, "RS256", "a")["n"]
    assert keys[1]["n"] == JWK_B["n"]
    assert (keys[2]["x"], keys[2]["y"]) == (JWK_C["x"], JWK_C["y"])


# --- refusals at start ---------------------------------------------------------


def _refused(verification_keys: str, signing_kid: str | None = "a") -> str:
    with pytest.raises(ValueError, match="OPAL_AUTH_") as refused:
        _verifier(signing_kid=signing_kid, verification_keys=verification_keys)
    return str(refused.value)


@pytest.mark.parametrize(
    ("jwk", "reason"),
    [
        ({"kty": "oct", "k": _b64(b"0" * 32), "kid": "s", "alg": "HS256"}, "symmetric"),
        ({"kty": "oct", "k": _b64(b"0" * 32), "kid": "s", "alg": "RS256"}, "symmetric"),
        ({**JWK_B, "kid": None}, "kid"),
        ({k: v for k, v in JWK_B.items() if k != "kid"}, "kid"),
        ({**JWK_B, "kid": ""}, "kid"),
        ({**JWK_B, "kid": 7}, "kid"),
        ({k: v for k, v in JWK_B.items() if k != "alg"}, "alg"),
        ({**JWK_B, "alg": "HS256"}, "'HS256', which is not an asymmetric"),
        ({**JWK_B, "alg": "none"}, "'none', which is not an asymmetric"),
        ({**JWK_B, "alg": "XS256"}, "'XS256', which is not an asymmetric"),
        ({**JWK_B, "alg": "ES256"}, "ES256"),
        (_public_jwk(KEY_P384, "ES384", "p") | {"alg": "ES256"}, "ES256"),
        (
            json.loads(get_default_algorithms()["RS256"].to_jwk(KEY_B))
            | {"kid": "x", "alg": "RS256"},
            "private",
        ),
        ("not a key", "object"),
        (_public_jwk(SHORT_PUBLIC_KEY, "RS256", "short"), "'short' is too short"),
        (_public_jwk(SHORT_PUBLIC_KEY, "PS256", "short"), "'short' is too short"),
    ],
    ids=[
        "oct, HS256",
        "oct, RS256",
        "kid null",
        "no kid",
        "empty kid",
        "kid not a string",
        "no alg",
        "alg HS256",
        "alg none",
        "alg unknown",
        "RSA key, ES256",
        "P-384 key, ES256",
        "private key",
        "not an object",
        "1024-bit RSA key, RS256",
        "1024-bit RSA key, PS256",
    ],
)
def test_a_key_that_cannot_be_used_stops_start(jwk: object, reason: str) -> None:
    message = _refused(_jwks(JWK_B | {"kid": "first"}, jwk))
    assert "OPAL_AUTH_VERIFICATION_KEYS" in message
    assert reason in message


def test_a_refused_private_key_is_not_repeated() -> None:
    private = json.loads(get_default_algorithms()["RS256"].to_jwk(KEY_B))
    message = _refused(_jwks(private | {"kid": "x", "alg": "RS256"}))
    assert private["d"] not in message


@pytest.mark.parametrize(
    "document",
    ["{not json", "[]", '{"keys": {}}', '{"other": []}', "null"],
    ids=["not json", "a list", "keys not a list", "no keys", "null"],
)
def test_a_document_that_is_not_a_jwks_stops_start(document: str) -> None:
    assert "OPAL_AUTH_VERIFICATION_KEYS" in _refused(document)


def test_a_repeated_kid_stops_start() -> None:
    message = _refused(_jwks(JWK_B, JWK_C | {"kid": "b"}))
    assert "OPAL_AUTH_VERIFICATION_KEYS" in message
    assert "'b'" in message


def test_a_further_key_with_the_signing_kid_stops_start() -> None:
    message = _refused(_jwks(JWK_B), signing_kid="b")
    assert "OPAL_AUTH_SIGNING_KID" in message
    assert "'b'" in message


@pytest.mark.parametrize(
    ("signing_kid", "verification_keys"),
    [("a", None), (None, VERIFICATION_KEYS)],
    ids=["signing kid", "further keys"],
)
def test_key_settings_without_a_public_key_stop_start(
    signing_kid: str | None, verification_keys: str | None
) -> None:
    with pytest.raises(ValueError, match="OPAL_AUTH_PUBLIC_KEY") as refused:
        _verifier(
            signing_kid=signing_kid,
            verification_keys=verification_keys,
            public_key=None,
        )
    assert "OPAL_AUTH_PUBLIC_KEY" in str(refused.value)


def _key_settings(
    monkeypatch: pytest.MonkeyPatch,
    signing_kid: str | None,
    verification_keys: str | None,
    public_key: PublicKey | None = PUBLIC_KEY_A,
) -> None:
    """OPAL_AUTH_PUBLIC_KEY for RS256, and the two key settings."""
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", public_key)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ALGORITHM", JWTAlgorithm.RS256)
    monkeypatch.setattr(opal_common_config, "AUTH_SIGNING_KID", signing_kid)
    monkeypatch.setattr(opal_common_config, "AUTH_VERIFICATION_KEYS", verification_keys)


SYMMETRIC_JWK = {"kty": "oct", "k": _b64(b"0" * 32), "kid": "s", "alg": "HS256"}

#: Further keys that stop the start, and what the refusal says.
START_REFUSALS = [
    pytest.param(_jwks(JWK_B, SYMMETRIC_JWK), "symmetric key (kty oct)", id="kty oct"),
    pytest.param(_jwks({k: v for k, v in JWK_B.items() if k != "kid"}), "has no kid", id="no kid"),
    pytest.param(_jwks({k: v for k, v in JWK_B.items() if k != "alg"}), "has no alg", id="no alg"),
    pytest.param(_jwks(JWK_B, JWK_C | {"kid": "b"}), "two keys with kid 'b'", id="repeated kid"),
    pytest.param(_jwks(JWK_B | {"kid": "a"}), "OPAL_AUTH_SIGNING_KID", id="kid a"),
    pytest.param(_jwks(JWK_B | {"alg": "HS256"}), "not an asymmetric algorithm", id="HS256"),
    pytest.param(_jwks(JWK_B | {"alg": "none"}), "not an asymmetric algorithm", id="none"),
    pytest.param("{not json", "is not JSON", id="not JSON"),
]


@pytest.mark.parametrize(("verification_keys", "reason"), START_REFUSALS)
def test_the_start_check_refuses_what_the_verifier_refuses(
    monkeypatch: pytest.MonkeyPatch, verification_keys: str, reason: str
) -> None:
    """``opal-server run`` and ``opal-client run`` print this refusal and exit before any worker.

    The refusal is the verifier's own.
    """
    _key_settings(monkeypatch, "a", verification_keys)

    refusal = public_key_refusal()

    assert refusal == _refused(verification_keys)
    assert "OPAL_AUTH_VERIFICATION_KEYS" in refusal
    assert reason in refusal


def test_the_start_refusal_does_not_repeat_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _key_settings(monkeypatch, None, _jwks(SYMMETRIC_JWK))

    refusal = public_key_refusal()

    assert refusal is not None
    assert SYMMETRIC_JWK["k"] not in refusal


@pytest.mark.parametrize(
    ("signing_kid", "verification_keys"),
    [("a", None), (None, VERIFICATION_KEYS)],
    ids=["signing kid", "further keys"],
)
def test_the_start_check_refuses_key_settings_without_a_public_key(
    monkeypatch: pytest.MonkeyPatch, signing_kid: str | None, verification_keys: str | None
) -> None:
    """With OPAL_AUTH_DISABLED=true, which leaves the public key unset."""
    _key_settings(monkeypatch, signing_kid, verification_keys, public_key=None)

    refusal = public_key_refusal()

    assert refusal is not None
    assert "OPAL_AUTH_PUBLIC_KEY is not" in refusal


@pytest.mark.parametrize(
    ("signing_kid", "verification_keys", "public_key"),
    [
        (None, None, KEY_A.public_key()),
        ("", "", KEY_A.public_key()),
        ("a", None, KEY_A.public_key()),
        (None, VERIFICATION_KEYS, KEY_A.public_key()),
        ("a", VERIFICATION_KEYS, KEY_A.public_key()),
        (None, '{"keys": []}', KEY_A.public_key()),
        (None, None, None),
        ("", "", None),
    ],
    ids=[
        "neither",
        "both empty",
        "signing kid",
        "further keys",
        "both",
        "no further keys",
        "neither, no public key",
        "both empty, no public key",
    ],
)
def test_the_start_check_passes_key_settings_it_can_use(
    monkeypatch: pytest.MonkeyPatch,
    signing_kid: str | None,
    verification_keys: str | None,
    public_key: PublicKey | None,
) -> None:
    _key_settings(monkeypatch, signing_kid, verification_keys, public_key=public_key)

    assert public_key_refusal() is None


def test_a_key_set_that_cannot_be_used_stops_start_with_one_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _key_settings(monkeypatch, "a", _jwks(JWK_B, JWK_C | {"kid": "b"}))

    with capture_logs() as logs, pytest.raises(StartRefused) as refused:
        refuse_to_start_on_public_key()

    assert "OPAL_AUTH_VERIFICATION_KEYS" in str(refused.value)
    errors = [line for line in logs.text if "OPAL_AUTH_VERIFICATION_KEYS" in line]
    assert len(errors) == 1
    assert "ERROR" in errors[0]


# --- the count of verifications ------------------------------------------------


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    """The metrics the test increments."""
    calls: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(metrics, "increment", lambda name, tags=None: calls.append((name, tags)))
    return calls


def _verify_quietly(verifier: JWTVerifier, token: str) -> None:
    with contextlib.suppress(Unauthorized):
        verifier.verify(token)


@pytest.mark.parametrize(
    ("token", "tags"),
    [
        (_token(KEY_B, "RS256", kid="b"), {"result": "ok", "kid": "b"}),
        (_token(KEY_A, "RS256", kid="a"), {"result": "ok", "kid": "a"}),
        (_token(KEY_A, "RS256"), {"result": "ok", "kid": "none"}),
        (
            _token(KEY_A, "RS256", kid="made-up"),
            {"result": "unknown_kid", "kid": "unknown"},
        ),
        (_token(KEY_A, "RS256", kid="b"), {"result": "invalid", "kid": "b"}),
        (_token(KEY_B, "RS256", kid="b", exp=1), {"result": "expired", "kid": "b"}),
        ("not.a.token", {"result": "invalid", "kid": "unknown"}),
    ],
    ids=[
        "ok b",
        "ok a",
        "ok no kid",
        "made-up kid",
        "bad signature",
        "expired",
        "garbage",
    ],
)
def test_each_verification_is_counted_once(
    counted: list[tuple[str, dict[str, str] | None]], token: str, tags: dict[str, str]
) -> None:
    _verify_quietly(_verifier(), token)
    assert counted == [("opal_server.auth.verified", tags)]


def test_a_revoked_token_is_counted_as_revoked(
    counted: list[tuple[str, dict[str, str] | None]],
) -> None:
    token = _token(KEY_B, "RS256", kid="b", jti="gone")
    verifier = JWTVerifier(
        KEY_A.public_key(),
        JWTAlgorithm.RS256,
        AUDIENCE,
        ISSUER,
        revoked_token_ids=["gone"],
        signing_kid="a",
        verification_keys=VERIFICATION_KEYS,
    )
    _verify_quietly(verifier, token)
    assert counted == [("opal_server.auth.verified", {"result": "revoked", "kid": "b"})]


def test_with_neither_setting_a_kid_is_counted_as_unknown(
    counted: list[tuple[str, dict[str, str] | None]],
) -> None:
    verifier = _verifier(signing_kid=None, verification_keys=None)
    verifier.verify(_token(KEY_A, "RS256", kid="a"))
    assert counted == [("opal_server.auth.verified", {"result": "ok", "kid": "unknown"})]
