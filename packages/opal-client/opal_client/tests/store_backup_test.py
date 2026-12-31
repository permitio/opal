"""The policy store backup is written to disk, and a good one is not lost.

OpalClient.backup_store exports the policy store into a temporary file
beside the backup (aiofiles' NamedTemporaryFile with delete=False), then
moves it over the backup. It logs a failure instead of raising, so a backup
that is never written shows only in the logs. aiofiles before 23.2.0 failed
there on Python 3.12 and later: its NamedTemporaryFile read the ``delete``
attribute that Python 3.12 took off the standard library's wrapper.

An engine that has no policies yet, or lost them (it restarted, or the backup
could not be loaded into it), exports none. The last backup is then kept until
the engine has its policies, even if the server's policy turns out to be empty.
It is also kept while the engine has a part of a commit: one that is being
written, or one that it did not take whole.

A stop ends the periodic backup before it stops the engine, which is not asked for a backup once
it is gone.
"""

import asyncio
import json
import os
import signal
from pathlib import Path
from typing import cast, override

import pytest
from aiofiles.threadpool.text import AsyncTextIOWrapper
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.data import DataSourceEntry, DataUpdate, JsonableValue
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import capture_logs

EXPORT = {"policies": {"rbac.rego": "package rbac"}, "data": {"users": ["alice"]}}
EMPTY = {"policies": {}, "data": {}}
STUCK = 30


class _Store(MockPolicyStoreClient):
    """A store that exports ``content``, and refuses backups and bundles while ``refusing``.

    It writes a bundle or a data entry, and exports, only once ``release`` is set.
    """

    def __init__(self, content: object = EXPORT) -> None:
        super().__init__()
        self.content = content
        self.refusing = False
        self.writing = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def _answer(self) -> None:
        self.writing.set()
        await self.release.wait()

    @override
    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        await self._answer()
        await writer.write(json.dumps(self.content))

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        await self._answer()

    @override
    async def full_import(self, reader: AsyncTextIOWrapper) -> None:
        if self.refusing:
            msg = "the store refused a policy"
            raise RuntimeError(msg)

    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        await self._answer()
        if self.refusing:
            msg = "the store refused a policy"
            raise RuntimeError(msg)


class _Fetcher:
    """Fetches the policy of a server that has none."""

    policy_endpoint_url = "http://opal-server.example.com/policy"

    def attempt_now(self) -> None:
        """It makes no second attempt."""

    async def fetch_policy_bundle(
        self, _directories: list[str], base_hash: str | None = None
    ) -> PolicyBundle:
        return PolicyBundle(
            manifest=[], hash="b" * 40, old_hash=base_hash, data_modules=[], policy_modules=[]
        )


class _DataUpdater:
    """Says whether the client's data sources are in the store."""

    data_sources_loaded = False


def _client(
    store: _Store,
    backup: Path,
    *,
    policy_updater: PolicyUpdater | None = None,
    data_updater: DataUpdater | None = None,
) -> OpalClient:
    return OpalClient(
        policy_store=store,
        data_updater=data_updater or False,
        policy_updater=policy_updater or False,
        inline_opa_enabled=True,
        offline_mode_enabled=True,
        store_backup_path=str(backup),
    )


def _policy_updater(
    monkeypatch: pytest.MonkeyPatch, store: _Store, pubsub_url: str = "ws://127.0.0.1:1/ws"
) -> PolicyUpdater:
    updater = PolicyUpdater(token="client-token", pubsub_url=pubsub_url, policy_store=store)
    monkeypatch.setattr(updater, "_policy_fetcher", _Fetcher())
    return updater


def _failing_policy_updater(monkeypatch: pytest.MonkeyPatch, store: _Store) -> PolicyUpdater:
    """One whose connection to the server ends with an error."""
    updater = _policy_updater(monkeypatch, store)

    async def failing() -> None:
        msg = "a fault"
        raise RuntimeError(msg)

    monkeypatch.setattr(updater, "_subscriber", failing)
    return updater


def _content(backup: Path) -> object:
    return json.loads(backup.read_text())


def _files_beside(backup: Path) -> list[str]:
    return sorted(path.name for path in backup.parent.iterdir())


@pytest.fixture
def backup(tmp_path: Path) -> Path:
    """A path in a directory that does not exist yet."""
    return tmp_path / "backup" / "opa_backup.json"


@pytest.fixture
def good_backup(backup: Path) -> Path:
    backup.parent.mkdir()
    backup.write_text(json.dumps(EXPORT))
    return backup


