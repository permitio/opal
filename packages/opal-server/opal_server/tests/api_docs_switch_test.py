"""``OPAL_API_DOCS_ENABLED``: whether opal-server serves its API docs.

The pages it serves are OPAL's own, not FastAPI's.
``/docs``, ``/redoc`` and ``/openapi.json`` are served without a token and
map every route. They stay on by default; with the setting off, all three
answer 404, and every other route is unchanged. FastAPI's pages load a
floating version of their script without an integrity value; what OPAL's
pages load is checked in opal_common/tests/api_docs_test.py.
"""

import pytest
from fastapi.testclient import TestClient
from opal_common.api_docs import REDOC_JS, SWAGGER_UI_JS, PinnedAsset
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer

DOCS_ROUTES = ["/docs", "/redoc", "/openapi.json"]


def _client() -> TestClient:
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=False),
    )
    return TestClient(server.app)


@pytest.mark.parametrize("route", DOCS_ROUTES)
def test_by_default_the_docs_are_served(route: str) -> None:
    assert _client().get(route).status_code == 200


@pytest.mark.parametrize("route", DOCS_ROUTES)
def test_with_the_setting_off_the_docs_are_not_served(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(opal_server_config, "API_DOCS_ENABLED", False)
    client = _client()
    assert client.get(route).status_code == 404
    assert client.get("/healthcheck").status_code == 200


def test_the_docs_are_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_API_DOCS_ENABLED", raising=False)
    assert OpalServerConfig(prefix="OPAL_").API_DOCS_ENABLED is True


@pytest.mark.parametrize(("route", "script"), [("/docs", SWAGGER_UI_JS), ("/redoc", REDOC_JS)])
def test_the_pages_are_opals_own(route: str, script: PinnedAsset) -> None:
    assert script.integrity in _client().get(route).text
