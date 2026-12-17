"""A server that starts and takes git webhooks without a strong secret says so at startup.

With a git policy source (the default) and ``OPAL_POLICY_REPO_URL`` set,
``POST /webhook`` checks the request against
``OPAL_POLICY_REPO_WEBHOOK_SECRET`` before it starts a policy check.
Without the secret it takes any request, and a short one can be guessed.
Such a server does not start (webhook_secret_required_test.py) except in two
cases, where it logs a WARNING instead: with ``OPAL_AUTH_DISABLED=true``,
when every route is open anyway, and with
``OPAL_POLICY_REPO_WEBHOOK_REQUIRE_STRONG_SECRET`` off. The warning never
names the secret or its length. Without ``OPAL_POLICY_REPO_URL`` the route
starts no check, and with an API policy source it takes a datasource token
instead: nothing is logged then.
"""

from typing import cast

import pytest
from opal_common.tests.log_capture import capture_records
from opal_server.config import PolicySourceTypes
from opal_server.tests.webhook_secret_required_test import REPO_URL, start

_WARNING = "POST /webhook"
SHORT_SECRET = "s3cr3t-short"


pytestmark = pytest.mark.usefixtures("keep_log_sinks")


@pytest.fixture(
    params=[
        {"auth_disabled": True},
        {"auth_disabled": False, "required": False},
    ],
    ids=["auth off", "setting off"],
)
def starting(request: pytest.FixtureRequest) -> dict[str, bool]:
    """The settings of a server that starts with a weak secret."""
    return cast("dict[str, bool]", request.param)


def _warnings(
    monkeypatch: pytest.MonkeyPatch,
    starting: dict[str, bool],
    secret: str | None,
    source: PolicySourceTypes = PolicySourceTypes.Git,
    repo_url: str | None = REPO_URL,
) -> list[str]:
    with capture_records() as logs:
        start(monkeypatch, secret, source=source, repo_url=repo_url, **starting)
    assert [r for r in logs.emitted if r["level"].name == "ERROR"] == []
    return [
        r["message"]
        for r in logs.deployed
        if r["level"].name == "WARNING" and r["message"].startswith(_WARNING)
    ]


@pytest.mark.parametrize("secret", [None, ""], ids=["unset", "empty"])
def test_without_a_secret_the_server_warns(
    monkeypatch: pytest.MonkeyPatch, starting: dict[str, bool], secret: str | None
) -> None:
    [line] = _warnings(monkeypatch, starting, secret)
    assert "OPAL_POLICY_REPO_WEBHOOK_SECRET is not set" in line


@pytest.mark.parametrize("secret", ["Z", SHORT_SECRET, "Q" * 15])
def test_a_secret_shorter_than_16_characters_gets_a_warning(
    monkeypatch: pytest.MonkeyPatch, starting: dict[str, bool], secret: str
) -> None:
    [line] = _warnings(monkeypatch, starting, secret)
    assert "shorter than 16 characters" in line
    assert secret not in line
    assert str(len(secret)) not in line.replace("16", "")


@pytest.mark.parametrize("secret", ["x" * 16, "y" * 64])
def test_a_secret_of_16_characters_or_more_gets_none(
    monkeypatch: pytest.MonkeyPatch, starting: dict[str, bool], secret: str
) -> None:
    assert _warnings(monkeypatch, starting, secret) == []


def test_an_api_policy_source_gets_none(
    monkeypatch: pytest.MonkeyPatch, starting: dict[str, bool]
) -> None:
    assert _warnings(monkeypatch, starting, None, PolicySourceTypes.Api) == []


@pytest.mark.parametrize("repo_url", [None, ""], ids=["no URL", "empty URL"])
@pytest.mark.parametrize("secret", [None, SHORT_SECRET], ids=["unset", "short"])
def test_without_a_repository_url_there_is_none(
    monkeypatch: pytest.MonkeyPatch,
    starting: dict[str, bool],
    secret: str | None,
    repo_url: str | None,
) -> None:
    """POST /webhook starts no policy check without ``OPAL_POLICY_REPO_URL``.

    So there is nothing to warn about.
    """
    assert _warnings(monkeypatch, starting, secret, repo_url=repo_url) == []
