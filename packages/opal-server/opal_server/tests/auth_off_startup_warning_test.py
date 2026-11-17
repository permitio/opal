"""A server without ``OPAL_AUTH_PUBLIC_KEY`` says loudly that authentication is
off.

Without the key every route and ``/ws`` take requests without a token. That
is how a development setup runs, so the server still starts, but it logs a
WARNING naming the setting instead of an INFO line.
"""

from typing import List

import pytest
from opal_common.tests.log_capture import capture_records
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer

_AUTH_OFF = "Authentication is off: OPAL_AUTH_PUBLIC_KEY is not set"


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _startup_lines(with_keys: bool) -> List[dict]:
    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
            signer=_signer(with_keys=with_keys),
            master_token="master",
        )
    return [r for r in logs.emitted if r["message"].startswith(_AUTH_OFF)]


def test_without_a_public_key_the_server_warns_that_authentication_is_off():
    [line] = _startup_lines(with_keys=False)
    assert line["level"].name == "WARNING"
    assert "/ws" in line["message"]
    assert "opal-client" in line["message"]


def test_with_keys_there_is_no_such_warning():
    assert _startup_lines(with_keys=True) == []