@pytest.mark.asyncio
async def test_backup_store_writes_the_export_to_the_backup_path(backup: Path) -> None:
    client = _client(_Store(), backup)

    with capture_logs() as logs:
        await client.backup_store()

    assert not [line for line in logs.text if "failed to backup" in line]
    assert _content(backup) == EXPORT
    assert _files_beside(backup) == [backup.name]


@pytest.mark.asyncio
async def test_a_failed_export_leaves_the_last_backup_and_no_other_file(
    good_backup: Path,
) -> None:
    class Unreadable(_Store):
        @override
        async def full_export(self, writer: AsyncTextIOWrapper) -> None:
            await writer.write('{"policies": ')
            msg = "the engine does not answer"
            raise ConnectionError(msg)

    client = _client(Unreadable(), good_backup)

    with capture_logs() as logs:
        await client.backup_store()

    assert [line for line in logs.text if "failed to backup" in line]
    assert _content(good_backup) == EXPORT
    assert _files_beside(good_backup) == [good_backup.name]


@pytest.mark.asyncio
async def test_an_engine_that_restarts_during_a_backup_leaves_the_last_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, good_backup: Path
) -> None:
    starts = tmp_path / "starts.txt"
    engine = tmp_path / "engine.sh"
    engine.write_text(f'#!/bin/sh\necho $$ >> "{starts}"\nexec sleep 60\n')
    engine.chmod(0o700)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_EXEC_PATH", str(engine))

    class Restarted(_Store):
        """Its engine restarts after the export began, so the export finds it empty."""

        @override
        async def full_export(self, writer: AsyncTextIOWrapper) -> None:
            [pid] = starts.read_text().split()
            os.kill(int(pid), signal.SIGKILL)
            async with asyncio.timeout(STUCK):
                while len(starts.read_text().split()) < 2:  # noqa: ASYNC110  # the engine writes it
                    await asyncio.sleep(0.02)
            await writer.write(json.dumps(EMPTY))

    client = _client(Restarted(), good_backup)
    started = asyncio.Event()

    async def healthy() -> bool:
        return True

    async def launched() -> None:
        started.set()

    assert client.engine_runner
    monkeypatch.setattr(client.engine_runner, "health_check", healthy)
    monkeypatch.setattr(client, "launch_policy_store_dependent_tasks", launched)
    running = asyncio.create_task(client.start_client_background_tasks())
    await asyncio.wait_for(started.wait(), timeout=STUCK)

    await client.backup_store()

    assert _content(good_backup) == EXPORT
    assert _files_beside(good_backup) == [good_backup.name]
    await client.stop_client_background_tasks()
    await running


@pytest.mark.asyncio
async def test_a_backup_of_an_engine_that_restarted_and_was_refilled_meanwhile_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    class Refilled(_Store):
        """Its engine restarts as the export begins, and has the policy again as it ends."""

        @override
        async def full_export(self, writer: AsyncTextIOWrapper) -> None:
            client._on_engine_restart()
            await updater.update_policy(None, force_full_update=False)
            await super().full_export(writer)

    store = Refilled(EMPTY)
    updater = _policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)

    await client.backup_store()

    assert client._may_back_up_the_engine()
    assert _content(good_backup) == EXPORT
    assert _files_beside(good_backup) == [good_backup.name]


@pytest.mark.parametrize("has_backup", [True, False])
@pytest.mark.asyncio
async def test_a_server_url_that_is_not_valid_stops_only_a_client_without_a_backup(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    backup: Path,
    *,
    has_backup: bool,
) -> None:
    """With the backup in the policy store, the client serves it, as without a server."""
    if has_backup:
        request.getfixturevalue("good_backup")
    store = _Store()
    updater = _policy_updater(monkeypatch, store, pubsub_url="opal-server:7002/ws")
    client = _client(store, backup, policy_updater=updater)
    shutdowns: list[str] = []
    monkeypatch.setattr(client, "_trigger_shutdown", lambda: shutdowns.append("SIGTERM"))

    with capture_logs() as logs:
        async with asyncio.timeout(STUCK):
            await client.launch_policy_store_dependent_tasks()
    runs_without_server = client.opal_server_connectivity_disabled
    await client.stop_client_background_tasks()

    assert shutdowns == ([] if has_backup else ["SIGTERM"])
    assert runs_without_server is has_backup
    [error] = [line for line in logs.text if "The URL of the OPAL server is not valid" in line]
    assert "| ERROR" in error
    assert not [line for line in logs.text if "Traceback" in line]


