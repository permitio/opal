"""A patch of data that comes before the policy is applied once the policy is stored.

When the client starts, or refills an OPA that restarted, it loads the data and the policy at the
same time. A patch may change a part of a data file of the policy bundle, and OPA answers it 404
until that file is there, which can take longer than the attempts of OPAL_POLICY_STORE_CONN_RETRY.
The data updater then keeps the patch until the data files of the first policy are stored, and tries
it once more. After that a 404 is final: what the patch changes may never come.

The updaters and the store client are the real ones, and OPA is a stand-in that keeps its data as
OPA does. Every other retry of an entry is an hour away, so the policy is what brings the next one.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, override
from unittest.mock import AsyncMock, Mock

import aiofiles
import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer, unused_port
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data import pending_entries
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.fake_opa_data import FakeOpaData, FakeOpaPolicies
from opal_common import retry_waits
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.data import (
    DataSourceConfig,
    DataSourceEntry,
    DataUpdate,
    DataUpdateReport,
    JsonableValue,
)
from opal_common.schemas.policy import DataModule, PolicyBundle, RegoModule
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from tenacity import RetryError, wait_none

type _Actions = list[dict[str, Any]]

STUCK = 30
TEN_MINUTES = 600
TOPIC = "policy_data"
SOURCE = "https://data.example/patch"
#: How often the store client itself sends a patch that OPA answers 404, for one try.
ATTEMPTS = opal_client_config.POLICY_STORE_CONN_RETRY.attempts
ADD_BOB: _Actions = [{"op": "add", "path": "/bob", "value": "viewer"}]
USERS_FILE = {"users": '{"alice": "admin"}'}
LOG_FILE = {"log": '{"lines": []}'}


def _bundle(files: dict[str, str]) -> PolicyBundle:
    """A full bundle of these data files, by the path of their folder."""
    return PolicyBundle(
        manifest=[f"{folder}/data.json" for folder in files],
        hash="1",
        old_hash=None,
        data_modules=[DataModule(path=folder, data=data) for folder, data in files.items()],
        policy_modules=[],
    )


def _bundle_with_a_module_that_opa_refuses(files: dict[str, str]) -> PolicyBundle:
    bundle = _bundle(files)
    bundle.manifest.append("bad.rego")
    bundle.policy_modules.append(
        RegoModule(path="bad.rego", package_name="bad", rego="package bad\nx :=")
    )
    return bundle


def _patch(dst_path: str, actions: _Actions) -> DataSourceEntry:
    return DataSourceEntry(
        url="", topics=[TOPIC], dst_path=dst_path, save_method="PATCH", data=actions
    )


def _put(dst_path: str, data: JsonableValue) -> DataSourceEntry:
    return DataSourceEntry(url="", topics=[TOPIC], dst_path=dst_path, data=data)


def _added_line(line: str) -> DataSourceEntry:
    return _patch("/log", [{"op": "add", "path": "/lines/-", "value": line}])


def _fetched(dst_path: str, save_method: str = "PATCH") -> DataSourceEntry:
    return DataSourceEntry(
        url=SOURCE, topics=[TOPIC], dst_path=dst_path, save_method=save_method, config={}
    )


class _Source(DataFetcher):
    """Answers every fetch with ``document``, or fails with ``error``, and counts the fetches."""

    def __init__(self) -> None:
        super().__init__()
        self.document: JsonableValue = {}
        self.error: Exception | None = None
        self.asked = 0

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        if data is not None:
            return data
        self.asked += 1
        # a request lets the other tasks run
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return self.document

    @override
    async def start(self) -> None:
        pass

    @override
    async def stop(self) -> None:
        pass


class _Client:
    """The data and policy updaters of a client, on one OPA client, without a server."""

    def __init__(self, opa: FakeOpaData, opa_url: str, *, policy_updater_enabled: bool) -> None:
        self.opa = opa
        self.store = OpaClient(opa_url, policy_updater_enabled=policy_updater_enabled)
        self.source = _Source()
        self.updater = DataUpdater(
            token="client-token",
            pubsub_url="ws://127.0.0.1:1/ws",
            data_sources_config_url="http://127.0.0.1:1/data/config",
            policy_store=self.store,
            data_fetcher=self.source,
            data_topics=[TOPIC],
            should_send_reports=True,
        )
        self.updater.callbacks_reporter.report_update_results = self._report
        self._reports: asyncio.Queue[DataUpdateReport] = asyncio.Queue()
        self._policy_updater = PolicyUpdater(
            token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=self.store
        )

    async def _report(
        self, report: DataUpdateReport, *_callbacks: object, **_named_callbacks: object
    ) -> None:
        self._reports.put_nowait(report)

    async def saved(self) -> list[bool | None]:
        """Whether each entry of the next report was saved."""
        async with asyncio.timeout(STUCK):
            report = await self._reports.get()
        return [entry.saved for entry in report.reports]

    async def update(self, *entries: DataSourceEntry) -> list[bool | None]:
        """Sends an update of the entries, and returns whether each was saved at first."""
        await self.updater.trigger_data_update(DataUpdate(entries=list(entries)))
        return await self.saved()

    async def store_policy(self, files: dict[str, str]) -> None:
        await self._policy_updater._store_bundle(_bundle(files))

    async def fail_to_store_policy(self, files: dict[str, str], error: type[Exception]) -> None:
        with pytest.raises(error):
            await self._policy_updater._store_bundle(_bundle(files))

    async def store_commit(self, files: dict[str, str]) -> None:
        """Stores a bundle of what changed since the last one."""
        delta = _bundle(files).model_copy(update={"hash": "2", "old_hash": "1"})
        await self._policy_updater._store_bundle(delta)

    async def store_policy_with_a_module_that_opa_refuses(self, files: dict[str, str]) -> None:
        with pytest.raises(RuntimeError, match="Giving up setting"):
            await self._policy_updater._store_bundle(_bundle_with_a_module_that_opa_refuses(files))

    async def fail_to_fetch_the_policy(self) -> None:
        await self._policy_updater._store_bundle(None, "the server is down")

    def restart_opa(self) -> None:
        """Leaves OPA empty, and tells the store, as the client does when it restarts OPA."""
        self.store.forget_ready()
        self.opa.data = {}

    def patches(self) -> int:
        return sum(method == "PATCH" for method, _path in self.opa.writes)

    async def patched(self, count: int) -> None:
        """Waits until OPA got this many patches."""
        async with asyncio.timeout(STUCK):
            while self.patches() < count:  # noqa: ASYNC110  # the stand-in sets no event
                await asyncio.sleep(0)

    def late(self) -> int:
        return len(self.updater._pending)

    async def ended(self) -> None:
        """Waits until no entry is late."""
        async with asyncio.timeout(STUCK):
            while tasks := [item.task for item in self.updater._pending._late if item.task]:
                await asyncio.wait(tasks)


@pytest.fixture(autouse=True)
def only_the_policy_brings_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", 3600)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", 3600)
    # the store's own attempts, whose wait is set when its module is imported
    monkeypatch.setattr(OpaClient.patch_policy_data.retry, "wait", wait_none())
    monkeypatch.setattr(OpaClient._write_data_files.retry, "wait", wait_none())


def _opa_app(opa: FakeOpaData) -> web.Application:
    app = web.Application()
    opa.add_routes(app)
    FakeOpaPolicies(opa).add_routes(app)
    return app


@pytest_asyncio.fixture
async def make_client() -> AsyncIterator[Callable[..., _Client]]:
    opa = FakeOpaData()
    clients: list[_Client] = []
    async with TestServer(_opa_app(opa)) as server:

        def make(*, policy_updater_enabled: bool = True) -> _Client:
            url = str(server.make_url("")).rstrip("/")
            clients.append(_Client(opa, url, policy_updater_enabled=policy_updater_enabled))
            return clients[-1]

        yield make
        opa.release.set()
        for client in clients:
            await client.updater.stop()


@pytest.fixture
def client(make_client: Callable[..., _Client]) -> _Client:
    return make_client()


def _given_up(logs: CapturedLogs) -> list[str]:
    return [line for line in logs.text if "| WARNING" in line and "is not tried again" in line]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_fetched", [False, True], ids=["inline", "fetched"])
async def test_a_patch_is_applied_to_a_data_file_that_comes_after_its_attempts(
    client: _Client, *, is_fetched: bool
) -> None:
    client.source.document = ADD_BOB
    with capture_logs() as logs:
        first = await client.update(_fetched("/users") if is_fetched else _patch("/users", ADD_BOB))
        assert first == [False]
        assert client.patches() == ATTEMPTS

        await client.store_policy(USERS_FILE)
        assert await client.saved() == [True]

    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}
    assert client.patches() == ATTEMPTS + 1
    assert client.source.asked == is_fetched
    assert client.late() == 0
    assert not _given_up(logs)
    assert len([line for line in logs.text if "It waits for the policy" in line]) == 1


@pytest.mark.asyncio
async def test_a_patch_of_data_that_the_policy_does_not_bring_is_tried_once_after_it(
    client: _Client,
) -> None:
    await client.update(_patch("/users", ADD_BOB))

    with capture_logs() as logs:
        await client.store_policy(LOG_FILE)
        await client.ended()
        assert client.patches() == ATTEMPTS + 1
        [warning] = _given_up(logs)
        assert "(path /users)" in warning
        assert "404" in warning

        await client.store_policy(USERS_FILE)
        await loop_turns()

    assert client.patches() == ATTEMPTS + 1
    assert client.opa.data == {"users": {"alice": "admin"}}


@pytest.mark.asyncio
async def test_patches_that_waited_behind_another_are_tried_once_too(client: _Client) -> None:
    """Between two attempts each would hold the lock of its path, and a slot of all updates."""
    for line in ("first", "second", "third"):
        await client.update(_added_line(line))
    assert client.patches() == ATTEMPTS

    await client.store_policy(USERS_FILE)
    await client.ended()

    assert client.patches() == ATTEMPTS + 3


@pytest.mark.asyncio
async def test_the_data_files_end_the_wait_also_when_opa_refuses_a_module(client: _Client) -> None:
    """OPA has them then, and the next policy may be long in coming."""
    await client.update(_added_line("first"))

    await client.store_policy_with_a_module_that_opa_refuses(LOG_FILE)

    assert await client.saved() == [True]
    assert not await client.store.is_policy_ready()
    assert await client.update(_added_line("second")) == [True]
    assert client.opa.data == {"log": {"lines": ["first", "second"]}}


@pytest.mark.asyncio
async def test_a_data_file_that_opa_refuses_ends_the_wait(client: _Client) -> None:
    """OPA would refuse it in the next policy too, and later patches would wait for this one."""
    client.opa.rules = {("zzz", "allow")}
    await client.update(_added_line("first"))

    await client.fail_to_store_policy(LOG_FILE | {"zzz": '{"allow": true}'}, UnexpectedStatusError)

    assert await client.saved() == [True]
    assert not await client.store.is_policy_ready()
    assert await client.update(_added_line("second")) == [True]
    assert client.opa.data == {"log": {"lines": ["first", "second"]}}


@pytest.mark.asyncio
async def test_a_data_file_that_opa_could_not_store_yet_does_not_end_the_wait(
    client: _Client,
) -> None:
    await client.update(_patch("/users", ADD_BOB))

    client.opa.faults = ["down"] * ATTEMPTS
    await client.fail_to_store_policy(USERS_FILE, RetryError)
    await loop_turns()
    assert client.patches() == ATTEMPTS
    assert client.late() == 1

    await client.store_policy(USERS_FILE)
    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
async def test_a_commit_after_a_restart_does_not_end_the_wait(client: _Client) -> None:
    """It brings only the files that changed: the others come with the next full bundle."""
    await client.store_policy(USERS_FILE)
    client.restart_opa()
    await client.update(_patch("/users", ADD_BOB))

    await client.store_commit(LOG_FILE)
    await loop_turns()
    assert client.late() == 1

    await client.store_policy(USERS_FILE | LOG_FILE)
    assert await client.saved() == [True]
    assert client.opa.data["users"] == {"alice": "admin", "bob": "viewer"}


@pytest.mark.asyncio
async def test_data_files_that_a_restart_loses_a_part_of_do_not_end_the_wait(
    client: _Client,
) -> None:
    await client.update(_patch("/users", ADD_BOB))
    # OPA has the first file, and restarts before it has the second
    client.opa.faults = [None, "held"]
    async with asyncio.timeout(STUCK), asyncio.TaskGroup() as tasks:
        tasks.create_task(client.store_policy(USERS_FILE | LOG_FILE))
        await client.opa.holding.wait()
        client.restart_opa()
        client.opa.release.set()
    await loop_turns()
    assert client.patches() == ATTEMPTS
    assert client.late() == 1

    await client.store_policy(USERS_FILE | LOG_FILE)

    assert await client.saved() == [True]
    assert client.opa.data["users"] == {"alice": "admin", "bob": "viewer"}


@pytest.mark.asyncio
async def test_a_policy_that_could_not_be_fetched_does_not_end_the_wait(client: _Client) -> None:
    """The store logs that failure as a policy transaction too."""
    await client.update(_patch("/users", ADD_BOB))

    await client.fail_to_fetch_the_policy()
    await loop_turns()
    assert client.patches() == ATTEMPTS
    assert client.late() == 1

    await client.store_policy(USERS_FILE)
    assert await client.saved() == [True]
    assert client.opa.data["users"]["bob"] == "viewer"


@pytest.mark.asyncio
async def test_a_backup_that_is_loaded_ends_the_wait(client: _Client, tmp_path: Path) -> None:
    """It has the policy, and the data of its files."""
    backup = tmp_path / "backup.json"
    backup.write_text(json.dumps({"policies": {}, "data": {"users": {"alice": "admin"}}}))
    await client.update(_patch("/users", ADD_BOB))

    async with aiofiles.open(backup) as reader:
        await client.store.full_import(reader)

    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("comes", ["before the restart", "after the restart"])
async def test_a_patch_waits_for_the_policy_of_an_engine_that_restarted(
    client: _Client, comes: str
) -> None:
    if comes == "before the restart":
        await client.update(_patch("/users", ADD_BOB))
        client.restart_opa()
    else:
        await client.store_policy(USERS_FILE)
        client.restart_opa()
        assert await client.update(_patch("/users", ADD_BOB)) == [False]
    await loop_turns()
    assert client.late() == 1

    await client.store_policy(USERS_FILE)

    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
async def test_a_patch_waits_again_when_the_engine_restarts_before_it_is_tried(
    client: _Client,
) -> None:
    """The policy came, but the engine that answers the patch has none."""
    await client.update(_patch("/users", ADD_BOB))
    # the write of the data file, and then the patch
    client.opa.faults = [None, "held"]
    async with asyncio.timeout(STUCK):
        await client.store_policy(USERS_FILE)
        await client.opa.holding.wait()
    client.restart_opa()
    client.opa.release.set()
    await client.patched(ATTEMPTS + 1)
    await loop_turns()
    assert client.late() == 1

    await client.store_policy(USERS_FILE)

    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["it has a policy", "policy updates are off"])
async def test_a_patch_is_given_up_at_once_when_no_policy_is_to_come(
    make_client: Callable[..., _Client], why: str
) -> None:
    client = make_client(policy_updater_enabled=why != "policy updates are off")
    if why == "it has a policy":
        await client.store_policy(LOG_FILE)

    with capture_logs() as logs:
        assert await client.update(_patch("/users", ADD_BOB)) == [False]

    assert client.patches() == ATTEMPTS
    assert client.late() == 0
    assert len(_given_up(logs)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(_patch("/users", [{"op": "move", "path": "/bob"}]), id="a-patch-with-400"),
        pytest.param(_put("/number/bob", {"role": "viewer"}), id="a-document-with-404"),
    ],
)
async def test_any_other_write_that_opa_refuses_does_not_wait_for_the_policy(
    client: _Client, entry: DataSourceEntry
) -> None:
    client.opa.data = {"number": 1}

    with capture_logs() as logs:
        assert await client.update(entry) == [False]

    assert client.late() == 0
    assert len(_given_up(logs)) == 1


@pytest.mark.asyncio
async def test_later_patches_of_the_same_data_are_applied_after_the_one_that_waits(
    client: _Client,
) -> None:
    assert await client.update(_added_line("first")) == [False]
    assert await client.update(_added_line("second")) == [False]
    assert client.patches() == ATTEMPTS

    await client.store_policy(LOG_FILE)
    assert await client.saved() == [True]
    assert await client.saved() == [True]

    assert client.opa.data == {"log": {"lines": ["first", "second"]}}


@pytest.mark.asyncio
async def test_a_newer_document_replaces_the_patch_that_waits(client: _Client) -> None:
    await client.update(_patch("/users", ADD_BOB))

    assert await client.update(_put("/users", {"carol": "editor"})) == [True]
    assert client.late() == 0
    await client.store_policy(LOG_FILE)
    await loop_turns()

    assert client.opa.data == {"users": {"carol": "editor"}, "log": {"lines": []}}
    assert client.patches() == ATTEMPTS


@pytest.mark.asyncio
async def test_a_patch_waits_for_an_older_entry_and_then_for_the_policy(client: _Client) -> None:
    """Either may bring what it lacks. The older entry ends without bringing it."""
    clock = LoopClock()
    client.source.error = OSError("down")
    await client.update(_fetched("/users/bob/address", "PUT"))
    assert await client.update(_patch("/users", ADD_BOB)) == [False]
    client.source.error = UnexpectedStatusError("no such address", 404)

    clock.advance(3600)
    await client.patched(ATTEMPTS + 1)
    await loop_turns()
    assert client.late() == 1

    await client.store_policy(USERS_FILE)
    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
async def test_the_policy_ends_the_wait_while_an_older_entry_is_late(client: _Client) -> None:
    """The source of the older entry may be down for hours."""
    client.source.error = OSError("down")
    await client.update(_fetched("/users/bob/address", "PUT"))
    assert await client.update(_patch("/users", ADD_BOB)) == [False]

    await client.store_policy(USERS_FILE)

    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
async def test_a_patch_that_the_policy_did_not_help_waits_for_an_older_entry(
    client: _Client,
) -> None:
    clock = LoopClock()
    client.source.error = OSError("down")
    await client.update(_fetched("/users/bob/address", "PUT"))
    await client.update(_patch("/users", ADD_BOB))

    await client.store_policy(LOG_FILE)
    await client.patched(ATTEMPTS + 1)
    await loop_turns()
    assert client.patches() == ATTEMPTS + 1
    assert client.late() == 2

    client.source.error, client.source.document = None, {"city": "Haifa"}
    clock.advance(3600)
    assert await client.saved() == [True]
    assert await client.saved() == [True]
    assert client.opa.data == {"users": {"bob": "viewer"}, "log": {"lines": []}}


@pytest.mark.asyncio
async def test_later_patches_wait_for_ten_minutes_at_most(client: _Client) -> None:
    """The one that waits for the policy still waits, as the client has its data."""
    clock = LoopClock()
    await client.update(_added_line("first"))
    client.opa.data = {"log": {"lines": []}}
    assert await client.update(_added_line("second")) == [False]

    with capture_logs() as logs:
        clock.advance(TEN_MINUTES)
        assert await client.saved() == [True]
    assert client.opa.data == {"log": {"lines": ["second"]}}
    assert [line for line in logs.text if "no longer wait for it" in line]
    assert client.late() == 1

    await client.store_policy({})
    assert await client.saved() == [True]
    assert client.opa.data == {"log": {"lines": ["second", "first"]}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "value"), [("MAX_LATE_ENTRIES", 1), ("MAX_KEPT_BYTES", 60)], ids=["entries", "bytes"]
)
async def test_too_many_patches_that_wait_for_the_policy_cost_the_oldest(
    client: _Client, monkeypatch: pytest.MonkeyPatch, limit: str, value: int
) -> None:
    monkeypatch.setattr(pending_entries, limit, value)
    with capture_logs() as logs:
        for name in ("a", "b", "c"):
            await client.update(_patch("/users", [{"op": "add", "path": f"/{name}", "value": 1}]))

    assert client.late() == 2
    [warning] = _given_up(logs)
    assert "too many updates wait to be saved" in warning
    client.updater.schedule_reload = Mock()
    await client.store_policy(USERS_FILE)
    await client.ended()
    client.updater.schedule_reload.assert_called_once()
    assert client.opa.data == {"users": {"alice": "admin", "b": 1, "c": 1}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("log_action", "is_kept"),
    [("/lines/-", False), ("/last", True)],
    ids=["adds-to-a-list", "sets-a-key"],
)
async def test_a_patch_split_by_root_key_waits_only_if_it_can_be_made_twice(
    client: _Client, monkeypatch: pytest.MonkeyPatch, log_action: str, *, is_kept: bool
) -> None:
    """OPA took the part for the first key, and lacks the data for the second."""
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    client.opa.data = {"log": {"lines": []}}
    client.source.document = {
        "log": [{"op": "add", "path": log_action, "value": "x"}],
        "users": ADD_BOB,
    }

    await client.update(_fetched("/"))
    assert client.late() == is_kept
    await client.store_policy(USERS_FILE)
    await client.ended()

    log = {"lines": [], "last": "x"} if is_kept else {"lines": ["x"]}
    users = {"alice": "admin", "bob": "viewer"} if is_kept else {"alice": "admin"}
    assert client.opa.data == {"log": log, "users": users}


@pytest.mark.asyncio
async def test_each_part_of_a_patch_split_by_root_key_is_tried_once_after_the_policy(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    client.source.document = {"users": ADD_BOB}
    await client.update(_fetched("/"))

    await client.store_policy(LOG_FILE)
    await client.ended()

    assert client.patches() == ATTEMPTS + 1


@pytest.mark.asyncio
async def test_a_patch_that_is_fetched_anew_after_the_policy_waits_between_its_fetches(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry of the configuration that too much is kept for loses the data it fetched."""
    client.source.document = ADD_BOB
    client.updater.get_policy_data_config = AsyncMock(
        return_value=DataSourceConfig(entries=[_fetched("/users")])
    )
    await client.updater.get_base_policy_data()
    assert await client.saved() == [False]
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 1)
    assert await client.update(_put("/users/bob/team", {"name": "ops"})) == [True]

    client.source.error = OSError("down")
    await client.store_policy(USERS_FILE)
    await loop_turns()

    assert client.late() == 1
    assert client.source.asked == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ready_waits", [True, False])
