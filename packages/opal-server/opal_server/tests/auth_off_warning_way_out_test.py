"""The server's WARNING that authentication is off gives the whole way out.

Without ``OPAL_AUTH_PUBLIC_KEY`` the server starts only with
``OPAL_AUTH_DISABLED=true`` (auth_required_at_start_test.py), and it refuses
to start with that setting and a public key. A WARNING that said only to set
the keys led an operator who followed it to that refusal: it names
``OPAL_AUTH_DISABLED`` and says to unset it too.
"""

import pytest
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.server import OpalServer


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def test_the_auth_off_warning_says_to_unset_auth_disabled_and_set_the_keys(
    monkeypatch,
):
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", True)

    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
        )

    [line] = starting_with(logs.deployed, "Authentication is off:")
    assert line["level"].name == "WARNING"
    message = line["message"]
    assert "OPAL_AUTH_DISABLED=true" in message
    assert (
        "To require tokens, unset OPAL_AUTH_DISABLED, set OPAL_AUTH_PUBLIC_KEY and "
        "OPAL_AUTH_PRIVATE_KEY"
    ) in message
