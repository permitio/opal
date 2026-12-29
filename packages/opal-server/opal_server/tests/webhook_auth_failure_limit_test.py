"""Failed webhook authentications are limited, per address and in all.

With a webhook secret, ``POST /webhook`` answers 401 to a wrong secret. A
server worker counts the failed checks of the last 60 seconds: once an address
has ``OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS`` of them (10 by
default), or all addresses together
``OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL`` (100 by default), another
failed check from that address (or from any address) gets 429 with Retry-After,
until the oldest failure is a minute old. A WARNING says when a limit is
reached. The secret is checked first: a webhook with the right one is taken
however many fail, also from the same address, as behind a proxy. A server
without a secret takes every webhook. 0 turns a limit off.

Each 401 is a WARNING too, at most one a minute for an address and ten a
minute for all.
"""

import hashlib
import hmac
import json

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.webhook import GitWebhookRequestParams
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_server.config import OpalServerConfig, PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.api import get_webhook_router
from opal_server.policy.webhook.deps import (
    extracted_git_changes,
    validate_git_secret_or_throw_factory,
)
from opal_server.tests.git_clone import ManualClock as _Clock

SECRET = "the-right-webhook-secret"
REPO_URL = "https://github.com/permitio/opal"
BODY = json.dumps({"repository": {"url": REPO_URL}}).encode()
PARAMS = GitWebhookRequestParams(
    secret_header_name="x-hub-signature-256",
    secret_type="signature",
    secret_parsing_regex="sha256=(.*)",
    event_header_name="X-GitHub-Event",
    event_request_key=None,
    push_event_value="push",
)


def _signature(secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), BODY, hashlib.sha256).hexdigest()


class _Server:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        secret: str | None = SECRET,
        per_address: int = 3,
        total: int = 100,
    ) -> None:
        monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", REPO_URL)
        self.clock = _Clock()
        self.published: list[str] = []

        async def publish(topic: str) -> None:
            self.published.append(topic)

        app = FastAPI()
        app.include_router(
            get_webhook_router(
                [
                    Depends(
                        validate_git_secret_or_throw_factory(
                            secret,
                            PARAMS,
                            failures_per_address=per_address,
                            failures_total=total,
                            clock=self.clock,
                        )
                    )
                ],
                Depends(extracted_git_changes),
                PolicySourceTypes.Git,
                publish,
                PARAMS,
            )
        )
        self.app = app

    def post(self, address: str, secret: str | None) -> int:
        client = TestClient(self.app, client=(address, 4000))
        signature = {} if secret is None else {"x-hub-signature-256": _signature(secret)}
        response = client.post(
            "/webhook",
            content=BODY,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                **signature,
            },
        )
        self.last = response
        return response.status_code


def test_an_address_past_its_failures_gets_429_and_the_right_secret_is_still_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch, per_address=3)
    with capture_records() as logs:
        assert [server.post("10.0.0.1", "guess") for _ in range(3)] == [401] * 3
        assert server.post("10.0.0.1", SECRET) == 200
        assert server.post("10.0.0.1", "guess") == 429
        assert 0 < int(server.last.headers["Retry-After"]) <= 60
        assert server.post("10.0.0.1", None) == 429
    assert server.published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]
    [line] = starting_with(logs.emitted, "Webhook authentication failed")
    assert line["level"].name == "WARNING"
    assert "10.0.0.1" in line["message"]
    assert "OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS" in line["message"]
    assert SECRET not in line["message"]


def test_other_addresses_are_not_affected(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch, per_address=3)
    for _ in range(3):
        server.post("10.0.0.1", "guess")
    assert server.post("10.0.0.2", "guess") == 401
    assert server.post("10.0.0.2", SECRET) == 200
    assert server.published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]