async def test_only_a_patch_that_ready_waits_for_is_tried_again_before_the_policy(
    client: _Client, monkeypatch: pytest.MonkeyPatch, *, ready_waits: bool
) -> None:
    """A newer update may bring what it lacks, and /ready then need not wait for the policy's."""
    monkeypatch.setattr(opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", ready_waits)
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", 60)
    clock = LoopClock()
    client.source.document = ADD_BOB
    client.updater.get_policy_data_config = AsyncMock(
        return_value=DataSourceConfig(entries=[_fetched("/users")])
    )
    await client.updater.get_base_policy_data()
    assert await client.saved() == [False]
    assert await client.update(_put("/users/carol", {"role": "editor"})) == [True]

    clock.advance(60)

    if ready_waits:
        assert await client.saved() == [True]
        assert client.opa.data["users"]["bob"] == "viewer"
    else:
        await loop_turns()
        assert client.patches() == ATTEMPTS


@pytest.mark.asyncio
async def test_ready_waits_for_a_patch_of_the_configuration_until_the_policy_brings_its_data(
    client: _Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", True)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    client.source.document = ADD_BOB
    client.updater.get_policy_data_config = AsyncMock(
        return_value=DataSourceConfig(entries=[_fetched("/users")])
    )
    app = OpalClient(
        policy_store=client.store,
        data_updater=client.updater,
        policy_updater=False,
        inline_opa_enabled=False,
        store_backup_path=str(tmp_path / "backup.json"),
    ).app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://client") as api:
        await client.updater.get_base_policy_data()
        assert await client.saved() == [False]
        # the write of the data file, and then the patch
        client.opa.faults = [None, "held"]
        async with asyncio.timeout(STUCK):
            await client.store_policy(USERS_FILE)
            await client.opa.holding.wait()
        assert await client.store.is_policy_ready()
        assert (await api.get("/ready")).status_code == 503

        client.opa.release.set()
        assert await client.saved() == [True]
        assert (await api.get("/ready")).status_code == 200

    assert client.opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


def test_a_client_that_stopped_while_a_patch_waited_waits_again_in_another_event_loop() -> None:
    """An event that is awaited in one event loop cannot be awaited in another one."""
    opa, port = FakeOpaData(), unused_port()
    client = _Client(opa, f"http://127.0.0.1:{port}", policy_updater_enabled=True)

    async def wait_and_stop() -> None:
        async with TestServer(_opa_app(opa), port=port):
            await client.update(_patch("/users", ADD_BOB))
            await loop_turns()
            assert client.late() == 1
            async with asyncio.timeout(STUCK):
                await client.updater.stop()
            assert client.late() == 0
            assert not client.store._transaction_state._data_file_waits

    async def start_again() -> None:
        client.updater.reset()
        client._reports = asyncio.Queue()
        async with TestServer(_opa_app(opa), port=port):
            await client.update(_patch("/users", ADD_BOB))
            await loop_turns()
            await client.store_policy(USERS_FILE)
            assert await client.saved() == [True]
            # a wait that fails would have the patch sent again and again
            assert client.patches() == 2 * ATTEMPTS + 1
            await client.updater.stop()

    asyncio.run(wait_and_stop())
    asyncio.run(start_again())

    assert opa.data == {"users": {"alice": "admin", "bob": "viewer"}}


@pytest.mark.asyncio
async def test_a_policy_that_came_before_the_wait_began_ends_it(client: _Client) -> None:
    await client.store_policy(USERS_FILE)

    async with asyncio.timeout(STUCK):
        await client.store.wait_for_policy()


@pytest.mark.asyncio
async def test_a_store_that_does_not_tell_whether_a_policy_is_to_come_waits_for_none() -> None:
    store = MockPolicyStoreClient()

    assert not store.awaits_policy()
    async with asyncio.timeout(STUCK):
        await store.wait_for_policy()
