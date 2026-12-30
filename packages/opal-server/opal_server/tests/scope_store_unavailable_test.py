"""DELETE /scopes/{id} and POST /scopes/{id}/refresh while Redis or the broker is away.

Both can be sent again, and the 503 with Retry-After says so. A 500 looked like a fault of the
server, and logged a traceback for each request of an outage.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Never, override

import pytest
from fastapi_websocket_pubsub import Topic, TopicList
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.repoint_purge_test import (
    FakePubSubEndpoint,
    FakeScopeRepository,
    _client,
)
from opal_server.tests.scope_fakes import git_scope
from redis.exceptions import ConnectionError as RedisConnectionError

FAULTS = [RedisConnectionError("gone"), TimeoutError("slow")]


@pytest.fixture(autouse=True)
def clear_caches() -> Iterator[None]:
    yield from cleared_fetcher_caches()


class _Unreadable(FakeScopeRepository):
    """Reads fail."""

    def __init__(self, fault: Exception) -> None:
        super().__init__([git_scope("s1", "https://git/repo.git")])
        self._fault = fault

    @override
    async def get(self, scope_id: str) -> Scope:
        raise self._fault


class _DeletesWithoutAnswer(FakeScopeRepository):
    """A delete is done, and its answer is lost."""

    @override
    async def delete(self, scope_id: str) -> Never:
        await super().delete(scope_id)
        msg = "connection dropped after the delete"
        raise RedisConnectionError(msg)


class _BrokerGone(FakePubSubEndpoint):
    @override
    async def publish(self, topics: TopicList | Topic, data: object = None) -> Never:
        msg = "the broker is gone"
        raise ConnectionError(msg)


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize(
    ("method", "path"), [("DELETE", "/scopes/s1"), ("POST", "/scopes/s1/refresh")]
)
def test_a_request_that_cannot_read_the_scope_is_to_be_sent_again(
    tmp_path: Path, method: str, path: str, fault: Exception
) -> None:
    pubsub = FakePubSubEndpoint()

    with capture_records() as logs:
        resp = _client(_Unreadable(fault), pubsub, tmp_path).request(method, path)

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert "s1" in resp.json()["detail"]
    assert pubsub.published == []
    assert [r["level"].name for r in logs.deployed if r["level"].no > 20] == ["WARNING"]


def test_a_delete_whose_answer_was_lost_is_a_503_and_still_frees_the_clones(tmp_path: Path) -> None:
    """The scope is gone, so the next try is a 204, and that one publishes no purge."""
    repo = _DeletesWithoutAnswer([git_scope("s1", "https://git/repo.git")])
    pubsub = FakePubSubEndpoint()
    client = _client(repo, pubsub, tmp_path)

    lost, again = client.delete("/scopes/s1"), client.delete("/scopes/s1")

    assert lost.status_code == 503
    assert "send the request again" in lost.json()["detail"]
    assert again.status_code == 204
    assert [topics for topics, _ in pubsub.published] == [[opal_server_config.SCOPES_PURGE_CHANNEL]]


def test_a_refresh_that_reached_no_server_is_a_503(tmp_path: Path) -> None:
    repo = FakeScopeRepository([git_scope("s1", "https://git/repo.git")])

    resp = _client(repo, _BrokerGone(), tmp_path).post("/scopes/s1/refresh")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


def test_a_missing_scope_is_answered_as_before(tmp_path: Path) -> None:
    client = _client(FakeScopeRepository([]), FakePubSubEndpoint(), tmp_path)

    assert client.delete("/scopes/s1").status_code == 204
    assert client.post("/scopes/s1/refresh").status_code == 404
