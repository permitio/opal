"""POST /webhook answers a body it cannot read with 400, not 500.

A git webhook's body is a JSON object. A body that is not JSON, JSON
nested too deep to parse, JSON that is not an object, fields of the
wrong type, or a body that names every repo URL field the route reads
used to raise inside the route, answered 500 and logged as an uncaught
server error. Each is now a 400 that says what is wrong, nothing is
published and nothing is logged as an error; a body the route can read
is handled as before.
"""

import json
from typing import TYPE_CHECKING

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from loguru import logger
from opal_common.middleware import register_default_server_exception_handler
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.webhook.api import get_webhook_router
from opal_server.policy.webhook.deps import (
    extracted_git_changes,
    validate_git_secret_or_throw_factory,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx2

REPO_URL = "https://github.com/permitio/opal"


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, list[str]]:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", REPO_URL)
    published: list[str] = []

    async def publish(topic: str) -> None:
        published.append(topic)

    app = FastAPI()
    register_default_server_exception_handler(app)
    app.include_router(
        get_webhook_router(
            [Depends(validate_git_secret_or_throw_factory(None))],
            Depends(extracted_git_changes),
            PolicySourceTypes.Git,
            publish,
        )
    )
    return TestClient(app, raise_server_exceptions=False), published


@pytest.fixture
def logged_errors() -> Iterator[list[str]]:
    """The messages logged at ERROR or above while the test runs."""
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="ERROR")
    yield messages
    logger.remove(sink)


def _post(client: TestClient, content: bytes) -> httpx2.Response:
    return client.post(
        "/webhook",
        content=content,
        headers={"Content-Type": "application/json", "X-GitHub-Event": "push"},
    )


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"not json", "not JSON"),
        (b"\xff\xfe", "not JSON"),
        # Deeper than any default stack parses: the test client runs the app
        # in a worker thread, whose stack holds twice the main thread's depth.
        pytest.param(b"[" * 1_000_000 + b"]" * 1_000_000, "not JSON", id="nested-too-deep"),
        (b"[1, 2]", "a JSON object"),
        (b'"text"', "a JSON object"),
        (b"null", "a JSON object"),
        (b'{"repository": "x"}', "repo url or full name not found"),
        (b'{"repository": {"clone_url": 5}}', "repo url or full name not found"),
        (b'{"refUpdates": [1], "repository": []}', "repo url or full name not found"),
    ],
)
def test_a_body_the_route_cannot_read_is_a_400(
    server: tuple[TestClient, list[str]], logged_errors: list[str], body: bytes, reason: str
) -> None:
    client, published = server
    response = _post(client, body)
    assert response.status_code == 400
    assert reason in response.json()["detail"]
    assert published == []
    assert logged_errors == []


def test_a_body_naming_every_url_field_is_handled(server: tuple[TestClient, list[str]]) -> None:
    """Every URL field the route reads is set, so no field is missing."""
    client, published = server
    repository = dict.fromkeys(
        ("git_url", "ssh_url", "clone_url", "git_ssh_url", "git_http_url", "url"), REPO_URL
    )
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


def test_a_branch_that_is_not_a_string_is_no_branch(server: tuple[TestClient, list[str]]) -> None:
    client, published = server
    response = _post(
        client, b'{"ref": 5, "repository": {"url": "https://github.com/permitio/opal"}}'
    )
    assert response.status_code == 200
    assert published == [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]
