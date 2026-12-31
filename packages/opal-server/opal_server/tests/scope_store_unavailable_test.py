"""DELETE /scopes/{id} and POST /scopes/{id}/refresh while Redis or the broadcaster is away.

Without Redis both can be sent again, and the 503 with Retry-After says so. A 500 looked like a
fault of the server, and logged a traceback for each request of an outage. Without the broadcaster
both work: the other servers are told once it is back.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Never, cast, override

import httpx
import pytest
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.tests.data_update_frozen_test import _serving
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.repoint_purge_test import (
    FakePubSubEndpoint,
    FakeScopeRepository,
    _client,
)
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import SharedBackbone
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


@pytest.mark.asyncio
async def test_without_the_broadcaster_both_work_and_other_servers_are_told_after(
    tmp_path: Path,
) -> None:
    topics = [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, opal_server_config.SCOPES_PURGE_CHANNEL]
    repo = FakeScopeRepository([git_scope("s1", "https://git/repo.git")])
    shared = SharedBackbone()
    async with (
        _serving(freeze=True, backbone="held", shared=shared) as other,
        _serving(freeze=True, backbone="lost", exempt=topics, shared=shared) as server,
    ):
        for topic in topics:
            await other.subscribe(topic)
        app = _client(repo, cast(FakePubSubEndpoint, server.endpoint), tmp_path).app
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://opal"
        ) as http:
            refreshed = await http.post("/scopes/s1/refresh")
            deleted = await http.delete("/scopes/s1")
        assert (refreshed.status_code, deleted.status_code) == (200, 204)
        assert other.received == []

        server.links.restore()
        await until(lambda: len(other.received) == 2)

    assert [message["scope_id"] for message in other.received] == ["s1", "s1"]


def test_a_missing_scope_is_answered_as_before(tmp_path: Path) -> None:
    client = _client(FakeScopeRepository([]), FakePubSubEndpoint(), tmp_path)

    assert client.delete("/scopes/s1").status_code == 204
    assert client.post("/scopes/s1/refresh").status_code == 404
