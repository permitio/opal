"""In signature mode the policy repo webhook admits only a body signed with its secret.

It admits only a body signed with the configured secret, and answers any
other signature header with 401.
"""

import hashlib
import hmac
import json
from typing import TYPE_CHECKING

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.webhook import GitWebhookRequestParams
from opal_server.policy.webhook.deps import validate_git_secret_or_throw_factory

if TYPE_CHECKING:
    import httpx2

SECRET = "FAKE-WEBHOOK-SECRET-123"
HEADER = "X-Hub-Signature-256"
SIGNATURE_MODE = GitWebhookRequestParams.model_validate(
    {
        "secret_header_name": HEADER,
        "secret_type": "signature",
        "secret_parsing_regex": "sha256=(.*)",
        "event_header_name": "X-GitHub-Event",
        "push_event_value": "push",
    }
)
BODY = json.dumps({"repository": {"full_name": "org/policy"}}).encode()
SIGNATURE = hmac.new(SECRET.encode(), BODY, hashlib.sha256).hexdigest()


def _client() -> TestClient:
    validate = validate_git_secret_or_throw_factory(SECRET, SIGNATURE_MODE)
    app = FastAPI()

    @app.post("/webhook", dependencies=[Depends(validate)], response_model=None)
    async def webhook() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app)


def _post(signature_header: bytes) -> httpx2.Response:
    return _client().post("/webhook", content=BODY, headers={HEADER.encode(): signature_header})


def test_a_body_signed_with_the_secret_passes() -> None:
    response = _post(f"sha256={SIGNATURE}".encode())

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.parametrize(
    "signature",
    [
        "0" * len(SIGNATURE),
        SIGNATURE.upper(),
        SIGNATURE[:-1],
        hmac.new(b"other-secret", BODY, hashlib.sha256).hexdigest(),
    ],
    ids=["same-length", "upper-case", "shorter", "other-secret"],
)
def test_any_other_signature_is_rejected(signature: str) -> None:
    response = _post(f"sha256={signature}".encode())

    assert response.status_code == 401
    assert response.json()["detail"] == "signatures didn't match!"


@pytest.mark.parametrize(
    "signature",
    ["é" * len(SIGNATURE), SIGNATURE[:-1] + "ü"],
    ids=["all-non-ascii", "one-non-ascii"],
)
def test_a_non_ascii_signature_is_rejected_with_401(signature: str) -> None:
    """Header bytes reach the app decoded as latin-1."""
    response = _post(f"sha256={signature}".encode("latin-1"))

    assert response.status_code == 401
    assert response.json()["detail"] == "signatures didn't match!"


def test_a_missing_signature_is_rejected() -> None:
    response = _client().post("/webhook", content=BODY)

    assert response.status_code == 401
    assert response.json()["detail"] == "No secret was provided!"
