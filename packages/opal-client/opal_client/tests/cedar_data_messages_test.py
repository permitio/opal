"""What opal-client says about the data it gives cedar-agent, and which calls it makes again.

cedar-agent takes its entities only from data updates, as one list (``PUT /v1/data``). The client
ignores the data files of the policy repository, with one WARNING per bundle that names them.
Data that is not a list, such as the empty JSON object of a server without
OPAL_DATA_CONFIG_SOURCES, is refused: the client says why it is not ready and what to set.

A call that the agent refuses (a 4xx status but 408, 425 and 429) is made once, and the error
gives the agent's reason. One that did not reach the agent, or that it could not serve then, is
made again, as OPAL_POLICY_STORE_CONN_RETRY says. The stand-in answers as cedar-agent 0.3.0 does.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, override
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.update_retry import store_may_recover
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.data import DataSourceConfig, DataUpdateReport, JsonableValue
from opal_common.schemas.policy import DataModule, DeletedFiles, PolicyBundle, RegoModule
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from tenacity import RetryError

PERMIT = "permit(principal, action, resource);"
ALICE = {"uid": {"type": "User", "id": "alice"}, "attrs": {}, "parents": []}
#: The data route of a server without OPAL_DATA_CONFIG_SOURCES, which answers ``{}``.
DEFAULT_DATA_URL = "http://opal-server:7002/policy-data"
WHAT_TO_SET = (
    "Set OPAL_DATA_CONFIG_SOURCES on the server to a data source that returns a list of "
    "entities, or set OPAL_DATA_UPDATER_ENABLED=false on the client when there is no data"
)
NOT_READY = "the client is not ready until it has saved a data update"


def _error(status: int, description: str) -> web.Response:
    reason = "Unauthorized" if status == 401 else "The request content is not valid"
    return web.json_response(
        {"reason": reason, "description": description, "code": status}, status=status
    )


class CedarAgent:
    """cedar-agent 0.3.0's policy and data API, as far as these tests call it.

    ``PUT /v1/data`` takes a list of entities. It answers 422 to a body that is not a list, and
    400 to an entity whose ``uid`` is not an object. With ``status`` set, every request gets an
    error with that status.
    """

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.data_puts: list[object] = []
        self.policy_puts: list[str] = []
        self.status: int | None = None
        app = web.Application()
        app.router.add_route("*", "/v1/{path:.*}", self._answer)
        self.server = TestServer(app)

    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    async def _answer(self, request: web.Request) -> web.Response:
        self.requests.append(f"{request.method} {request.path}")
        if self.status is not None:
            return _error(self.status, "The agent cannot answer this request.")
        if request.method == "PUT" and request.path == "/v1/data":
            return await self._put_data(request)
        if request.method == "PUT":
            self.policy_puts.append(request.path.removeprefix("/v1/policies/"))
            return web.json_response(await request.json())
        if request.method == "DELETE":
            return web.Response(status=204)
        return web.json_response([])

    async def _put_data(self, request: web.Request) -> web.Response:
        entities = await request.json()
        self.data_puts.append(entities)
        if not isinstance(entities, list):
            return _error(
                422,
                "The JSON body does not have the expected shape: invalid type: map, expected a "
                "sequence (line 1, column 0).",
            )
        for index, entity in enumerate(entities):
            if not isinstance(entity["uid"], dict):
                return _error(
                    400,
                    f"The entity at index {index} is not valid: in uid field, expected an "
                    "object with type and id.",
                )
        return web.json_response(entities)


@pytest_asyncio.fixture
async def agent() -> AsyncIterator[CedarAgent]:
    stand_in = CedarAgent()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest.fixture
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skips the waits between attempts, which the client fixes when it is imported."""
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)


def _warnings(logs: CapturedLogs) -> list[str]:
    return [line for line in logs.text if "| WARNING" in line]


def _bundle(data_dirs: list[str]) -> PolicyBundle:
    return PolicyBundle(
        manifest=["policy.cedar", *(f"{folder}/data.json" for folder in data_dirs)],
        hash="abc",
        data_modules=[DataModule(path=folder, data="[]") for folder in data_dirs],
        policy_modules=[RegoModule(path="policy.cedar", package_name="", rego=PERMIT)],
        deleted_files=DeletedFiles(),
    )


async def _log(store: CedarClient, transaction_type: TransactionType) -> None:
    await store.log_transaction(
        StoreTransaction(id="t", actions=["set"], transaction_type=transaction_type, success=True)
    )


