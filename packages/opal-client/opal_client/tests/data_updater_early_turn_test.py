"""Of the updates of one document that wait, only the newest is fetched, in the turn of the oldest.

Updates of one path are fetched and saved one after the other. A server that sent the same change
of an object many times had the client fetch the object as often, and an update of all users, or
of a new one, waited for all of that.

The newest is asked for with its own url and headers: a source that keeps its answers may have an
older one for the update before. Its update reports what came of it, and each other one is saved
once it is, as it replaces them. A patch, and data that came with its update, are never passed: they
keep their turn, and so does what came after them.
"""

import asyncio
import inspect
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from opal_client.config import opal_client_config
from opal_client.data import updater
from opal_client.tests.data_entry_keeps_retrying_test import (
    ALICE,
    OTHER_USERS,
    STUCK,
    USERS,
    _config_entry,
    _entry,
    _patch,
    _put,
    _retry_after,
    _saved,
    _unreachable,
    _until,
)
from opal_client.tests.data_updater_fresh_answer_test import ASKS_ANEW, _NotingClient
from opal_client.tests.data_updater_slow_fetch_test import (
    BOB,
    PATIENCE,
    _assert_each_saved_once,
    _at,
    _Fetch,
    _HeldClient,
    _request_key,
    _users,
    _versions,
)
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.schemas.data import DataSourceEntry, DataUpdateReport
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import capture_logs, response_error

FIRST = "https://data.example/first"
CAROL = "https://data.example/carol"
DAVE = "https://data.example/dave"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[_NotingClient]:
    stand_in = _NotingClient()
    try:
        yield stand_in
    finally:
        # so that the updates that still wait for their turn end before the stop cancels them
        stand_in.sources.are_down = True
        for fetch in stand_in.sources.under_way():
            fetch.fail()
        async with asyncio.timeout(STUCK):
            await stand_in.updater.stop()


@pytest_asyncio.fixture
async def clock() -> LoopClock:
    return LoopClock()


@pytest.fixture(autouse=True)
def patience(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a test that moves the clock on makes a fetch slow, and never a slow machine."""
    monkeypatch.setattr(updater, "_SLOW_FETCH_SECONDS", PATIENCE)


def _of_update(number: int, url: str = ALICE, dst_path: str = "/users/alice") -> DataSourceEntry:
    """An entry whose request has a header that no other update's has."""
    config = {"headers": {"update": str(number)}}
    return _entry(url, dst_path).model_copy(update={"config": config})


def _request(entry: DataSourceEntry) -> tuple[str, str]:
    return _request_key(entry.url, entry.config)


def _requests(client: _HeldClient) -> list[tuple[str, str]]:
    """The requests that the sources got, but for the one that all others waited for."""
    return [fetch.request for fetch in client.sources.fetches if fetch.url != FIRST]


async def _send_all_while_busy(
    client: _HeldClient, dst_path: str, *entries: DataSourceEntry
) -> tuple[_Fetch, list[str]]:
    """Sends an update for each entry while the source of an earlier one keeps ``dst_path`` busy.

    Returns:
        The fetch that they wait for, and the ids of their updates.
    """
    await client.send(_entry(FIRST, dst_path))
    first = await client.sources.begun(FIRST)
    updates = [await client.send(entry) for entry in entries]
    await loop_turns()
    assert client.sources.under_way() == [first]
    return first, updates


def _outcome(report: DataUpdateReport) -> list[tuple[bool | None, bool | None]]:
    return [(entry.fetched, entry.saved) for entry in report.reports]


def _locals_of(task: asyncio.Task[Any]) -> dict[str, Any]:
    coroutine = task.get_coro()
    assert inspect.iscoroutine(coroutine)
    return inspect.getcoroutinelocals(coroutine)


def _task_of(client: _HeldClient, update_id: str) -> asyncio.Task[Any]:
    [task] = [
        task for task in client.updater._tasks._tasks if _locals_of(task)["update"].id == update_id
    ]
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "newest",
    [
        pytest.param(_of_update(3), id="the same url"),
        pytest.param(_of_update(3, "https://data.example/new-alice"), id="another url"),
        pytest.param(_of_update(3, dst_path="users/%61lice/"), id="another spelling of the path"),
    ],
)
async def test_only_the_newest_update_of_a_document_that_waits_is_fetched(
    client: _HeldClient, newest: DataSourceEntry
) -> None:
    entries = [_of_update(1), _of_update(2), newest]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)

    with capture_logs() as logs:
        first.answer({"version": 0})
        (await client.sources.begun(newest.url)).answer({"version": 3})
        reports = [await client.first_report(update) for update in updates]

    assert _requests(client) == [_request(newest)]
    assert client.store.history == [{"users": _users(alice=0)}, {"users": _users(alice=3)}]
    assert [_outcome(report) for report in reports] == [
        [(False, True)],
        [(False, True)],
        [(True, True)],
    ]
    assert [report.reports[0].entry for report in reports] == entries
    assert [report.reports[0].hash for report in reports] == [
        None,
        None,
        client.updater.calc_hash({"version": 3}),
    ]
    [line] = [line for line in logs.text if "is fetched in the turn of" in line]
    assert "| INFO" in line
    assert f"update {updates[2]} is fetched in the turn of update {updates[0]}" in line


