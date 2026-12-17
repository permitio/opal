"""A signed webhook body that is sent again starts no new policy check.

With a webhook secret of the signature type, the signature covers the body
only, and the git service's delivery-id header is not signed: anyone who saw
a signed delivery could send it again. A server worker remembers the SHA-256
digest of each signed body it accepted in the last 10 minutes, at most 1024,
oldest dropped first. A body it remembers gets the answer of its first
delivery, starts no policy check and publishes nothing. Only a body whose
signature verified is remembered. A secret of the token type, or no secret,
works as before.
"""

import asyncio
import hashlib
import hmac
import json
from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_common.schemas.webhook import GitWebhookRequestParams
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.api import get_webhook_router
from opal_server.policy.webhook.deps import (
    extracted_git_changes,
    validate_git_secret_or_throw_factory,
)
from opal_server.tests.git_clone import ManualClock as _Clock

if TYPE_CHECKING:
    import httpx2

SECRET = "the-right-webhook-secret"
REPO_URL = "https://github.com/permitio/opal"
TOPIC = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
SIGNATURE = GitWebhookRequestParams(
    secret_header_name="x-hub-signature-256",
    secret_type="signature",
    secret_parsing_regex="sha256=(.*)",
    event_header_name="X-GitHub-Event",
    event_request_key=None,
    push_event_value="push",
)
TOKEN = GitWebhookRequestParams(
    secret_header_name="X-Gitlab-Token",
    secret_type="token",
    secret_parsing_regex="(.*)",
    event_header_name="X-Gitlab-Event",
    event_request_key=None,
    push_event_value="push",
)


def _body(commit: str) -> bytes:
    return json.dumps({"after": commit, "repository": {"url": REPO_URL}}).encode()


class _Server:
    """A webhook route with a secret, that records what it publishes.

    ``hold_first_publish`` keeps the first publish waiting until it is set;
    ``fail_first_publish`` makes the first publish raise.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        params: GitWebhookRequestParams = SIGNATURE,
        secret: str | None = SECRET,
    ) -> None:
        monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", REPO_URL)
        self.params = params
        self.clock = _Clock()
        self.published: list[str] = []
        self.hold_first_publish: asyncio.Event | None = None
        self.first_publish_started = asyncio.Event()
        self.fail_first_publish = False

        async def publish(topic: str) -> None:
            first = not self.published
            self.published.append(topic)
            if first and self.fail_first_publish:
                msg = "the broadcaster is down"
                raise RuntimeError(msg)
            if first and self.hold_first_publish is not None:
                self.first_publish_started.set()
                await self.hold_first_publish.wait()

        validate = validate_git_secret_or_throw_factory(secret, params, clock=self.clock)
        self.app = FastAPI()
        self.app.include_router(
            get_webhook_router(
                [Depends(validate)],
                Depends(extracted_git_changes),
                PolicySourceTypes.Git,
                publish,
                params,
            )
        )
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def headers(self, body: bytes, secret: str = SECRET, event: str = "push") -> dict[str, str]:
        if self.params.secret_type == "signature":
            digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            secret_header = f"sha256={digest}"
        else:
            secret_header = secret
        assert self.params.event_header_name is not None
        return {
            "Content-Type": "application/json",
            self.params.secret_header_name: secret_header,
            self.params.event_header_name: event,
        }

    def post(self, body: bytes, secret: str = SECRET, event: str = "push") -> httpx2.Response:
        return self.client.post("/webhook", content=body, headers=self.headers(body, secret, event))


def test_the_same_signed_body_twice_starts_one_check(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch)
    body = _body("a1")

    first = server.post(body)
    again = server.post(body)

    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert server.published == [TOPIC]


def test_a_different_body_starts_its_own_check(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch)

    assert server.post(_body("a1")).status_code == 200
    assert server.post(_body("b2")).status_code == 200

    assert server.published == [TOPIC, TOPIC]


def test_a_repeat_gets_the_first_answer_whatever_its_unsigned_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signed ping sent again as a push is still the ping, and starts no check.

    The event header is not signed: a signed ping sent again as a push is
    still the ping, and starts no check.
    """
    server = _Server(monkeypatch)
    body = _body("a1")

    first = server.post(body, event="ping")
    again = server.post(body, event="push")

    assert first.json()["event"] == "ping"
    assert again.json() == first.json()
    assert server.published == []


def test_after_the_window_the_same_body_starts_a_check_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window runs from the first delivery: a repeat does not extend it."""
    server = _Server(monkeypatch)
    body = _body("a1")

    server.post(body)
    server.clock.now += 300
    server.post(body)
    server.clock.now += 299
    server.post(body)
    assert server.published == [TOPIC]

    server.clock.now += 1
    assert server.post(body).status_code == 200
    assert server.published == [TOPIC, TOPIC]


def test_entry_1025_drops_the_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch)
    bodies = [_body(f"commit-{number}") for number in range(1025)]
    for body in bodies:
        server.post(body)
    assert len(server.published) == 1025

    server.post(bodies[1])
    assert len(server.published) == 1025

    server.post(bodies[0])
    assert len(server.published) == 1026


def test_a_body_with_a_bad_signature_is_not_remembered_and_answers_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch)
    body = _body("a1")

    assert server.post(body, secret="a-wrong-secret").status_code == 401
    assert server.post(body).status_code == 200
    assert server.published == [TOPIC]


def test_a_remembered_body_with_a_bad_signature_still_answers_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch)
    body = _body("a1")
    server.post(body)

    refused = server.post(body, secret="a-wrong-secret")

    assert refused.status_code == 401
    assert refused.json() == {"detail": "signatures didn't match!"}
    assert server.published == [TOPIC]


def test_a_secret_of_the_token_type_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch, params=TOKEN)
    body = _body("a1")

    assert [server.post(body).status_code for _ in range(2)] == [200, 200]
    assert server.published == [TOPIC, TOPIC]


def test_without_a_secret_every_webhook_starts_a_check(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch, secret=None)
    body = _body("a1")

    assert [server.post(body).status_code for _ in range(2)] == [200, 200]
    assert server.published == [TOPIC, TOPIC]


@pytest.mark.asyncio
async def test_the_same_body_twice_at_once_starts_one_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second delivery arrives while the first one's publish is still under way."""
    server = _Server(monkeypatch)
    server.hold_first_publish = asyncio.Event()
    body = _body("a1")
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://opal") as client:

        async def post() -> httpx.Response:
            return await client.post("/webhook", content=body, headers=server.headers(body))

        first = asyncio.ensure_future(post())
        await asyncio.wait_for(server.first_publish_started.wait(), timeout=10)
        again = await asyncio.wait_for(post(), timeout=10)
        server.hold_first_publish.set()
        first_response = await asyncio.wait_for(first, timeout=10)

    assert first_response.status_code == again.status_code == 200
    assert again.json() == first_response.json()
    assert server.published == [TOPIC]


def test_a_delivery_whose_check_did_not_start_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish that fails answers 500, and a redelivery of the same body starts the check."""
    server = _Server(monkeypatch)
    server.fail_first_publish = True
    body = _body("a1")

    assert server.post(body).status_code == 500
    assert server.post(body).status_code == 200
    assert server.published == [TOPIC, TOPIC]


def test_a_repeat_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch)
    body = _body("a1")
    server.post(body)

    with capture_records() as logs:
        server.post(body)

    [line] = starting_with(logs.deployed, "Answered a repeated webhook delivery")
    assert line["level"].name == "INFO"
    assert "10 minutes" in line["message"]
    assert SECRET not in line["message"]
