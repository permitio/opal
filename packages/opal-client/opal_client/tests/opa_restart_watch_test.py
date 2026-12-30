"""An OPA that the client does not run is refilled when its instance id changes, and only then.

OPA makes up a new instance id each time it starts. The fake OPA here answers ``GET /v1/config``
with an id that the tests change, as a restart would. The watch is off by default
(OPAL_POLICY_STORE_REHYDRATION_ENABLED), and only for an OPA that the client does not run.

An OPA that is replaced while the client loads it is empty though the client saved everything, so
/ready answers 200 only once OPA still has the id that it had when the load began.
"""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from unittest.mock import AsyncMock, Mock

import aiohttp
import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client import client as client_module
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.engine.runner import OpaRunner
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store import restart_watch
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_client.policy_store.opa_client import OAuthTokenError, OpaClient
from opal_client.policy_store.restart_watch import OpaRestartWatch
from opal_client.policy_store.schemas import PolicyStoreAuth, PolicyStoreTypes
from opal_client.tests.fake_opa_data import FakeOpaData
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import wait_none

#: An interval the watch never reaches in a test that makes each read itself.
NEVER = 3600
#: The interval of a watch whose sleeps the test ends (see _Sleeps).
INTERVAL = 5
#: A wait longer than the interval, as the waits after failures grow.
LONGER = 60
STUCK = 30


class _FakeOpa:
    """Answers ``GET /v1/config`` as OPA does, and OPA's data API, until it is stopped."""

    def __init__(self) -> None:
        self.instance_id = "first-opa"
        #: The status of the answers. OPA's authorization policy answers 401.
        self.status = 200
        #: Whether each read gets a new id, as when several OPAs answer at one URL.
        self.new_id_each_read = False
        #: Whether the answers leave the id out.
        self.without_id = False
        self.reads = 0
        self.data = FakeOpaData()
        self.port = 0
        self._server: TestServer | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        """Answers at the port of the last start, if any."""
        app = web.Application()
        app.router.add_get("/v1/config", self._config)
        self.data.add_routes(app)
        self._server = TestServer(app, port=self.port)
        await self._server.start_server()
        assert self._server.port is not None
        self.port = self._server.port

    async def stop(self) -> None:
        """Answers no more: a connection is refused."""
        if self._server is not None:
            await self._server.close()
            self._server = None

    async def _config(self, _request: web.Request) -> web.Response:
        self.reads += 1
        if self.status != 200:
            return web.json_response(
                {"code": "unauthorized", "message": "request rejected by administrative policy"},
                status=self.status,
            )
        if self.new_id_each_read:
            self.instance_id = uuid.uuid4().hex
        labels = {"version": "1.23.3"} if self.without_id else {"id": self.instance_id}
        return web.json_response({"result": {"labels": labels, "default_decision": "/system/main"}})


class _Refills:
    """The refill the watch runs: counts the runs, and can hold or fail them."""

    def __init__(self) -> None:
        self.count = 0
        self.running = 0
        self.most_at_once = 0
        #: How many of the next refills fail.
        self.failures = 0
        #: While set, a refill waits for ``release``.
        self.holds = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self) -> None:
        self.count += 1
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        self.started.set()
        try:
            if self.failures:
                self.failures -= 1
                msg = "the server did not answer"
                raise ConnectionError(msg)
            if self.holds:
                await self.release.wait()
        finally:
            self.running -= 1


class _Sleeps:
    """The watch's sleeps between two reads: each ends when the test ends it, not with time."""

    def __init__(self) -> None:
        #: The seconds the watch asked to sleep, in order.
        self.seconds: list[float] = []
        self._ends = asyncio.Semaphore(0)
        self._asleep = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.seconds.append(seconds)
        self._asleep.set()
        await self._ends.acquire()
        self._asleep.clear()

    @property
    def asleep(self) -> bool:
        """Whether the watch sleeps now, before its next read."""
        return self._asleep.is_set()

    def end_next(self) -> None:
        """Ends the watch's next sleep: the one it sleeps now, or the next it starts."""
        self._asleep.clear()
        self._ends.release()

    async def run(self, reads: int) -> None:
        """Ends ``reads`` sleeps one after the other, and returns once the watch sleeps again.

        Every read it let happen was checked by then, and every refill those brought has ended.
        """
        async with asyncio.timeout(STUCK):
            for _ in range(reads):
                await self._asleep.wait()
                self.end_next()
            await self._asleep.wait()