@pytest.mark.asyncio
async def test_a_burst_of_repeats_and_loads_is_one_fetch_for_each_document(
    client: _HeldClient,
) -> None:
    """The source keeps what it answered each update, which is what it had as that was sent."""
    alice, bob, carol, dave = "/users/alice", "/users/bob", "/users/carol", "/users/dave"
    sent = [
        (_of_update(1, ALICE, alice), {"version": 1}),
        (_of_update(2, BOB, bob), {"version": 1}),
        (_of_update(3, USERS, "/users"), _users(alice=1, bob=1)),
        (_of_update(4, ALICE, alice), {"version": 2}),
        (_of_update(5, DAVE, dave), {"version": 1}),
        (_of_update(6, USERS, "/users"), _users(alice=2, bob=1, dave=1)),
        (_of_update(7, BOB, bob), {"version": 2}),
        (_of_update(8, CAROL, carol), {"version": 1}),
    ]
    entries = [entry for entry, _ in sent]
    answers = {_request(entry): answer for entry, answer in sent}
    first, updates = await _send_all_while_busy(client, "/users", *entries)

    first.answer(_users(alice=0, bob=0))
    await loop_turns()
    while fetches := client.sources.under_way():
        for fetch in fetches:
            fetch.answer(answers[fetch.request])
        await loop_turns()

    of_alice, of_dave, of_all, of_bob, of_carol = entries[3:]
    assert _requests(client) == [_request(e) for e in (of_alice, of_bob, of_all, of_carol)]
    assert _request(of_dave) not in _requests(client)
    _assert_each_saved_once(client, ["update-1", *updates])
    assert client.store.document == {"users": _users(alice=2, bob=2, carol=1, dave=1)}
    for name in ("alice", "bob"):
        assert _versions(client.store.history, name) == sorted(
            _versions(client.store.history, name)
        )


