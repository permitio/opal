"""opal-server serves OPAL's own API docs pages, not FastAPI's.

FastAPI's pages load a floating version of their script without an
integrity value. What OPAL's pages load is checked in
opal_common/tests/api_docs_test.py, and OPAL_API_DOCS_ENABLED in
api_docs_switch_test.py.
"""

import pytest
from fastapi.testclient import TestClient
from opal_common.api_docs import REDOC_JS, SWAGGER_UI_JS
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer


@pytest.mark.parametrize(
    "route, script", [("/docs", SWAGGER_UI_JS), ("/redoc", REDOC_JS)]
)
def test_the_pages_are_opals_own(route, script):
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=False),
    )
    assert script.integrity in TestClient(server.app).get(route).text
