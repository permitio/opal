"""A server with a git policy source refuses to start without a webhook secret
of at least 16 characters.

With a git policy source, ``POST /webhook`` checks git webhooks against
``OPAL_POLICY_REPO_WEBHOOK_SECRET``, also on a server that only polls the
repository. With ``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` on, the
default, a server whose secret is missing or shorter than 16 characters does
not start: it logs an ERROR naming both settings, never the secret or its
length. Two cases start with a WARNING instead
(webhook_secret_startup_warning_test.py): ``OPAL_AUTH_DISABLED=true``, when
every route is open anyway, and the setting turned off. With an API policy
source the webhook takes a datasource token, and nothing is checked.
"""

from typing import Optional

import pytest
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records
from opal_server.config import OpalServerConfig, PolicySourceTypes, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import PRIVATE_KEY

_REFUSAL = "Cannot start: OPAL_POLICY_REPO_WEBHOOK_SECRET is"


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


def _default_requirement(monkeypatch) -> bool:
    monkeypatch.delenv("OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", raising=False)
    return OpalServerConfig(prefix="OPAL_").POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET


def start(
    monkeypatch,
    secret: Optional[str],
    *,
    auth_disabled: bool = False,
    required: Optional[bool] = None,
    source: PolicySourceTypes = PolicySourceTypes.Git,
) -> OpalServer:
    """A server built from its settings: the keys, or no key and
    ``OPAL_AUTH_DISABLED``; ``required`` None for the setting's default."""
    with_keys = not auth_disabled
    monkeypatch.setattr(
        opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY if with_keys else None
    )
    monkeypatch.setattr(
        opal_common_config,
        "AUTH_PUBLIC_KEY",
        PRIVATE_KEY.public_key() if with_keys else None,
    )
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", auth_disabled)
    if required is None:
        required = _default_requirement(monkeypatch)
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET", required
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", source)
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token="master",
    )


@pytest.mark.parametrize(
    "secret", [None, "", "Q" * 15], ids=["unset", "empty", "15 characters"]
)
def test_by_default_a_server_with_keys_refuses_a_missing_or_short_secret(
    monkeypatch, secret
):
    with capture_records() as logs, pytest.raises(ValueError) as refusal:
        start(monkeypatch, secret)

    message = str(refusal.value)
    assert message.startswith(_REFUSAL)
    assert "only polls" in message
    assert "OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET=false" in message
    if secret:
        assert secret not in message
        assert "15" not in message
    [logged] = [r for r in logs.deployed if r["level"].name == "ERROR"]
    assert logged["message"] == message


@pytest.mark.parametrize("secret", ["Q" * 16, "y" * 64])
def test_by_default_a_secret_of_16_characters_or_more_starts(monkeypatch, secret):
    with capture_records() as logs:
        start(monkeypatch, secret)

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


@pytest.mark.parametrize("auth_disabled", [False, True], ids=["keys", "auth off"])
def test_an_api_policy_source_is_not_checked(monkeypatch, auth_disabled):
    with capture_records() as logs:
        start(
            monkeypatch,
            None,
            auth_disabled=auth_disabled,
            source=PolicySourceTypes.Api,
        )

    assert [r for r in logs.emitted if "/webhook" in r["message"]] == []


def test_the_setting_is_on_by_default(monkeypatch):
    assert _default_requirement(monkeypatch) is True