@pytest.mark.asyncio
async def test_the_older_updates_are_fetched_after_all_if_the_newest_fails(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest had its turn then: it is fetched again as any other that failed."""
    _retry_after(monkeypatch, 3600)
    entries = [_of_update(number) for number in (1, 2, 3)]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})

    (await client.sources.begun(ALICE)).fail()
    (await client.sources.begun(ALICE)).answer({"version": 1})
    (await client.sources.begun(ALICE)).answer({"version": 2})
    reports = [await client.first_report(update) for update in updates]
    await loop_turns()

    assert [_outcome(report) for report in reports] == [
        [(True, True)],
        [(True, True)],
        [(False, False)],
    ]
    assert _requests(client) == [_request(entries[number]) for number in (2, 0, 1)]
    assert client.store.transactions == [True, False, True, True]
    assert not client.sources.under_way()

    clock.advance(2 * 3600)
    (await client.sources.begun(ALICE)).answer({"version": 3})
    await _until(client.has_no_retry_left)
    await _until(lambda: len(client.reports) == 5)

    assert client.reports[-1].update_id == updates[2]
    assert _outcome(client.reports[-1]) == [(True, True)]
    assert _requests(client)[3:] == [_request(entries[2])]
    assert _versions(client.store.history) == [0, 1, 2, 3]


@pytest.mark.asyncio
async def test_a_newest_that_failed_counts_as_saved_once_newer_data_replaces_it(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its report is sent in its own turn, and the store has newer data by then."""
    _retry_after(monkeypatch, 3600)
    entries = [_of_update(number) for number in (1, 2, 3, 4)]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries[:3])
    first.answer({"version": 0})

    fetch = await client.sources.begun(ALICE)
    updates.append(await client.send(entries[3]))
    fetch.fail()
    (await client.sources.begun(ALICE)).answer({"version": 1})
    (await client.sources.begun(ALICE)).answer({"version": 4})
    reports = [await client.first_report(update) for update in updates]
    await loop_turns()

    assert [_outcome(report) for report in reports] == [
        [(True, True)],
        [(False, True)],
        [(False, True)],
        [(True, True)],
    ]
    assert _requests(client) == [_request(entries[number]) for number in (2, 0, 3)]
    assert client.has_no_retry_left()
    assert _versions(client.store.history) == [0, 1, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_at", ["its source", "the store"])
async def test_a_newest_that_failed_asks_for_a_new_answer_once_an_older_update_is_saved(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch, fails_at: str
) -> None:
    """Its source may have kept its answer, and the older update has newer data by then.

    It asks so until it is saved, and the next update of the very entry is fetched as usual.
    """
    _retry_after(monkeypatch, 3600)
    kept, has_now = {"version": 1}, {"version": 2}
    older, newest = _of_update(1), _of_update(2)
    first, _ = await _send_all_while_busy(client, "/users/alice", older, newest)
    first.answer({"version": 0})

    fetches = [await client.sources.begun(ALICE)]
    if fails_at == "the store":
        client.store.error = _unreachable()
        fetches[-1].answer(kept)
    else:
        fetches[-1].fail()
    fetches.append(await client.sources.begun(ALICE))
    client.store.error = None
    fetches[-1].answer(has_now)
    await _until(lambda: len(client.store.history) == 2)
    for is_answered in (False, True):
        await loop_turns()
        clock.advance(2 * 3600)
        fetches.append(await client.sources.begun(ALICE))
        if is_answered:
            asks_anew = "Cache-Control" in client.headers(fetches[-1])
            fetches[-1].answer(has_now if asks_anew else kept)
        else:
            fetches[-1].fail()
    await _until(client.has_no_retry_left)
    await client.send(newest)
    fetches.append(await client.sources.begun(ALICE))

    again = {"update": "2", **ASKS_ANEW}
    assert [client.headers(fetch) for fetch in fetches] == [
        {"update": "2"},
        {"update": "1"},
        again,
        again,
        {"update": "2"},
    ]
    assert _versions(client.store.history) == [0, 2, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_at", ["its source", "the store"])
async def test_a_newest_that_failed_does_not_ask_for_a_new_answer_if_the_older_failed_too(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch, fails_at: str
) -> None:
    """The store has nothing newer then, and the source may be in trouble."""
    _retry_after(monkeypatch, 3600)
    entries = [_of_update(1), _of_update(2)]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})
    (await client.sources.begun(ALICE)).fail()
    fetch = await client.sources.begun(ALICE)
    if fails_at == "the store":
        client.store.error = _unreachable()
        fetch.answer({"version": 1})
    else:
        fetch.fail()
    for update in updates:
        assert _saved(await client.first_report(update)) == [False]
    client.store.error = None

    await loop_turns()
    clock.advance(2 * 3600)
    retries = [await client.sources.begun(ALICE) for _ in entries]

    assert sorted(client.headers(retry)["update"] for retry in retries) == ["1", "2"]
    assert not any("Cache-Control" in client.headers(retry) for retry in retries)


