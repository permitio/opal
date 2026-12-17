"""The JWKS route serves the JSON Web Key Set file and nothing else.

The server writes its public key, as a JWKS, to ``jwks.json`` in
``OPAL_AUTH_JWKS_STATIC_DIR`` and serves it at ``OPAL_AUTH_JWKS_URL``
(``/.well-known/jwks.json``). It used to serve the whole directory under
``/.well-known``, so any other file in it was served too; now only the JWKS
file is.

With ``OPAL_AUTH_SIGNING_KID`` or ``OPAL_AUTH_VERIFICATION_KEYS`` set, the
file lists every public key a token may be checked with, each further key with
its ``kid`` and ``alg``. With neither set, the file is byte for byte what the
server wrote before those settings existed.

A JWKS file the server cannot write stops its start, with one ERROR that
names ``OPAL_AUTH_JWKS_STATIC_DIR``.
"""

import json
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import get_default_algorithms
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.start_refusal import StartRefused
from opal_common.tests.log_capture import capture_records
from opal_server.security.jwks import JwksStaticEndpoint
from opal_server.tests.scoped_topic_subscriptions_test import AUDIENCE, ISSUER
from opal_server.tests.token_route_master_token_test import _signer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

JWKS_URL = "/.well-known/jwks.json"

#: Fixed test keys, and the JWKS file the server wrote for each before
#: OPAL_AUTH_SIGNING_KID and OPAL_AUTH_VERIFICATION_KEYS existed.
EC_KEY = ec.derive_private_key(0x0A11CE, ec.SECP256R1())
EC_JWKS = (
    '{"keys": [{"kty": "EC", "crv": "P-256", '
    '"x": "cmiHbhnbfXplHVXV880IsPFPDy2ZrDg9VucFzFiy3gk", '
    '"y": "Jy80YNEIRNnYp3wPb1dUyOHH-jpYxmcfkZnYcQr0OHg"}]}'
)
ED_KEY = ed25519.Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
ED_JWKS = (
    '{"keys": [{"x": "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg", '
    '"kty": "OKP", "crv": "Ed25519"}]}'
)


def _client(tmp_path: Path, *, with_keys: bool = True) -> TestClient:
    app = FastAPI()
    JwksStaticEndpoint(
        signer=_signer(with_keys=with_keys), jwks_url=JWKS_URL, jwks_static_dir=str(tmp_path)
    ).configure_app(app)
    return TestClient(app)


def test_the_jwks_is_served(tmp_path: Path) -> None:
    response = _client(tmp_path).get(JWKS_URL)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    [key] = response.json()["keys"]
    assert key["kty"] == "RSA"
    assert json.loads((tmp_path / "jwks.json").read_text()) == response.json()


#: OPAL_AUTH_VERIFICATION_KEYS with one further key, ED_KEY's public key.
FURTHER_JWK = json.loads(get_default_algorithms()["EdDSA"].to_jwk(ED_KEY.public_key())) | {
    "kid": "b",
    "alg": "EdDSA",
}


@pytest.mark.parametrize(
    ("signing_kid", "first_key"),
    [("a", {"kid": "a", "alg": "ES256"}), (None, {})],
    ids=["signing kid", "further keys only"],
)
def test_the_jwks_lists_every_public_key_with_its_kid_and_alg(
    tmp_path: Path, signing_kid: str | None, first_key: dict[str, str]
) -> None:
    signer = JWTSigner(
        private_key=EC_KEY,
        public_key=EC_KEY.public_key(),
        algorithm=JWTAlgorithm.ES256,
        audience=AUDIENCE,
        issuer=ISSUER,
        signing_kid=signing_kid,
        verification_keys=json.dumps({"keys": [FURTHER_JWK]}),
    )
    app = FastAPI()
    JwksStaticEndpoint(
        signer=signer, jwks_url=JWKS_URL, jwks_static_dir=str(tmp_path)
    ).configure_app(app)

    served = TestClient(app).get(JWKS_URL).json()
    assert served == json.loads((tmp_path / "jwks.json").read_text())
    assert served["keys"] == [
        json.loads(EC_JWKS)["keys"][0] | first_key,
        FURTHER_JWK,
    ]
    assert all(key["kty"] != "oct" and "d" not in key for key in served["keys"])


def test_a_head_request_is_answered(tmp_path: Path) -> None:
    assert _client(tmp_path).head(JWKS_URL).status_code == 200


@pytest.mark.parametrize(
    "path",
    ["/.well-known/other.json", "/.well-known/", "/.well-known/sub/secret.txt"],
)
def test_no_other_file_in_the_directory_is_served(tmp_path: Path, path: str) -> None:
    client = _client(tmp_path)
    (tmp_path / "other.json").write_text('{"secret": 1}')
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "secret.txt").write_text("secret")
    response = client.get(path)
    assert response.status_code == 404
    assert "secret" not in response.text


@pytest.mark.parametrize(
    ("private_key", "algorithm", "written"),
    [(EC_KEY, JWTAlgorithm.ES256, EC_JWKS), (ED_KEY, JWTAlgorithm.EdDSA, ED_JWKS)],
    ids=["ES256", "EdDSA"],
)
@pytest.mark.parametrize("unset", [None, ""], ids=["unset", "empty"])
def test_with_neither_key_setting_the_jwks_is_byte_for_byte_as_before(
    tmp_path: Path,
    private_key: ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey,
    algorithm: JWTAlgorithm,
    written: str,
    unset: str | None,
) -> None:
    signer = JWTSigner(
        private_key=private_key,
        public_key=private_key.public_key(),
        algorithm=algorithm,
        audience=AUDIENCE,
        issuer=ISSUER,
        signing_kid=unset,
        verification_keys=unset,
    )
    app = FastAPI()
    JwksStaticEndpoint(
        signer=signer, jwks_url=JWKS_URL, jwks_static_dir=str(tmp_path)
    ).configure_app(app)

    assert (tmp_path / "jwks.json").read_bytes() == written.encode()
    assert TestClient(app).get(JWKS_URL).content == written.encode()


def test_without_keys_the_jwks_is_byte_for_byte_as_before(tmp_path: Path) -> None:
    client = _client(tmp_path, with_keys=False)

    assert (tmp_path / "jwks.json").read_bytes() == b"{}"
    assert client.get(JWKS_URL).content == b"{}"


def _under_a_file(tmp_path: Path) -> str:
    (tmp_path / "a-file").write_text("")
    return str(tmp_path / "a-file" / "jwks")


def _where_the_file_is_a_directory(tmp_path: Path) -> str:
    (tmp_path / "jwks.json").mkdir()
    return str(tmp_path)


@pytest.mark.parametrize("static_dir", [_under_a_file, _where_the_file_is_a_directory])
def test_a_jwks_file_it_cannot_write_stops_the_server_with_one_error(
    tmp_path: Path, static_dir: Callable[[Path], str]
) -> None:
    """A refusal, which opal_server.main ends with exit code 3, as it does every refusal at start.

    An OSError there ends a uvicorn worker with a Traceback and exit code 1,
    and uvicorn starts it again without end.
    """
    endpoint = JwksStaticEndpoint(
        signer=_signer(with_keys=True), jwks_url=JWKS_URL, jwks_static_dir=static_dir(tmp_path)
    )

    with capture_records() as logs, pytest.raises(StartRefused) as refused:
        endpoint.configure_app(FastAPI())

    message = str(refused.value)
    assert message.startswith("Cannot start: cannot write the JWKS file")
    assert "OPAL_AUTH_JWKS_STATIC_DIR" in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message
