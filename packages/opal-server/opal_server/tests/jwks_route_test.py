"""The JWKS route serves the JSON Web Key Set file and nothing else.

The server writes its public key, as a JWKS, to ``jwks.json`` in
``OPAL_AUTH_JWKS_STATIC_DIR`` and serves it at ``OPAL_AUTH_JWKS_URL``
(``/.well-known/jwks.json``). It used to serve the whole directory under
``/.well-known``, so any other file in it was served too; now only the JWKS
file is.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_server.security.jwks import JwksStaticEndpoint
from opal_server.tests.token_route_master_token_test import _signer

JWKS_URL = "/.well-known/jwks.json"


def _client(tmp_path, with_keys: bool = True) -> TestClient:
    app = FastAPI()
    JwksStaticEndpoint(
        signer=_signer(with_keys), jwks_url=JWKS_URL, jwks_static_dir=str(tmp_path)
    ).configure_app(app)
    return TestClient(app)


def test_the_jwks_is_served(tmp_path):
    response = _client(tmp_path).get(JWKS_URL)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    [key] = response.json()["keys"]
    assert key["kty"] == "RSA"
    assert json.loads((tmp_path / "jwks.json").read_text()) == response.json()


def test_without_keys_the_jwks_is_empty(tmp_path):
    assert _client(tmp_path, with_keys=False).get(JWKS_URL).json() == {}


def test_a_head_request_is_answered(tmp_path):
    assert _client(tmp_path).head(JWKS_URL).status_code == 200


@pytest.mark.parametrize(
    "path",
    ["/.well-known/other.json", "/.well-known/", "/.well-known/sub/secret.txt"],
)
def test_no_other_file_in_the_directory_is_served(tmp_path, path):
    client = _client(tmp_path)
    (tmp_path / "other.json").write_text('{"secret": 1}')
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "secret.txt").write_text("secret")
    response = client.get(path)
    assert response.status_code == 404
    assert "secret" not in response.text
