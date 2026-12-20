"""Which of the pending data entries replace, outlive or wait for one another.

The updates themselves, with their retries, are in data_entry_keeps_retrying_test: these are the
cases that depend on how the paths of two entries relate.
"""

from typing import Any

import pytest
from opal_client.data.pending_entries import PendingEntries, PendingEntry
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.schemas.store import JSONPatchAction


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
        order=entries.next_order(),
        split_root_data=split,
    )


def _patch(entries: PendingEntries, dst_path: str, **action: Any) -> PendingEntry:
    """A patch of one action that comes now."""
    action.setdefault("value", 1)
    return _came(
        entries, dst_path, save_method="PATCH", data=[JSONPatchAction.model_validate(action)]
    )


def _failed(entries: PendingEntries, dst_path: str, **fields: Any) -> PendingEntry:
    """A PUT that was not saved."""
    item = _came(entries, dst_path, **fields)
    entries.keep(item)
    return item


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
    failed = _failed(entries, older)

    assert entries.settle(_came(entries, newer), [newer]) == ([failed] if replaced else [])
    assert (failed not in entries) is replaced


@pytest.mark.parametrize(
    ("action", "waits"),
    [
        ({"op": "add", "path": "/alice/role"}, False),
        ({"op": "remove", "path": "/alice"}, False),
        ({"op": "add", "path": "/bob/role"}, False),
        ({"op": "move", "path": "/alice/role", "from": "/alice/old~1role"}, False),
        ({"op": "move", "path": "/alice/role", "from": "/bob/role"}, True),
        ({"op": "copy", "path": "/bob/role", "from": "/alice/role"}, True),
        ({"op": "replace", "path": ""}, True),
        # a new first item moves the others: /alice may be one of them
        ({"op": "add", "path": "/0"}, True),
        ({"op": "add", "path": "/-"}, True),
    ],
)
def test_a_patch_waits_unless_the_missing_document_holds_all_it_changes(
    action: dict[str, Any], *, waits: bool
) -> None:
    entries = PendingEntries()
    _failed(entries, "/users/alice")

    assert entries.must_wait(_patch(entries, "/users", **action)) is waits


def test_a_patch_with_its_actions_at_a_url_may_change_all_under_its_path() -> None:
    entries = PendingEntries()
    _failed(entries, "/users/alice")
    url = "https://data.example/patch"

    assert entries.must_wait(_came(entries, "/users", url=url, save_method="PATCH"))
    assert not entries.must_wait(_came(entries, "/users/alice", url=url, save_method="PATCH"))
    assert not entries.must_wait(_came(entries, "/groups", url=url, save_method="PATCH"))


def test_newer_entries_are_written_again_as_long_as_an_older_one_would_undo_them() -> None:
    entries = PendingEntries()
    users = _failed(entries, "/users")
    alice = _came(entries, "/users/alice")
    role = _patch(entries, "/users", op="add", path="/alice/role")
    bob, groups = _came(entries, "/users/bob"), _came(entries, "/groups")
    for item, paths in ((alice, ["/users/alice"]), (role, []), (bob, ["/users/bob"])):
        entries.settle(item, paths)
    entries.settle(groups, ["/groups"])

    assert entries.ready() == [users]
    assert entries.replays_after(users) == [alice, role, bob]
    assert groups not in entries

    newer_alice = _came(entries, "/users/alice")
    entries.settle(newer_alice, ["/users/alice"])
    assert entries.replays_after(users) == [bob, newer_alice]

    entries.discard(users)
    assert len(entries) == 0


def test_a_failed_newer_put_replaces_an_older_retry_and_not_what_the_store_has() -> None:
    entries = PendingEntries()
    users = _failed(entries, "/users")
    in_the_store = _came(entries, "/users/alice")
    entries.settle(in_the_store, ["/users/alice"])

    newer = _failed(entries, "/users/alice")
    newest = _failed(entries, "/users/alice")

    assert newer not in entries
    assert entries.ready() == [users, newest]
    assert entries.replays_after(users) == [in_the_store]


def test_a_root_document_saved_key_by_key_replaces_only_its_keys() -> None:
    entries = PendingEntries()
    users, groups = _failed(entries, "/users/alice"), _failed(entries, "/groups")
    root = _came(entries, "/", split=True)

    assert entries.settle(root, ["/users", "/roles"]) == [users]
    assert groups in entries
    # it did not touch /groups, so nothing can undo it
    assert root not in entries


def test_a_root_document_to_be_saved_key_by_key_replaces_nothing_and_holds_patches() -> None:
    entries = PendingEntries()
    users = _failed(entries, "/users")
    root = _failed(entries, "/", split=True)

    assert entries.ready() == [users, root]
    assert entries.must_wait(_patch(entries, "/users", op="add", path="/alice"))


def test_a_periodic_entry_that_keeps_failing_is_pending_once() -> None:
    entries = PendingEntries()
    url = "https://data.example/all"
    first = _failed(entries, "/", url=url, split=True)
    first.retries, first.announced = 3, True

    second = _failed(entries, "/", url=url, split=True)

    assert entries.ready() == [second]
    assert (second.retries, second.announced) == (3, True)


def test_a_new_configuration_drops_the_entries_of_the_one_before_that_were_never_saved() -> None:
    entries = PendingEntries()
    load = entries.start_config_load()
    of_the_configuration = _came(entries, "/users")
    of_the_configuration.config_load = load
    entries.keep(of_the_configuration)
    update = _failed(entries, "/groups")

    assert entries.start_config_load() == load + 1
    assert entries.ready() == [update]