@pytest.mark.asyncio
async def test_a_bundle_with_data_files_logs_one_warning_that_names_them(
    agent: CedarAgent,
) -> None:
    client = CedarClient(cedar_server_url=agent.url())

    with capture_logs() as logs:
        await client.set_policies(_bundle([".", "users", "apps/docs"]))

    (warning,) = _warnings(logs)
    assert "cedar-agent takes no data from the policy repository" in warning
    assert "data.json, users/data.json, apps/docs/data.json." in warning
    assert WHAT_TO_SET in warning
    assert agent.policy_puts == ["policy.cedar"]
    assert agent.data_puts == []


@pytest.mark.asyncio
async def test_a_bundle_without_data_files_logs_no_warning(agent: CedarAgent) -> None:
    client = CedarClient(cedar_server_url=agent.url())

    with capture_logs() as logs:
        await client.set_policies(_bundle([]))

    assert _warnings(logs) == []
    assert agent.policy_puts == ["policy.cedar"]


@pytest.mark.asyncio
async def test_the_warning_names_ten_data_files_and_counts_the_rest(agent: CedarAgent) -> None:
    client = CedarClient(cedar_server_url=agent.url())
    folders = [f"f{number:02}" for number in range(13)]

    with capture_logs() as logs:
        await client.set_policies(_bundle(folders))

    (warning,) = _warnings(logs)
    assert "f09/data.json and 3 more." in warning
    assert "f10/data.json" not in warning


@pytest.mark.asyncio
async def test_data_that_is_not_a_list_says_why_the_client_is_not_ready(
    agent: CedarAgent,
) -> None:
    client = CedarClient(cedar_server_url=agent.url())
    await _log(client, TransactionType.policy)

    with capture_logs() as logs, pytest.raises(UnexpectedStatusError) as refused:
        await client.set_policy_data({})

    (warning,) = _warnings(logs)
    assert "takes data only as a list of entities" in warning
    assert NOT_READY in warning
    assert "A server without OPAL_DATA_CONFIG_SOURCES sends an empty JSON object" in warning
    assert WHAT_TO_SET in warning
    assert refused.value.status == 422
    assert str(refused.value) == (
        "cedar-agent refused the data with status 422, and keeps the data it had: The JSON body "
        "does not have the expected shape: invalid type: map, expected a sequence "
        "(line 1, column 0)."
    )
    assert agent.data_puts == [{}]
    assert not await client.is_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("ready_without_it", ["data saved before", "data updater off"])
async def test_the_warning_leaves_out_ready_when_the_client_does_not_wait_for_data(
    agent: CedarAgent, ready_without_it: str
) -> None:
    client = CedarClient(
        cedar_server_url=agent.url(),
        data_updater_enabled=ready_without_it == "data saved before",
    )
    if ready_without_it == "data saved before":
        await _log(client, TransactionType.data)

    with capture_logs() as logs, pytest.raises(UnexpectedStatusError):
        await client.set_policy_data({"users": [ALICE]})

    (warning,) = _warnings(logs)
    assert "takes data only as a list of entities" in warning
    assert NOT_READY not in warning
    assert WHAT_TO_SET in warning


@pytest.mark.asyncio
async def test_data_the_agent_refuses_is_sent_once_with_its_reason(agent: CedarAgent) -> None:
    client = CedarClient(cedar_server_url=agent.url())
    entities = [ALICE, {"uid": 'User::"bob"', "attrs": {}, "parents": []}]

    with capture_logs() as logs, pytest.raises(UnexpectedStatusError) as refused:
        await client.set_policy_data(entities)

    assert agent.data_puts == [entities]
    assert refused.value.status == 400
    assert str(refused.value) == (
        "cedar-agent refused the data with status 400, and keeps the data it had: The entity at "
        "index 1 is not valid: in uid field, expected an object with type and id."
    )
    assert not store_may_recover(refused.value)
    assert _warnings(logs) == []


@pytest.mark.asyncio
async def test_a_list_the_agent_takes_is_sent_once(agent: CedarAgent) -> None:
    client = CedarClient(cedar_server_url=agent.url())

    with capture_logs() as logs:
        response = await client.set_policy_data([ALICE])

    assert response.status_code == 200
    assert agent.data_puts == [[ALICE]]
    assert _warnings(logs) == []


#: Each call of the client to cedar-agent.
CALLS: dict[str, Callable[[CedarClient], Awaitable[object]]] = {
    "set_policy": lambda client: client.set_policy("a.cedar", PERMIT),
    "get_policy": lambda client: client.get_policy("a.cedar"),
    "get_policies": lambda client: client.get_policies(),
    "delete_policy": lambda client: client.delete_policy("a.cedar"),
    "set_policy_data": lambda client: client.set_policy_data([ALICE]),
    "delete_policy_data": lambda client: client.delete_policy_data(),
    "get_data": lambda client: client.get_data(""),
}