def test_the_limit_lifts_once_the_failures_are_a_minute_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failures that got 429 do not count: they do not keep the limit up."""
    server = _Server(monkeypatch, per_address=3)
    for _ in range(3):
        server.post("10.0.0.1", "guess")
    server.clock.now += 59
    assert [server.post("10.0.0.1", "guess") for _ in range(3)] == [429] * 3
    server.clock.now += 2
    assert server.post("10.0.0.1", "guess") == 401


def test_the_right_secret_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch, per_address=3)
    assert [server.post("10.0.0.1", SECRET) for _ in range(10)] == [200] * 10


def test_all_addresses_together_are_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch, per_address=10, total=4)
    with capture_records() as logs:
        for number in range(4):
            assert server.post(f"10.0.1.{number}", "guess") == 401
        assert server.post("10.0.2.1", "guess") == 429
        assert server.post("10.0.2.1", SECRET) == 200
    [line] = starting_with(logs.emitted, "Webhook authentication failed")
    assert "OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL" in line["message"]


@pytest.mark.parametrize("unset", [None, ""])
def test_without_a_secret_every_webhook_is_taken(
    monkeypatch: pytest.MonkeyPatch, unset: str | None
) -> None:
    """A variable set to nothing is an unset one, as the server's check at its start takes it."""
    server = _Server(monkeypatch, secret=unset, per_address=1, total=1)
    assert [server.post("10.0.0.1", "anything") for _ in range(3)] == [200] * 3
    assert server.post("10.0.0.1", None) == 200


def test_zero_turns_the_limits_off(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch, per_address=0, total=0)
    assert [server.post("10.0.0.1", "guess") for _ in range(30)] == [401] * 30
    assert server.post("10.0.0.1", SECRET) == 200


def test_the_limits_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS",
        "OPAL_POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL",
    ):
        monkeypatch.delenv(name, raising=False)
    config = OpalServerConfig(prefix="OPAL_")
    assert config.POLICY_REPO_WEBHOOK_AUTH_FAILURES_PER_ADDRESS == 10
    assert config.POLICY_REPO_WEBHOOK_AUTH_FAILURES_TOTAL == 100


def _refusals(logs: CapturedRecords) -> list[str]:
    """The line of each refused webhook in OPAL's default log."""
    refusals = starting_with(logs.deployed, "Refused a webhook")
    assert {line["level"].name for line in refusals} <= {"WARNING"}
    return [line["message"] for line in refusals]


@pytest.mark.parametrize(
    ("secret", "reason"),
    [("guess", "signatures didn't match!"), (None, "No secret was provided!")],
)
def test_a_refused_webhook_is_a_warning_with_its_address_and_the_reason(
    monkeypatch: pytest.MonkeyPatch, secret: str | None, reason: str
) -> None:
    server = _Server(monkeypatch)
    with capture_records() as logs:
        assert server.post("10.0.0.1", secret) == 401

    [line] = _refusals(logs)
    assert line.startswith(f"Refused a webhook from 10.0.0.1 with 401: {reason}")
    assert "OPAL_POLICY_REPO_WEBHOOK_SECRET" in line
    for private in (SECRET, _signature(SECRET), _signature("guess")):
        assert private.removeprefix("sha256=") not in str(logs.emitted)


def test_the_refusals_of_an_address_are_logged_once_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch, per_address=0)
    with capture_records() as logs:
        for _ in range(12):  # one each ten seconds
            server.post("10.0.0.1", "guess")
            server.clock.now += 10
    assert len(_refusals(logs)) == 2


def test_the_refusals_of_many_addresses_do_not_fill_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch, per_address=0, total=0)
    with capture_records() as logs:
        for number in range(40):
            assert server.post(f"10.0.1.{number}", "guess") == 401
        server.clock.now += 60
        assert server.post("10.0.2.1", "guess") == 401
    refusals = _refusals(logs)
    assert len(refusals) == 11
    assert "10.0.2.1" in refusals[-1]


def test_a_webhook_with_the_right_secret_is_no_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch)
    with capture_records() as logs:
        assert server.post("10.0.0.1", SECRET) == 200
    assert _refusals(logs) == []