@pytest.mark.asyncio
async def test_an_updater_that_fails_otherwise_stops_a_client_with_a_backup_too(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    """A restart may end such a failure. Without one, the client would get no more updates."""
    store = _Store()
    updater = _failing_policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)
    shutdowns: list[str] = []
    monkeypatch.setattr(client, "_trigger_shutdown", lambda: shutdowns.append("SIGTERM"))

    async with asyncio.timeout(STUCK):
        await client.launch_policy_store_dependent_tasks()

    assert client._backup_loaded
    assert shutdowns == ["SIGTERM"]
    await client.stop_client_background_tasks()


@pytest.mark.asyncio
async def test_an_updater_that_fails_stops_the_client_while_the_other_one_still_ends(
    monkeypatch: pytest.MonkeyPatch, backup: Path
) -> None:
    shutdown = asyncio.Event()

    class EndsLate(DataUpdater):
        """Takes its time to stop, as when the policy store does not answer."""

        @override
        async def stop(self) -> None:
            await shutdown.wait()
            await super().stop()

    store = _Store()
    client = _client(
        store,
        backup,
        policy_updater=_failing_policy_updater(monkeypatch, store),
        data_updater=EndsLate(
            token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=store
        ),
    )
    monkeypatch.setattr(client, "_trigger_shutdown", shutdown.set)

    async with asyncio.timeout(STUCK):
        await client.launch_policy_store_dependent_tasks()

    assert shutdown.is_set()
    await client.stop_client_background_tasks()


@pytest.mark.asyncio
async def test_a_backup_that_could_not_be_loaded_is_kept_until_the_server_gave_a_policy(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    """The policy the server gives here is empty: that is then what the backup holds."""
    store = _Store(EMPTY)
    store.refusing = True
    updater = _policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)

    await client.load_store_from_backup()
    store.refusing = False
    await client.backup_store()
    kept = _content(good_backup)
    await updater.update_policy(None, force_full_update=False)
    await client.backup_store()

    assert kept == EXPORT
    assert _content(good_backup) == EMPTY


@pytest.mark.asyncio
async def test_without_policy_updates_a_backup_that_could_not_be_loaded_is_replaced_once_data_is_in(
    good_backup: Path,
) -> None:
    """Nothing fills the policies of such a client, so its data is what it waits for."""
    store = _Store({"policies": {}, "data": {"users": ["bob"]}})
    store.refusing = True
    data_updater = _DataUpdater()
    client = _client(store, good_backup, data_updater=cast("DataUpdater", data_updater))

    await client.load_store_from_backup()
    await client.backup_store()
    kept = _content(good_backup)
    data_updater.data_sources_loaded = True
    await client.backup_store()

    assert kept == EXPORT
    assert _content(good_backup) == store.content


