"""Which data entries not saved yet newer ones replace, wait for, or are put into.

The entries not saved yet are the late ones, and those that wait for their turn.

The updates themselves, with their retries, are in data_entry_keeps_retrying_test: these are the
cases that depend on how the paths of two entries relate, and on what their data is.
"""

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest
from opal_client.data import pending_entries
from opal_client.data.pending_entries import PendingEntries, PendingEntry, Write
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.schemas.store import JSONPatchAction

URL = "https://data.example/all"


def _came(
    entries: PendingEntries, dst_path: str, *, url: str = "", split: bool = False, **fields: Any
) -> PendingEntry:
    """An entry that comes now."""
    if not url:
        fields.setdefault("data", {})
    entry = DataSourceEntry(url=url, dst_path=dst_path, **fields)
    return PendingEntry(
        entry=entry,
        update=DataUpdate(entries=[entry]),
        write=Write(entry, entries.next_order(), split_root_data=split),
    )


def _action(op: str, path: str, value: object = None) -> dict[str, Any]:
    return {"op": op, "path": path} | ({} if op == "remove" else {"value": value})


def _patch(entries: PendingEntries, dst_path: str, *actions: dict[str, Any]) -> PendingEntry:
    """A patch that comes now, with its actions in the update."""
    data = [JSONPatchAction.model_validate(action) for action in actions]
    return _came(entries, dst_path, save_method="PATCH", data=data)


def _failed(entries: PendingEntries, dst_path: str, **fields: Any) -> PendingEntry:
    """An entry that comes now and is not saved."""
    item = _came(entries, dst_path, **fields)
    entries.keep(item)
    return item


def _queued(entries: PendingEntries, dst_path: str, **fields: Any) -> PendingEntry:
    """An entry that comes now and waits for its turn."""
    item = _came(entries, dst_path, **fields)
    entries.queue(item)
    return item


def _save(entries: PendingEntries, item: PendingEntry) -> list[PendingEntry]:
    """Saves an entry with its own data, and returns the older ones that it replaces."""
    entries.prepare(item, item.entry.data)
    return entries.saved(item)


@pytest.mark.parametrize(
    ("older", "newer", "replaced"),
    [
        ("/users", "/users", True),
        ("/users", "users/", True),
        ("/users", "", True),
        ("/users/alice", "/users", True),
        ("/a%20b", "/a b", True),
        ("/users", "/users/alice", False),
        ("/users", "/user", False),
        ("/user", "/users", False),
    ],
)
def test_a_saved_put_replaces_the_older_entries_at_or_under_its_path(
    older: str, newer: str, *, replaced: bool
) -> None:
    entries = PendingEntries()
    late = _failed(entries, older)

    assert _save(entries, _came(entries, newer)) == ([late] if replaced else [])
    assert (late not in entries) is replaced


@pytest.mark.parametrize(
    ("action", "replaced"),
    [
        (_action("add", "", {}), True),
        (_action("replace", "/alice", {}), True),
        (_action("remove", "/alice"), True),
        (_action("add", "/alice/role", "admin"), False),
        (_action("add", "/bob", {}), False),
        # in a list, what was there has another place now
        (_action("add", "/0", {}), False),
    ],
)
def test_a_saved_patch_replaces_the_older_entries_at_or_under_its_keys(
    action: dict[str, Any], *, replaced: bool
) -> None:
    entries = PendingEntries()
    alice = _failed(entries, "/users/alice")

    assert _save(entries, _patch(entries, "/users", action)) == ([alice] if replaced else [])


def test_an_older_patch_is_replaced_once_all_it_changes_is() -> None:
    entries = PendingEntries()
    patch = _patch(entries, "/", _action("add", "/users/alice", {}), _action("remove", "/roles"))
    entries.keep(patch)

    assert _save(entries, _came(entries, "/users")) == []
    assert _save(entries, _came(entries, "/")) == [patch]


