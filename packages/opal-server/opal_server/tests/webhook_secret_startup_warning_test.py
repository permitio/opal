"""A server that takes git webhooks without a strong secret says so at startup.

With a git policy source (the default), ``POST /webhook`` checks the
request against ``OPAL_POLICY_REPO_WEBHOOK_SECRET``. Without the secret it
takes any request, and a short one can be guessed. The server still starts,
as deployments that rely on it keep working, but logs a WARNING: when the
secret is unset, and when it is shorter than 16 characters. The warning
never names the secret or its length. With an API policy source the webhook
takes a datasource token instead, and nothing is logged.
"""

from typing import List, Optional

import pytest
from opal_common.tests.log_capture import capture_records
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.token_route_master_token_test import _signer

_WARNING = "POST /webhook"
SHORT_SECRET = "s3cr3t-short"


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _warnings(
    monkeypatch, secret: Optional[str], source=PolicySourceTypes.Git
) -> List[str]:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", source)
    with capture_records() as logs:
        OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
            signer=_signer(with_keys=False),
        )
    return [
        r["message"]
        for r in logs.emitted
        if r["level"].name == "WARNING" and r["message"].startswith(_WARNING)
    ]


@pytest.mark.parametrize("secret", [None, ""], ids=["unset", "empty"])
def test_without_a_secret_the_server_warns(monkeypatch, secret):
    [line] = _warnings(monkeypatch, secret)
    assert "OPAL_POLICY_REPO_WEBHOOK_SECRET is not set" in line


@pytest.mark.parametrize("secret", ["Z", SHORT_SECRET, "Q" * 15])
def test_a_secret_shorter_than_16_characters_gets_a_warning(monkeypatch, secret):
    [line] = _warnings(monkeypatch, secret)
    assert "shorter than 16 characters" in line
    assert secret not in line
    assert str(len(secret)) not in line.replace("16", "")


@pytest.mark.parametrize("secret", ["x" * 16, "y" * 64])
def test_a_secret_of_16_characters_or_more_gets_none(monkeypatch, secret):
    assert _warnings(monkeypatch, secret) == []


def test_an_api_policy_source_gets_none(monkeypatch):
    assert _warnings(monkeypatch, None, PolicySourceTypes.Api) == []
