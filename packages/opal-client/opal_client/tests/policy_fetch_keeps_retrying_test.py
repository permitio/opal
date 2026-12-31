"""A policy fetch that failed is made again until it succeeds.

A client fetches the policy when it connects and when the server tells it of a new commit, and the
server tells it of each commit once. A server whose first clone outlasts the fetch's own attempts
(OPAL_POLICY_UPDATER_CONN_RETRY) answers 503 to all of them, and sends nothing once the clone is
there. The client asks again, with a growing wait, until it has the policy, until a newer update's
fetch brings it, or until the server gives an answer that asking again would not change. A 404 is
none of those: the scope may be stored again, or the directory added.

A failed retry is one request and one INFO line: the failed update is recorded in the policy store
and logged once, so /healthy says the same during the retries as after the first failure.
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import override
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import retry_waits
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.store import StoreTransaction
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs

#: The requests of one fetch before it gives up.
ATTEMPTS = 2
STORED = "a" * 40
NEWEST = "b" * 40
STUCK = 30
#: What the server sends when the policy changed.
_NOTICE = {
    "old_policy_hash": STORED,
    "new_policy_hash": NEWEST,
    "changed_directories": ["."],
}


class _PolicyServer:
    """Answers GET /policy with ``status``: 200 is the bundle of NEWEST.

    It records the directories and the base hash of each request.
    """

    def __init__(self) -> None:
        self.status = 503
        self.asked: list[tuple[list[str], str | None]] = []
        self.holding = False
        self.release = asyncio.Event()
        self.release.set()
        app = web.Application()
        app.router.add_get("/policy", self._policy)
        self.server = TestServer(app)

    async def _policy(self, request: web.Request) -> web.Response:
        base_hash = request.query.get("base_hash")
        self.asked.append((sorted(request.query.getall("path", [])), base_hash))
        if not self.release.is_set():
            self.holding = True
            await self.release.wait()
        if self.status != web.HTTPOk.status_code:
            return web.json_response({"detail": "no policy"}, status=self.status)
        return web.json_response(
            {
                "manifest": [],
                "hash": NEWEST,
                "old_hash": base_hash,
                "data_modules": [],
                "policy_modules": [],
            }
        )


class _Store(MockPolicyStoreClient):
    """A store that keeps its policy version, and whether each transaction succeeded."""

    def __init__(self, version: str | None = None) -> None:
        super().__init__()
        self.version = version
        self.transactions: list[bool] = []

    @override
    async def get_policy_version(self) -> str | None:
        return self.version

    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        self.version = bundle.hash

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.transactions.append(transaction.success)


@pytest_asyncio.fixture
async def policy_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_PolicyServer]:
    stand_in = _PolicyServer()
    await stand_in.server.start_server()
    base_url = str(stand_in.server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "SERVER_URL", base_url)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=ATTEMPTS, wait_time=0),
    )
    try:
        yield stand_in
    finally:
        stand_in.release.set()
        await stand_in.server.close()


def _retry_after(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", seconds)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", seconds)


@pytest.fixture
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each retry is due at once, with no wait."""
    _retry_after(monkeypatch, 0)


@pytest.fixture
def no_retry_comes_due(monkeypatch: pytest.MonkeyPatch) -> None:
    _retry_after(monkeypatch, 3600)


def _updater(store: _Store) -> PolicyUpdater:
    updater = PolicyUpdater(
        token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=store
    )
    updater._should_send_reports = True
    updater.callbacks_reporter.report_update_results = AsyncMock()
    return updater


@asynccontextmanager
async def _handling_updates(updater: PolicyUpdater) -> AsyncGenerator[None]:
    """Runs the updates queued, as the started updater does, with no connection to a server."""
    updater._policy_update_task = asyncio.create_task(updater.handle_policy_updates())
    try:
        yield
    finally:
        async with asyncio.timeout(STUCK):
            await updater.stop()


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(0.005)


def _loud(logs: CapturedLogs) -> list[str]:
    """The lines at WARNING and above."""
    return [line for line in logs.text if "| WARNING" in line or "| ERROR" in line]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("status", [503, 404])