@pytest.mark.parametrize(
    ("dst_path", "action", "waits"),
    [
        ("/users", _action("add", "/alice", {}), True),
        ("/users", _action("add", "/alice/role", "admin"), True),
        ("/users/alice", _action("add", "/lines/-", 1), True),
        ("/", _action("remove", "/users"), True),
        ("/", _action("add", "/us%65rs/alice/role", "admin"), True),
        ("/users", _action("add", "/bob", {}), False),
        ("/groups", _action("add", "/alice", {}), False),
        # an item added to a list moves others: /alice may be one of them
        ("/users", _action("add", "/0", {}), True),
        ("/users", _action("add", "/-", {}), True),
    ],
)
def test_a_patch_waits_for_an_older_patch_of_the_same_data(
    dst_path: str, action: dict[str, Any], *, waits: bool
) -> None:
    entries = PendingEntries()
    older = _patch(entries, "/users", _action("add", "/alice", {}))
    entries.keep(older)

    item = _patch(entries, dst_path, action)
    assert entries.patch_before(item) is (older if waits else None)


def test_a_document_waits_for_nothing_and_a_patch_for_no_document() -> None:
    entries = PendingEntries()
    _failed(entries, "/users")
    assert entries.patch_before(_patch(entries, "/users", _action("add", "/bob", {}))) is None

    entries.keep(_patch(entries, "/users", _action("add", "/alice", {})))
    assert entries.patch_before(_came(entries, "/users/alice")) is None


def test_a_patch_with_its_actions_at_a_url_may_change_all_under_its_path() -> None:
    entries = PendingEntries()
    older = _came(entries, "/users", url=URL, save_method="PATCH")
    entries.keep(older)
    under, elsewhere = (
        _patch(entries, path, _action("add", "/role", "admin"))
        for path in ("/users/bob", "/groups")
    )
    assert entries.patch_before(under) is older
    assert entries.patch_before(elsewhere) is None

    older.write.hold([_action("add", "/alice", {})])
    assert entries.patch_before(under) is None


@pytest.mark.parametrize("data", [{"alice": {}}, ["alice"], [{"op": "add"}], [None]])
def test_a_patch_that_is_none_is_kept_for_the_store_to_refuse(
    data: list[Any] | dict[str, Any],
) -> None:
    entries = PendingEntries()
    item = _came(entries, "/users", url=URL, save_method="PATCH")

    item.write.hold(data)

    assert item.data == data


_PEOPLE = {"alice": {"role": "old"}, "bob": {"role": "old"}, "lines": ["a", "b"]}


@pytest.mark.parametrize(
    ("newer", "expected"),
    [
        ([("/users/alice", {"role": "new"})], _PEOPLE | {"alice": {"role": "new"}}),
        ([("/users/%61lice", {"role": "new"})], _PEOPLE | {"alice": {"role": "new"}}),
        ([("/users/alice/teams/x", {})], _PEOPLE | {"alice": {"role": "old", "teams": {"x": {}}}}),
        ([("/users/7", {"a": 1}), ("/users/7/a", {})], _PEOPLE | {"7": {"a": {}}}),
        ([[_action("replace", "/alice/role", "new")]], _PEOPLE | {"alice": {"role": "new"}}),
        ([[_action("add", "/%61lice/r%6Fle", "new")]], _PEOPLE | {"alice": {"role": "new"}}),
        ([[_action("add", "/a~1b%20c", {})]], _PEOPLE | {"a/b c": {}}),
        ([[_action("add", "/carol", {}), _action("remove", "/carol")]], _PEOPLE),
        ([[_action("remove", "/alice"), _action("remove", "/bob")]], {"lines": ["a", "b"]}),
        ([[_action("add", "/lines/-", "c")]] * 2, _PEOPLE | {"lines": ["a", "b", "c", "c"]}),
        ([[_action("add", "/lines/0", "c")]], _PEOPLE | {"lines": ["c", "a", "b"]}),
        ([[_action("add", "/lines/2", "c")]], _PEOPLE | {"lines": ["a", "b", "c"]}),
        ([[_action("replace", "/lines/1", "c")]], _PEOPLE | {"lines": ["a", "c"]}),
        ([[_action("remove", "/lines/0")]], _PEOPLE | {"lines": ["b"]}),
        # they do not fit this document, whose source changed since
        ([[_action("add", "/carol/role", "new")]], _PEOPLE),
        ([[_action("replace", "/carol", {})]], _PEOPLE),
        ([[_action("add", "/lines/3", "c")]], _PEOPLE),
        ([[_action("remove", "/lines/2")]], _PEOPLE),
        ([[_action("add", "/lines/x", "c")]], _PEOPLE),
    ],
)
def test_newer_data_is_put_into_a_late_document(newer: list[Any], expected: dict[str, Any]) -> None:
    """Each is a document and its path, or the actions of a patch of /users."""
    entries = PendingEntries()
    users = _failed(entries, "/users", url=URL)
    for write in newer:
        item = (
            _patch(entries, "/users", *write)
            if isinstance(write, list)
            else _came(entries, write[0], data=write[1])
        )
        _save(entries, item)

    merged = users.write.merged(deepcopy(_PEOPLE), entries.newer_than(users))

    assert merged == expected