@pytest.mark.asyncio
async def test_a_newest_that_failed_keeps_a_cache_control_of_its_own(
    client: _NotingClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _retry_after(monkeypatch, 3600)
    headers = {"update": "2", "cache-control": "max-age=0"}
    newest = _entry(ALICE, "/users/alice").model_copy(update={"config": {"headers": headers}})
    first, [older, _] = await _send_all_while_busy(client, "/users/alice", _of_update(1), newest)
    first.answer({"version": 0})
    (await client.sources.begun(ALICE)).fail()
    (await client.sources.begun(ALICE)).answer({"version": 1})
    assert _saved(await client.first_report(older)) == [True]

    await loop_turns()
    clock.advance(2 * 3600)

    assert client.headers(await client.sources.begun(ALICE)) == headers


@pytest.mark.asyncio
async def test_the_newest_is_not_reported_as_saved_when_its_source_refuses_it(
    client: _HeldClient,
) -> None:
    """Nor does its failure count as one of the older update, which is saved."""
    client.store.log_transaction = AsyncMock()
    entries = [_of_update(1), _of_update(2)]
    first, [older, newest] = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})

    fetch = await client.sources.begun(ALICE)
    fetch.answered.set_exception(response_error({}, status=404))
    (await client.sources.begun(ALICE)).answer({"version": 1})

    assert _outcome(await client.first_report(older)) == [(True, True)]
    assert _outcome(await client.first_report(newest)) == [(False, False)]
    assert client.has_no_retry_left()
    logged = [call.args[0] for call in client.store.log_transaction.await_args_list]
    assert [(transaction.id, transaction.success) for transaction in logged] == [
        ("update-1", True),
        (newest, False),
        (older, True),
    ]
    assert _versions(client.store.history) == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("between", "then"),
    [
        pytest.param(
            _patch("/users/alice", ("/role", "guest")), {"role": "guest"}, id="a patch of the path"
        ),
        pytest.param(
            _patch("/users", ("/alice/role", "guest")), {"role": "guest"}, id="a patch above it"
        ),
        pytest.param(
            _patch("/users/alice/tags", ("/new", 1)), {"tags": {"new": 1}}, id="a patch under it"
        ),
        pytest.param(
            _put("/users/alice", {"version": 2}), {"version": 2, "tags": None}, id="data for it"
        ),
        pytest.param(
            _put("/users/alice/tags", {"new": 1}), {"tags": {"new": 1}}, id="data under it"
        ),
    ],
)
async def test_what_came_with_an_update_keeps_its_turn_and_so_does_what_came_after_it(
    client: _HeldClient, between: DataSourceEntry, then: dict[str, Any]
) -> None:
    """It is neither passed nor dropped, though the newest update replaces it at once."""
    entries = [_of_update(1), between, _of_update(3)]
    first, updates = await _send_all_while_busy(client, "/users", *entries)
    with capture_logs() as logs:
        first.answer({})
        (await client.sources.begun(ALICE)).answer({"version": 1, "tags": {}})
        last = await client.sources.begun(ALICE)
        written = client.store.history[1:]
        last.answer({"version": 3})
        reports = [await client.first_report(update) for update in updates]

    changed = {"version": 1, "tags": {}, **then}
    alice = {key: value for key, value in changed.items() if value is not None}
    assert written == [
        {"users": {"alice": {"version": 1, "tags": {}}}},
        {"users": {"alice": alice}},
    ]
    assert client.store.document == {"users": _users(alice=3)}
    assert _requests(client) == [_request(entries[0]), _request(entries[2])]
    assert [_outcome(report) for report in reports] == [[(True, True)]] * 3
    assert not [line for line in logs.text if "is fetched in the turn of" in line]