@pytest.mark.asyncio
async def test_after_a_failed_load_the_servers_policy_without_its_data_does_not_replace_the_backup(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    store = _Store({"policies": {"rbac.rego": "package rbac"}, "data": {}})
    store.refusing = True
    updater = _policy_updater(monkeypatch, store)
    data_updater = _DataUpdater()
    client = _client(
        store,
        good_backup,
        policy_updater=updater,
        data_updater=cast("DataUpdater", data_updater),
    )
    await client.load_store_from_backup()
    store.refusing = False

    await updater.update_policy(None, force_full_update=False)
    await client.backup_store()
    kept = _content(good_backup)
    data_updater.data_sources_loaded = True
    await client.backup_store()

    assert kept == EXPORT
    assert _content(good_backup) == store.content


@pytest.mark.asyncio
async def test_nothing_replaces_a_backup_that_could_not_be_loaded_when_no_updater_runs(
    good_backup: Path,
) -> None:
    store = _Store(EMPTY)
    store.refusing = True
    client = _client(store, good_backup)

    await client.load_store_from_backup()
    await client.backup_store()

    assert _content(good_backup) == EXPORT


@pytest.mark.asyncio
async def test_a_backup_is_not_replaced_while_a_commit_is_written(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    store = _Store({"policies": {"rbac.rego": "half of a commit"}, "data": {}})
    updater = _policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)
    store.release.clear()
    update = asyncio.create_task(updater.update_policy(None, force_full_update=False))
    await asyncio.wait_for(store.writing.wait(), timeout=STUCK)

    await client.backup_store()
    kept = _content(good_backup)
    store.release.set()
    await update
    await client.backup_store()

    assert kept == EXPORT
    assert _content(good_backup) == store.content
    assert _files_beside(good_backup) == [good_backup.name]


@pytest.mark.asyncio
async def test_a_commit_that_is_not_stored_whole_during_a_backup_leaves_the_last_one(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    class Updated(_Store):
        """The engine refuses a part of a commit that comes after the backup began."""

        @override
        async def full_export(self, writer: AsyncTextIOWrapper) -> None:
            self.refusing = True
            with pytest.raises(RuntimeError, match="refused a policy"):
                await updater.update_policy(None, force_full_update=False)
            await super().full_export(writer)

    store = Updated({"policies": {"rbac.rego": "half of a commit"}, "data": {}})
    updater = _policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)

    await client.backup_store()

    assert _content(good_backup) == EXPORT
    assert _files_beside(good_backup) == [good_backup.name]


@pytest.mark.asyncio
async def test_after_a_commit_the_engine_refused_the_next_whole_one_is_backed_up(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    store = _Store({"policies": {"rbac.rego": "half of a commit"}, "data": {}})
    updater = _policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)
    store.refusing = True
    with pytest.raises(RuntimeError, match="refused a policy"):
        await updater.update_policy(None, force_full_update=False)

    await client.backup_store()
    kept = _content(good_backup)
    store.refusing = False
    await updater.update_policy(None, force_full_update=False)
    await client.backup_store()

    assert kept == EXPORT
    assert _content(good_backup) == store.content


@pytest.mark.asyncio
async def test_the_connection_turned_off_during_an_update_backs_up_the_whole_commit(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    store = _Store({"policies": {"rbac.rego": "the new commit"}, "data": {}})
    updater = _policy_updater(monkeypatch, store)
    client = _client(store, good_backup, policy_updater=updater)
    store.release.clear()
    updates = updater._policy_update_task = asyncio.create_task(updater.handle_policy_updates())
    await updater.trigger_update_policy()
    async with asyncio.timeout(STUCK):
        await store.writing.wait()
        disabling = asyncio.create_task(client.disable_opal_server_connectivity())
        while not updates.cancelling():  # noqa: ASYNC110  # nothing is set when it is cancelled
            await asyncio.sleep(0.005)
        store.release.set()
        await disabling

    assert _content(good_backup) == store.content


@pytest.mark.parametrize("ending", ["stop", "disconnect"])
@pytest.mark.parametrize("held", ["policy", "data", "export"])
@pytest.mark.asyncio
async def test_an_engine_that_does_not_answer_holds_no_stop_up(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path, held: str, ending: str
) -> None:
    clock = LoopClock()
    monkeypatch.setattr("opal_client.client._LONGEST_LAST_WRITES_SECONDS", 3600)
    # The data updater's own limit is longer, so the client's is the one that runs out.
    monkeypatch.setattr("opal_client.data.updater._STOP_SECONDS", 7200)
    store = _Store({"policies": {"rbac.rego": "the new commit"}, "data": {}})
    policy_updater = _policy_updater(monkeypatch, store)
    data_updater = DataUpdater(
        token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=store
    )
    client = _client(store, good_backup, policy_updater=policy_updater, data_updater=data_updater)
    tasks = asyncio.all_tasks()
    store.release.clear()
    if held == "policy":
        policy_updater._policy_update_task = asyncio.create_task(
            policy_updater.handle_policy_updates()
        )
        await policy_updater.trigger_update_policy()
        policy_updater._tasks.add_task(asyncio.Event().wait())  # a report that is being sent
    elif held == "data":
        await data_updater.callbacks_reporter.start()
        entry = DataSourceEntry(url="", data={"bob": "viewer"}, dst_path="/users")
        await data_updater.trigger_data_update(DataUpdate(reason="a change", entries=[entry]))

    if held != "export":
        async with asyncio.timeout(STUCK):
            await store.writing.wait()
    with capture_logs() as logs:
        ending_it = asyncio.create_task(
            client.stop_client_background_tasks()
            if ending == "stop"
            else client.disable_opal_server_connectivity()
        )
        await loop_turns()  # to the client's wait for the last writes
        async with asyncio.timeout(STUCK):
            await store.writing.wait()  # the backup's export, when nothing else is held
        clock.advance(3600)
        async with asyncio.timeout(STUCK):
            await ending_it

    assert store.writing.is_set()
    assert [line for line in logs.text if "did not end within 3600 seconds" in line]
    assert asyncio.all_tasks() == tasks
    assert _content(good_backup) == EXPORT
    assert _files_beside(good_backup) == [good_backup.name]


class _Engine(_Store):
    """An inline engine that answers nothing once it is stopped."""

    def __init__(self, content: object = EXPORT) -> None:
        super().__init__(content)
        self.stopped = False
        self.asked_too_late = 0

    @override
    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        if self.stopped:
            self.asked_too_late += 1
            msg = "nothing listens there"
            raise ConnectionError(msg)
        await super().full_export(writer)


@pytest.mark.asyncio
async def test_the_periodic_backup_asks_no_engine_that_a_stop_stopped(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    """The next backup comes due while the engine ends, which logged an ERROR at each stop."""
    clock = LoopClock()
    engine = _Engine({"policies": {"rbac.rego": "the new commit"}, "data": {}})
    client = _client(engine, good_backup)

    async def stop() -> None:
        engine.stopped = True
        clock.advance(2 * client.store_backup_interval)
        await loop_turns()

    assert client.engine_runner
    monkeypatch.setattr(client.engine_runner, "stop", stop)
    await client.launch_policy_store_dependent_tasks()
    await loop_turns()  # to the wait for the first backup
    with capture_logs() as logs:
        await client.stop_client_background_tasks()

    assert engine.stopped
    assert engine.asked_too_late == 0
    assert not [line for line in logs.text if "| ERROR" in line]
    assert _content(good_backup) == engine.content


@pytest.mark.parametrize("answers", [True, False], ids=["answers the stop", "hangs"])
@pytest.mark.asyncio
async def test_a_stop_gives_up_the_periodic_backup_that_is_being_written(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path, *, answers: bool
) -> None:
    """The stop makes a newer one, and need not wait for it. If it cannot, the last one stays."""
    clock = LoopClock()
    monkeypatch.setattr("opal_client.client._LONGEST_LAST_WRITES_SECONDS", 3600)
    engine = _Engine({"policies": {"rbac.rego": "the new commit"}, "data": {}})
    client = _client(engine, good_backup)
    await client.launch_policy_store_dependent_tasks()
    await loop_turns()  # to the wait for the first backup
    engine.release.clear()
    clock.advance(client.store_backup_interval)
    async with asyncio.timeout(STUCK):
        await engine.writing.wait()
    engine.writing.clear()

    with capture_logs() as logs:
        if answers:
            engine.release = asyncio.Event()
            engine.release.set()
        stopping = asyncio.create_task(client.stop_client_background_tasks())
        async with asyncio.timeout(STUCK):
            await engine.writing.wait()  # the export of the stop's own backup
        if not answers:
            clock.advance(3600)
        async with asyncio.timeout(STUCK):
            await stopping

    assert not [line for line in logs.text if "| ERROR" in line]
    assert _content(good_backup) == (engine.content if answers else EXPORT)
    assert _files_beside(good_backup) == [good_backup.name]


@pytest.mark.asyncio
async def test_a_report_that_gets_no_answer_leaves_a_stop_the_time_for_the_backup(
    monkeypatch: pytest.MonkeyPatch, good_backup: Path
) -> None:
    clock = LoopClock()
    store = _Store({"policies": {"rbac.rego": "package rbac"}, "data": {"users": {"bob": {}}}})
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        policy_store=store,
        should_send_reports=True,
    )
    client = _client(store, good_backup, data_updater=updater)
    reporting = asyncio.Event()

    async def report(*_args: object, **_kwargs: object) -> None:
        reporting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(updater.callbacks_reporter, "report_update_results", report)
    entry = DataSourceEntry(url="", data={"bob": {}}, dst_path="/users")
    await updater.trigger_data_update(DataUpdate(reason="a change", entries=[entry]))
    async with asyncio.timeout(STUCK):
        await reporting.wait()
    stopping = asyncio.create_task(client.stop_client_background_tasks())
    await loop_turns()
    assert not stopping.done()
    clock.advance(5)
    async with asyncio.timeout(STUCK):
        await stopping

    assert _content(good_backup) == store.content


@pytest.mark.asyncio
async def test_an_engine_that_restarts_while_the_backup_is_loaded_does_not_connect_the_client(
    good_backup: Path,
) -> None:
    """The client is to run without the server, and loads the backup again after the restart."""

    class Restarted(_Store):
        @override
        async def full_import(self, reader: AsyncTextIOWrapper) -> None:
            client._on_engine_restart()

    client = _client(Restarted(), good_backup)
    client.opal_server_connectivity_disabled = True

    await client.launch_policy_store_dependent_tasks()

    assert client.opal_server_connectivity_disabled
    assert not client._backup_loaded