@pytest.mark.parametrize(
    ("actions", "newer", "expected"),
    [
        (
            [_action("add", "/alice", {"role": "old", "age": 1}), _action("add", "/bob", {})],
            [("/users/alice/role", {"is": "new"})],
            [
                _action("add", "/alice", {"role": {"is": "new"}, "age": 1}),
                _action("add", "/bob", {}),
            ],
        ),
        (
            [_action("add", "/alice", {}), _action("replace", "/bob/role", "old")],
            [("/users/alice", {"role": "new"})],
            [_action("replace", "/bob/role", "old")],
        ),
        (
            [_action("remove", "/alice"), _action("remove", "/bob")],
            [("/users/alice/role", {"is": "new"})],
            [_action("add", "/alice", {"role": {"is": "new"}}), _action("remove", "/bob")],
        ),
        (
            [_action("remove", "/alice"), _action("add", "/bob", {})],
            [("/users/alice", {})],
            [_action("add", "/bob", {})],
        ),
        (
            [_action("add", "/lines/0", "old"), _action("add", "/bob", {})],
            [("/users/lines", ["new"])],
            [_action("add", "/bob", {})],
        ),
        (
            [_action("add", "/alice/lines/-", "old"), _action("add", "/bob", {})],
            [("/users/alice/role", {"is": "new"})],
            [_action("add", "/alice/lines/-", "old"), _action("add", "/bob", {})],
        ),
    ],
)
def test_a_late_patch_does_not_undo_newer_documents(
    actions: list[Any], newer: list[Any], expected: list[Any]
) -> None:
    entries = PendingEntries()
    patch = _came(entries, "/users", url=URL, save_method="PATCH")
    entries.keep(patch)
    patch.write.hold(actions)
    for path, document in newer:
        _save(entries, _came(entries, path, data=document))

    assert patch.write.merged(None, entries.newer_than(patch)) == expected


def test_two_items_added_to_one_list_are_two_items() -> None:
    """The older patch was refused, as the list was not there yet, and the newer one was not."""
    entries = PendingEntries()
    older, newer = (_patch(entries, "/log", _action("add", "/-", number)) for number in (1, 2))
    entries.keep(older)
    older.write.hold(older.entry.data)
    older.passed.set()
    assert entries.patch_before(newer) is None
    _save(entries, newer)

    assert older.write.merged(None, entries.newer_than(older)) == [_action("add", "/-", 1)]


def test_kept_data_is_what_the_store_would_be_sent() -> None:
    """Also when a fetch provider returns values that are not JSON."""
    entries = PendingEntries()
    patch = _came(entries, "/users", url=URL, save_method="PATCH")

    patch.write.hold([_action("add", "/alice", {"since": datetime(2026, 1, 1, tzinfo=UTC)})])

    assert patch.data == [_action("add", "/alice", {"since": "2026-01-01T00:00:00+00:00"})]


def test_a_late_list_for_the_data_root_takes_newer_data() -> None:
    """The store is sent an object with the list in it, as the root can be no list."""
    entries = PendingEntries()
    root = _failed(entries, "/", url=URL)
    _save(entries, _came(entries, "/users", data={"alice": {}}))

    merged = root.write.merged(["a"], entries.newer_than(root))

    assert merged == {"items": ["a"], "users": {"alice": {}}}


def test_newer_data_is_kept_as_long_as_an_older_entry_would_undo_it() -> None:
    entries = PendingEntries()
    users = _failed(entries, "/users", url=URL)
    alice, bob, groups = (
        _came(entries, path) for path in ("/users/alice", "/users/bob", "/groups")
    )
    for item in (alice, bob, groups):
        _save(entries, item)
    assert entries.newer_than(users) == [alice.write, bob.write]

    newer_alice = _came(entries, "/users/alice")
    _save(entries, newer_alice)
    assert entries.newer_than(users) == [bob.write, newer_alice.write]

    entries.drop(users)
    assert entries.newer_than(users) == []


