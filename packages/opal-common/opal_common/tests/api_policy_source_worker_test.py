"""An API policy source leaves the worker's event loop free, and stops when it is told to.

The leader worker runs the source beside its requests and its clients'
connections, and waits for the source to stop before it ends.
"""

import asyncio
import io
import tarfile
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from git import Repo
from git.objects import Commit
from opal_common.logger import logger
from opal_common.sources import api_policy_source
from opal_common.sources.api_policy_source import ApiPolicySource
from opal_common.tests.loop_clock import loop_turns

#: Seconds after which a wait for what comes at once fails, rather than hangs.
MOMENT = 30


def _bundle(package: str) -> bytes:
    out = io.BytesIO()
    policy = f"package {package}\n".encode()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo("policy.rego")
        info.size = len(policy)
        tar.addfile(info, io.BytesIO(policy))
    return out.getvalue()


class _BundleServer:
    """Serves ``self.bundle`` once ``self.answers`` is set; ``self.asked`` says a request came."""

    def __init__(self) -> None:
        self.bundle = _bundle("v1")
        self.asked = asyncio.Event()
        self.answers = asyncio.Event()
        self.answers.set()

    async def handle(self, _request: web.Request) -> web.Response:
        self.asked.set()
        await self.answers.wait()
        return web.Response(body=self.bundle)


@asynccontextmanager
async def _source(bundles: _BundleServer, tmp_path: Path) -> AsyncGenerator[ApiPolicySource]:
    """A source of ``bundles`` that checks for a new one once it has loaded the first."""
    app = web.Application()
    app.router.add_get("/bundle.tar.gz", bundles.handle)
    async with TestServer(app) as server:
        source = ApiPolicySource(
            remote_source_url=str(server.make_url("")).rstrip("/"),
            local_clone_path=str(tmp_path / "clone"),
            polling_interval=3600,
            policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
        )
        try:
            yield source
        finally:
            bundles.answers.set()
            # Again and again: a poll that outlives one cancel would keep a failed test's loop open.
            while source._checking is not None and not source._checking.done():
                source._checking.cancel()
                await asyncio.sleep(0.05)


class _HeldWork:
    """``work``, held when it starts until ``go_on`` is called.

    ``started`` is set on the event loop, which is free only when the work is
    not on it. ``was_let_go`` says whether ``go_on`` came in a moment.
    """

    def __init__(self, work: Callable[..., Any]) -> None:
        self._work = work
        self._loop = asyncio.get_running_loop()
        self._let_go = threading.Event()
        self.started = asyncio.Event()
        self.was_let_go = False
        self.error: Exception | None = None

    def __call__(self, *args: object, **kwargs: object) -> object:
        self._loop.call_soon_threadsafe(self.started.set)
        self.was_let_go = self._let_go.wait(MOMENT)
        if self.error is not None:
            raise self.error
        return self._work(*args, **kwargs)

    def go_on(self) -> None:
        self._let_go.set()


def _served_package(tmp_path: Path) -> str:
    """The package of the policy in the repo's last commit, which the server serves."""
    with Repo(tmp_path / "clone") as repo:
        return str(repo.git.show("HEAD:policy.rego"))


def _record_updates(source: ApiPolicySource) -> list[tuple[str, str]]:
    """The policy before and after each update that the source tells the clients of."""
    updates: list[tuple[str, str]] = []

    def policy_in(commit: Commit) -> str:
        return str(commit.repo.git.show(f"{commit.hexsha}:policy.rego"))

    async def on_new_policy(old: Commit, new: Commit) -> None:
        updates.append((policy_in(old), policy_in(new)))

    source.add_on_new_policy_callback(on_new_policy)
    return updates


