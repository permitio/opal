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
from collections import Counter, defaultdict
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


def _request_key(url: str, config: object) -> tuple[str, str]:
    """What a source knows a request by that ignores whether it is asked for a new answer."""
    settings = config if isinstance(config, dict) else {}
    headers = {**settings.get("headers", {})}
    headers.pop("Cache-Control", None)
    return url, repr({**settings, "headers": headers})


class _Fetch:
    """A fetch that waits for the test to answer it."""

    def __init__(
        self, url: str, config: object = None, validators: CacheValidators | None = None
    ) -> None:
        self.url = url
        self.request = _request_key(url, config)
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
        fetch = _Fetch(url, config, validators)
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


def _assert_each_saved_once(client: _HeldClient, updates: Iterable[str]) -> None:
    """Each of ``updates`` has one report, which says that all of it was saved."""
    assert Counter(report.update_id for report in client.reports) == Counter(updates)
    assert all(_saved(report) == [True] for report in client.reports)


async def _answer_long_before_newer(fetch: _Fetch, data: JsonableValue, clock: LoopClock) -> None:
    """Answers a fetch. The newer ones take longer than its entry waits for them."""
    fetch.answer(data)
    await loop_turns()
    clock.advance(2 * PATIENCE)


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
    await _answer_long_before_newer(slow, _at(older, 2), clock)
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
@pytest.mark.parametrize(
    ("older", "newer", "versions"),
    [
        ("/users/alice", "/users/alice", [2, 3]),
        ("/users", "/users/alice", [2, 2, 3]),
        ("/users/alice", "/users", [2, 3]),
    ],
)
async def test_of_two_fetches_at_once_the_newer_entry_is_saved_first(
    client: _HeldClient, clock: LoopClock, older: str, newer: str, versions: list[int]
) -> None:
    """The source read version 2 for the second update, and 3 for the first, which it answers first.

    It may answer the same request with the same data again, so fetching version 2 again would
    not help. The update of version 3 is still on its way. Each update is reported once, with its
    path, as the store has its version or a newer one.
    """
    first = await client.send(_entry(BOB, older))
    slow = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, newer))
    fetch = await client.sources.begun(ALICE)

    slow.answer(_at(older, 3))
    await loop_turns()
    assert client.store.history == []
    fetch.answer(_at(newer, 2))
    await _until(lambda: len(client.reports) == 2)
    third = await client.send(_entry(ALICE, newer))
    (await client.sources.begun(ALICE)).answer(_at(newer, 3))
    await client.first_report(third)

    assert _versions(client.store.history) == versions
    assert len(client.sources.fetches) == 3
    _assert_each_saved_once(client, [first, second, third])
    paths = {report.update_id: report.reports[0].entry.dst_path for report in client.reports}
    assert paths == {first: older, second: newer, third: newer}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_an_entry_that_is_fetched_again_is_not_saved_over_a_newer_one(
    client: _HeldClient, clock: LoopClock
) -> None:
    """The source answers the same request with the same data again, for both that are."""
    users = _entry(USERS, "/users")
    updates = [await client.send(users)]
    oldest = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    updates.append(await client.send(_entry(BOB, "/users/alice")))
    older = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    updates.append(await client.send(_entry(ALICE, "/users/alice")))
    newer = await client.sources.begun(ALICE)
    await _answer_long_before_newer(oldest, _users(alice=1), clock)
    await client.first_report(updates[0])

    await _answer_long_before_newer(older, {"version": 2}, clock)
    older_again = await client.sources.begun(BOB)
    newer.answer({"version": 3})
    (await client.sources.begun(ALICE)).answer({"version": 3})
    await client.first_report(updates[2])
    older_again.answer({"version": 2})
    await client.first_report(updates[1])

    assert _versions(client.store.history) == [1, 3]
    _assert_each_saved_once(client, updates)


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_data_that_is_here_does_not_wait_long_for_a_newer_fetch(
    client: _HeldClient, clock: LoopClock
) -> None:
    first = await client.send(_entry(BOB, "/users/alice"))
    slow = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, "/users/alice"))
    hanging = await client.sources.begun(ALICE)

    slow.answer({"version": 1})
    await loop_turns()
    assert client.store.history == []
    clock.advance(2 * PATIENCE)

    assert _saved(await client.first_report(first)) == [True]
    assert _versions(client.store.history) == [1]
    hanging.answer({"version": 2})
    (await client.sources.begun(ALICE)).answer({"version": 2})
    assert _saved(await client.first_report(second)) == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_data_that_is_here_is_saved_as_soon_as_the_newer_fetch_fails(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clock stands still from the first answer on."""
    _retry_after(monkeypatch, 3600)
    first = await client.send(_entry(BOB, "/users/alice"))
    slow = await client.sources.begun(BOB)
    clock.advance(PATIENCE)
    second = await client.send(_entry(ALICE, "/users/alice"))
    failing = await client.sources.begun(ALICE)

    slow.answer({"version": 1})
    await loop_turns()
    failing.fail()

    assert _saved(await client.first_report(first)) == [True]
    assert _saved(await client.first_report(second)) == [False]
    assert _versions(client.store.history) == [1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_of_three_fetches_at_once_the_newest_entry_is_saved_first(
    client: _HeldClient, clock: LoopClock
) -> None:
    """No fourth fetch begins before one of them is saved. In a steady stream none would be."""
    updates, fetches = [], []
    for _ in range(3):
        updates.append(await client.send(_entry(ALICE, "/users/alice")))
        fetches.append(await client.sources.begun(ALICE))
        clock.advance(PATIENCE)
    updates.append(await client.send(_entry(ALICE, "/users/alice")))

    fetches[1].answer({"version": 3})
    fetches[0].answer({"version": 4})
    await loop_turns()
    assert client.sources.under_way() == [fetches[2]]
    assert client.store.history == []
    fetches[2].answer({"version": 2})
    (await client.sources.begun(ALICE)).answer({"version": 4})
    await _until(lambda: len(client.reports) == 4)

    assert _versions(client.store.history) == [2, 4]
    _assert_each_saved_once(client, updates)


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_retry_lets_a_newer_entry_that_is_fetched_at_once_be_saved_first(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer entry replaces it, so the update that had failed gets no other report."""
    _retry_after(monkeypatch, 0.002)
    failed = await client.send(_entry(BOB, "/users/alice"))
    (await client.sources.begun(BOB)).fail()
    await client.first_report(failed)
    retry = await client.sources.begun(BOB)
    newer = await client.send(_entry(ALICE, "/users/alice"))
    fetch = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    await loop_turns()

    retry.answer({"version": 3})
    await loop_turns()
    assert client.store.history == []
    fetch.answer({"version": 2})
    await _until(client.has_no_retry_left)
    await client.first_report(newer)

    assert _versions(client.store.history) == [2]
    assert [(report.update_id, _saved(report)) for report in client.reports] == [
        (failed, [False]),
        (newer, [True]),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_retries_that_hang_do_not_keep_later_updates_from_passing_a_slow_fetch(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _retry_after(monkeypatch, 0.002)
    for url in (BOB, USERS):
        failed = await client.send(_entry(url, "/users/alice"))
        (await client.sources.begun(url)).fail()
        await client.first_report(failed)
        await client.sources.begun(url)
    await client.send(_entry(ALICE, "/users/alice"))
    await client.sources.begun(ALICE)
    clock.advance(PATIENCE)

    last = await client.send(_entry(ALICE, "/users/alice"))
    (await client.sources.begun(ALICE)).answer({"version": 1})

    assert _saved(await client.first_report(last)) == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_late_patch_does_not_wait_for_a_newer_patch(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are saved in the order they came. The clock stands still."""
    _retry_after(monkeypatch, 0.002)
    await client.update(_put("/users", {}))
    await client.send(_entry(BOB, "/users", "PATCH"))
    (await client.sources.begun(BOB)).fail()
    older = await client.sources.begun(BOB)
    await client.send(_entry(ALICE, "/users", "PATCH"))
    newer = await client.sources.begun(ALICE)

    newer.answer([{"op": "add", "path": "/alice/version", "value": 2}])
    await loop_turns()
    older.answer([{"op": "add", "path": "/alice", "value": {"version": 1}}])
    await _until(client.has_no_retry_left)

    assert _versions(client.store.history) == [1, 2]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_document_does_not_wait_long_for_a_newer_patch_that_waits_itself(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The patch waits for an older one, whose source hangs."""
    _retry_after(monkeypatch, 0.002)
    await client.update(_put("/users", {}))
    await client.send(_entry(BOB, "/users", "PATCH"))
    (await client.sources.begun(BOB)).fail()
    await client.sources.begun(BOB)
    of_all = await client.send(_entry(USERS, "/users"))
    slow = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    await client.send(_entry(ALICE, "/users", "PATCH"))
    (await client.sources.begun(ALICE)).answer(
        [{"op": "add", "path": "/alice/version", "value": 2}]
    )
    await loop_turns()

    await _answer_long_before_newer(slow, _users(alice=1), clock)

    assert _saved(await client.first_report(of_all)) == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_patch_that_is_tried_again_lets_the_retry_of_a_newer_document_go_first(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The patch waited for its document. The retry needs the lock that it holds as it fetches."""
    _retry_after(monkeypatch, 0.002)
    first = await client.send(_entry(USERS, "/users"))
    slow = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    patch = await client.send(_entry(BOB, "/users", "PATCH"))
    alice = [{"op": "add", "path": "/alice", "value": {"version": 3}}]
    (await client.sources.begun(BOB)).answer(alice)
    await loop_turns()
    newer = await client.send(_entry(ALICE, "/users"))
    (await client.sources.begun(ALICE)).fail()
    await client.first_report(newer)
    retry = await client.sources.begun(ALICE)
    await _answer_long_before_newer(slow, _users(alice=1), clock)
    await client.first_report(first)
    fetched_anew = await client.sources.begun(BOB)
    retry.answer(_users(alice=2))
    await loop_turns()

    fetched_anew.answer(alice)
    (await client.sources.begun(ALICE)).answer(_users(alice=2))

    assert _saved(await client.first_report(patch)) == [True]
    await _until(client.has_no_retry_left)
    assert _versions(client.store.history) == [1, 2]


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
    await _answer_long_before_newer(slow, {"version": 2}, clock)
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
    await _answer_long_before_newer(slow, {"version": 2}, clock)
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
    await _answer_long_before_newer(slow, {}, clock)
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
    await _answer_long_before_newer(of_alice, {"version": 2}, clock)
    await _until(lambda: len(client.reports) == 1)
    await _answer_long_before_newer(slow, _users(alice=1), clock)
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
    await _answer_long_before_newer(slow, {"version": 2}, clock)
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
    and would soon have them all. Each comes once those before it had the time to be fetched: of
    updates that wait together only the newest is.
    """
    for _ in range(12):
        for path in range(paths):
            await client.send(_entry(f"https://data.example/{path}", f"/hangs/{path}"))
        await loop_turns()
        clock.advance(0.75)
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
    """Of less than four, it takes only one, as before.

    Each update comes once those before it had the time to be fetched.
    """
    monkeypatch.setattr(opal_common_config, "FETCHING_WORKER_COUNT", workers)
    client.updater._max_concurrent_data_updates = slots
    client.updater._make_slots()
    for _ in range(6):
        await client.send(_entry(ALICE, "/users/alice"))
        await loop_turns()
        clock.advance(1)
        await loop_turns()

    assert len(client.sources.under_way()) == most


async def _reload_before_each_answer(
    client: _HeldClient, documents: dict[str, JsonableValue], *, times: int
) -> None:
    """Loads all sources, and anew before each of the next answers, as when a connection flaps."""
    await client.updater.get_base_policy_data()
    for _ in range(times):
        await loop_turns()
        fetches = client.sources.under_way()
        await client.updater.get_base_policy_data()
        for fetch in fetches:
            fetch.answer(documents[fetch.url])
    await loop_turns()


@pytest.mark.asyncio
async def test_loads_that_are_replaced_faster_than_they_end_are_saved_all_the_same(
    client: _HeldClient,
) -> None:
    """The connection is lost again and again, and each reconnect loads all sources anew."""
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))

    await _reload_before_each_answer(client, {USERS: _users(alice=1), LOG: {"last": 1}}, times=2)

    assert client.store.document == {"users": _users(alice=1), "log": {"last": 1}}
    assert client.updater.data_sources_loaded
    # the newest load still brings the data of its own time
    assert client.sources.under_way()


@pytest.mark.asyncio
async def test_each_entry_is_saved_while_each_load_is_replaced_before_its_first_answer(
    client: _HeldClient,
) -> None:
    entries = [_config_entry(url, f"/{url.rpartition('/')[2]}") for url in (USERS, BOB, LOG)]
    client.serve(*entries)

    await client.updater.get_base_policy_data()
    for reload in range(1, 9):
        await loop_turns()
        # one source answers for each time that the connection lasts
        oldest = client.sources.under_way()[0]
        await client.updater.get_base_policy_data()
        oldest.answer({"load": reload})
        if client.updater.data_sources_loaded:
            break

    assert client.updater.data_sources_loaded
    assert set(client.store.document) == {"users", "bob", "log"}


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["answers", "fails"])
async def test_what_the_newer_configuration_lacks_is_not_reported_as_saved(
    client: _HeldClient, ends: str
) -> None:
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    users = await client.sources.begun(USERS)
    client.serve(_config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()

    if ends == "answers":
        users.answer(_users(alice=1))
    else:
        users.fail()
    await _until(lambda: len(client.reports) == 1)

    assert _saved(client.reports[0]) == [False]
    assert client.store.document == {}
    assert client.has_no_retry_left()


@pytest.mark.asyncio
async def test_an_older_load_that_hangs_holds_back_no_newer_one(
    client: _HeldClient, clock: LoopClock
) -> None:
    """The source of its first entry never answers it, but answers the next load."""
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    hangs = await client.sources.begun(USERS)
    clock.advance(1)
    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    log = await client.sources.begun(LOG)

    await client.updater.get_base_policy_data()
    log.answer({"last": 1})
    await _until(lambda: client.updater.data_sources_loaded)

    assert client.store.document == {"users": _users(alice=1), "log": {"last": 1}}
    assert not hangs.answered.done()


@pytest.mark.asyncio
async def test_a_load_from_before_the_store_lost_its_data_goes_on_but_does_not_count(
    client: _HeldClient,
) -> None:
    """It fills the store sooner. What newer data had replaced may be missing in it, though."""
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    before = await client.sources.begun(USERS)
    await client.update(_put("/log", {"last": 2}))

    client.updater.forget_loaded_data()
    client.store.document = {}
    await client.updater.get_base_policy_data()
    before.answer(_users(alice=1))
    users = await client.sources.begun(USERS)
    await loop_turns()

    assert client.store.document == {"users": _users(alice=1)}
    assert not client.updater.data_sources_loaded
    users.answer(_users(alice=2))
    (await client.sources.begun(LOG)).answer({"last": 2})
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document == {"users": _users(alice=2), "log": {"last": 2}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
@pytest.mark.parametrize("reloads_first", [False, True], ids=["before a reload", "after it"])
async def test_a_part_saved_after_the_store_lost_the_rest_does_not_count(
    client: _HeldClient,
    clock: LoopClock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reloads_first: bool,
) -> None:
    """The older load leaves out what a newer update had brought, which the store has lost."""
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    client.serve(_config_entry(USERS, "/"))
    await client.updater.get_base_policy_data()
    older = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    await client.update(_put("/", {"users": _users(alice=2)}))

    client.updater.forget_loaded_data()
    client.store.document = {}
    if reloads_first:
        await client.updater.get_base_policy_data()
    await _answer_long_before_newer(older, {"users": _users(alice=1), "log": {"last": 1}}, clock)
    await _until(lambda: len(client.reports) == 2)
    assert client.store.document == {"log": {"last": 1}}
    assert not client.updater.data_sources_loaded
    if not reloads_first:
        await client.updater.get_base_policy_data()
        assert not client.updater.data_sources_loaded

    newest: dict[str, JsonableValue] = {"users": _users(alice=2), "log": {"last": 2}}
    (await client.sources.begun(USERS)).answer(newest)
    if reloads_first:
        # that fetch began before the older one had ended, so it is made again
        (await client.sources.begun(USERS)).answer(newest)
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document == newest


@pytest.mark.asyncio
async def test_an_older_load_does_not_count_for_what_the_newer_one_writes_over(
    client: _HeldClient, clock: LoopClock
) -> None:
    """The data of one source is a part of another's, which does not bring it."""
    client.serve(
        _config_entry(LOG, "/log"),
        _config_entry(USERS, "/users"),
        _config_entry(BOB, "/users/bob"),
    )
    await client.updater.get_base_policy_data()
    (await client.sources.begun(LOG)).answer({"last": 1})
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    hangs = await client.sources.begun(BOB)
    clock.advance(1)

    await client.updater.get_base_policy_data()
    (await client.sources.begun(LOG)).answer({"last": 1})
    (await client.sources.begun(USERS)).answer(_users(alice=2))
    await _until(lambda: client.store.document.get("users") == _users(alice=2))
    await loop_turns()

    assert not client.updater.data_sources_loaded
    assert not hangs.answered.done()
    (await client.sources.begun(BOB)).answer({"version": 2})
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(alice=2, bob=2)


@pytest.mark.asyncio
async def test_what_an_older_load_saved_is_waited_for_again_when_it_is_written_over(
    client: _HeldClient,
) -> None:
    client.serve(
        _config_entry(USERS, "/users"),
        _config_entry(BOB, "/users/bob"),
        _config_entry(LOG, "/log"),
    )
    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    (await client.sources.begun(BOB)).answer({"version": 1})
    log = await client.sources.begun(LOG)
    await _until(lambda: client.store.document == {"users": _users(alice=1, bob=1)})

    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=2))
    log.answer({"last": 1})
    await _until(lambda: client.store.document == {"users": _users(alice=2), "log": {"last": 1}})
    await loop_turns()

    assert not client.updater.data_sources_loaded
    (await client.sources.begun(BOB)).answer({"version": 2})
    (await client.sources.begun(LOG)).answer({"last": 1})
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(alice=2, bob=2)


@pytest.mark.asyncio
async def test_what_an_older_load_saved_does_not_count_where_a_new_entry_writes_over_it(
    client: _HeldClient,
) -> None:
    users, bob, log = (
        _config_entry(USERS, "/users"),
        _config_entry(BOB, "/users/bob"),
        _config_entry(LOG, "/log"),
    )
    client.serve(bob, log)
    await client.updater.get_base_policy_data()
    (await client.sources.begun(BOB)).answer({"version": 1})
    older_log = await client.sources.begun(LOG)
    await _until(lambda: client.store.document == {"users": _users(bob=1)})

    client.serve(users, bob, log)
    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=2))
    older_log.answer({"last": 1})
    await _until(lambda: client.store.document == {"users": _users(alice=2), "log": {"last": 1}})
    await loop_turns()

    assert not client.updater.data_sources_loaded
    (await client.sources.begun(BOB)).answer({"version": 2})
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(alice=2, bob=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_saved_before", [False, True])
async def test_an_older_load_does_not_count_for_what_another_source_brought_then(
    client: _HeldClient, *, is_saved_before: bool
) -> None:
    """The newer configurations have one source fewer: another brings its data from then on."""
    users, log = _config_entry(USERS, "/users"), _config_entry(LOG, "/log")
    client.serve(_config_entry(BOB, "/users/bob"), users, log)
    await client.updater.get_base_policy_data()
    (await client.sources.begun(BOB)).answer({"version": 1})
    older = await client.sources.begun(USERS)
    if is_saved_before:
        older.answer(_users(alice=1))
        await _until(lambda: client.store.document == {"users": _users(alice=1)})

    client.serve(log, users)
    await client.updater.get_base_policy_data()
    await client.updater.get_base_policy_data()
    if not is_saved_before:
        older.answer(_users(alice=1))
    client.sources.documents[LOG] = {"last": 1}
    for fetch in client.sources.under_way():
        if fetch.url == LOG:
            fetch.answer({"last": 1})
    await _until(lambda: client.store.document == {"users": _users(alice=1), "log": {"last": 1}})
    await loop_turns()

    assert not client.updater.data_sources_loaded
    client.sources.documents[USERS] = _users(alice=1, bob=1)
    (await client.sources.begun(USERS)).answer(_users(alice=1, bob=1))
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(alice=1, bob=1)


@pytest.mark.asyncio
async def test_what_a_write_of_the_configuration_before_may_undo_does_not_count(
    client: _HeldClient,
) -> None:
    """The newer configuration lacks the entry that is being written over the other."""
    bob, log = _config_entry(BOB, "/users/bob"), _config_entry(LOG, "/log")
    client.serve(bob, _config_entry(USERS, "/users"), log)
    await client.updater.get_base_policy_data()
    (await client.sources.begun(BOB)).answer({"version": 1})
    client.store.held_path = "/users"
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    await client.store.holding.wait()

    client.serve(bob, log)
    await client.updater.get_base_policy_data()
    client.store.release.set()
    (await client.sources.begun(LOG)).answer({"last": 1})
    await _until(lambda: client.store.document == {"users": _users(alice=1), "log": {"last": 1}})
    await loop_turns()

    assert not client.updater.data_sources_loaded
    (await client.sources.begun(BOB)).answer({"version": 2})
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(alice=1, bob=2)


@pytest.mark.asyncio
async def test_a_write_that_the_newer_configuration_lacks_does_not_count_for_what_it_replaces(
    client: _HeldClient, clock: LoopClock
) -> None:
    """It was under way as the newer configuration came, and undoes what that one waits for."""
    bob = _config_entry(BOB, "/users/bob")
    client.serve(_config_entry(USERS, "/users"), bob)
    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    await client.sources.begun(BOB)
    clock.advance(1)
    await client.updater.get_base_policy_data()
    client.store.held_path = "/users"
    (await client.sources.begun(USERS)).answer(_users(alice=2))
    await client.store.holding.wait()

    client.serve(bob)
    await client.updater.get_base_policy_data()
    client.store.release.set()
    await _until(lambda: client.store.document == {"users": _users(alice=2)})
    await loop_turns()

    assert not client.updater.data_sources_loaded
    (await client.sources.begun(BOB)).answer({"version": 3})
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(alice=2, bob=3)


@pytest.mark.asyncio
async def test_a_reload_begins_with_the_short_waits_while_an_older_load_goes_on(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source may be back, and so may the network, once the client is connected again."""
    retries: list[int] = []

    def wait(count: int) -> float:
        retries.append(count)
        return 0.002 if len(retries) < 4 else 3600

    monkeypatch.setattr(updater, "retry_wait", wait)
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    for _ in range(4):
        (await client.sources.begun(USERS)).fail()
    await _until(lambda: len(retries) == 4)
    goes_on = await client.sources.begun(LOG)

    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).fail()
    await _until(lambda: len(retries) == 5)

    assert retries == [0, 1, 2, 3, 0]
    goes_on.answer({"last": 1})
    await _until(lambda: client.store.document == {"log": {"last": 1}})


@pytest.mark.asyncio
async def test_an_entry_that_a_configuration_in_between_lacked_is_waited_for_again(
    client: _HeldClient,
) -> None:
    """Another entry may have been written over it meanwhile."""
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    await client.sources.begun(LOG)
    client.serve(_config_entry(BOB, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    (await client.sources.begun(BOB)).answer(_users(bob=1))
    await _until(lambda: client.store.document == {"users": _users(bob=1)})

    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()

    assert not client.updater.data_sources_loaded
    (await client.sources.begun(USERS)).answer(_users(alice=2))
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document == {"users": _users(alice=2)}


@pytest.mark.asyncio
async def test_an_entry_that_the_newer_configuration_changed_is_waited_for(
    client: _HeldClient,
) -> None:
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    (await client.sources.begun(USERS)).answer(_users(alice=1))
    log = await client.sources.begun(LOG)

    client.serve(_config_entry(BOB, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    log.answer({"last": 1})
    changed = await client.sources.begun(BOB)
    await _until(lambda: client.store.document.get("log") == {"last": 1})

    assert not client.updater.data_sources_loaded
    changed.answer(_users(bob=1))
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document["users"] == _users(bob=1)


@pytest.mark.asyncio
async def test_a_replaced_load_goes_on_past_an_entry_that_the_newer_one_lacks(
    client: _HeldClient,
) -> None:
    users, log = _config_entry(USERS, "/users"), _config_entry(LOG, "/log")
    client.serve(users, _config_entry(BOB, "/bob"), log)
    await client.updater.get_base_policy_data()
    client.serve(users, log)

    await _reload_before_each_answer(client, {USERS: _users(alice=1), LOG: {"last": 1}}, times=2)

    assert client.store.document == {"users": _users(alice=1), "log": {"last": 1}}
    assert BOB not in [fetch.url for fetch in client.sources.fetches]


@pytest.mark.asyncio
async def test_a_replaced_load_leaves_a_refused_entry_to_the_newer_one(
    client: _HeldClient,
) -> None:
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/../policies/x"))
    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        older = await client.sources.begun(USERS)
        await client.updater.get_base_policy_data()
        client.sources.documents[USERS] = _users(alice=1)
        older.answer(_users(alice=1))
        await _until(lambda: len(client.reports) == 2)

    assert len([line for line in logs.text if "Refused data entry" in line]) == 1


@pytest.mark.asyncio
async def test_loads_that_wait_for_each_other_are_fetched_once(client: _HeldClient) -> None:
    """So a connection that flaps leaves no fetches behind for each of its reconnects."""
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    for _ in range(5):
        await client.updater.get_base_policy_data()
        await loop_turns()
    client.sources.documents = {USERS: _users(alice=2), LOG: {"last": 2}}

    (await client.sources.begun(USERS)).answer(_users(alice=1))
    await _until(lambda: len(client.reports) == 5)

    assert client.store.document == {"users": _users(alice=2), "log": {"last": 2}}
    assert client.sources.asked == {USERS: 1, LOG: 1}
    assert client.has_no_retry_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("patience")
async def test_a_replaced_load_brings_no_older_value_back(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Its answer is from before an update that was saved since."""
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    older = await client.sources.begun(USERS)
    clock.advance(PATIENCE)
    await client.update(_put("/users/alice", {"version": 2}))
    await client.updater.get_base_policy_data()

    newer = await client.sources.begun(USERS)
    await _answer_long_before_newer(older, _users(alice=1, bob=1), clock)
    await _until(lambda: len(client.reports) == 2)
    client.sources.documents[USERS] = _users(alice=3, bob=1)
    newer.answer(_users(alice=1, bob=1))
    await _until(lambda: len(client.reports) == 3)

    assert _versions(client.store.history) == [2, 2, 3]
    assert client.store.document == {"users": _users(alice=3, bob=1)}


@pytest.mark.asyncio
async def test_a_replaced_load_that_fails_leaves_its_entry_to_the_newer_one(
    client: _HeldClient,
) -> None:
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    older = await client.sources.begun(USERS)
    await client.updater.get_base_policy_data()

    older.fail()
    newer = await client.sources.begun(USERS)

    assert client.has_no_retry_left()
    newer.answer(_users(alice=1))
    await _until(lambda: client.updater.data_sources_loaded)
    assert client.store.document == {"users": _users(alice=1)}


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
    """Users that change, and a source that reads and answers the fetches of them in any order.

    One that repeats itself answers the same request with the same data again. Each update makes
    another request then, and an answer takes less than half a second once its data was read.
    """

    names = ("alice", "bob")

    def __init__(self, seed: int, client: _HeldClient, clock: LoopClock, source: str) -> None:
        self._random = random.Random(seed)  # noqa: S311  # an order to repeat, not cryptography
        self._client = client
        self._clock = clock
        self._fails = source == "fails at times"
        self._repeats_itself = source == "repeats itself"
        self._users: dict[str, int] = dict.fromkeys(self.names, 0)
        self._read: dict[object, dict[str, Any]] = {}
        # who changed before each update was sent, and to which version
        self.sent: dict[str, tuple[str, int]] = {}

    async def step(self) -> None:
        fetches = self._client.sources.under_way()
        roll = self._random.random()
        if roll < 0.3 or not fetches:
            await self._change()
        elif roll < 0.5:
            self._answer_to(self._random.choice(fetches))
        elif roll < 0.75:
            fails = self._fails and self._random.random() < 0.15
            self.end(self._random.choice(fetches), fails=fails)
        else:
            await self._let_time_pass()
        await loop_turns()

    async def _let_time_pass(self) -> None:
        while self._repeats_itself and (
            made := [
                fetch for fetch in self._client.sources.under_way() if fetch.request in self._read
            ]
        ):
            self.end(self._random.choice(made))
            await loop_turns()
        self._clock.advance(PATIENCE)

    async def _change(self) -> None:
        """Changes a user, and sends an update of that one, or of all of them."""
        name = self._random.choice(self.names)
        self._users[name] += 1
        path = self._random.choice(["/users", f"/users/{name}"])
        entry = _entry(f"https://data.example{path}", path)
        if self._repeats_itself:
            entry = entry.model_copy(
                update={"config": {"headers": {"update": str(len(self.sent))}}}
            )
        update_id = await self._client.send(entry)
        self.sent[update_id] = name, self._users[name]

    def end(self, fetch: _Fetch, *, fails: bool = False) -> None:
        if fails:
            fetch.fail()
        else:
            fetch.answer(self._answer_to(fetch))

    def _answer_to(self, fetch: _Fetch) -> dict[str, Any]:
        """What the source answers: what it has when it reads that first."""
        request = fetch.request if self._repeats_itself else fetch
        return self._read.setdefault(request, self._document(fetch.url))

    def _document(self, url: str) -> dict[str, Any]:
        users = _users(**self._users)
        return users.get(url.rpartition("/")[2], users)

    async def settle(self) -> None:
        """Answers all that is asked, until every update is saved.

        That nothing is asked does not say so: an update may be merging its data, in a thread.
        """
        updates = self._client.updater._tasks._tasks
        async with asyncio.timeout(None) as stuck:
            while updates or not self._client.has_no_retry_left():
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
@pytest.mark.parametrize("source", ["fails at times", "works", "repeats itself"])
@pytest.mark.parametrize("seed", range(40))
async def test_in_whatever_order_a_source_answers_no_older_value_follows_a_newer_one(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch, seed: int, source: str
) -> None:
    """Some writes fail too when the source does, so that late entries are among them.

    An update is sent once its user changed, so the store has that version, or a newer one, when
    the update is reported as saved. If nothing fails, that is its only report.
    """
    world = _World(seed, client, clock, source)
    if source == "fails at times":
        client.store.flaky = random.Random(seed + 1000)  # noqa: S311  # not cryptography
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
    if source == "fails at times":
        assert {report.update_id for report in client.reports} == world.sent.keys(), f"seed {seed}"
    else:
        _assert_each_saved_once(client, list(world.sent))
    # a user that never changed may be there too, once all users were saved
    users = client.store.document["users"]
    assert {name: user for name, user in users.items() if user["version"]} == world.document[
        "users"
    ]