@pytest.mark.asyncio
async def test_a_late_patch_is_not_passed_either(
    client: _HeldClient, clock: LoopClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It had its turn before that of the older entry, whose update had another one to fetch."""
    _retry_after(monkeypatch, 3600)
    await client.update(_put("/users/alice", {"version": 0}))
    older = await client.send(_entry(BOB, "/bob"), _of_update(1))
    of_bob = await client.sources.begun(BOB)
    client.store.error = ConnectionRefusedError()
    patched = await client.update(_patch("/users/alice", ("/role", "guest")))
    assert _saved(patched) == [False]
    client.store.error = None
    newer = await client.send(_entry(DAVE, "/dave"), _of_update(3))
    of_dave = await client.sources.begun(DAVE)

    of_bob.answer({})
    fetch = await client.sources.begun(ALICE)
    assert fetch.request == _request(_of_update(1))
    fetch.answer({"version": 1})
    assert _saved(await client.first_report(older)) == [True, True]
    clock.advance(2 * 3600)
    await _until(client.has_no_retry_left)
    assert client.store.document["users"] == {"alice": {"version": 1, "role": "guest"}}

    of_dave.answer({})
    (await client.sources.begun(ALICE)).answer({"version": 3})
    assert _saved(await client.first_report(newer)) == [True, True]
    assert client.store.document["users"] == _users(alice=3)


@pytest.mark.asyncio
async def test_the_newest_before_each_of_them_has_the_early_turn(client: _HeldClient) -> None:
    entries = [
        _of_update(1),
        _of_update(2),
        _patch("/users/alice", ("/role", "guest")),
        _of_update(4),
        _of_update(5),
        _put("/users/alice", {"version": 6}),
        _of_update(7),
    ]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})

    (await client.sources.begun(ALICE)).answer({"version": 2})
    (await client.sources.begun(ALICE)).answer({"version": 5})
    (await client.sources.begun(ALICE)).answer({"version": 7})
    for update in updates:
        assert _saved(await client.first_report(update)) == [True]

    assert _requests(client) == [_request(entries[number]) for number in (1, 4, 6)]
    assert [document["users"]["alice"] for document in client.store.history] == [
        {"version": 0},
        {"version": 2},
        {"version": 2, "role": "guest"},
        {"version": 5},
        {"version": 6},
        {"version": 7},
    ]


@pytest.mark.asyncio
async def test_data_that_came_with_an_update_is_not_saved_before_an_older_fetch(
    client: _HeldClient,
) -> None:
    entries = [_of_update(1), _put("/users/alice", {"version": 2})]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})

    (await client.sources.begun(ALICE)).answer({"version": 1})
    for update in updates:
        assert _outcome(await client.first_report(update)) == [(True, True)]

    assert _versions(client.store.history) == [0, 1, 2]


@pytest.mark.asyncio
async def test_a_late_patch_that_came_before_them_ends_nothing(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _retry_after(monkeypatch, 3600)
    await client.update(_put("/users/alice", {"version": 0}))
    client.store.error = ConnectionRefusedError()
    await client.update(_patch("/users/alice", ("/role", "guest")))
    client.store.error = None
    entries = [_of_update(1), _of_update(2)]
    first, updates = await _send_all_while_busy(client, "/users/alice/tags", *entries)
    first.answer({})

    (await client.sources.begun(ALICE)).answer({"version": 2})
    for update in updates:
        assert _saved(await client.first_report(update)) == [True]

    assert _requests(client) == [_request(entries[1])]
    assert client.store.document == {"users": _users(alice=2)}
    assert client.has_no_retry_left()


@pytest.mark.asyncio
async def test_a_patch_of_other_data_is_no_reason_to_wait(client: _HeldClient) -> None:
    await client.update(_put("/users", {"bob": {}}))
    entries = [_of_update(1), _patch("/users/bob", ("/role", "guest")), _of_update(3)]
    first, updates = await _send_all_while_busy(client, "/users", *entries)
    first.answer({"bob": {}})

    (await client.sources.begun(ALICE)).answer({"version": 3})
    for update in updates:
        assert _saved(await client.first_report(update)) == [True]

    assert _requests(client) == [_request(entries[2])]
    assert client.store.document == {"users": {**_users(alice=3), "bob": {"role": "guest"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older", "saved"),
    [
        pytest.param(_put("/users/alice", {"version": 1}), {"version": 1}, id="a document"),
        pytest.param(
            _patch("/users/alice", ("/role", "guest")),
            {"version": 0, "role": "guest"},
            id="a patch",
        ),
    ],
)
async def test_data_that_came_with_an_update_is_written_in_its_turn(
    client: _HeldClient, older: DataSourceEntry, saved: dict[str, Any]
) -> None:
    """There is nothing to fetch for it, so nothing is spared."""
    first, updates = await _send_all_while_busy(client, "/users/alice", older, _of_update(2))
    first.answer({"version": 0})

    fetch = await client.sources.begun(ALICE)
    assert client.store.document == {"users": {"alice": saved}}
    fetch.answer({"version": 2})

    for update in updates:
        assert _saved(await client.first_report(update)) == [True]
    assert client.store.document == {"users": _users(alice=2)}


@pytest.mark.asyncio
async def test_a_load_that_waits_between_them_does_not_undo_the_newest(
    client: _HeldClient,
) -> None:
    entries = [_of_update(1), _of_update(2, USERS, "/users"), _of_update(3)]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})

    (await client.sources.begun(ALICE)).answer({"version": 3})
    (await client.sources.begun(USERS)).answer(_users(alice=1, bob=1))
    for update in updates:
        assert _saved(await client.first_report(update)) == [True]

    assert _requests(client) == [_request(entries[2]), _request(entries[1])]
    assert client.store.history == [
        {"users": _users(alice=0)},
        {"users": _users(alice=3)},
        {"users": _users(alice=3, bob=1)},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "users"),
    [
        pytest.param([ALICE, USERS, ALICE], _users(alice=1, bob=1), id="the user is newest"),
        pytest.param([USERS, ALICE, USERS], _users(bob=1), id="all users are newest"),
    ],
)
async def test_the_store_ends_with_the_newest_of_each_of_two_sources(
    client: _HeldClient, sent: list[str], users: dict[str, Any]
) -> None:
    """The source of all users has no alice, whom another one has."""
    paths = {ALICE: "/users/alice", USERS: "/users"}
    entries = [_of_update(number, url, paths[url]) for number, url in enumerate(sent)]
    first, updates = await _send_all_while_busy(client, "/users", *entries)
    first.answer({})

    await loop_turns()
    while fetches := client.sources.under_way():
        for fetch in fetches:
            fetch.answer({"version": 1} if fetch.url == ALICE else _users(bob=1))
        await loop_turns()

    _assert_each_saved_once(client, ["update-1", *updates])
    assert client.store.document == {"users": users}


@pytest.mark.asyncio
@pytest.mark.parametrize("between", ["all users", "the user"])
async def test_an_older_answer_that_a_source_kept_is_not_shown_between_two_newer_ones(
    client: _HeldClient, between: str
) -> None:
    """Without the early turn, each in its turn, the store has version 2, then 1, then 2 again.

    The source answers the update in between as it answered another client that was faster.
    """
    alice, users = (_of_update(1), _of_update(2, USERS, "/users"))
    newer, kept = (alice, users) if between == "all users" else (users, alice)
    first, updates = await _send_all_while_busy(client, "/users", newer, kept, newer)
    first.answer(_users(alice=0))

    await loop_turns()
    while fetches := client.sources.under_way():
        for fetch in fetches:
            version = 1 if fetch.url == kept.url else 2
            fetch.answer(_at("/users" if fetch.url == USERS else "/users/alice", version))
        await loop_turns()

    _assert_each_saved_once(client, ["update-1", *updates])
    assert set(_versions(client.store.history)[1:]) == {2}


@pytest.mark.asyncio
async def test_a_burst_that_is_replaced_at_once_is_one_line_of_the_log(
    client: _HeldClient,
) -> None:
    """The log is written in the event loop, and thousands of lines would hold that up."""
    first, updates = await _send_all_while_busy(client, "/users/alice", *[_of_update(1)] * 3000)

    with capture_logs() as logs:
        first.answer({"version": 0})
        (await client.sources.begun(ALICE)).answer({"version": 1})
        await client.first_report(updates[0])

    [line] = [line for line in logs.text if "| INFO" in line and "replaces" in line]
    assert "2999 data entries were not saved" in line
    assert f"{ALICE} (path /users/alice) replaces them" in line


@pytest.mark.asyncio
async def test_a_slow_fetch_of_the_newest_holds_back_its_own_path_alone(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Nobody may fetch it a second time meanwhile."""
    entries = [_of_update(1), _of_update(2)]
    first, _ = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})
    slow = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)
    later = await client.send(_put("/users/alice", {"version": 3}))

    await client.update(_put("/users/bob", {"version": 1}))
    await loop_turns()
    assert client.store.document == {"users": _users(alice=0, bob=1)}
    assert client.sources.under_way() == [slow]
    slow.answer({"version": 2})

    assert _saved(await client.first_report(later)) == [True]
    assert _versions(client.store.history) == [0, 0, 2, 3]