def _names_in(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


async def _ends(task: asyncio.Task[None]) -> bool:
    """Whether ``task`` ends in a moment; wait_for would cancel it, and so hide that it does not."""
    done, _ = await asyncio.wait({task}, timeout=MOMENT)
    return bool(done)


@pytest.mark.asyncio
async def test_a_stop_during_a_download_ends_the_source(tmp_path: Path) -> None:
    """Mutation: retried as a failed download, the cancelled poll goes on, and the stop waits."""
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.run()
        bundles.asked.clear()
        bundles.answers.clear()
        await asyncio.wait_for(bundles.asked.wait(), MOMENT)

        stop = asyncio.create_task(source.stop())

        assert await _ends(stop)
        assert not bundles.answers.is_set()


@pytest.mark.asyncio
async def test_the_event_loop_is_free_while_the_first_bundle_is_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: unpacked on the event loop, the bundle holds up what would let it go on."""
    async with _source(_BundleServer(), tmp_path) as source:
        held = _HeldWork(source.tar_to_git.extract_bundle_tar)
        monkeypatch.setattr(source.tar_to_git, "extract_bundle_tar", held)

        load = asyncio.create_task(source.get_initial_policy_state_from_remote())
        await held.started.wait()
        held.go_on()
        await load

    assert held.was_let_go
    assert _served_package(tmp_path) == "package v1"


@pytest.mark.asyncio
@pytest.mark.parametrize("work", ["hash", "unpacking"])
async def test_the_event_loop_is_free_while_an_update_is_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, work: str
) -> None:
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.get_initial_policy_state_from_remote()
        bundles.bundle = _bundle("v2")
        owner, name = (
            (api_policy_source, "hash_file")
            if work == "hash"
            else (source.tar_to_git, "extract_bundle_tar")
        )
        held = _HeldWork(getattr(owner, name))
        monkeypatch.setattr(owner, name, held)

        check = asyncio.create_task(source.check_for_changes())
        await held.started.wait()
        held.go_on()
        await check

    assert held.was_let_go
    assert _served_package(tmp_path) == "package v2"


@pytest.mark.asyncio
async def test_a_check_waits_for_the_update_a_cancelled_check_left_in_its_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread goes on when its check is cancelled, and both use the same files.

    Mutation: without the wait for the thread, the next check downloads its
    bundle over the one that is being unpacked.
    """
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.get_initial_policy_state_from_remote()
        bundles.bundle = _bundle("v2")
        held = _HeldWork(source.tar_to_git.extract_bundle_tar)
        with monkeypatch.context() as patch:
            patch.setattr(source.tar_to_git, "extract_bundle_tar", held)
            cancelled = asyncio.create_task(source.check_for_changes())
            await held.started.wait()
        bundles.asked.clear()
        bundles.bundle = _bundle("v3")

        # Twice: the second cancel comes while the first one waits for the thread.
        for _ in range(2):
            cancelled.cancel()
            await asyncio.sleep(0)  # the cancel reaches the check
        later = asyncio.create_task(source.check_for_changes())

        def waits_or_asks() -> bool:
            return later.done() or bundles.asked.is_set() or bool(source._update_lock._waiters)

        # It waits for the cancelled check, or, with nothing to make it wait, asks for its bundle.
        async with asyncio.timeout(MOMENT):
            while not waits_or_asks():  # noqa: ASYNC110  # no event says that it waits
                await asyncio.sleep(0)
        asked_while_held = bundles.asked.is_set()
        held.go_on()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        served_after_the_cancelled_check = _served_package(tmp_path)
        await later

    assert not asked_while_held
    assert served_after_the_cancelled_check == "package v2"
    assert _served_package(tmp_path) == "package v3"


@pytest.mark.asyncio
async def test_a_stop_waits_for_the_commit_under_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.run()
        bundles.bundle = _bundle("v2")
        held = _HeldWork(source.tar_to_git.extract_bundle_tar)
        monkeypatch.setattr(source.tar_to_git, "extract_bundle_tar", held)
        await held.started.wait()

        stop = asyncio.create_task(source.stop())
        await loop_turns()
        stopped_while_held = stop.done()
        held.go_on()

        assert await _ends(stop)
        assert not stopped_while_held
        assert _served_package(tmp_path) == "package v2"
        # the folder it was unpacked in is gone
        assert _names_in(tmp_path) == ["bundle.tar.gz", "clone"]


@pytest.mark.asyncio
async def test_a_bundle_a_cancelled_check_did_not_apply_is_applied_by_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: with the cancelled check's hash kept, the next check finds no new bundle."""
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.get_initial_policy_state_from_remote()
        bundles.bundle = _bundle("v2")
        held = _HeldWork(source.tar_to_git.extract_bundle_tar)
        held.error = OSError("no space left")
        with monkeypatch.context() as patch:
            patch.setattr(source.tar_to_git, "extract_bundle_tar", held)
            cancelled = asyncio.create_task(source.check_for_changes())
            await held.started.wait()
            cancelled.cancel()
            held.go_on()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
        assert _served_package(tmp_path) == "package v1"

        await source.check_for_changes()

    assert _served_package(tmp_path) == "package v2"


@pytest.mark.asyncio
async def test_the_next_leader_tells_of_a_commit_that_a_stop_left_untold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clients of the other workers stay connected when the leader stops."""
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        updates = _record_updates(source)
        await source.run()
        bundles.bundle = _bundle("v2")
        held = _HeldWork(source.tar_to_git.extract_bundle_tar)
        monkeypatch.setattr(source.tar_to_git, "extract_bundle_tar", held)
        await held.started.wait()
        stop = asyncio.create_task(source.stop())
        await loop_turns()
        held.go_on()
        assert await _ends(stop)
        assert _served_package(tmp_path) == "package v2"
        assert updates == []

    async with _source(bundles, tmp_path) as next_leader:
        updates = _record_updates(next_leader)
        await next_leader.get_initial_policy_state_from_remote()
        await next_leader.check_for_changes()

    assert updates == [("package v1", "package v2")]


@pytest.mark.asyncio
async def test_a_leaders_first_load_tells_of_what_changed_since_the_one_before_it(
    tmp_path: Path,
) -> None:
    bundles = _BundleServer()
    for package, told in [
        ("v1", []),  # the first policy there is
        ("v1", []),
        ("v2", [("package v1", "package v2")]),
        ("v2", []),
    ]:
        bundles.bundle = _bundle(package)
        async with _source(bundles, tmp_path) as source:
            updates = _record_updates(source)
            await source.get_initial_policy_state_from_remote()
            assert updates == told


@pytest.mark.asyncio
async def test_a_leader_tells_of_a_new_bundle_for_a_repo_of_an_earlier_release(
    tmp_path: Path,
) -> None:
    """That repo does not say which commit the clients were told of last."""
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.get_initial_policy_state_from_remote()
    with Repo(tmp_path / "clone") as repo:
        repo.git.update_ref("-d", "refs/opal/announced")
    bundles.bundle = _bundle("v2")

    async with _source(bundles, tmp_path) as source:
        updates = _record_updates(source)
        await source.get_initial_policy_state_from_remote()

    assert updates == [("package v1", "package v2")]


@pytest.mark.asyncio
async def test_a_first_load_that_could_not_tell_the_clients_leaves_it_to_the_next_check(
    tmp_path: Path,
) -> None:
    """Mutation: an error out of the first load stops the worker (PolicyWatcherTask)."""
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.get_initial_policy_state_from_remote()
    bundles.bundle = _bundle("v2")
    failures = [ConnectionError("the publisher is gone")]

    async def fail_once(_old: Commit, _new: Commit) -> None:
        if failures:
            raise failures.pop()

    async with _source(bundles, tmp_path) as source:
        source.add_on_new_policy_callback(fail_once)
        await source.get_initial_policy_state_from_remote()
        updates = _record_updates(source)
        await source.check_for_changes()
        await source.check_for_changes()

    assert updates == [("package v1", "package v2")]


@pytest.mark.asyncio
async def test_a_check_that_cannot_write_down_what_it_told_tells_it_once(tmp_path: Path) -> None:
    """Mutation: an error for the ref that was not written fails the check, and each one after."""
    bundles = _BundleServer()
    warnings: list[str] = []
    sink = logger.add(lambda message: warnings.append(message.record["message"]), level="WARNING")
    try:
        async with _source(bundles, tmp_path) as source:
            updates = _record_updates(source)
            await source.get_initial_policy_state_from_remote()
            (tmp_path / "clone/.git/refs/opal/announced.lock").touch()
            bundles.bundle = _bundle("v2")
            await source.check_for_changes()
            await source.check_for_changes()
    finally:
        logger.remove(sink)

    assert updates == [("package v1", "package v2")]
    [warning] = warnings
    assert "refs/opal/announced" in warning