class _AsyncioWithSleeps:
    """The asyncio module, as the watch sees it, with the sleep of a ``_Sleeps``."""

    def __init__(self, sleeps: _Sleeps) -> None:
        self.sleep = sleeps.sleep

    def __getattr__(self, name: str) -> object:
        return getattr(asyncio, name)


@pytest_asyncio.fixture
async def fake_opa() -> AsyncGenerator[_FakeOpa]:
    opa = _FakeOpa()
    await opa.start()
    try:
        yield opa
    finally:
        await opa.stop()


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> _Sleeps:
    """The watch reads only when the test ends its sleep, whatever its interval."""
    stand_in = _Sleeps()
    monkeypatch.setattr(restart_watch, "asyncio", _AsyncioWithSleeps(stand_in))
    return stand_in


def _watch(opa: OpaClient, refills: _Refills, interval: float = NEVER) -> OpaRestartWatch:
    return OpaRestartWatch(opa.get_instance_id, refills, interval_seconds=interval)


@pytest.mark.asyncio
async def test_a_new_instance_id_refills_opa_once(fake_opa: _FakeOpa, sleeps: _Sleeps) -> None:
    refills = _Refills()
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, INTERVAL)
    await watch.start()
    try:
        await sleeps.run(3)
        assert refills.count == 0

        fake_opa.instance_id = "second-opa"
        await sleeps.run(1)
        assert refills.count == 1
        await sleeps.run(10)
    finally:
        await watch.stop()

    assert refills.count == 1


@pytest.mark.asyncio
async def test_ids_that_change_during_a_refill_bring_one_more_refill(
    fake_opa: _FakeOpa, sleeps: _Sleeps
) -> None:
    refills = _Refills()
    refills.holds = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, INTERVAL)
    await watch.start()
    try:
        fake_opa.instance_id = "second-opa"
        sleeps.end_next()
        async with asyncio.timeout(STUCK):
            await refills.started.wait()
        fake_opa.instance_id = "third-opa"
        # it reads only after a sleep, which it starts once the refill ended
        assert not sleeps.asleep
        fake_opa.instance_id = "fourth-opa"
        refills.holds = False
        refills.release.set()

        await sleeps.run(1)
        assert refills.count == 2
        await sleeps.run(10)
    finally:
        await watch.stop()

    assert refills.count == 2
    assert refills.most_at_once == 1


@pytest.mark.asyncio
async def test_no_answer_an_error_or_a_root_write_is_no_restart(fake_opa: _FakeOpa) -> None:
    refills = _Refills()
    opa = OpaClient(opa_server_url=fake_opa.url)
    watch = _watch(opa, refills)
    await watch.start()
    try:
        with capture_logs() as logs:
            await fake_opa.stop()
            await watch.check()
            await watch.check()
            await fake_opa.start()
            await watch.check()

            fake_opa.status = 503
            await watch.check()
            fake_opa.status = 200
            await watch.check()

            # OPAL's own write of all data, which replaces OPA's whole data tree
            await opa.set_policy_data({"users": {"alice": {"admin": True}}})
            await watch.check()
    finally:
        await watch.stop()

    assert refills.count == 0
    assert fake_opa.data.writes == [("PUT", "")]
    # once for each time the reads failed, not at each read
    refused, unavailable = [
        line for line in logs.text if "Could not read OPA's instance id" in line
    ]
    assert "INFO" in refused
    assert "ClientConnectorError" in refused
    assert "WARNING" in unavailable
    assert "status code: 503" in unavailable
    assert sum("can be read again" in line for line in logs.text) == 2


@pytest.mark.asyncio
async def test_a_read_that_opa_refuses_is_logged_once_with_the_rule_opa_needs(
    fake_opa: _FakeOpa,
) -> None:
    refills = _Refills()
    opa = OpaClient(opa_server_url=fake_opa.url)
    watch = _watch(opa, refills)
    await watch.start()
    try:
        with capture_logs() as logs:
            fake_opa.status = 401
            for _ in range(3):
                await watch.check()
            assert opa._get_engine_reachable() is True

            fake_opa.status = 200
            await watch.check()
    finally:
        await watch.stop()

    assert refills.count == 0
    [refused] = [line for line in logs.text if "Could not read OPA's instance id" in line]
    assert "WARNING" in refused
    assert "status code: 401" in refused
    assert "system.authz" in refused
    assert 'input.path == ["v1", "config"]' in refused
    assert sum("can be read again" in line for line in logs.text) == 1


