"""``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET``: refuse to start without
a webhook secret of at least 16 characters.

By default a server with a git policy source starts with a missing or short
``OPAL_POLICY_REPO_WEBHOOK_SECRET`` and logs a WARNING, so secretless
webhooks keep working. With the setting on, such a server does not start:
it logs an ERROR naming both settings, never the secret or its length. With
an API policy source the webhook takes a datasource token, and the setting
does not apply.
"""

from typing import Optional

import pytest
from opal_common.tests.log_capture import capture_records
from opal_server.config import OpalServerConfig, PolicySourceTypes, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _start(
    monkeypatch, secret: Optional[str], required: bool, source=PolicySourceTypes.Git
):
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", source)
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required
    )
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=False),
    )


@pytest.mark.parametrize(
    "secret", [None, "", "Q" * 15], ids=["unset", "empty", "short"]
)
def test_with_the_setting_on_a_weak_secret_stops_the_server(monkeypatch, secret):
    with capture_records() as logs:
        with pytest.raises(ValueError, match="OPAL_POLICY_REPO_WEBHOOK_SECRET"):
            _start(monkeypatch, secret, required=True)
    [line] = [r for r in logs.emitted if r["level"].name == "ERROR"]
    assert "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET" in line["message"]
    if secret:
        assert secret not in line["message"]
        assert "15" not in line["message"]


def test_with_the_setting_on_a_strong_secret_starts(monkeypatch):
    _start(monkeypatch, "Q" * 16, required=True)


@pytest.mark.parametrize("secret", [None, "short"])
def test_by_default_a_weak_secret_still_starts(monkeypatch, secret):
    _start(monkeypatch, secret, required=False)


def test_an_api_policy_source_is_not_affected(monkeypatch):
    _start(monkeypatch, None, required=True, source=PolicySourceTypes.Api)


def test_the_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", raising=False)
    assert (
        OpalServerConfig(prefix="OPAL_").POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET
        is False
    )
