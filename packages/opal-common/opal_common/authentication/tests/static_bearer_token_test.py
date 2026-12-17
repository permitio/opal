"""The master-token check admits only the configured token, and compares it in constant time.

Without a configured token (unset or empty) it refuses every request.
"""

import hmac

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import StaticBearerAuthenticator
from opal_common.authentication.verifier import Unauthorized

MASTER_TOKEN = "FAKE-MASTER-TOKEN-123"


def _client(preconfigured_token: str | None) -> TestClient:
    app = FastAPI()

    @app.get(
        "/protected",
        dependencies=[Depends(StaticBearerAuthenticator(preconfigured_token))],
    )
    async def protected() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app)


def test_the_configured_token_passes() -> None:
    response = _client(MASTER_TOKEN).get(
        "/protected", headers={"Authorization": f"Bearer {MASTER_TOKEN}"}
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer FAKE-MASTER-TOKEN-124",
        "Bearer fake-master-token-123",
        f"Bearer {MASTER_TOKEN}x",
        f"Bearer {MASTER_TOKEN[:-1]}",
        f"Basic {MASTER_TOKEN}",
        "Bearer",
        "",
    ],
    ids=["same-length", "case", "longer", "shorter", "not-bearer", "no-token", "empty"],
)
def test_any_other_token_is_rejected(authorization: str) -> None:
    response = _client(MASTER_TOKEN).get("/protected", headers={"Authorization": authorization})

    assert response.status_code == 401


def test_a_missing_header_is_rejected() -> None:
    response = _client(MASTER_TOKEN).get("/protected")

    assert response.status_code == 401
    assert response.json()["detail"]["error"] == "Authorization header is required!"


@pytest.mark.parametrize("configured", [None, ""], ids=["unset", "empty"])
@pytest.mark.parametrize(
    "authorization",
    [None, "Bearer anything", "Bearer ", "Bearer"],
    ids=["no-header", "some-token", "empty-token", "no-token"],
)
def test_without_a_configured_token_every_request_is_refused(
    configured: str | None, authorization: str | None
) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}

    response = _client(configured).get("/protected", headers=headers)

    assert response.status_code == 503
    assert "OPAL_AUTH_MASTER_TOKEN" in response.json()["detail"]["error"]


def test_non_ascii_tokens_compare_without_error() -> None:
    """The token is compared as UTF-8 bytes.

    Comparing non-ASCII ``str`` values in constant time raises ``TypeError``.
    """
    authenticator = StaticBearerAuthenticator("tökén-ü")

    assert authenticator(authorization="Bearer tökén-ü") is None
    with pytest.raises(Unauthorized):
        authenticator(authorization="Bearer tökén-ö")


def test_the_token_is_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[bytes, bytes]] = []
    compare_digest = hmac.compare_digest

    def recording_compare_digest(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return compare_digest(a, b)

    monkeypatch.setattr(hmac, "compare_digest", recording_compare_digest)
    authenticator = StaticBearerAuthenticator(MASTER_TOKEN)

    assert authenticator(authorization=f"Bearer {MASTER_TOKEN}") is None
    with pytest.raises(Unauthorized):
        authenticator(authorization="Bearer FAKE-MASTER-TOKEN-124")

    assert compared == [
        (MASTER_TOKEN.encode(), MASTER_TOKEN.encode()),
        (b"FAKE-MASTER-TOKEN-124", MASTER_TOKEN.encode()),
    ]