@pytest.mark.asyncio
async def test_an_id_unknown_before_the_first_load_is_refilled_at_the_first_read(
    fake_opa: _FakeOpa,
) -> None:
    """OPA may have restarted between the start of the client's first load and the first read."""
    refills = _Refills()
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills)
    fake_opa.status = 401
    with capture_logs() as logs:
        await watch.start()
    try:
        await watch.check()
        assert refills.count == 0

        fake_opa.status = 200
        await watch.check()
        await watch.check()
    finally:
        await watch.stop()

    assert refills.count == 1
    assert any("refilled once its instance id can be read" in line for line in logs.text)


@pytest.mark.asyncio
async def test_an_answer_without_an_id_is_no_restart(fake_opa: _FakeOpa) -> None:
    refills = _Refills()
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills)
    await watch.start()
    try:
        with capture_logs() as logs:
            fake_opa.without_id = True
            await watch.check()
            fake_opa.without_id = False
            await watch.check()
    finally:
        await watch.stop()

    assert refills.count == 0
    [missing] = [line for line in logs.text if "Could not read OPA's instance id" in line]
    assert "WARNING" in missing
    assert "no instance id in result.labels.id" in missing


@pytest.mark.asyncio
async def test_a_refill_that_fails_runs_again_after_a_wait_until_one_succeeds(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch, sleeps: _Sleeps
) -> None:
    waits: list[int] = []

    def retry_wait(retries: int) -> float:
        waits.append(retries)
        return LONGER

    monkeypatch.setattr(restart_watch, "retry_wait", retry_wait)
    refills = _Refills()
    refills.failures = 2
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, INTERVAL)
    await watch.start()
    try:
        with capture_logs() as logs:
            fake_opa.instance_id = "second-opa"
            await sleeps.run(3)
            assert refills.count == 3
            await sleeps.run(10)
    finally:
        await watch.stop()

    assert refills.count == 3
    assert waits == [0, 1]
    assert sleeps.seconds[:4] == [INTERVAL, LONGER, LONGER, INTERVAL]
    failed = [line for line in logs.text if "Could not refill OPA" in line]
    assert len(failed) == 2
    assert all("ConnectionError: the server did not answer" in line for line in failed)


@pytest.mark.asyncio
async def test_an_id_new_at_each_read_spaces_the_reads_out_and_warns_once(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch, sleeps: _Sleeps
) -> None:
    waits: list[int] = []

    def retry_wait(retries: int) -> float:
        waits.append(retries)
        return LONGER

    monkeypatch.setattr(restart_watch, "retry_wait", retry_wait)
    refills = _Refills()
    fake_opa.new_id_each_read = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, INTERVAL)
    with capture_logs() as logs:
        await watch.start()
        try:
            await sleeps.run(6)
        finally:
            await watch.stop()

    assert waits[:4] == [0, 1, 2, 3]
    assert sleeps.seconds[:4] == [INTERVAL, INTERVAL, LONGER, LONGER]
    [warning] = [line for line in logs.text if "several OPAs answer" in line]
    assert "WARNING" in warning
    assert "up to 120 seconds" in warning


@pytest.mark.asyncio
async def test_stop_cancels_a_refill_that_runs(fake_opa: _FakeOpa, sleeps: _Sleeps) -> None:
    refills = _Refills()
    refills.holds = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, INTERVAL)
    await watch.start()
    fake_opa.instance_id = "second-opa"
    sleeps.end_next()
    async with asyncio.timeout(STUCK):
        await refills.started.wait()
        await watch.stop()

    assert refills.count == 1
    assert refills.running == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("token_status", [403, 503])
async def test_a_token_that_the_oauth_server_does_not_give_gets_no_advice_about_opa(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch, token_status: int
) -> None:
    """OPA's authorization policy plays no part: OPA is not asked."""
    monkeypatch.setattr(OpaClient._get_oauth_token.retry, "wait", wait_none())

    async def token(_request: web.Request) -> web.Response:
        return web.json_response({"error": "unavailable"}, status=token_status)

    app = web.Application()
    app.router.add_post("/token", token)
    async with TestServer(app) as oauth_server:
        opa = OpaClient(
            opa_server_url=fake_opa.url,
            auth_type=PolicyStoreAuth.OAUTH,
            oauth_client_id="client",
            oauth_client_secret="secret",
            oauth_server=str(oauth_server.make_url("/token")),
        )
        watch = _watch(opa, _Refills())
        with capture_logs() as logs:
            await watch.start()
        await watch.stop()

    assert fake_opa.reads == 0
    [failed] = [line for line in logs.text if "Could not read OPA's instance id" in line]
    assert "WARNING" in failed
    assert f"status {token_status}" in failed
    assert "system.authz" not in failed


