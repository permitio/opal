"""With POLICY_SOURCE_TYPE=API, POST /webhook takes only an unscoped datasource token.

That is, a datasource token without an allowed_scopes claim. A bundle
server (or whatever stands for it) triggers a bundle check with
a datasource token, the kind that publishes data updates. The check is
server-wide, so a datasource token held to some scopes is refused it, as
/ws refuses it the webhook topic and POST /scopes/refresh refuses it a
server-wide sync. Client, listener and other tokens get 401 and nothing
is published. Without JWT keys the server verifies no tokens, and the
route stays open as before.

The git policy source's webhook is checked against
POLICY_REPO_WEBHOOK_SECRET, not tokens; without a secret it stays open,
as polling is off by default and a webhook may be the only way the
server learns of new commits.
"""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.api import init_git_webhook_router
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _token,
)

if TYPE_CHECKING:
    from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint


class _RecordingEndpoint:
    def __init__(self) -> None:
        self.published: list[str] = []

    async def publish(self, topics: str, _data: object = None) -> None:
        self.published.append(topics)


def _signer(*, with_keys: bool) -> JWTSigner:
    return JWTSigner(
        private_key=PRIVATE_KEY if with_keys else None,
        public_key=PRIVATE_KEY.public_key() if with_keys else None,
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )


def _app(
    monkeypatch: pytest.MonkeyPatch, source_type: PolicySourceTypes, *, with_keys: bool = True
) -> tuple[TestClient, _RecordingEndpoint]:
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", source_type)
    endpoint = _RecordingEndpoint()
    router = init_git_webhook_router(
        cast("PubSubEndpoint", endpoint), JWTAuthenticator(_signer(with_keys=with_keys))
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), endpoint


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_api_source_webhook_takes_a_datasource_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client, endpoint = _app(monkeypatch, PolicySourceTypes.Api)

    response = client.post("/webhook", headers=_bearer(_token(peer_type="datasource")))

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert endpoint.published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        _bearer(_token(peer_type="client")),
        _bearer(_token(peer_type="listener")),
        _bearer(_token()),
        _bearer(_token(peer_type="Datasource")),
        _bearer(_token(peer_type=["datasource"])),
        _bearer("not-a-jwt"),
        _bearer(_token(peer_type="datasource", allowed_scopes=["tenant-a"])),
        _bearer(_token(peer_type="datasource", allowed_scopes=[])),
        _bearer(_token(peer_type="datasource", allowed_scopes="tenant-a")),
        _bearer(_token(peer_type="datasource", allowed_scopes=None)),
    ],
    ids=[
        "no-token",
        "client",
        "listener",
        "no-peer-type",
        "case-variant",
        "list",
        "not-a-jwt",
        "scoped-datasource",
        "datasource-no-scopes",
        "datasource-scopes-not-a-list",
        "datasource-scopes-null",
    ],
)
def test_api_source_webhook_refuses_other_tokens(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    client, endpoint = _app(monkeypatch, PolicySourceTypes.Api)

    response = client.post("/webhook", headers=headers)

    assert response.status_code == 401
    assert endpoint.published == []


def test_api_source_webhook_without_keys_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    client, endpoint = _app(monkeypatch, PolicySourceTypes.Api, with_keys=False)

    response = client.post("/webhook")

    assert response.status_code == 200
    assert endpoint.published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]


@pytest.mark.parametrize(
    "headers",
    [{}, _bearer(_token(peer_type="client"))],
    ids=["no-token", "client-token"],
)
def test_git_source_webhook_without_a_secret_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", None)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_ENFORCE_BRANCH", False)
    monkeypatch.setattr(
        opal_server_config,
        "POLICY_REPO_URL",
        "https://git.example.com/org/policy.git",
    )
    client, endpoint = _app(monkeypatch, PolicySourceTypes.Git)
    event_header = opal_server_config.POLICY_REPO_WEBHOOK_PARAMS.event_header_name
    assert event_header is not None
    body = {
        "ref": "refs/heads/master",
        "repository": {"clone_url": "https://git.example.com/org/policy.git"},
    }

    response = client.post("/webhook", json=body, headers={**headers, event_header: "push"})

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert endpoint.published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]
