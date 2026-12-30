"""PUT and DELETE /scopes/{scope_id}/token-cutoff, on the server's own app.

A datasource token without ``allowed_scopes`` sets the time before which the tokens that name a
scope were issued to be refused. Every route of the server that takes a token refuses them.
"""

import asyncio
import fnmatch
import re
import socket
import time
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from typing import Any, Self, cast
from uuid import uuid4

import httpx2
import pytest
import pytest_asyncio
import uvicorn
from fastapi.testclient import TestClient
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import loop_turns
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.redis_utils import RedisDB
from opal_server.scopes import token_cutoffs
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.token_cutoffs import TokenCutoffs
from opal_server.server import OpalServer
from opal_server.tests.redis_db_reconnect_test import REDIS_HOST, REDIS_PORT, requires_redis
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    TIMEOUT,
    _serving,
    _token,
    _wait_for,
)
from opal_server.tests.token_cutoff_fakes import NOW, CutoffHash, ManualTime
from opal_server.tests.ws_token_expiry_test import _connect, _connections

# Issued long before the test, and refused by a cutoff that is before the test too.
OLD = int(time.time()) - 1000
CUTOFF = OLD + 500
REFUSAL = "Access token was issued before its scope's cutoff"


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A server in scopes mode that verifies tokens; no test reaches the Redis it names."""
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", PRIVATE_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", False)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ISSUER", ISSUER)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "REDIS_URL", "redis://localhost:1")
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "DEBUG_INTERNAL_STATS", True)


@pytest.fixture
def auth_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", True)


def _headers(token: str) -> dict[str, str]:
    return dict([get_authorization_header(token)])


def _operator() -> dict[str, str]:
    return _headers(_token(peer_type="datasource", iat=OLD))


class _Server:
    """A worker of a server whose cutoffs are stored in ``store``."""

    def __init__(self, store: CutoffHash) -> None:
        self.server = OpalServer(
            init_policy_watcher=False,
            init_publisher=False,
            broadcaster_uri=None,
            enable_jwks_endpoint=False,
        )
        cutoffs = self.server._token_cutoffs
        assert cutoffs is not None
        self.cutoffs = cutoffs
        cutoffs._redis_db = cast(RedisDB, store)
        self.client = TestClient(self.server.app, raise_server_exceptions=False)

    def put(
        self, scope_id: str, body: object, headers: dict[str, str] | None = None
    ) -> httpx2.Response:
        return self.client.put(
            f"/scopes/{scope_id}/token-cutoff",
            json=body,
            headers=_operator() if headers is None else headers,
        )

    def delete(self, scope_id: str, headers: dict[str, str] | None = None) -> httpx2.Response:
        return self.client.delete(
            f"/scopes/{scope_id}/token-cutoff",
            headers=_operator() if headers is None else headers,
        )

    def takes(self, token: str) -> bool:
        """Whether GET /loadlimit, which any valid token may ask, takes ``token``."""
        response = self.client.get("/loadlimit", headers=_headers(token))
        assert response.status_code in (200, 401)
        return response.status_code == 200


@pytest.fixture
def store() -> CutoffHash:
    return CutoffHash()


@pytest.fixture
def worker(store: CutoffHash) -> _Server:
    return _Server(store)


def _client_token(iat: int, *scope_ids: str) -> str:
    return _token(peer_type="client", iat=iat, allowed_scopes=list(scope_ids))


# --- what a cutoff does ---------------------------------------------------------


def test_a_cutoff_refuses_the_older_tokens_of_its_scope_alone(worker: _Server) -> None:
    old, new = _client_token(OLD, "a"), _client_token(CUTOFF, "a")
    other, unscoped = _client_token(OLD, "b"), _token(peer_type="client", iat=OLD)
    tokens = [old, new, other, unscoped]
    assert [worker.takes(token) for token in tokens] == [True] * 4

    answer = worker.put("a", {"issued_before": CUTOFF})
    assert answer.status_code == 200
    assert answer.json() == {"issued_before": CUTOFF}
    assert [worker.takes(token) for token in tokens] == [False, True, True, True]

    earlier = worker.put("a", {"issued_before": 1})
    assert earlier.status_code == 200
    assert earlier.json() == {"issued_before": CUTOFF}
    assert not worker.takes(old)

    for _ in range(2):
        assert worker.delete("a").status_code == 204
    assert [worker.takes(token) for token in tokens] == [True] * 4


# The routes of the app's schema that take no token of the server's: POST /token takes the
# master token, POST /webhook the webhook's secret, and the example data source none.
_WITHOUT_A_TOKEN = {
    "POST /token",
    "POST /webhook",
    f"GET {opal_server_config.ALL_DATA_ROUTE}",
}


def _error(response: httpx2.Response) -> tuple[int, object]:
    body = response.json()
    detail = body.get("detail") if isinstance(body, dict) else None
    return response.status_code, detail.get("error") if isinstance(detail, dict) else detail


def test_every_route_that_takes_a_token_refuses_an_older_one(worker: _Server) -> None:
    """The routes come from the app's schema, so one added later is asked too."""
    assert worker.put("a", {"issued_before": CUTOFF}).status_code == 200
    old = _headers(_token(peer_type="datasource", iat=OLD, allowed_scopes=["a"]))
    routes = {
        f"{method.upper()} {path}"
        for path, methods in worker.server.app.openapi()["paths"].items()
        for method in methods
    }
    routes.add("GET /internal/git-fetcher-cache-stats")
    assert routes >= _WITHOUT_A_TOKEN

    answers = {}
    for route in routes - _WITHOUT_A_TOKEN:
        method, path = route.split(" ")
        url = re.sub(r"\{\w+\}", "a", path)
        answers[route] = _error(worker.client.request(method, url, json={}, headers=old))

    assert {route: answer for route, answer in answers.items() if answer != (401, REFUSAL)} == {}
    assert {"PUT /scopes", "GET /scopes/{scope_id}/policy", "GET /policy"} <= set(answers)