async def test_the_client_gets_the_policy_once_the_server_recovers(
    policy_server: _PolicyServer, status: int
) -> None:
    """The server is down for longer than the fetch's own attempts, and sends no update after.

    Or it does not store the client's scope for that long.
    """
    policy_server.status = status
    store = _Store()
    updater = _updater(store)
    with capture_logs() as logs:
        async with _handling_updates(updater):
            await updater.trigger_update_policy()
            await _until(lambda: store.transactions == [False])
            loud_after_the_failure = _loud(logs)
            await _until(lambda: len(policy_server.asked) >= ATTEMPTS + 3)
            assert store.transactions == [False]

            policy_server.status = 200
            await _until(lambda: store.transactions == [False, True])

    assert store.version == NEWEST
    report = updater.callbacks_reporter.report_update_results
    assert isinstance(report, AsyncMock)
    report.assert_awaited_once()
    assert len([line for line in loud_after_the_failure if "fetching it again" in line]) == 1
    assert _loud(logs) == loud_after_the_failure
    assert len([line for line in logs.text if "| INFO" in line and "at last" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_after_the_retries_succeed_the_server_is_not_asked_again(
    policy_server: _PolicyServer,
) -> None:
    store = _Store()
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy()
        await _until(lambda: store.transactions == [False])
        policy_server.status = 200
        await _until(lambda: store.transactions == [False, True])
        asked = len(policy_server.asked)

        await updater.trigger_update_policy()
        await _until(lambda: len(store.transactions) == 3)

    assert len(policy_server.asked) == asked + 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_newer_update_is_fetched_at_once_and_covers_the_one_that_failed(
    policy_server: _PolicyServer,
) -> None:
    """The fetch moves the store to its commit.

    So it asks for the directories of the update that failed too, or their changes would be lost.
    """
    store = _Store(version=STORED)
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy(["service-a"])
        await _until(lambda: store.transactions == [False])

        policy_server.status = 200
        await updater.trigger_update_policy(["service-b"])
        await _until(lambda: store.transactions == [False, True])
        assert updater._missed_fetch is None

    assert len(policy_server.asked) == ATTEMPTS + 1
    assert policy_server.asked[-1] == (["service-a", "service-b"], STORED)
    assert store.version == NEWEST


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 503])
@pytest.mark.parametrize("answered", [True, False], ids=["waiting", "under-way"])
async def test_an_update_ends_the_wait_between_two_attempts(
    policy_server: _PolicyServer, monkeypatch: pytest.MonkeyPatch, status: int, *, answered: bool
) -> None:
    """The client starts before its scope is stored, and the server tells it once it is.

    It has nothing to wait for then, also when it is told before the attempt was answered. The
    waits here are an hour long.

    Mutations: a wait that nothing ends asks no second time; one that stays ended uses up all the
    attempts at the first update.
    """
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=3, wait_time=3600),
    )
    policy_server.status = status
    store = _Store()
    updater = _updater(store)
    retries = updater._policy_fetcher._retry_config
    wait = retries["sleep"]
    waits: list[float] = []

    async def _wait(seconds: float) -> None:
        waits.append(seconds)
        await wait(seconds)

    retries["sleep"] = _wait
    if not answered:
        policy_server.release.clear()
    async with _handling_updates(updater):
        await updater.trigger_update_policy()
        await _until(lambda: waits == [3600] if answered else policy_server.holding)
        await updater._update_policy_callback(_NOTICE, topic="policy:.")
        policy_server.release.set()
        await _until(lambda: waits == [3600, 3600])

        policy_server.status = 200
        await updater._update_policy_callback(_NOTICE, topic="policy:.")
        await _until(lambda: len(store.transactions) == 3)

    assert store.transactions == [True, True, True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_retry_of_updates_that_failed_one_after_another_covers_them_all(
    policy_server: _PolicyServer,
) -> None:
    store = _Store(version=STORED)
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy(["service-a"])
        await updater.trigger_update_policy(["service-b"])
        await _until(lambda: store.transactions == [False, False])
        policy_server.status = 200
        await _until(lambda: store.transactions == [False, False, True])

    assert policy_server.asked[-1] == (["service-a", "service-b"], STORED)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("forced", [False, True], ids=["diff", "full"])
async def test_a_retry_asks_for_a_full_bundle_only_when_one_is_needed(
    policy_server: _PolicyServer, *, forced: bool
) -> None:
    store = _Store(version=STORED)
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy(["."], force_full_update=forced)
        await _until(lambda: len(policy_server.asked) >= ATTEMPTS + 1)
        policy_server.status = 200
        await _until(lambda: store.version == NEWEST)

    assert {base_hash for _, base_hash in policy_server.asked} == {None if forced else STORED}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
@pytest.mark.parametrize("status", [401, 403])
async def test_an_answer_that_would_come_again_is_not_asked_for_again(
    policy_server: _PolicyServer, status: int
) -> None:
    policy_server.status = status
    store = _Store()
    updater = _updater(store)
    with capture_logs() as logs:
        async with _handling_updates(updater):
            await updater.trigger_update_policy()
            await _until(lambda: store.transactions == [False])
            assert updater._missed_fetch is None

    assert [line for line in _loud(logs) if "Failed all attempts to fetch bundle" in line]
    assert "fetching it again" not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_retries_end_when_the_server_gives_such_an_answer(
    policy_server: _PolicyServer,
) -> None:
    store = _Store()
    updater = _updater(store)
    with capture_logs() as logs:
        async with _handling_updates(updater):
            await updater.trigger_update_policy()
            await _until(lambda: store.transactions == [False])
            policy_server.status = 403
            await _until(lambda: updater._missed_fetch is None)

    assert store.transactions == [False]
    assert len([line for line in _loud(logs) if "No longer fetching the policy" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_refused_newer_update_leaves_the_retries_of_the_one_that_failed(
    policy_server: _PolicyServer,
) -> None:
    """The server has no such directory: that says nothing about the directories asked before."""
    store = _Store()
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy(["service-a"])
        await _until(lambda: store.transactions == [False])
        policy_server.status = 404
        await updater.trigger_update_policy(["no-such-directory"])
        await _until(lambda: store.transactions == [False, False])

        missed = updater._missed_fetch
        assert missed is not None
        assert missed.directories == ["service-a"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_404_does_not_end_the_retries(policy_server: _PolicyServer) -> None:
    """The server is back before the scope is stored again."""
    store = _Store()
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy()
        await _until(lambda: store.transactions == [False])
        policy_server.status = 404
        answered = len(policy_server.asked)
        await _until(lambda: len(policy_server.asked) >= answered + 3)

        policy_server.status = 200
        await _until(lambda: store.transactions == [False, True])

    assert store.version == NEWEST


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_directory_that_is_missing_does_not_fail_the_updates_after_it(
    policy_server: _PolicyServer,
) -> None:
    """The client does not subscribe to it, so nothing says that it will ever come."""
    policy_server.status = 404
    store = _Store()
    updater = _updater(store)
    async with _handling_updates(updater):
        await updater.trigger_update_policy(["no-such-directory"])
        await _until(lambda: store.transactions == [False])

        policy_server.status = 200
        await updater.trigger_update_policy()
        await _until(lambda: store.transactions == [False, True])

    assert policy_server.asked[-1] == (["."], None)
    assert len(policy_server.asked) == ATTEMPTS + 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_stop_ends_the_wait_for_a_retry(policy_server: _PolicyServer) -> None:
    store = _Store()
    updater = _updater(store)
    async with _handling_updates(updater):
        handling = updater._policy_update_task
        await updater.trigger_update_policy()
        await _until(lambda: store.transactions == [False])

    assert handling is not None
    assert handling.done()
    assert updater._missed_fetch is None
    assert len(policy_server.asked) == ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_stop_ends_a_retry_that_is_under_way(policy_server: _PolicyServer) -> None:
    store = _Store()
    updater = _updater(store)
    async with _handling_updates(updater):
        handling = updater._policy_update_task
        await updater.trigger_update_policy()
        await _until(lambda: store.transactions == [False])
        policy_server.release.clear()
        await _until(lambda: policy_server.holding)

    assert handling is not None
    assert handling.done()
    assert store.transactions == [False]
