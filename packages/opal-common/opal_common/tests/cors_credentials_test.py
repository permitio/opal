"""CORS allows credentials only for origins ``OPAL_ALLOWED_ORIGINS`` names.

With the default ``OPAL_ALLOWED_ORIGINS=*`` any site may call the API, and
the answer says ``Access-Control-Allow-Origin: *`` without
``Access-Control-Allow-Credentials``, so a browser sends no cookies or HTTP
credentials of its own with such a call. Starlette would otherwise answer a
credentialed call from any site with that site's origin and allow its
credentials. With a list of origins, those origins get their own origin back
and credentials allowed, as before. The answers of the server's 500 handler
follow the same rule.
"""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.config import opal_common_config
from opal_common.middleware import configure_middleware

if TYPE_CHECKING:
    import httpx

SITE = "https://site.example"


def _client(monkeypatch: pytest.MonkeyPatch, origins: list[str]) -> TestClient:
    monkeypatch.setattr(opal_common_config, "ALLOWED_ORIGINS", origins)
    app = FastAPI()
    configure_middleware(app)

    @app.get("/ok", response_model=None)
    async def ok() -> dict[str, str]:
        return {}

    @app.get("/fails")
    async def fails() -> None:
        msg = "boom"
        raise RuntimeError(msg)

    return TestClient(app, raise_server_exceptions=False)


def _preflight(client: TestClient, origin: str = SITE) -> httpx.Response:
    # starlette types TestClient against httpx2, which is not installed, so ty cannot see its
    # methods; at run time it is an httpx.Client.
    return cast(
        "httpx.Response",
        client.options(
            "/ok",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        ),
    )


@pytest.mark.parametrize("cookie", [False, True], ids=["no cookie", "cookie"])
def test_with_any_origin_allowed_credentials_are_not(
    monkeypatch: pytest.MonkeyPatch, *, cookie: bool
) -> None:
    client = _client(monkeypatch, ["*"])
    headers = {"Origin": SITE}
    if cookie:
        headers["Cookie"] = "session=abc"

    for response in (client.get("/ok", headers=headers), _preflight(client)):
        assert response.headers["access-control-allow-origin"] == "*"
        assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize("origins", [["*"], [SITE, "*"]], ids=["*", "list with *"])
def test_the_500_answer_with_any_origin_allows_no_credentials(
    monkeypatch: pytest.MonkeyPatch, origins: list[str]
) -> None:
    client = _client(monkeypatch, origins)

    response = client.get("/fails", headers={"Origin": SITE, "Cookie": "s=1"})

    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in response.headers


def test_listed_origins_keep_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, [SITE])

    for response in (
        client.get("/ok", headers={"Origin": SITE}),
        _preflight(client),
        client.get("/fails", headers={"Origin": SITE}),
    ):
        assert response.headers["access-control-allow-origin"] == SITE
        assert response.headers["access-control-allow-credentials"] == "true"


def test_an_origin_not_listed_gets_no_cors_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, [SITE])

    response = client.get("/ok", headers={"Origin": "https://other.example"})

    assert "access-control-allow-origin" not in response.headers
