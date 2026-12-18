"""POST /webhook answers a body it cannot read with 400, not 500.

A git webhook's body is a JSON object. A body that is not JSON, JSON
that is not an object, fields of the wrong type, or a body that names
every repo URL field the route reads used to raise inside the route,
answered 500 and logged as an uncaught server error. Each is now a 400
that says what is wrong, and nothing is published; a body the route can
read is handled as before.
"""

import json
from typing import List

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.api import get_webhook_router
from opal_server.policy.webhook.deps import (
    extracted_git_changes,
    validate_git_secret_or_throw_factory,
)

REPO_URL = "https://github.com/permitio/opal"


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", REPO_URL)
    published: List[str] = []

    async def publish(topic):
        published.append(topic)

    app = FastAPI()
    app.include_router(
        get_webhook_router(
            [Depends(validate_git_secret_or_throw_factory(None))],
            Depends(extracted_git_changes),
            PolicySourceTypes.Git,
            publish,
        )
    )
    return TestClient(app, raise_server_exceptions=False), published


def _post(client: TestClient, content: bytes):
    return client.post(
        "/webhook",
        content=content,
        headers={"Content-Type": "application/json", "X-GitHub-Event": "push"},
    )


@pytest.mark.parametrize(
    "body,reason",
    [
        (b"not json", "not JSON"),
        (b"\xff\xfe", "not JSON"),
        (b"[1, 2]", "a JSON object"),
        (b'"text"', "a JSON object"),
        (b"null", "a JSON object"),
        (b'{"repository": "x"}', "repo url or full name not found"),
        (b'{"repository": {"clone_url": 5}}', "repo url or full name not found"),
        (b'{"refUpdates": [1], "repository": []}', "repo url or full name not found"),
    ],
)
def test_a_body_the_route_cannot_read_is_a_400(server, body, reason):
    client, published = server
    response = _post(client, body)
    assert response.status_code == 400
    assert reason in response.json()["detail"]
    assert published == []


def test_a_body_naming_every_url_field_is_handled(server):
    """Every URL field the route reads is set, so no field is missing."""
    client, published = server
    repository = {
        name: REPO_URL
        for name in (
            "git_url",
            "ssh_url",
            "clone_url",
            "git_ssh_url",
            "git_http_url",
            "url",
        )
    }
    body = {
        "ref": "refs/heads/master",
        "repository": {**repository, "full_name": "permitio/opal"},
        "project": {
            "git_http_url": REPO_URL,
            "git_ssh_url": REPO_URL,
            "path_with_namespace": "permitio/opal",
        },
        "resource": {"repository": {"remoteUrl": REPO_URL}},
    }
    response = _post(client, json.dumps(body).encode())
    assert response.status_code == 200
    assert published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]


def test_a_branch_that_is_not_a_string_is_no_branch(server):
    client, published = server
    response = _post(
        client, b'{"ref": 5, "repository": {"url": "https://github.com/permitio/opal"}}'
    )
    assert response.status_code == 200
    assert published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]
