"""A data fetch that is slow, or hangs, holds back no later update of the same data for long.

Updates of one path, or of a path and one under it, are fetched and saved one after the other. A
source that did not answer held back all of them until its fetch timed out. Now a fetch gives up
its turn after half a second, and the later updates go ahead of it.

So two fetches of the same data can be under way at once, and either may have the newer data. The
policy store must not show it: it never has an older value after a newer one, and an update is
reported as saved only once the store has its data, or newer data.
"""

import asyncio
import gc
import random
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable
from copy import deepcopy
from typing import Any, override
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from opal_client.config import opal_client_config
from opal_client.data import updater
from opal_client.tests.data_entry_keeps_retrying_test import (
    ALICE,
    LOG,
    STUCK,
    USERS,
    _Client,
    _config_entry,
    _entry,
    _loud,
    _patch,
    _put,
    _retry_after,
    _saved,
    _Sources,
    _until,
)
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.events import FetcherConfig
from opal_common.schemas.data import DataUpdateReport, JsonableValue
from opal_common.schemas.store import JSONPatchAction
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import capture_logs

BOB = "https://data.example/bob"
#: how long a fetch may take before later ones go ahead, in most of these tests: only a test that
#: moves the clock on makes a fetch slow, and never a slow machine
PATIENCE = 60


class _Fetch:
    """A fetch that waits for the test to answer it."""

    def __init__(self, url: str, validators: CacheValidators | None) -> None:
        self.url = url
        self.validators = validators
        self.answered = asyncio.get_running_loop().create_future()

    def answer(self, data: JsonableValue | ValidatedData | NotModified) -> None:
        self.answered.set_result(deepcopy(data))

    def fail(self) -> None:
        self.answered.set_exception(OSError("down"))


class _HeldSources(_Sources):
    """Answers at once for a url in ``documents``. Each fetch of another one waits for the test."""

    def __init__(self) -> None:
        super().__init__()
        self.fetches: list[_Fetch] = []
        self.are_down = False
        self._begun: defaultdict[str, asyncio.Queue[_Fetch]] = defaultdict(asyncio.Queue)

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        if url is None or data is not None or url in self.documents:
            return await super().handle_url(url, config, data, validators=validators)
        if self.are_down:
            raise ConnectionRefusedError
        fetch = _Fetch(url, validators)
        self.fetches.append(fetch)
        self._begun[url].put_nowait(fetch)
        return await fetch.answered

    async def begun(self, url: str) -> _Fetch:
        """The next fetch of ``url``, once it began."""
        async with asyncio.timeout(STUCK):
            return await self._begun[url].get()

    def under_way(self) -> list[_Fetch]:
        return [fetch for fetch in self.fetches if not fetch.answered.done()]


class _HeldClient(_Client):
    """A data updater whose fetches the test answers."""

    sources: _HeldSources

    def __init__(self) -> None:
        super().__init__(_HeldSources())


@pytest_asyncio.fixture
async def client() -> AsyncIterator[_HeldClient]:
    stand_in = _HeldClient()
    try:
        yield stand_in
    finally:
        # so that the updates that still wait for their turn end before the stop cancels them
        stand_in.sources.are_down = True
        for fetch in stand_in.sources.under_way():
            fetch.fail()
        stand_in.store.release.set()
        async with asyncio.timeout(STUCK):
            await stand_in.updater.stop()


@pytest_asyncio.fixture
async def clock() -> LoopClock:
    return LoopClock()


@pytest.fixture
def patience(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updater, "_SLOW_FETCH_SECONDS", PATIENCE)


def _users(**versions: int) -> dict[str, Any]:
    """The users, each with a version that grows with each change."""
    return {name: {"version": version} for name, version in versions.items()}


def _at(path: str, version: int) -> dict[str, Any]:
    """What a source has for ``path``, which is alice's or the one of all users."""
    users = _users(alice=version)
    return users if path == "/users" else users["alice"]


def _versions(history: Iterable[dict[str, Any]], name: str = "alice") -> list[int]:
    """The version of a user after each write that left the store with one."""
    users = [document.get("users", {}) for document in history]
    return [document[name]["version"] for document in users if name in document]