def test_of_the_newer_data_at_one_path_only_the_newest_is_kept() -> None:
    """A periodic entry saves its data again and again while an older one is late."""
    entries = PendingEntries()
    root = _failed(entries, "/", url=URL)
    for run in range(50):
        _save(entries, _came(entries, "/users", data={"run": run}))
        _save(entries, _patch(entries, "/users", _action("add", "/extra", run)))

    assert len(entries.newer_than(root)) == 2
    assert root.write.merged({}, entries.newer_than(root)) == {"users": {"run": 49, "extra": 49}}


def test_a_newer_update_that_failed_does_not_replace_what_the_store_has() -> None:
    entries = PendingEntries()
    users = _failed(entries, "/users", url=URL)
    in_the_store = _came(entries, "/users/alice")
    _save(entries, in_the_store)

    _failed(entries, "/users/alice")

    assert entries.newer_than(users) == [in_the_store.write]


def test_a_root_document_saved_key_by_key_replaces_only_its_keys() -> None:
    entries = PendingEntries()
    alice, groups = _failed(entries, "/users/alice"), _failed(entries, "/groups")

    root = _came(entries, "/", split=True, data={"users": {}, "roles": {}})

    assert _save(entries, root) == [alice]
    assert groups in entries


def test_newer_data_is_put_into_a_late_root_document_key_by_key() -> None:
    entries = PendingEntries()
    root = _failed(entries, "/", url=URL, split=True)
    _save(entries, _came(entries, "/users", data={"from": "newer"}))
    _save(entries, _came(entries, "/roles/admin", data={"from": "newer"}))
    document = {"users": {}, "roles": {"admin": {}, "guest": {}}, "groups": {}}

    merged = root.write.merged(document, entries.newer_than(root))

    assert merged == {"roles": {"admin": {"from": "newer"}, "guest": {}}, "groups": {}}
    assert root.write.merged({"users": {}}, entries.newer_than(root)) is None


def test_a_root_patch_by_key_changes_what_its_keys_name() -> None:
    """With OPAL_SPLIT_ROOT_DATA, a source may answer with the actions for each key."""
    entries = PendingEntries()
    root = _came(entries, "/", url=URL, split=True, save_method="PATCH")
    entries.keep(root)
    root.write.hold({"users": [_action("add", "/alice", {})], "groups": [_action("add", "/x", {})]})
    assert entries.patch_before(_patch(entries, "/roles", _action("add", "/x", {}))) is None
    assert entries.patch_before(_patch(entries, "/groups", _action("add", "/x/y", {}))) is root

    _save(entries, _came(entries, "/users"))

    merged = root.write.merged(None, entries.newer_than(root))
    assert merged == {"groups": [_action("add", "/x", {})]}


def test_a_late_entry_that_counts_as_the_newest_holds_back_nothing() -> None:
    """Newer data is not kept for it, so what it fetched before that is of no use."""
    entries = PendingEntries()
    patch = _came(entries, "/users", url=URL, save_method="PATCH")
    entries.keep(patch)
    patch.write.hold([_action("add", "/alice", {"role": "old"}), _action("add", "/bob", {})])
    _save(entries, _came(entries, "/users/alice", data={"role": "new"}))
    assert len(entries.newer_than(patch)) == 1
    later = _patch(entries, "/users", _action("add", "/alice/role", "newest"))
    assert entries.patch_before(later) is patch
    patch.refused = True

    entries.make_newest(patch)

    assert not patch.refused
    assert entries.newer_than(patch) == []
    assert entries.patch_before(later) is None
    assert not patch.is_fetched
    after_it = _patch(entries, "/users", _action("remove", "/alice"))
    assert entries.older_than(after_it) == [patch]
    assert entries.patch_before(after_it) is None


def test_an_entry_that_is_fetched_again_and_again_is_late_once() -> None:
    entries = PendingEntries()
    first = _failed(entries, "/", url=URL, split=True)
    first.retries, first.announced = 3, True

    second = _failed(entries, "/", url=URL, split=True)

    assert len(entries) == 1
    assert second in entries
    assert (second.retries, second.announced) == (3, True)