def test_another_server_on_the_same_redis_refuses_them_at_its_next_look(
    worker: _Server, store: CutoffHash
) -> None:
    """With no broadcaster between the two."""
    other = _Server(store)
    old = _client_token(OLD, "a")
    assert worker.put("a", {"issued_before": CUTOFF}).status_code == 200
    assert other.takes(old)
    asyncio.run(other.cutoffs.refresh())
    assert not other.takes(old)


@pytest.mark.asyncio
async def test_setting_a_cutoff_closes_the_connections_it_refuses(worker: _Server) -> None:
    """On the server's own app: its cutoffs tell its pub/sub of each change."""
    async with (
        _serving(worker.server.app) as host,
        await _connect(host, _client_token(OLD, "a")) as peer,
        httpx2.AsyncClient(base_url=f"http://{host}") as http,
    ):
        await _wait_for(lambda: _connections(worker.server.pubsub) == 1)
        answer = await http.put(
            "/scopes/a/token-cutoff", json={"issued_before": CUTOFF}, headers=_operator()
        )
        assert answer.status_code == 200
        await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    assert (peer.close_code, peer.close_reason) == (1008, "token cutoff")


# --- what the routes refuse -----------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"issued_before": NOW + 61}, id="more than a minute ahead"),
        pytest.param({"issued_before": NOW * 1000}, id="milliseconds"),
        pytest.param({"issued_before": 0}, id="zero"),
        pytest.param({"issued_before": -1}, id="negative"),
        pytest.param({"issued_before": float(NOW)}, id="a float"),
        pytest.param({"issued_before": 1.5}, id="a fraction"),
        pytest.param({"issued_before": str(NOW)}, id="text"),
        pytest.param({"issued_before": True}, id="a boolean"),
        pytest.param({"issued_before": None}, id="null"),
        pytest.param({}, id="missing"),
        pytest.param([NOW], id="a list"),
        pytest.param(NOW, id="a bare number"),
    ],
)
def test_a_value_that_cannot_be_a_cutoff_answers_422_and_stores_nothing(
    worker: _Server, store: CutoffHash, monkeypatch: pytest.MonkeyPatch, body: object
) -> None:
    monkeypatch.setattr(token_cutoffs, "time", ManualTime())
    assert worker.put("a", body).status_code == 422
    assert store.calls == []