#: The calls for which a 404 is an answer: there is no such policy, or no data.
_NOT_FOUND_IS_AN_ANSWER = {"get_policy", "delete_policy", "delete_policy_data"}

#: 401, for a token that the agent does not take, is refused by every call, and 404 by those it is
#: no answer to. Which other statuses the agent refuses, and which may pass, is
#: ``store_may_recover``'s, and update_retry_test.py tests it.
REFUSALS = [
    (call, status)
    for call in CALLS
    for status in (401, 404)
    if not (status == 404 and call in _NOT_FOUND_IS_AN_ANSWER)
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("call", "status"), REFUSALS)
async def test_a_call_the_agent_refuses_is_made_once(
    agent: CedarAgent, call: str, status: int
) -> None:
    agent.status = status
    client = CedarClient(cedar_server_url=agent.url())

    with pytest.raises(UnexpectedStatusError) as refused:
        await CALLS[call](client)

    assert refused.value.status == status
    assert len(agent.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.usefixtures("no_waits")
async def test_a_call_the_agent_cannot_serve_now_is_made_again(
    agent: CedarAgent, call: str
) -> None:
    agent.status = 503
    client = CedarClient(cedar_server_url=agent.url())

    with pytest.raises(RetryError) as failed:
        await CALLS[call](client)

    last = failed.value.last_attempt.exception()
    assert isinstance(last, UnexpectedStatusError)
    assert last.status == 503
    assert len(agent.requests) == opal_client_config.POLICY_STORE_CONN_RETRY.attempts


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_a_call_that_reaches_no_agent_is_made_again() -> None:
    """The warning about data that is not a list comes once, not at each attempt."""
    client = CedarClient(cedar_server_url="http://127.0.0.1:1")

    with capture_logs() as logs, pytest.raises(RetryError):
        await client.set_policy_data({})

    warnings = _warnings(logs)
    attempts = [line for line in warnings if "Cedar Agent connection error" in line]
    assert len(attempts) == opal_client_config.POLICY_STORE_CONN_RETRY.attempts
    assert len([line for line in warnings if "takes data only as a list" in line]) == 1


@pytest.mark.asyncio
async def test_a_policy_the_agent_cannot_read_is_answered_once(agent: CedarAgent) -> None:
    """The 400 for a policy is an answer: the bundle goes on with the next policy."""
    agent.status = 400
    client = CedarClient(cedar_server_url=agent.url())

    response = await client.set_policy("a.cedar", "permit(")

    assert response is not None
    assert response.status_code == 400
    assert agent.requests == ["PUT /v1/policies/a.cedar"]


class ServerDefaultData(DataFetcher):
    """The data route of a server without OPAL_DATA_CONFIG_SOURCES: an empty JSON object."""

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[str] = []

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        assert url is not None
        self.fetched.append(url)
        return {}

    @override
    async def stop(self) -> None:
        pass


@pytest.mark.asyncio
async def test_a_client_without_a_data_source_says_what_to_set(
    agent: CedarAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The client tries the server's ``{}`` once, says what to set, and stays not ready."""
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    store = CedarClient(cedar_server_url=agent.url())
    sources = ServerDefaultData()
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        data_topics=["policy_data"],
        policy_store=store,
        data_fetcher=sources,
        should_send_reports=True,
    )
    entry = {"url": DEFAULT_DATA_URL, "topics": ["policy_data"]}
    updater.get_policy_data_config = AsyncMock(return_value=DataSourceConfig(entries=[entry]))
    reports: asyncio.Queue[DataUpdateReport] = asyncio.Queue()

    async def report(report: DataUpdateReport, *_args: object, **_kwargs: object) -> None:
        await reports.put(report)

    updater.callbacks_reporter.report_update_results = report
    opal_client = OpalClient(
        policy_store=store,
        data_updater=updater,
        policy_updater=False,
        inline_opa_enabled=False,
        store_backup_path=str(tmp_path / "backup.json"),
    )
    api = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=opal_client.app), base_url="http://opal-client"
    )
    try:
        await _log(store, TransactionType.policy)
        with capture_logs() as logs:
            await updater.get_base_policy_data()
            update = await reports.get()
        ready = (await api.get("/ready")).status_code
    finally:
        await updater.stop()
        await api.aclose()

    assert [(item.fetched, item.saved) for item in update.reports] == [(True, False)]
    assert sources.fetched == [DEFAULT_DATA_URL]
    assert agent.data_puts == [{}]
    assert ready == 503
    warnings = _warnings(logs)
    assert [line for line in warnings if WHAT_TO_SET in line and NOT_READY in line]
    assert [
        line
        for line in warnings
        if "is not tried again" in line and "cedar-agent refused the data with status 422" in line
    ]