def test_of_two_late_entries_that_make_one_fetch_the_newer_one_stays() -> None:
    """Also when it failed first: the older one waited for its turn meanwhile."""
    entries = PendingEntries()
    older = _queued(entries, "/users", url=URL)
    between = _came(entries, "/users/alice")
    _save(entries, between)
    assert entries.newer_than(older) == [between.write]
    newer = _failed(entries, "/users", url=URL)

    assert entries.keep(older) is False

    assert len(entries) == 1
    assert newer in entries
    assert not newer.gone.is_set()
    # its source has the data that came between the two
    assert entries.newer_than(newer) == []
    assert older not in entries
    assert older.gone.is_set()
    assert older.passed.is_set()
    assert older.turn_over.is_set()


def test_a_new_configuration_drops_the_entries_of_the_one_before_that_were_never_saved() -> None:
    entries = PendingEntries()
    load = entries.start_config_load([])
    of_the_configuration, waiting = _came(entries, "/users"), _came(entries, "/roles")
    of_the_configuration.config_load = waiting.config_load = load
    entries.keep(of_the_configuration)
    entries.queue(waiting)
    update = _failed(entries, "/groups")

    assert entries.start_config_load([]) == load + 1
    assert of_the_configuration not in entries
    assert waiting not in entries
    assert waiting.turn_over.is_set()
    assert update in entries


def test_what_a_new_configuration_has_too_keeps_its_turn_but_is_not_tried_again() -> None:
    """The entry of the new one is fetched at once, and a late one of the old may wait long."""
    entries = PendingEntries()
    load = entries.start_config_load([])
    late, waiting = _came(entries, "/users"), _came(entries, "/roles")
    late.config_load = waiting.config_load = load
    entries.keep(late)
    entries.queue(waiting)

    entries.start_config_load([late.entry.model_copy(), waiting.entry.model_copy()])

    assert late not in entries
    assert entries.is_queued(waiting)
    assert not waiting.is_left_out


@pytest.mark.asyncio
async def test_of_several_older_loads_the_one_nearest_to_saving_an_entry_keeps_it() -> None:
    entries = PendingEntries()

    def load(name: str, *paths: str) -> list[PendingEntry]:
        number = entries.start_config_load(configuration)
        items = [_came(entries, path) for path in paths]
        for item in items:
            item.config_load = number
            item.update = DataUpdate(id=name, entries=[])
            entries.queue(item)
        return items

    configuration = [_came(entries, path).entry for path in ("/users", "/roles", "/log")]
    first = load("first", "/users", "/roles", "/log")
    entries.end_turns(first[0])
    second = load("second", "/users", "/roles", "/log")
    # in the turn of the first one's entry
    entries.begin_fetch(second[2])

    entries.start_config_load(configuration)

    assert [item for item in first + second if entries.is_queued(item)] == [
        first[1],
        second[0],
        second[2],
    ]
    assert [item.is_left_out for item in second] == [False, True, False]


def test_newer_data_is_put_into_an_entry_that_waits_for_its_turn() -> None:
    """A later update was saved before the entry of an earlier update had its turn."""
    entries = PendingEntries()
    users = _queued(entries, "/users", url=URL)
    alice = _came(entries, "/users/alice", data={"role": "new"})

    assert _save(entries, alice) == []

    assert entries.newer_than(users) == [alice.write]
    merged = users.write.merged(deepcopy(_PEOPLE), entries.newer_than(users))
    assert merged == _PEOPLE | {"alice": {"role": "new"}}


@pytest.mark.parametrize(
    ("save_method", "data", "expected"),
    [
        ("PUT", {"lines": []}, {"lines": ["x"]}),
        (
            "PATCH",
            [JSONPatchAction(op="add", path="/lines", value=[])],
            [_action("add", "/lines", ["x"])],
        ),
    ],
    ids=["document", "patch"],
)
def test_newer_data_is_put_into_a_copy_of_the_data_of_an_update(
    save_method: str, data: list[Any] | dict[str, Any], expected: list[Any] | dict[str, Any]
) -> None:
    """The update's data is written again by a retry, and its report carries it."""
    entries = PendingEntries()
    older = _queued(entries, "/b", save_method=save_method, data=deepcopy(data))
    _save(entries, _patch(entries, "/b", _action("add", "/lines/-", "x")))

    merged = older.write.merged(older.entry.data, entries.newer_than(older))

    assert merged == expected
    assert older.entry.data == data


def test_a_saved_document_replaces_an_entry_that_waits_for_its_turn() -> None:
    entries = PendingEntries()
    alice = _queued(entries, "/users/alice")

    assert _save(entries, _came(entries, "/users")) == [alice]

    assert alice not in entries
    assert alice.gone.is_set()
    assert alice.turn_over.is_set()


