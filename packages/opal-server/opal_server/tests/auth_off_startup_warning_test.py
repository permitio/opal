"""A server without ``OPAL_AUTH_PUBLIC_KEY`` says loudly that authentication is
off.

Without the key every route and ``/ws`` take requests without a token. A
development setup runs that way with ``OPAL_AUTH_DISABLED=true``, without
which the server does not start (auth_required_at_start_test.py); it then
logs a WARNING naming the setting instead of an INFO line. The server
refuses to start with that setting and a public key, so the WARNING says to
unset ``OPAL_AUTH_DISABLED`` as well as to set the keys. With
``OPAL_WS_ALLOWED_ORIGINS`` empty too, a second WARNING recommends it: a
browser then lets any web page it opens use ``/ws``.
"""

from typing import List

import pytest
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY

_AUTH_OFF = "Authentication is off: OPAL_AUTH_PUBLIC_KEY is not set"
_NO_ORIGINS = "Authentication is off and OPAL_WS_ALLOWED_ORIGINS is empty"


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _startup_lines(
    monkeypatch, with_keys: bool, starting: str = _AUTH_OFF
) -> List[dict]:
    """The startup records of a server built from its settings: the keys, or
    no key and ``OPAL_AUTH_DISABLED``."""
    monkeypatch.setattr(
        opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if with_keys else None
    )
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if with_keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", not with_keys)
    # With authentication on, a git policy source starts only with a strong webhook secret.
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", "w" * 16)
    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
            master_token="master",
        )
    return [r for r in logs.emitted if r["message"].startswith(starting)]


def test_without_a_public_key_the_server_warns_that_authentication_is_off(
    monkeypatch,
):
    [line] = _startup_lines(monkeypatch, with_keys=False)
    assert line["level"].name == "WARNING"
    assert "/ws" in line["message"]
    assert "opal-client" in line["message"]
    assert "OPAL_AUTH_DISABLED=true" in line["message"]
    assert (
        "To require tokens, unset OPAL_AUTH_DISABLED, set OPAL_AUTH_PUBLIC_KEY and "
        "OPAL_AUTH_PRIVATE_KEY"
    ) in line["message"]


def test_with_keys_there_is_no_such_warning(monkeypatch):
    assert _startup_lines(monkeypatch, with_keys=True) == []


def test_without_a_public_key_or_allowed_origins_the_server_recommends_origins(
    monkeypatch,
):
    monkeypatch.setattr(opal_server_config, "WS_ALLOWED_ORIGINS", [])
    [line] = _startup_lines(monkeypatch, with_keys=False, starting=_NO_ORIGINS)
    assert line["level"].name == "WARNING"
    assert "web page" in line["message"]
    assert "opal-client sends no Origin" in line["message"]


@pytest.mark.parametrize(
    "with_keys,origins",
    [(False, ["https://admin.example.com"]), (True, [])],
    ids=["origins set", "authentication on"],
)
def test_with_keys_or_allowed_origins_there_is_no_origins_warning(
    monkeypatch, with_keys, origins
):
    monkeypatch.setattr(opal_server_config, "WS_ALLOWED_ORIGINS", origins)
    assert _startup_lines(monkeypatch, with_keys=with_keys, starting=_NO_ORIGINS) == []