@pytest.mark.asyncio
async def test_later_updates_are_saved_within_a_second_while_a_fetch_hangs(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Before, the update of all users, and each one after it, waited for alice's source."""
    hanging = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    client.sources.documents = {USERS: _users(alice=2, bob=1), BOB: {"version": 2}}
    of_all = await client.send(_entry(USERS, "/users"))
    of_bob = await client.send(_entry(BOB, "/users/bob"))

    clock.advance(1)

    assert _saved(await client.first_report(of_all)) == [True]
    assert _saved(await client.first_report(of_bob)) == [True]
    assert client.store.document == {"users": _users(alice=2, bob=2)}
    assert not fetch.answered.done()
    assert hanging not in [report.update_id for report in client.reports]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("fails", [False, True], ids=["answers", "fails"])
async def test_a_fetch_that_ends_after_newer_data_was_saved_changes_nothing(
    client: _HeldClient, clock: LoopClock, *, fails: bool
) -> None:
    """The newer data replaces its own, so the store is as if that had been saved in its turn."""
    hanging = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    await client.update(_put("/users/alice", {"version": 2}))
    client.sources.documents[USERS] = _users(alice=3, bob=1)
    await client.update(_entry(USERS, "/users"))

    if fails:
        fetch.fail()
    else:
        fetch.answer({"version": 1})

    assert _saved(await client.first_report(hanging)) == [True]
    assert client.store.history == [
        {"users": _users(alice=2)},
        {"users": _users(alice=3, bob=1)},
    ]
    assert client.has_no_retry_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_document_that_comes_late_has_the_newer_data_put_into_it(
    client: _HeldClient, clock: LoopClock
) -> None:
    hanging = await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    await client.update(_put("/users/alice", {"version": 2}))

    fetch.answer(_users(alice=1, bob=1))

    assert _saved(await client.first_report(hanging)) == [True]
    assert client.store.history == [
        {"users": _users(alice=2)},
        {"users": _users(alice=2, bob=1)},
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("url", ["", ALICE], ids=["inline", "from a url"])
async def test_a_patch_waits_for_the_first_fetch_of_the_document_it_changes(
    client: _HeldClient, clock: LoopClock, *, url: str
) -> None:
    """At a start the store has nothing to patch until that slow fetch ends.

    The update of another path takes the last slot meanwhile.
    """
    client.updater._max_concurrent_data_updates = 4
    client.updater._make_slots()
    patch = _patch("/users", ("/alice/version", 2))
    if url:
        client.sources.documents[url] = [{"op": "add", "path": "/alice/version", "value": 2}]
        patch = _entry(url, "/users", "PATCH")
    document = await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    with capture_logs() as logs:
        patched = await client.send(patch)
        await _until(lambda: client.store.refused == 1)
        for path in ("/roles", "/teams"):
            await client.send(_entry(BOB, path))
            await client.sources.begun(BOB)
        groups = await client.send(_put("/groups", {}))
        await client.first_report(groups)
        assert [report.update_id for report in client.reports] == [groups]

        fetch.answer(_users(alice=1))

        assert _saved(await client.first_report(patched)) == [True]
    assert _saved(await client.first_report(document)) == [True]
    assert client.store.document == {"users": _users(alice=2), "groups": {}}
    assert len(client.reports) == 3
    assert client.store.transactions == [True, True, True]
    assert not _loud(logs)


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_goes_ahead_of_a_hanging_fetch_of_a_document_that_is_there(
    client: _HeldClient, clock: LoopClock
) -> None:
    await client.update(_put("/users", _users(alice=1)))
    hanging = await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)

    assert _saved(await client.update(_patch("/users", ("/alice/version", 2)))) == [True]
    assert client.store.document == {"users": _users(alice=2)}

    fetch.answer(_users(alice=1, bob=1))
    assert _saved(await client.first_report(hanging)) == [True]
    assert _versions(client.store.history) == [1, 2, 2]
    assert client.store.document == {"users": _users(alice=2, bob=1)}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_is_saved_once_any_older_update_brought_its_document(
    client: _HeldClient, clock: LoopClock
) -> None:
    """The first of the two hangs, and need not end for the patch to be saved."""
    await client.send(_entry(USERS, "/users"))
    hanging = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    patched = await client.send(_patch("/users", ("/alice/version", 2)))
    await _until(lambda: client.store.refused == 1)

    fetch.answer({"version": 1})

    assert _saved(await client.first_report(patched)) == [True]
    assert not hanging.answered.done()
    assert _versions(client.store.history) == [1, 2]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_that_waits_is_replaced_by_newer_data(
    client: _HeldClient, clock: LoopClock
) -> None:
    await client.send(_entry(USERS, "/users"))
    hanging = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    patched = await client.send(_patch("/users", ("/alice/version", 2)))
    await _until(lambda: client.store.refused == 1)

    await client.update(_put("/users/alice", {"version": 3}))

    assert _saved(await client.first_report(patched)) == [True]
    assert not hanging.answered.done()
    assert client.store.document == {"users": _users(alice=3)}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_is_late_when_the_document_it_waited_for_is(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a patch is whose document failed before it came: both are saved, one after the other."""
    _retry_after(monkeypatch, 0.002)
    await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    patched = await client.send(_patch("/users", ("/alice/version", 2)))
    await _until(lambda: client.store.refused == 1)

    fetch.fail()
    assert _saved(await client.first_report(patched)) == [False]
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    await _until(lambda: len(client.reports) == 4)

    assert client.reports[-1].update_id == patched
    assert _saved(client.reports[-1]) == [True]
    assert _versions(client.store.history) == [1, 2]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_later_patches_wait_for_one_that_waits_for_its_document(
    client: _HeldClient, clock: LoopClock
) -> None:
    await client.send(_entry(LOG, "/log"))
    fetch = await client.sources.begun(LOG)
    clock.advance(PATIENCE)
    for number in range(2, 5):
        last = await client.send(_patch("/log", ("/-", number)))
    await _until(lambda: client.store.refused == 1)

    fetch.answer([1])

    assert _saved(await client.first_report(last)) == [True]
    assert client.store.document == {"log": [1, 2, 3, 4]}
    assert client.store.refused == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_of_several_root_keys_is_written_once(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each key is a write of its own, and the store has a part of them when it refuses one.

    To write the patch again would add the item to the log twice.
    """
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    await client.update(_put("/log", [1]))
    await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    patch = {
        "log": [{"op": "add", "path": "/-", "value": 2}],
        "users": [{"op": "add", "path": "/alice/version", "value": 2}],
    }
    patched = await client.send(
        _put("/", patch).model_copy(update={"save_method": "PATCH"}),
    )
    await loop_turns()
    fetch.answer(_users(alice=1))

    assert _saved(await client.first_report(patched)) == [True]
    assert client.store.document == {"log": [1, 2], "users": _users(alice=2)}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_that_waits_for_its_document_is_tried_once_for_now(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store would try it again after a while, and the document could not be saved until then.

    Once no older update is under way, the store may do so: a data file may bring the document.
    """
    attempts: list[bool] = []
    patch_policy_data = client.store.patch_policy_data

    async def patch(
        policy_data: list[JSONPatchAction],
        path: str = "",
        transaction_id: str | None = None,
        *,
        data_may_come: bool = True,
    ) -> None:
        attempts.append(data_may_come)
        await patch_policy_data(policy_data, path, transaction_id)

    monkeypatch.setattr(client.store, "patch_policy_data", patch)
    await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    patched = await client.send(_patch("/users", ("/alice/version", 2)))
    await _until(lambda: client.store.refused == 1)
    fetch.answer(_users(alice=1))

    assert _saved(await client.first_report(patched)) == [True]
    assert attempts == [False, True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("while_written", [False, True], ids=["after", "during the last write"])
async def test_quick_changes_of_one_object_show_no_older_value_of_a_slow_fetch(
    client: _HeldClient, clock: LoopClock, *, while_written: bool
) -> None:
    """The slow answer waits for a write under way, and looks again at what is newer after it."""
    slow = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, "/users/alice"))
    (await client.sources.begun(ALICE)).answer({"version": 2})
    await client.first_report(second)
    if while_written:
        client.store.held_path = "/users/alice"
    third = await client.send(_entry(ALICE, "/users/alice"))
    (await client.sources.begun(ALICE)).answer({"version": 3})
    if while_written:
        async with asyncio.timeout(STUCK):
            await client.store.holding.wait()
    else:
        await client.first_report(third)

    fetch.answer({"version": 1})
    await loop_turns()
    client.store.release.set()

    assert _saved(await client.first_report(slow)) == [True]
    assert _saved(await client.first_report(third)) == [True]
    assert _versions(client.store.history) == [2, 3]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("again_fails", [False, True], ids=["", "the second fetch fails"])
@pytest.mark.parametrize(
    ("older", "newer"),
    [("/users/alice", "/users/alice"), ("/users", "/users/alice"), ("/users/alice", "/users")],
)
async def test_data_that_may_be_older_than_what_was_saved_meanwhile_is_fetched_again(
    client: _HeldClient,
    clock: LoopClock,
    monkeypatch: pytest.MonkeyPatch,
    older: str,
    newer: str,
    *,
    again_fails: bool,
) -> None:
    """The source answered the later fetch first, and changed before it answered the other one.

    The answer to the later fetch comes last. The later update is not reported before its data
    was saved, which takes a second fetch.
    """
    _retry_after(monkeypatch, 0.002)
    first = await client.send(_entry(BOB, older))
    slow = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, newer))
    fetch = await client.sources.begun(ALICE)
    slow.answer(_at(older, 2))
    assert _saved(await client.first_report(first)) == [True]

    fetch.answer(_at(newer, 1))
    again = await client.sources.begun(ALICE)
    await loop_turns()
    assert [report.update_id for report in client.reports] == [first]
    if again_fails:
        again.fail()
        assert _saved(await client.first_report(second)) == [False]
        again = await client.sources.begun(ALICE)
    again.answer(_at(newer, 3))
    await _until(lambda: _saved(client.reports[-1]) == [True] and len(client.reports) > 1)

    assert client.reports[-1].update_id == second
    assert len(client.reports) == (3 if again_fails else 2)
    assert _versions(client.store.history) == [2, 3]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_write_whose_answer_was_lost_counts_as_newer_data_too(
    client: _HeldClient, clock: LoopClock
) -> None:
    """The store took it, though the client cannot know."""
    first = await client.send(_entry(BOB, "/users/alice"))
    slow = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    client.store.lost_answer = aiohttp.ServerDisconnectedError()
    slow.answer({"version": 2})
    assert _saved(await client.first_report(first)) == [False]

    fetch.answer({"version": 1})
    (await client.sources.begun(ALICE)).answer({"version": 3})

    assert _saved(await client.first_report(second)) == [True]
    assert _versions(client.store.history) == [2, 3]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_the_very_data_that_was_saved_meanwhile_is_not_fetched_again(
    client: _HeldClient, clock: LoopClock
) -> None:
    """A burst of updates of one path, whose source is slow, does not ask it twice for each."""
    first = await client.send(_entry(ALICE, "/users/alice"))
    slow = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    slow.answer({"version": 2})
    await client.first_report(first)

    fetch.answer({"version": 2})

    assert _saved(await client.first_report(second)) == [True]
    assert len(client.sources.fetches) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_equal_data_of_another_path_does_not_count_as_the_very_data(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Alice was added with no data, and there were no users before: both are empty objects."""
    await client.send(_entry(ALICE, "/users/alice"))
    slow = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    of_all = await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    slow.answer({})
    await _until(lambda: len(client.reports) == 1)

    fetch.answer({})
    (await client.sources.begun(USERS)).answer({"alice": {}})

    assert _saved(await client.first_report(of_all)) == [True]
    assert client.store.history == [{"users": {"alice": {}}}] * 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_data_that_was_saved_with_newer_data_in_it_does_not_count_as_the_very_data(
    client: _HeldClient, clock: LoopClock
) -> None:
    """The first and the last update of all users bring the same, from before alice changed."""
    await client.send(_entry(USERS, "/users"))
    slow = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    await client.send(_entry(ALICE, "/users/alice"))
    of_alice = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    last = await client.send(_entry(USERS, "/users"))
    fetch = await client.sources.begun(USERS)
    of_alice.answer({"version": 2})
    await _until(lambda: len(client.reports) == 1)
    slow.answer(_users(alice=1))
    await _until(lambda: len(client.reports) == 2)

    fetch.answer(_users(alice=1))
    (await client.sources.begun(USERS)).answer(_users(alice=3))

    assert _saved(await client.first_report(last)) == [True]
    assert _versions(client.store.history) == [2, 2, 3]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("is_patch", [False, True], ids=["a document", "a patch"])
async def test_a_retry_that_brings_data_that_may_be_older_is_made_again_at_once(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch, *, is_patch: bool
) -> None:
    """The source answers, so there is nothing to wait for: the next retry is an hour away."""

    def alice(version: int) -> JsonableValue:
        user = {"version": version}
        return [{"op": "add", "path": "/alice", "value": user}] if is_patch else user

    entry = _entry(ALICE, "/users", "PATCH") if is_patch else _entry(ALICE, "/users/alice")
    _retry_after(monkeypatch, 0.002)
    await client.send(_entry(BOB, "/users/alice"))
    slow = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    failed = await client.send(entry)
    (await client.sources.begun(ALICE)).fail()
    assert _saved(await client.first_report(failed)) == [False]
    retry = await client.sources.begun(ALICE)
    _retry_after(monkeypatch, 3600)
    slow.answer({"version": 2})
    await _until(lambda: len(client.store.history) == 1)

    retry.answer(alice(1))
    (await client.sources.begun(ALICE)).answer(alice(3))
    await _until(lambda: len(client.reports) == 3)

    assert client.reports[-1].update_id == failed
    assert _saved(client.reports[-1]) == [True]
    assert _versions(client.store.history) == [2, 3]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_not_modified_answer_is_not_trusted_once_newer_data_was_saved(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Bob was saved after the fetch began, so the store has more than what was not modified."""
    client.store.get_instance_id = AsyncMock(return_value="opa-1")
    validators = CacheValidators(etag='"v1"')
    users = ValidatedData(data=_users(alice=1), validators=validators)
    entry = _entry(USERS, "/users").model_copy(update={"config": {"conditional_requests": True}})
    first = await client.send(entry)
    (await client.sources.begun(USERS)).answer(users)
    await client.first_report(first)
    second = await client.send(entry)
    conditional = await client.sources.begun(USERS)
    assert conditional.validators == validators
    clock.advance(PATIENCE)
    await client.update(_put("/users/bob", {"version": 1}))

    conditional.answer(NotModified(validators=validators))
    in_full = await client.sources.begun(USERS)
    in_full.answer(users)

    assert in_full.validators is None
    assert _saved(await client.first_report(second)) == [True]
    assert client.store.document == {"users": _users(alice=1, bob=1)}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_load_that_was_replaced_while_it_waited_to_be_saved_is_not_saved(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Its slow answer waits for a newer write, and a newer configuration is loaded meanwhile."""
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    fetch = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    client.store.held_path = "/users/alice"
    await client.send(_put("/users/alice", {"version": 2}))
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()
    fetch.answer(_users(alice=1, bob=1))
    await loop_turns()

    client.serve(_config_entry("", "/groups", data={}))
    await client.updater.get_base_policy_data()
    client.store.release.set()
    await _until(lambda: len(client.reports) == 3)

    assert client.store.document == {"users": _users(alice=2), "groups": {}}
    [of_the_old_load] = [
        report for report in client.reports if report.reports[0].entry.url == USERS
    ]
    assert _saved(of_the_old_load) == [False]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_retry_and_a_first_attempt_do_not_wait_for_each_other(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one slot: the retry would hold the path's lock, and the other one the slot."""
    client.updater._max_concurrent_data_updates = 1
    client.updater._make_slots()
    _retry_after(monkeypatch, 0.002)
    failed = await client.send(_entry(USERS, "/users"))
    (await client.sources.begun(USERS)).fail()
    await client.first_report(failed)
    retry = await client.sources.begun(USERS)
    newer = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)

    retry.answer(_users(alice=1, bob=1))
    await loop_turns()
    fetch.answer({"version": 2})

    assert _saved(await client.first_report(newer)) == [True]
    await _until(client.has_no_retry_left)
    assert client.store.history == [
        {"users": _users(alice=2)},
        {"users": _users(alice=2, bob=1)},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("paths", "most"), [(1, 3), (2, 4), (3, 3), (5, 5)])
async def test_sources_that_hang_leave_slots_and_workers_for_other_paths(
    client: _HeldClient, clock: LoopClock, *, paths: int, most: int
) -> None:
    """There are ten slots and six workers, and a fetch times out after ten seconds by default.

    A path takes one of each while its source hangs. The later updates that go ahead take more,
    and would soon have them all.
    """
    for _ in range(12):
        for path in range(paths):
            await client.send(_entry(f"https://data.example/{path}", f"/hangs/{path}"))
    await loop_turns()
    for _ in range(9):
        clock.advance(1)
        await loop_turns()

    assert len(client.sources.under_way()) == most
    assert _saved(await client.update(_put("/groups", {}))) == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slots", "workers", "most"), [(3, 6, 1), (4, 6, 2), (0, 3, 1), (0, 4, 2), (0, 6, 3)]
)
async def test_a_path_whose_source_hangs_leaves_two_of_few_slots_or_workers(
    client: _HeldClient,
    clock: LoopClock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    slots: int,
    workers: int,
    most: int,
) -> None:
    """Of less than four, it takes only one, as before."""
    monkeypatch.setattr(opal_common_config, "FETCHING_WORKER_COUNT", workers)
    client.updater._max_concurrent_data_updates = slots
    client.updater._make_slots()
    for _ in range(6):
        await client.send(_entry(ALICE, "/users/alice"))
    await loop_turns()
    for _ in range(5):
        clock.advance(1)
        await loop_turns()

    assert len(client.sources.under_way()) == most


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_later_updates_pass_a_slow_fetch_once_few_others_are_under_way(
    client: _HeldClient, clock: LoopClock
) -> None:
    await client.send(_entry(ALICE, "/users/alice"))
    hanging = await client.sources.begun(ALICE)
    for url in (USERS, BOB):
        await client.send(_entry(url, f"/{url.rpartition('/')[2]}-copy"))
        other = await client.sources.begun(url)
    clock.advance(PATIENCE)
    newer = await client.send(_put("/users/alice", {"version": 2}))
    await loop_turns()
    assert not client.reports

    other.answer({})

    assert _saved(await client.first_report(newer)) == [True]
    assert not hanging.answered.done()


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_stop_ends_a_fetch_that_hangs(client: _HeldClient, clock: LoopClock) -> None:
    await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    await client.update(_put("/users/alice", {"version": 2}))

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    clock.advance(5)
    async with asyncio.timeout(STUCK):
        await stopping

    assert fetch.answered.cancelled()
    assert _versions(client.store.history) == [2]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_stop_as_a_fetch_fails_leaves_no_error_behind(client: _HeldClient) -> None:
    """The log would have an error that nobody took from its task, once that is forgotten."""
    unhandled: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, what: unhandled.append(what))
    await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)

    async def cancel_as_it_fails() -> None:
        [update] = client.updater._tasks._tasks
        [task] = client.updater._fetches
        task.add_done_callback(lambda _: update.cancel())
        fetch.fail()
        await asyncio.wait({update})
        assert update.cancelled()

    await cancel_as_it_fails()
    gc.collect()

    assert not unhandled


@pytest.mark.asyncio
async def test_a_key_that_the_source_added_before_a_retry_undoes_no_newer_data(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document for the root that is saved key by key failed when it had no bob yet."""
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    _retry_after(monkeypatch, 0.002)
    client.store.error = aiohttp.ClientConnectionError()
    failed = await client.send(_entry(USERS, "/"))
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    assert _saved(await client.first_report(failed)) == [False]
    client.store.error = None
    retry = await client.sources.begun(USERS)
    await client.update(_put("/bob", {"version": 2}))

    retry.answer(_users(alice=1, bob=1))
    await _until(client.has_no_retry_left)

    assert client.store.document == _users(alice=1, bob=2)
    assert all(document["bob"] == {"version": 2} for document in client.store.history)


class _World:
    """Users that change, and a source that reads and answers the fetches of them in any order."""

    names = ("alice", "bob")

    def __init__(self, seed: int, client: _HeldClient, clock: LoopClock) -> None:
        self._random = random.Random(seed)  # noqa: S311  # an order to repeat, not cryptography
        self._client = client
        self._clock = clock
        self._users: dict[str, int] = dict.fromkeys(self.names, 0)
        self._read: dict[_Fetch, dict[str, Any]] = {}
        # who changed before each update was sent, and to which version
        self.sent: dict[str, tuple[str, int]] = {}

    async def step(self) -> None:
        fetches = self._client.sources.under_way()
        roll = self._random.random()
        if roll < 0.3 or not fetches:
            await self._change()
        elif roll < 0.5:
            fetch = self._random.choice(fetches)
            self._read.setdefault(fetch, self._document(fetch.url))
        elif roll < 0.75:
            self.end(self._random.choice(fetches), fails=self._random.random() < 0.15)
        else:
            self._clock.advance(PATIENCE)
        await loop_turns()

    async def _change(self) -> None:
        """Changes a user, and sends an update of that one, or of all of them."""
        name = self._random.choice(self.names)
        self._users[name] += 1
        path = self._random.choice(["/users", f"/users/{name}"])
        update_id = await self._client.send(_entry(f"https://data.example{path}", path))
        self.sent[update_id] = name, self._users[name]

    def end(self, fetch: _Fetch, *, fails: bool = False) -> None:
        if fails:
            fetch.fail()
        else:
            fetch.answer(self._read.get(fetch, self._document(fetch.url)))

    def _document(self, url: str) -> dict[str, Any]:
        users = _users(**self._users)
        return users.get(url.rpartition("/")[2], users)

    async def settle(self) -> None:
        """Answers all that is asked, until every update is saved."""
        async with asyncio.timeout(None) as stuck:
            while self._client.sources.under_way() or not self._client.has_no_retry_left():
                for fetch in self._client.sources.under_way():
                    self.end(fetch)
                self._clock.advance(PATIENCE)
                stuck.reschedule(asyncio.get_running_loop().time() + STUCK)
                await loop_turns()

    @property
    def document(self) -> dict[str, Any]:
        return {"users": _users(**{name: v for name, v in self._users.items() if v})}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("seed", range(40))
async def test_in_whatever_order_a_source_answers_no_older_value_follows_a_newer_one(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Some fetches fail, and some writes, so that late entries are among them.

    An update is sent once its user changed, so the store has that version, or a newer one, when
    the update is reported as saved.
    """
    world = _World(seed, client, clock)
    client.store.flaky = random.Random(seed + 1000)  # noqa: S311  # what fails, not cryptography
    problems: list[str] = []
    report = client.updater.callbacks_reporter.report_update_results

    async def check_report(whole: DataUpdateReport, **_callbacks: object) -> None:
        name, version = world.sent[whole.update_id or ""]
        if _saved(whole) == [True]:
            has = _versions([client.store.document], name)
            if not has or has[0] < version:
                problems.append(f"{whole.update_id} saved {name} {version}: the store has {has}")
        await report(whole)

    monkeypatch.setattr(client.updater.callbacks_reporter, "report_update_results", check_report)
    for _ in range(80):
        await world.step()
    client.store.flaky = None
    await world.settle()

    for name in world.names:
        versions = _versions(client.store.history, name)
        if versions != sorted(versions):
            problems.append(f"{name} went through the versions {versions}")
    assert not problems, f"seed {seed}: {problems}"
    assert {report.update_id for report in client.reports} == world.sent.keys(), f"seed {seed}"
    # a user that never changed may be there too, once all users were saved
    users = client.store.document["users"]
    assert {name: user for name, user in users.items() if user["version"]} == world.document[
        "users"
    ]