def test_a_cutoff_a_minute_ahead_of_the_clock_is_taken(
    worker: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(token_cutoffs, "time", ManualTime())
    answer = worker.put("a", {"issued_before": NOW + 60})
    assert answer.status_code == 200
    assert answer.json() == {"issued_before": NOW + 60}


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"peer_type": "client"}, id="client"),
        pytest.param({"peer_type": "client", "allowed_scopes": ["a"]}, id="the scope's client"),
        pytest.param({"peer_type": "listener"}, id="listener"),
        pytest.param(
            {"peer_type": "datasource", "allowed_scopes": ["a"]}, id="the scope's datasource"
        ),
        pytest.param({}, id="no peer type"),
        pytest.param(None, id="no token"),
    ],
)
def test_only_a_datasource_token_without_allowed_scopes_may_change_a_cutoff(
    worker: _Server, store: CutoffHash, claims: dict[str, Any] | None
) -> None:
    headers = {} if claims is None else _headers(_token(**claims))
    assert worker.put("a", {"issued_before": CUTOFF}, headers).status_code == 401
    # Before the body is judged.
    assert worker.put("a", {"issued_before": "soon"}, headers).status_code == 401
    assert worker.delete("a", headers).status_code == 401
    assert store.calls == []


@pytest.mark.parametrize("failing", ["script", "version"])
def test_a_change_redis_does_not_take_or_give_back_is_not_answered_as_made(
    worker: _Server, store: CutoffHash, failing: str
) -> None:
    store.failing = {failing}
    assert worker.put("a", {"issued_before": CUTOFF}).status_code == 500
    assert worker.delete("a").status_code == 500


@pytest.mark.usefixtures("auth_off")
def test_with_authentication_off_a_cutoff_can_be_set_and_refuses_nobody(
    store: CutoffHash,
) -> None:
    """There is no token to refuse; the servers that verify tokens on that Redis do."""
    worker = _Server(store)
    assert worker.put("a", {"issued_before": CUTOFF}, {}).status_code == 200
    assert store.fields[b"scope:a"] == str(CUTOFF).encode()
    assert worker.takes(_client_token(OLD, "a"))
    assert worker.delete("a", {}).status_code == 204


def test_a_server_without_scopes_has_neither_the_routes_nor_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
    )
    client = TestClient(server.app)
    assert client.delete("/scopes/a/token-cutoff", headers=_operator()).status_code == 404
    assert server._token_cutoffs is None
    assert server.signer._cutoff_check is None


# --- a worker's start and stop --------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_during_the_start_waits_for_the_first_read(
    worker: _Server, store: CutoffHash
) -> None:
    """The socket listens before the worker serves, as gunicorn's does.

    Mutation: with the first read in the background, the worker serves while it still runs, and
    answers the token.
    """
    store.write({"a": CUTOFF})
    store.gate = gate = asyncio.Event()
    listening = socket.create_server(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listening.getsockname()[1]}"
    server = uvicorn.Server(
        uvicorn.Config(worker.server.app, log_config=None, log_level="warning", lifespan="on")
    )
    serving = asyncio.create_task(server.serve(sockets=[listening]))
    try:
        await asyncio.wait_for(store.paused.wait(), TIMEOUT)
        async with httpx2.AsyncClient(base_url=url, timeout=TIMEOUT) as http:
            asking = asyncio.create_task(
                http.get("/scopes/a/data", headers=_headers(_client_token(OLD, "a")))
            )
            await loop_turns()
            assert not server.started
            assert not asking.done()

            gate.set()
            assert _error(await asking) == (401, REFUSAL)
    finally:
        gate.set()
        server.should_exit = True
        await serving


@pytest.mark.asyncio
async def test_a_worker_whose_first_read_fails_serves_without_the_cutoffs(
    worker: _Server, store: CutoffHash
) -> None:
    """A Redis that is down keeps out no client, also where nobody set a cutoff."""
    store.write({"a": CUTOFF})
    store.failing = {"version"}
    app = worker.server.app
    with capture_records() as logs:
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(worker.takes, _client_token(OLD, "a"))
    [record] = starting_with(logs.deployed, "Could not read the token cutoffs of the scopes")
    assert record["level"].name == "WARNING"