@pytest.mark.asyncio
async def test_an_update_that_was_saved_is_reported_before_a_later_one_is_fetched(
    client: _HeldClient,
) -> None:
    first, updates = await _send_all_while_busy(
        client, "/users/alice", _of_update(1), _of_update(2)
    )
    first.answer({"version": 0})
    fetch = await client.sources.begun(ALICE)
    later = await client.send(_of_update(3))
    fetch.answer({"version": 2})

    assert _outcome(await client.first_report(updates[0])) == [(False, True)]
    assert _outcome(await client.first_report(updates[1])) == [(True, True)]
    (await client.sources.begun(ALICE)).answer({"version": 3})
    assert _outcome(await client.first_report(later)) == [(True, True)]


@pytest.mark.asyncio
async def test_a_newer_fetch_that_is_slow_is_not_made_a_second_time(
    client: _HeldClient, clock: LoopClock
) -> None:
    """Its turn began before that of the older entry, whose update had another one to fetch."""
    older = await client.send(_entry(BOB, "/users/bob"), _of_update(1))
    of_bob = await client.sources.begun(BOB)
    newer = await client.send(_of_update(2))
    slow = await client.sources.begun(ALICE)
    clock.advance(PATIENCE)

    of_bob.answer({"version": 1})
    fetch = await client.sources.begun(ALICE)

    assert fetch.request == _request(_of_update(1))
    slow.answer({"version": 2})
    fetch.answer({"version": 1})
    assert _saved(await client.first_report(older)) == [True, True]
    assert _saved(await client.first_report(newer)) == [True]
    assert client.store.document == {"users": _users(alice=2, bob=1)}