@pytest.mark.asyncio
async def test_an_opa_replaced_during_a_refill_is_confirmed_only_once_it_is_refilled(
    fake_opa: _FakeOpa, sleeps: _Sleeps
) -> None:
    refills = _Refills()
    refills.holds = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, INTERVAL)
    await watch.start()
    try:
        fake_opa.instance_id = "second-opa"
        sleeps.end_next()
        async with asyncio.timeout(STUCK):
            await refills.started.wait()
        fake_opa.instance_id = "third-opa"
        assert not await watch.confirms_refill()

        refills.holds = False
        refills.release.set()
        await sleeps.run(0)
        assert refills.count == 1
        assert not await watch.confirms_refill()

        await sleeps.run(1)
        assert refills.count == 2
        assert await watch.confirms_refill()
    finally:
        await watch.stop()


@pytest.mark.asyncio
async def test_a_refill_that_begins_while_the_id_is_read_is_not_confirmed_by_that_read() -> None:
    """The read returns the new id, but it was made for what was loaded before the restart."""
    loop = asyncio.get_running_loop()
    at_start, for_ready, at_check, after_refill = (loop.create_future() for _ in range(4))
    answers: list[asyncio.Future[str]] = [at_start, for_ready, at_check, after_refill]
    asked = asyncio.Event()

    async def read_instance_id() -> str:
        answer = answers.pop(0)
        asked.set()
        return await answer

    refills = _Refills()
    refills.holds = True
    watch = OpaRestartWatch(read_instance_id, refills, interval_seconds=NEVER)
    at_start.set_result("first-opa")
    await watch.start()
    try:
        async with asyncio.timeout(STUCK):
            asked.clear()
            confirms = asyncio.create_task(watch.confirms_refill())
            await asked.wait()
            at_check.set_result("second-opa")
            check = asyncio.create_task(watch.check())
            await refills.started.wait()

            for_ready.set_result("second-opa")
            assert not await confirms

            refills.release.set()
            await check
            after_refill.set_result("second-opa")
            assert await watch.confirms_refill()
    finally:
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "confirms"),
    [
        pytest.param(TimeoutError(), False, id="no answer in time"),
        pytest.param(aiohttp.ClientPayloadError(), False, id="an answer cut off"),
        pytest.param(OAuthTokenError("status 403"), True, id="no token to ask OPA with"),
    ],
)
async def test_only_a_read_that_opa_did_not_answer_leaves_a_refill_unconfirmed(
    error: Exception, *, confirms: bool
) -> None:
    answers: list[str | Exception] = ["first-opa", error, "first-opa"]

    async def read_instance_id() -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    watch = OpaRestartWatch(read_instance_id, _Refills(), interval_seconds=NEVER)
    await watch.start()
    try:
        assert await watch.confirms_refill() is confirms
        assert await watch.confirms_refill()
        assert await watch.confirms_refill()
    finally:
        await watch.stop()

    # once confirmed, it reads no more
    assert answers == (["first-opa"] if confirms else [])


# The client's use of the watch


