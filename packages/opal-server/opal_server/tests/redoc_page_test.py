"""The API docs page loads redoc from an exact version.

A floating version (``redoc@2``) serves whatever the CDN resolves it to on
the day, so the page's script could change without a change to OPAL.
"""

import re

from fastapi.testclient import TestClient
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer


def _redoc_page() -> str:
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=False),
    )
    response = TestClient(server.app).get("/redoc")
    assert response.status_code == 200
    return response.text


def test_the_docs_page_loads_an_exact_redoc_version():
    [script] = re.findall(r'src="([^"]*redoc[^"]*)"', _redoc_page())
    assert script == (
        "https://cdn.jsdelivr.net/npm/redoc@2.5.4/bundles/redoc.standalone.js"
    )