@pytest.mark.asyncio
async def test_conditional_fetches_take_their_own_turns(client: _HeldClient) -> None:
    """Each is asked with the validators of what the store has, and answered without the data."""
    client.store.get_instance_id = AsyncMock(return_value="opa-1")
    validators = CacheValidators(etag='"v1"')
    entry = _entry(ALICE, "/users/alice").model_copy(
        update={"config": {"conditional_requests": True}}
    )
    saved = await client.send(entry)
    (await client.sources.begun(ALICE)).answer(
        ValidatedData(data={"version": 1}, validators=validators)
    )
    await client.first_report(saved)
    updates = [await client.send(entry) for _ in range(3)]

    for _ in updates:
        fetch = await client.sources.begun(ALICE)
        assert fetch.validators == validators
        fetch.answer(NotModified(validators=validators))

    for update in updates:
        [report] = (await client.first_report(update)).reports
        assert (report.saved, report.not_modified) == (True, True)
    assert _versions(client.store.history) == [1]


@pytest.mark.asyncio
async def test_documents_whose_root_keys_are_saved_one_by_one_are_all_fetched(
    client: _HeldClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest may lack a key that an older one has, and that stays in the store."""
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    entries = [_of_update(number, USERS, "/") for number in (1, 2)]
    first, updates = await _send_all_while_busy(client, "/", *entries)
    first.answer({})

    (await client.sources.begun(USERS)).answer(_users(alice=1, bob=1))
    (await client.sources.begun(USERS)).answer(_users(alice=2))
    for update in updates:
        assert _saved(await client.first_report(update)) == [True]

    assert _requests(client) == [_request(entry) for entry in entries]
    assert client.store.document == _users(alice=2, bob=1)


@pytest.mark.asyncio
async def test_an_entry_of_the_configuration_is_loaded_once_a_newer_update_replaces_it(
    client: _HeldClient,
) -> None:
    first, _ = await _send_all_while_busy(client, "/users")
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    newest = await client.send(_of_update(1, OTHER_USERS, "/users"))
    await loop_turns()
    first.answer({})

    fetch = await client.sources.begun(OTHER_USERS)
    assert not client.updater.data_sources_loaded
    fetch.answer(_users(alice=1))
    await client.first_report(newest)

    assert client.updater.data_sources_loaded
    assert _requests(client) == [_request(_of_update(1, OTHER_USERS))]


@pytest.mark.asyncio
async def test_nothing_is_written_for_a_configuration_that_was_replaced_meanwhile(
    client: _HeldClient,
) -> None:
    client.serve(_config_entry(USERS, "/users"), _config_entry(OTHER_USERS, "/users"))
    await client.updater.get_base_policy_data()
    fetch = await client.sources.begun(OTHER_USERS)

    client.serve(_config_entry("", "/groups", data={}))
    await client.updater.get_base_policy_data()
    fetch.answer(_users(alice=1))
    await _until(lambda: len(client.reports) == 2)

    assert client.updater.data_sources_loaded
    assert client.store.history == [{"groups": {}}]
    assert [fetch.url for fetch in client.sources.fetches] == [OTHER_USERS]


@pytest.mark.asyncio
async def test_an_update_is_saved_though_the_configuration_it_goes_before_is_replaced(
    client: _HeldClient,
) -> None:
    """The entry of the old configuration, in whose turn it is fetched, is not fetched any more."""
    first, _ = await _send_all_while_busy(client, "/users")
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    newest = await client.send(_of_update(1, OTHER_USERS, "/users"))
    await loop_turns()
    first.answer({})
    fetch = await client.sources.begun(OTHER_USERS)

    client.serve(_config_entry("", "/groups", data={}))
    await client.updater.get_base_policy_data()
    fetch.answer(_users(alice=1))

    assert _outcome(await client.first_report(newest)) == [(True, True)]
    await _until(lambda: len(client.reports) == 4)
    assert client.updater.data_sources_loaded
    [of_the_old_load] = [report for report in client.reports if not report.reports]
    assert of_the_old_load.update_id not in ("update-1", newest)
    assert client.store.document == {"users": _users(alice=1), "groups": {}}
    assert _requests(client) == [_request(_of_update(1, OTHER_USERS))]


@pytest.mark.asyncio
async def test_of_two_entries_of_one_update_for_one_path_the_last_is_fetched(
    client: _HeldClient,
) -> None:
    with capture_logs() as logs:
        update = await client.send(_of_update(1), _of_update(2))
        fetch = await client.sources.begun(ALICE)
        fetch.answer({"version": 2})

        assert _outcome(await client.first_report(update)) == [(False, True), (True, True)]

    [line] = [line for line in logs.text if "| INFO" in line and "replaces" in line]
    assert f"{ALICE} (path /users/alice) was not saved, and newer data replaces it" in line
    assert _requests(client) == [_request(_of_update(2))]
    assert client.store.transactions == [True]


@pytest.mark.asyncio
async def test_the_newest_is_fetched_in_a_later_turn_if_the_update_it_goes_before_ends(
    client: _HeldClient,
) -> None:
    """It is not lost with the older update, in whose turn it was being fetched."""
    entries = [_of_update(number) for number in (1, 2, 3)]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})
    cut_off = await client.sources.begun(ALICE)

    _task_of(client, updates[0]).cancel()
    fetch = await client.sources.begun(ALICE)
    fetch.answer({"version": 3})

    assert cut_off.answered.cancelled()
    assert _outcome(await client.first_report(updates[1])) == [(False, True)]
    assert _outcome(await client.first_report(updates[2])) == [(True, True)]
    assert _requests(client) == [_request(entries[2]), _request(entries[2])]
    assert _versions(client.store.history) == [0, 3]


@pytest.mark.asyncio
async def test_a_stop_leaves_none_of_them_waiting(client: _HeldClient, clock: LoopClock) -> None:
    entries = [_of_update(number) for number in (1, 2, 3)]
    first, _ = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})
    fetch = await client.sources.begun(ALICE)

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    clock.advance(5)
    async with asyncio.timeout(STUCK):
        await stopping

    assert fetch.answered.cancelled()
    assert not client.updater._pending._queued
    assert client.has_no_retry_left()
    assert _versions(client.store.history) == [0]


@pytest.mark.asyncio
async def test_the_newest_is_not_fetched_again_as_it_fails_while_the_client_stops(
    client: _HeldClient,
) -> None:
    """No entry is tried again then, and the older updates end with a turn of their own."""
    entries = [_of_update(number) for number in (1, 2, 3)]
    first, updates = await _send_all_while_busy(client, "/users/alice", *entries)
    first.answer({"version": 0})
    fetch = await client.sources.begun(ALICE)

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    fetch.fail()
    for version in (1, 2):
        (await client.sources.begun(ALICE)).answer({"version": version})
    async with asyncio.timeout(STUCK):
        await stopping

    assert _requests(client) == [_request(entries[number]) for number in (2, 0, 1)]
    assert _saved(await client.first_report(updates[2])) == [False]
    assert _versions(client.store.history) == [0, 1, 2]
