"""In token mode the policy repo webhook admits only its secret, compared in constant time.

It admits only the configured secret, and compares it in constant time.
"""

import hmac

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from opal_common.schemas.webhook import GitWebhookRequestParams
from opal_server.policy.webhook.deps import validate_git_secret_or_throw_factory
from starlette.requests import Request

SECRET = "FAKE-WEBHOOK-TOKEN-123"
HEADER = "X-Gitlab-Token"
TOKEN_MODE = GitWebhookRequestParams.model_validate(
    {
        "secret_header_name": HEADER,
        "secret_type": "token",
        "secret_parsing_regex": "(.*)",
        "event_header_name": "X-Gitlab-Event",
        "push_event_value": "Push Hook",
    }
)


def _client() -> TestClient:
    validate = validate_git_secret_or_throw_factory(SECRET, TOKEN_MODE)
    app = FastAPI()

    @app.post("/webhook", dependencies=[Depends(validate)], response_model=None)
    async def webhook() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app)


def _request(secret: bytes) -> Request:
    """A request carrying ``secret`` in the token header, as the server receives it.

    Header bytes are decoded as latin-1.
    """
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhook",
            "headers": [(HEADER.lower().encode(), secret)],
        }
    )


def test_the_configured_token_passes() -> None:
    response = _client().post("/webhook", headers={HEADER: SECRET})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.parametrize(
    "secret",
    [
        "FAKE-WEBHOOK-TOKEN-124",
        "fake-webhook-token-123",
        f"{SECRET}x",
        SECRET[:-1],
    ],
    ids=["same-length", "case", "longer", "shorter"],
)
def test_any_other_token_is_rejected(secret: str) -> None:
    response = _client().post("/webhook", headers={HEADER: secret})

    assert response.status_code == 401
    assert response.json()["detail"] == "secret-tokens didn't match!"


@pytest.mark.parametrize("headers", [{}, {HEADER: ""}], ids=["missing", "empty"])
def test_a_missing_token_is_rejected(headers: dict[str, str]) -> None:
    response = _client().post("/webhook", headers=headers)

    assert response.status_code == 401
    assert response.json()["detail"] == "No secret was provided!"


@pytest.mark.asyncio
async def test_non_ascii_tokens_compare_without_error() -> None:
    """The token is compared as UTF-8 bytes.

    Comparing non-ASCII ``str`` values in constant time raises ``TypeError``.
    """
    validate = validate_git_secret_or_throw_factory("sécret-é", TOKEN_MODE)

    assert await validate(_request("sécret-é".encode("latin-1"))) is True
    with pytest.raises(HTTPException) as rejected:
        await validate(_request("sécret-è".encode("latin-1")))
    assert rejected.value.status_code == 401


@pytest.mark.asyncio
async def test_the_token_is_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[bytes, bytes]] = []
    compare_digest = hmac.compare_digest

    def recording_compare_digest(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return compare_digest(a, b)

    monkeypatch.setattr(hmac, "compare_digest", recording_compare_digest)
    validate = validate_git_secret_or_throw_factory(SECRET, TOKEN_MODE)

    assert await validate(_request(SECRET.encode())) is True
    with pytest.raises(HTTPException):
        await validate(_request(b"FAKE-WEBHOOK-TOKEN-124"))

    assert compared == [
        (SECRET.encode(), SECRET.encode()),
        (b"FAKE-WEBHOOK-TOKEN-124", SECRET.encode()),
    ]