@pytest.fixture
def opa_outside(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client runs no OPA, and has no liveness probe that would read the fake OPA too."""
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_LIVENESS_PROBE_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_REHYDRATION_INTERVAL_SECONDS", NEVER)


def _refill_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_REHYDRATION_ENABLED", True)


async def _save_all(opa: OpaClient) -> None:
    """Has the client's policy store as after a policy update and a data update."""
    for kind in (TransactionType.policy, TransactionType.data):
        await opa.log_transaction(
            StoreTransaction(id="loaded", actions=["set"], transaction_type=kind, success=True)
        )


def _watching_client(
    opa: OpaClient, load_policy: Callable[..., Awaitable[None]] | None = None
) -> tuple[OpalClient, OpaRestartWatch]:
    """A client that watches ``opa``, and its watch. A refill runs ``load_policy``."""
    client = OpalClient(
        policy_store=opa,
        policy_updater=Mock(
            spec=PolicyUpdater, trigger_update_policy=AsyncMock(side_effect=load_policy)
        ),
        data_updater=Mock(
            spec=DataUpdater,
            get_base_policy_data=AsyncMock(),
            callbacks_reporter=Mock(),
            data_sources_loaded=True,
        ),
    )
    watch = client._restart_watch
    assert watch is not None
    return client, watch


async def _status(client: OpalClient, path: str) -> int:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://opal-client"
    ) as api:
        return (await api.get(path)).status_code


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_by_default_the_client_never_reads_the_instance_id(fake_opa: _FakeOpa) -> None:
    opa = OpaClient(opa_server_url=fake_opa.url)
    client = OpalClient(policy_store=opa, policy_updater=False, data_updater=False)

    await client.launch_policy_store_dependent_tasks()
    await _save_all(opa)
    assert await _status(client, "/ready") == 200
    await client.stop_client_background_tasks()

    assert fake_opa.reads == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_the_client_reads_the_id_before_its_first_load_and_stops_with_it(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refill_on(monkeypatch)
    client = OpalClient(
        policy_store=OpaClient(opa_server_url=fake_opa.url),
        policy_updater=False,
        data_updater=False,
    )
    reads_at_first_load: list[int] = []

    async def start_updaters() -> None:
        reads_at_first_load.append(fake_opa.reads)

    monkeypatch.setattr(client, "_start_updaters", start_updaters)

    await client.launch_policy_store_dependent_tasks()
    await client.stop_client_background_tasks()

    assert reads_at_first_load == [1]
    watch = client._restart_watch
    assert watch is not None
    assert watch._task is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_a_restart_of_opa_refills_it_through_the_updaters(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As for the inline OPA.

    Every policy update is full until a full bundle is stored, the data sources are loaded again,
    and /ready waits for both.
    """
    _refill_on(monkeypatch)
    opa = OpaClient(opa_server_url=fake_opa.url)
    policy_updater = Mock(spec=PolicyUpdater, trigger_update_policy=AsyncMock())
    data_updater = Mock(
        spec=DataUpdater, get_base_policy_data=AsyncMock(), callbacks_reporter=Mock()
    )
    client = OpalClient(policy_store=opa, policy_updater=policy_updater, data_updater=data_updater)
    await _save_all(opa)
    assert await opa.is_ready()
    watch = client._restart_watch
    assert watch is not None
    await watch.start()
    try:
        await watch.check()
        policy_updater.trigger_update_policy.assert_not_awaited()

        fake_opa.instance_id = "second-opa"
        await watch.check()
        await watch.check()
    finally:
        await watch.stop()

    assert not await opa.is_ready()
    policy_updater.require_full_update.assert_called_with()
    policy_updater.trigger_update_policy.assert_awaited_once_with(force_full_update=True)
    data_updater.forget_loaded_data.assert_called_once_with()
    data_updater.get_base_policy_data.assert_awaited_once_with(
        data_fetch_reason="policy store rehydration"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
@pytest.mark.parametrize("waits_for_all", [False, True], ids=["one source", "all sources"])
async def test_ready_answers_503_while_an_opa_replaced_during_its_refill_is_empty(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch, *, waits_for_all: bool
) -> None:
    """The client saved everything, but into the OPA before: its own state says that it is ready."""
    _refill_on(monkeypatch)
    monkeypatch.setattr(opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", waits_for_all)
    opa = OpaClient(opa_server_url=fake_opa.url)
    replaced_by = ["third-opa"]

    async def load_policy(**_: object) -> None:
        await _save_all(opa)
        if replaced_by:
            fake_opa.instance_id = replaced_by.pop()

    client, watch = _watching_client(opa, load_policy)
    await watch.start()
    try:
        await _save_all(opa)
        assert await _status(client, "/ready") == 200

        fake_opa.instance_id = "second-opa"
        await watch.check()
        assert await opa.is_ready()
        assert await _status(client, "/ready") == 503
        assert await _status(client, "/healthy") == 200

        await watch.check()
        assert await _status(client, "/ready") == 200
    finally:
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_ready_answers_503_while_an_opa_replaced_during_the_first_load_is_empty(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refill_on(monkeypatch)
    opa = OpaClient(opa_server_url=fake_opa.url)

    async def load_policy(**_: object) -> None:
        await _save_all(opa)

    client, watch = _watching_client(opa, load_policy)
    await watch.start()
    try:
        fake_opa.instance_id = "second-opa"
        await _save_all(opa)
        assert await _status(client, "/ready") == 503

        await watch.check()
        assert await _status(client, "/ready") == 200
    finally:
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_ready_reads_the_id_once_for_each_load(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read at each /ready would turn it to 503 whenever a busy OPA does not answer in time."""
    _refill_on(monkeypatch)
    opa = OpaClient(opa_server_url=fake_opa.url)

    async def load_policy(**_: object) -> None:
        await _save_all(opa)

    client, watch = _watching_client(opa, load_policy)
    await watch.start()
    try:
        assert await _status(client, "/ready") == 503
        assert fake_opa.reads == 1  # the one at the start: nothing is loaded yet

        await _save_all(opa)
        assert [await _status(client, "/ready") for _ in range(3)] == [200, 200, 200]
        assert fake_opa.reads == 2

        fake_opa.instance_id = "second-opa"
        await watch.check()
        assert fake_opa.reads == 3
        assert [await _status(client, "/ready") for _ in range(3)] == [200, 200, 200]
        assert fake_opa.reads == 4
    finally:
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
@pytest.mark.parametrize("status", [401, 403, 404, 500, None])
async def test_an_opa_that_answers_without_its_id_does_not_keep_ready_at_503(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    """The policy that was loaded can forbid the read: /ready would answer 503 for good."""
    _refill_on(monkeypatch)
    opa = OpaClient(opa_server_url=fake_opa.url)
    client, watch = _watching_client(opa)
    await watch.start()
    try:
        await _save_all(opa)
        if status is None:
            fake_opa.without_id = True
        else:
            fake_opa.status = status
        with capture_logs() as logs:
            assert [await _status(client, "/ready") for _ in range(3)] == [200, 200, 200]
            await watch.check()
        assert fake_opa.reads == 3  # at the start, for the first /ready, and at the check
        assert sum("Could not read OPA's instance id" in line for line in logs.text) == 1

        # a restart is noticed as before, once the id can be read
        fake_opa.without_id = False
        fake_opa.status = 200
        fake_opa.instance_id = "second-opa"
        await watch.check()
        assert await _status(client, "/ready") == 503
    finally:
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
@pytest.mark.parametrize("proxy_status", [None, 502, 503, 504])
async def test_ready_answers_503_until_opa_answers_with_the_id_it_had(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch, proxy_status: int | None
) -> None:
    """OPA refuses the connection, or a proxy in front of it answers that OPA does not."""
    _refill_on(monkeypatch)
    opa = OpaClient(opa_server_url=fake_opa.url)
    client, watch = _watching_client(opa)
    await watch.start()
    try:
        await _save_all(opa)
        if proxy_status is None:
            await fake_opa.stop()
        else:
            fake_opa.status = proxy_status
        assert [await _status(client, "/ready") for _ in range(2)] == [503, 503]

        if proxy_status is None:
            await fake_opa.start()
        fake_opa.status = 200
        assert await _status(client, "/ready") == 200
    finally:
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_ready_does_not_wait_for_an_id_that_was_never_read(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refill_on(monkeypatch)
    opa = OpaClient(opa_server_url=fake_opa.url)
    client, watch = _watching_client(opa)
    fake_opa.status = 401
    await watch.start()
    try:
        await _save_all(opa)
        assert await _status(client, "/ready") == 200
    finally:
        await watch.stop()

    assert fake_opa.reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "reason"),
    [
        ("inline OPA", "refills the inline engine that it runs"),
        ("outside Cedar", "for an OPA policy store only"),
    ],
)
async def test_the_setting_is_ignored_with_a_warning_where_it_does_not_apply(
    monkeypatch: pytest.MonkeyPatch, engine: str, reason: str
) -> None:
    _refill_on(monkeypatch)
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_ENABLED", engine == "inline OPA")
    monkeypatch.setattr(opal_client_config, "INLINE_CEDAR_ENABLED", False)
    monkeypatch.setattr(OpaRunner, "setup_opa_runner", lambda **_: Mock(spec=OpaRunner))

    with capture_logs() as logs:
        if engine == "inline OPA":
            client = OpalClient(
                policy_store=OpaClient(opa_server_url="http://127.0.0.1:1"),
                policy_updater=False,
                data_updater=False,
            )
        else:
            client = OpalClient(
                policy_store_type=PolicyStoreTypes.CEDAR,
                policy_store=BasePolicyStoreClient(),
                policy_updater=False,
                data_updater=False,
            )

    assert client._restart_watch is None
    [ignored] = [line for line in logs.text if "REHYDRATION_ENABLED is ignored" in line]
    assert "WARNING" in ignored
    assert reason in ignored
