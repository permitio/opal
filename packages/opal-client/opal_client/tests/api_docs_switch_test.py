"""OPAL_API_DOCS_ENABLED on the client.

The same variable as the server's: true (the default) serves /docs,
/redoc and /openapi.json, which need no token and map every route; false
serves none of them (404). The other routes are unchanged. What the two
pages load is checked in opal_common/tests/api_docs_test.py.
"""

import pytest
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.api_docs import REDOC_JS, SWAGGER_UI_JS, PinnedAsset
from opal_common.config import opal_common_config

DOCS_ROUTES = ["/docs", "/redoc", "/openapi.json"]


def _api(monkeypatch: pytest.MonkeyPatch, *, docs_enabled: bool) -> TestClient:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_client_config, "API_DOCS_ENABLED", docs_enabled, raising=False)
    client = OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False)  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it
    return TestClient(client.app)


def test_the_docs_are_on_by_default() -> None:
    assert opal_client_config.API_DOCS_ENABLED is True


@pytest.mark.parametrize("route", DOCS_ROUTES)
def test_the_docs_are_served_when_enabled(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    assert _api(monkeypatch, docs_enabled=True).get(route).status_code == 200


@pytest.mark.parametrize("route", DOCS_ROUTES)
def test_no_docs_are_served_when_disabled(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    assert _api(monkeypatch, docs_enabled=False).get(route).status_code == 404


def test_other_routes_are_served_when_the_docs_are_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _api(monkeypatch, docs_enabled=False)

    assert api.get("/callbacks").status_code == 200
    assert api.get("/policy-store/config").status_code == 200


@pytest.mark.parametrize(("route", "script"), [("/docs", SWAGGER_UI_JS), ("/redoc", REDOC_JS)])
def test_the_pages_are_opals_own(
    monkeypatch: pytest.MonkeyPatch, route: str, script: PinnedAsset
) -> None:
    """FastAPI's own pages load a floating version without an integrity value.

    The client serves OPAL's, which pin both.
    """
    assert script.integrity in _api(monkeypatch, docs_enabled=True).get(route).text
