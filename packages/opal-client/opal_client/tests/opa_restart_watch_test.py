"""An OPA that the client does not run is refilled when its instance id changes, and only then.

OPA makes up a new instance id each time it starts. The fake OPA here answers ``GET /v1/config``
with an id that the tests change, as a restart would. The watch is off by default
(OPAL_POLICY_STORE_REHYDRATION_ENABLED), and only for an OPA that the client does not run.
"""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable
from unittest.mock import AsyncMock, Mock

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
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.restart_watch import OpaRestartWatch
from opal_client.policy_store.schemas import PolicyStoreAuth, PolicyStoreTypes
from opal_client.tests.fake_opa_data import FakeOpaData
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import wait_none

#: An interval the watch never reaches in a test that makes each read itself.
NEVER = 3600
#: An interval that makes many reads in a short test.
SHORT = 0.01
STUCK = 10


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


@pytest_asyncio.fixture
async def fake_opa() -> AsyncGenerator[_FakeOpa]:
    opa = _FakeOpa()
    await opa.start()
    try:
        yield opa
    finally:
        await opa.stop()


def _watch(opa: OpaClient, refills: _Refills, interval: float = NEVER) -> OpaRestartWatch:
    return OpaRestartWatch(opa.get_instance_id, refills, interval_seconds=interval)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while True:
            if condition():
                return
            await asyncio.sleep(SHORT)


async def _after_reads(fake_opa: _FakeOpa, reads: int) -> None:
    """Waits until the fake OPA was read ``reads`` more times."""
    target = fake_opa.reads + reads
    await _until(lambda: fake_opa.reads >= target)


@pytest.mark.asyncio
async def test_a_new_instance_id_refills_opa_once(fake_opa: _FakeOpa) -> None:
    refills = _Refills()
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, SHORT)
    await watch.start()
    try:
        await _after_reads(fake_opa, 3)
        assert refills.count == 0

        fake_opa.instance_id = "second-opa"
        await _until(lambda: refills.count == 1)
        await _after_reads(fake_opa, 10)
    finally:
        await watch.stop()

    assert refills.count == 1


@pytest.mark.asyncio
async def test_ids_that_change_during_a_refill_bring_one_more_refill(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restart_watch, "retry_wait", lambda _retries: SHORT)
    refills = _Refills()
    refills.holds = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, SHORT)
    await watch.start()
    try:
        fake_opa.instance_id = "second-opa"
        async with asyncio.timeout(STUCK):
            await refills.started.wait()
        fake_opa.instance_id = "third-opa"
        await asyncio.sleep(SHORT * 5)
        fake_opa.instance_id = "fourth-opa"
        refills.holds = False
        refills.release.set()

        await _until(lambda: refills.count == 2)
        await _after_reads(fake_opa, 10)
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
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[int] = []

    def retry_wait(retries: int) -> float:
        waits.append(retries)
        return SHORT

    monkeypatch.setattr(restart_watch, "retry_wait", retry_wait)
    refills = _Refills()
    refills.failures = 2
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, SHORT)
    await watch.start()
    try:
        with capture_logs() as logs:
            fake_opa.instance_id = "second-opa"
            await _until(lambda: refills.count == 3)
            await _after_reads(fake_opa, 10)
    finally:
        await watch.stop()

    assert refills.count == 3
    assert waits == [0, 1]
    failed = [line for line in logs.text if "Could not refill OPA" in line]
    assert len(failed) == 2
    assert all("ConnectionError: the server did not answer" in line for line in failed)


@pytest.mark.asyncio
async def test_an_id_new_at_each_read_spaces_the_reads_out_and_warns_once(
    fake_opa: _FakeOpa, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[int] = []

    def retry_wait(retries: int) -> float:
        waits.append(retries)
        return SHORT

    monkeypatch.setattr(restart_watch, "retry_wait", retry_wait)
    refills = _Refills()
    fake_opa.new_id_each_read = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, SHORT)
    with capture_logs() as logs:
        await watch.start()
        try:
            await _until(lambda: refills.count >= 6)
        finally:
            await watch.stop()

    assert waits[:4] == [0, 1, 2, 3]
    [warning] = [line for line in logs.text if "several OPAs answer" in line]
    assert "WARNING" in warning
    assert "up to 120 seconds" in warning


@pytest.mark.asyncio
async def test_stop_cancels_a_refill_that_runs(fake_opa: _FakeOpa) -> None:
    refills = _Refills()
    refills.holds = True
    watch = _watch(OpaClient(opa_server_url=fake_opa.url), refills, SHORT)
    await watch.start()
    fake_opa.instance_id = "second-opa"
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


@pytest.mark.asyncio
@pytest.mark.usefixtures("opa_outside")
async def test_by_default_the_client_never_reads_the_instance_id(fake_opa: _FakeOpa) -> None:
    client = OpalClient(
        policy_store=OpaClient(opa_server_url=fake_opa.url),
        policy_updater=False,
        data_updater=False,
    )

    await client.launch_policy_store_dependent_tasks()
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
    for kind in (TransactionType.policy, TransactionType.data):
        opa._transaction_state.process_transaction(
            StoreTransaction(
                id="loaded", actions=["set_policies"], transaction_type=kind, success=True
            )
        )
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