def test_the_older_entries_are_those_that_came_before_late_or_waiting_in_order() -> None:
    entries = PendingEntries()
    first = _failed(entries, "/users")
    second = _queued(entries, "/users")
    third = _failed(entries, "/users")
    fourth = _queued(entries, "/users/alice")
    _queued(entries, "/users")

    assert entries.older_than(fourth) == [first, second, third]
    assert entries.older_than(second) == [first]
    assert entries.older_than(_came(entries, "/groups")) == []


def test_a_patch_follows_an_older_patch_that_waits_for_its_turn() -> None:
    """And still follows it once that is late after its turn, until it is saved."""
    entries = PendingEntries()
    older = _patch(entries, "/users", _action("add", "/alice", {}))
    entries.queue(older)
    newer = _patch(entries, "/users", _action("add", "/alice/role", "admin"))
    assert entries.patch_before(newer) is older

    entries.keep(older)

    assert older.turn_over.is_set()
    assert not entries.is_queued(older)
    assert len(entries) == 1
    assert entries.patch_before(newer) is older
    _save(entries, older)
    assert entries.patch_before(newer) is None


def test_the_entries_of_an_update_that_ends_wait_for_their_turn_no_more() -> None:
    """Those that are late after their turn stay late."""
    entries = PendingEntries()
    waiting = _queued(entries, "/users", url=URL)
    late = _queued(entries, "/groups", url=URL)
    entries.keep(late)
    newer = _came(entries, "/users/alice")
    _save(entries, newer)
    assert entries.newer_than(waiting) == [newer.write]

    entries.end_turns(waiting, late)

    assert waiting not in entries
    assert waiting.gone.is_set()
    assert waiting.passed.is_set()
    assert waiting.turn_over.is_set()
    assert entries.newer_than(waiting) == []
    assert late in entries
    assert not late.gone.is_set()


def test_entries_that_wait_for_their_turn_are_not_late(monkeypatch: pytest.MonkeyPatch) -> None:
    """None is given up for the room late entries take, and clearing leaves them to their update."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 0)
    entries = PendingEntries()
    waiting = _queued(entries, "/users", url=URL)
    assert len(entries) == 0
    assert entries.one_too_many() is None
    late = _failed(entries, "/groups", url=URL)
    assert entries.one_too_many() is late

    entries.clear()

    assert entries.is_queued(waiting)
    assert late not in entries


def test_newer_data_kept_for_an_entry_that_waits_for_its_turn_costs_no_late_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Giving up a late entry would not free that data. Once the entry is late, it counts."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 3_000)
    entries = PendingEntries()
    groups = _failed(entries, "/groups", url=URL)
    _save(entries, _came(entries, "/groups/admins"))
    users = _queued(entries, "/users", url=URL)
    _save(entries, _came(entries, "/users/alice", data={"about": "a" * 5_000}))
    assert entries.one_too_many() is None

    entries.keep(users)

    assert entries.one_too_many() is groups


def test_newer_data_kept_also_for_an_entry_that_waits_for_its_turn_costs_no_late_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The late entry would be given up for nothing. Once the turn is over, the data counts."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 3_000)
    entries = PendingEntries()
    users = _failed(entries, "/users", url=URL)
    alice = _queued(entries, "/users/alice", url=URL)
    _save(entries, _came(entries, "/users/alice/profile", data={"about": "a" * 5_000}))
    assert entries.one_too_many() is None

    entries.end_turns(alice)

    assert entries.one_too_many() is users


def test_a_longer_queue_makes_it_no_more_work_to_count_the_newer_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is counted after each save, also while many updates of a late entry's data wait."""

    def lookups(queued: int) -> int:
        """How often an entry is looked up in a set or a dict to count the data once."""
        entries = PendingEntries()
        _failed(entries, "/users", url=URL)
        for number in range(20):
            _save(entries, _came(entries, f"/users/{number}"))
        for number in range(queued):
            _queued(entries, f"/users/queued-{number}")
        looked_up: list[PendingEntry] = []

        def counted_hash(item: PendingEntry) -> int:
            looked_up.append(item)
            return object.__hash__(item)

        with monkeypatch.context() as patched:
            patched.setattr(PendingEntry, "__hash__", counted_hash)
            assert entries.one_too_many() is None
        return len(looked_up)

    assert lookups(queued=200) == lookups(queued=2)
