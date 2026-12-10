"""A server that starts and takes git webhooks without a strong secret says so
at startup.

With a git policy source (the default), ``POST /webhook`` checks the
request against ``OPAL_POLICY_REPO_WEBHOOK_SECRET``. Without the secret it
takes any request, and a short one can be guessed. Such a server does not
start (webhook_secret_required_test.py) except in two cases, where it logs
a WARNING instead: with ``OPAL_AUTH_DISABLED=true``, when every route is
open anyway, and with ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET``
off. The warning never names the secret or its length. With an API policy
source the webhook takes a datasource token instead, and nothing is logged.
"""

from typing import List, Optional

import pytest
from opal_common.tests.log_capture import capture_records
from opal_server.config import PolicySourceTypes
from opal_server.tests.webhook_secret_required_test import start

_WARNING = "POST /webhook"
SHORT_SECRET = "s3cr3t-short"


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


@pytest.fixture(
    params=[
        {"auth_disabled": True},
        {"auth_disabled": False, "required": False},
    ],
    ids=["auth off", "setting off"],
)
def starting(request) -> dict:
    """The settings of a server that starts with a weak secret."""
    return request.param


def _warnings(
    monkeypatch, starting: dict, secret: Optional[str], source=PolicySourceTypes.Git
) -> List[str]:
    with capture_records() as logs:
        start(monkeypatch, secret, source=source, **starting)
    assert [r for r in logs.emitted if r["level"].name == "ERROR"] == []
    return [
        r["message"]
        for r in logs.deployed
        if r["level"].name == "WARNING" and r["message"].startswith(_WARNING)
    ]


@pytest.mark.parametrize("secret", [None, ""], ids=["unset", "empty"])
def test_without_a_secret_the_server_warns(monkeypatch, starting, secret):
    [line] = _warnings(monkeypatch, starting, secret)
    assert "OPAL_POLICY_REPO_WEBHOOK_SECRET is not set" in line


@pytest.mark.parametrize("secret", ["Z", SHORT_SECRET, "Q" * 15])
def test_a_secret_shorter_than_16_characters_gets_a_warning(
    monkeypatch, starting, secret
):
    [line] = _warnings(monkeypatch, starting, secret)
    assert "shorter than 16 characters" in line
    assert secret not in line
    assert str(len(secret)) not in line.replace("16", "")


@pytest.mark.parametrize("secret", ["x" * 16, "y" * 64])
def test_a_secret_of_16_characters_or_more_gets_none(monkeypatch, starting, secret):
    assert _warnings(monkeypatch, starting, secret) == []


def test_an_api_policy_source_gets_none(monkeypatch, starting):
    assert _warnings(monkeypatch, starting, None, PolicySourceTypes.Api) == []