@pytest.mark.asyncio
async def test_a_worker_looks_for_the_cutoffs_until_it_stops(
    worker: _Server, store: CutoffHash
) -> None:
    store.write({"a": CUTOFF})
    app = worker.server.app
    async with app.router.lifespan_context(app):
        assert not await asyncio.to_thread(worker.takes, _client_token(OLD, "a"))
        task = worker.server._token_cutoffs_task
        assert task is not None
        assert not task.done()
    assert task.cancelled()


@pytest.mark.asyncio
async def test_a_worker_reads_them_also_while_its_background_tasks_wait(
    worker: _Server, store: CutoffHash, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that is not the leader waits for the leadership lock as long as it runs.

    Mutation: with the read after the publisher's start, or by the leader alone, it is never
    made here.
    """
    store.write({"a": CUTOFF})

    class _NeverStarts:
        async def __aenter__(self) -> Self:
            await asyncio.Event().wait()
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

        async def stop(self) -> None:
            pass

    monkeypatch.setattr(worker.server, "publisher", _NeverStarts())
    app = worker.server.app
    async with app.router.lifespan_context(app):
        waiting = worker.server._task
        assert waiting is not None
        assert not waiting.done()
        assert worker.server.signer.is_before_cutoff({"allowed_scopes": ["a"]})
        waiting.cancel()
        await asyncio.wait({waiting})


@pytest.mark.usefixtures("auth_off")
@pytest.mark.asyncio
async def test_with_authentication_off_a_worker_reads_no_cutoffs(store: CutoffHash) -> None:
    server = _Server(store).server
    async with server.app.router.lifespan_context(server.app):
        assert server._token_cutoffs_task is None
    assert store.calls == []


# --- beside the scopes' records -------------------------------------------------


class _Records:
    """The scopes and their cutoffs on a real Redis, under a name of the test's own."""

    def __init__(self, tag: str) -> None:
        self.db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")
        self.scopes = ScopeRepository(self.db)
        self.scopes._prefix = f"{tag}/Scope"
        self.cutoffs = TokenCutoffs(self.db)

    async def stored(self) -> dict[bytes, bytes | None]:
        """What Redis holds of the scopes, as every version of the server scans them."""
        return {key: value async for key, value in self.db.scan(f"{self.scopes._prefix}:*")}


@pytest_asyncio.fixture
async def records(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Records]:
    tag = f"opal-test-{uuid4().hex}"
    monkeypatch.setattr(token_cutoffs, "_KEY", token_cutoffs._KEY.replace("permit.io", tag))
    records = _Records(tag)
    try:
        yield records
    finally:
        await records.scopes.delete("a")
        await records.db.delete(token_cutoffs._KEY)
        await records.db.close()


@requires_redis
@pytest.mark.asyncio
async def test_a_cutoff_changes_nothing_of_a_scopes_record(records: _Records) -> None:
    """A server of an earlier version on the same Redis reads the same scopes as before."""
    await records.scopes.put(git_scope("a", "https://git.example.test/policy.git"))
    before = await records.stored()
    assert len(before) == 1

    await records.cutoffs.put("a", CUTOFF)
    await records.cutoffs.put("not-stored", CUTOFF)

    assert await records.stored() == before
    assert await records.scopes.ids() == ["a"]


@requires_redis
@pytest.mark.asyncio
async def test_a_scope_stored_again_or_deleted_keeps_its_cutoff(records: _Records) -> None:
    """Also when a server of an earlier version stores or deletes it."""
    scope = git_scope("a", "https://git.example.test/policy.git")
    old = {"iat": OLD, "allowed_scopes": ["a"]}
    await records.scopes.put(scope)
    await records.cutoffs.put("a", CUTOFF)
    store_again = partial(records.scopes.put, scope)
    for change in (store_again, partial(records.scopes.delete, "a"), store_again):
        await change()
        another_worker = TokenCutoffs(records.db)
        await another_worker.refresh()
        assert another_worker.refuses(old)


def test_the_cutoffs_key_is_none_the_scopes_are_read_from() -> None:
    prefix = ScopeRepository(RedisDB("redis://localhost:1"))._prefix
    assert not fnmatch.fnmatchcase(token_cutoffs._KEY, f"{prefix}:*")
