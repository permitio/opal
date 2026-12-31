"""OPA has the data files of the newest commit, and keeps the data that others wrote among them.

A data file's data is under the path of its folder, next to the data of the files of deeper
folders, and of data updates. A PUT to OPA replaces everything under its path, so a commit that
changes one file must not take the rest with it. Data that others wrote goes only where a commit
changes the very same value.

The engine here keeps its document as OPA does. The bundles are the server's own, made from a git
repo, so that their files come in the order in which the server sends them.
"""

import asyncio
import json
import random
import threading
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from git import Actor, Commit, Repo
from opal_client.policy_store import data_files, opa_client
from opal_client.policy_store.data_files import StoredDataFiles, read_data_files
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.fake_opa_data import FakeOpaData, FakeOpaPolicies
from opal_client.utils import policy_store_json
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.policy import DataModule, DeletedFiles, PolicyBundle, RegoModule
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import RetryError, wait_none

type _Documents = Mapping[str, object]

STUCK = 30
AUTHOR = Actor("A developer", "developer@example.com")


def _json(document: object) -> str:
    """The document as text, to compare: in Python, 1 == True."""
    return json.dumps(document, sort_keys=True)


class _PolicyRepo:
    """A git repo of data files, and the bundles that the server makes of its commits."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self.git = Repo.init(root, initial_branch="master")
        self._maker = BundleMaker(self.git, in_directories={Path()}, extensions=[".json"])
        self._files: set[str] = set()

    def commit(self, files: _Documents) -> Commit:
        """Commits these files alone: a string as it is, and any other document as JSON."""
        gone = sorted(self._files - files.keys())
        if gone:
            self.git.index.remove([str(self._root / name) for name in gone], working_tree=True)
        for name, document in files.items():
            path = self._root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(document if isinstance(document, str) else json.dumps(document))
        if files:
            self.git.index.add([str(self._root / name) for name in files])
        self._files = set(files)
        return self.git.index.commit("change", author=AUTHOR, committer=AUTHOR)

    def bundle(self, commit: Commit, base: Commit | None) -> PolicyBundle:
        if base is None:
            return self._maker.make_bundle(commit)
        return self._maker.make_diff_bundle(base, commit)


class _Client:
    """The OPA client with an offline copy of the data, and the commits that it is sent."""

    def __init__(self, opa_url: str, repo: _PolicyRepo) -> None:
        self.store = OpaClient(opa_url, cache_policy_data=True)
        self._repo = repo
        self._stored: Commit | None = None

    async def load(self, files: _Documents) -> None:
        """Commits the files, and stores a full bundle of them."""
        commit = self._repo.commit(files)
        await self.store.set_policies(self._repo.bundle(commit, None))
        self._stored = commit

    async def update(self, files: _Documents) -> None:
        """Commits the files, and stores a bundle of what changed since the last one stored."""
        commit = self._repo.commit(files)
        await self.store.set_policies(self._repo.bundle(commit, self._stored))
        self._stored = commit

    def copy(self) -> dict[str, Any]:
        cache = self.store._policy_data_cache
        assert cache is not None
        return cache.get_data()


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[_PolicyRepo]:
    stand_in = _PolicyRepo(tmp_path / "repo")
    yield stand_in
    stand_in.git.close()


@pytest.fixture
def opa() -> FakeOpaData:
    return FakeOpaData()


@pytest.fixture
def policies(opa: FakeOpaData) -> FakeOpaPolicies:
    return FakeOpaPolicies(opa)


@pytest_asyncio.fixture
async def opa_url(
    opa: FakeOpaData, policies: FakeOpaPolicies, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[str]:
    # the store's own attempts, whose wait is set when its module is imported
    monkeypatch.setattr(OpaClient._write_data_files.retry, "wait", wait_none())
    # OPA takes bodies of up to 256 MiB by default
    app = web.Application(client_max_size=2**28)
    opa.add_routes(app)
    policies.add_routes(app)
    async with TestServer(app) as server:
        yield str(server.make_url("")).rstrip("/")
        opa.release.set()


@pytest.fixture
def client(opa_url: str, repo: _PolicyRepo) -> _Client:
    return _Client(opa_url, repo)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while not condition():  # noqa: ASYNC110  # nothing sets an event for what is awaited
            await asyncio.sleep(0.005)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param(
            {"x/data.json": {"k": 1}, "x/y/data.json": {"n": 1}},
            {"x/data.json": {"k": 2}, "x/y/data.json": {"n": 1}},
            {"x": {"k": 2, "y": {"n": 1}}},
            id="changed-above-an-unchanged-one",
        ),
        pytest.param(
            {"x/data.json": {"k": 1}},
            {"x/data.json": {"_salary": 1, "y": {"_sales": 2}}},
            {"x": {"_salary": 1, "y": {"_sales": 2}}},
            id="keys-that-the-json-encoder-leaves-out-by-default",
        ),
        pytest.param(
            {"x/data.json": {"k": 1}, "x/y/data.json": {"n": 1}},
            {"x/y/data.json": {"n": 1}},
            {"x": {"y": {"n": 1}}},
            id="deleted-above-an-unchanged-one",
        ),
        pytest.param(
            {"data.json": {"k": 1}, "x/y/data.json": {"n": 1}},
            {"data.json": {"k": 2}, "x/y/data.json": {"n": 1}},
            {"k": 2, "x": {"y": {"n": 1}}},
            id="changed-at-the-root",
        ),
        pytest.param(
            {"data.json": {"k": 1}, "x/y/data.json": {"n": 1}},
            {"x/y/data.json": {"n": 1}},
            {"x": {"y": {"n": 1}}},
            id="deleted-at-the-root",
        ),
        pytest.param(
            {"x/a/data.json": {"n": 1}, "x/data.json": {"k": 1}},
            {"x/a/data.json": {"n": 2}, "x/data.json": {"k": 2}},
            {"x": {"a": {"n": 2}, "k": 2}},
            id="both-changed-and-the-deeper-one-sent-first",
        ),
        pytest.param(
            {"x/data.json": {"k": 1}},
            {"x/a/data.json": {"n": 1}, "x/data.json": {"k": 2}},
            {"x": {"a": {"n": 1}, "k": 2}},
            id="a-new-deeper-one",
        ),
        pytest.param(
            {"x/data.json": {"y": {"own": 1}}, "x/y/data.json": {"n": 1}},
            {"x/data.json": {"y": {"own": 1}}},
            {"x": {"y": {"own": 1}}},
            id="the-deeper-one-deleted-from-over-a-value-of-the-outer-one",
        ),
        pytest.param(
            {"data.json": {"k": 1}, "x/data.json": {"k": 1}},
            {},
            {},
            id="all-deleted",
        ),
    ],
)
@pytest.mark.asyncio
async def test_after_a_diff_opa_has_every_data_file_of_the_commit(
    opa: FakeOpaData,
    client: _Client,
    before: _Documents,
    after: _Documents,
    expected: dict[str, Any],
) -> None:
    await client.load(before)

    await client.update(after)

    assert opa.data == expected
    assert client.copy() == expected


@pytest.mark.asyncio
async def test_a_file_that_shares_its_path_with_nothing_is_written_in_one_request(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"k": 1, "l": 1}, "z/data.json": {"k": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/users")
    opa.writes.clear()

    await client.update({"x/data.json": {"k": 2, "m": 1}})

    assert opa.writes == [("PUT", "/x"), ("DELETE", "/z")]
    assert opa.data == {"x": {"k": 2, "m": 1}, "users": {"bob": 1}}


@pytest.mark.asyncio
async def test_a_commit_that_changes_no_data_file_writes_no_data(
    opa: FakeOpaData, client: _Client
) -> None:
    files = {"x/data.json": {"k": 1}, "y/data.json": {"n": 1}}
    await client.load(files)
    opa.writes.clear()

    await client.update(files)

    assert opa.writes == []
    assert opa.data == {"x": {"k": 1}, "y": {"n": 1}}


async def _put_users(store: OpaClient, folder: str) -> None:
    await store.set_policy_data({"bob": "viewer"}, path=f"{folder}/users")


async def _patch_users(store: OpaClient, folder: str) -> None:
    await store.patch_policy_data(
        [{"op": "add", "path": "/users", "value": {"bob": "viewer"}}], path=folder
    )


@pytest.mark.parametrize("write_users", [_put_users, _patch_users])
@pytest.mark.parametrize(
    ("folder", "in_folder"), [("", lambda data: data), ("/x/y", lambda data: {"x": {"y": data}})]
)
@pytest.mark.asyncio
async def test_a_commit_leaves_the_data_of_data_updates_in_a_folder_it_changes(
    opa: FakeOpaData,
    client: _Client,
    write_users: Callable[..., Any],
    folder: str,
    in_folder: Callable[[object], object],
) -> None:
    file = f"{folder}/data.json".lstrip("/")
    users = {"users": {"bob": "viewer"}}
    await client.load({file: {"k": True, "gone": {"a": 1}, "deep": {"a": 1, "b": 1}}})
    await write_users(client.store, folder)

    changed = {"k": 1, "new": {"a": 1}, "deep": {"a": 2}}
    await client.update({file: changed})
    assert _json(opa.data) == _json(in_folder({**changed, **users}))
    assert _json(client.copy()) == _json(opa.data)

    await client.update({})
    assert opa.data == in_folder(users)
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_keys_are_written_as_they_are_next_to_the_data_of_others(
    opa: FakeOpaData, client: _Client
) -> None:
    keys = ["a/b", "~1", "100%", "%41", "é *", ".", ".."]
    await client.load({"x/data.json": {"k": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/x/users")

    document = {key: {"deep": key} for key in keys}
    await client.update({"x/data.json": document})
    assert opa.data == {"x": {**document, "users": {"bob": 1}}}
    assert client.copy() == opa.data

    await client.update({"x/data.json": {"k": 1}})
    assert opa.data == {"x": {"k": 1, "users": {"bob": 1}}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_new_file_joins_the_data_that_a_data_update_put_at_its_path(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"z/data.json": {"k": 1}})
    await client.store.set_policy_data({"bob": 1, "shared": {"a": 1}}, path="/x")

    await client.update({"z/data.json": {"k": 1}, "x/data.json": {"k": 1, "shared": {"b": 1}}})
    assert opa.data == {"z": {"k": 1}, "x": {"bob": 1, "k": 1, "shared": {"a": 1, "b": 1}}}

    await client.update({"z/data.json": {"k": 1}})
    assert opa.data == {"z": {"k": 1}, "x": {"bob": 1, "shared": {"a": 1}}}


@pytest.mark.asyncio
async def test_a_value_that_a_data_update_replaced_changes_only_when_the_file_changes_it(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"mode": "file", "k": 1}})
    await client.store.set_policy_data("update", path="/x/mode")

    await client.update({"x/data.json": {"mode": "file", "k": 2}})
    assert opa.data == {"x": {"mode": "update", "k": 2}}

    await client.update({"x/data.json": {"mode": "new", "k": 2}})
    assert opa.data == {"x": {"mode": "new", "k": 2}}

    await client.update({"x/data.json": {"k": 2}})
    assert opa.data == {"x": {"k": 2}}


@pytest.mark.parametrize("file", [{"bob": "admin"}, {"deep": {"bob": "admin"}}])
@pytest.mark.asyncio
async def test_a_value_that_a_data_update_deleted_returns_only_when_the_file_changes_it(
    opa: FakeOpaData, client: _Client, file: dict[str, Any]
) -> None:
    path = "/x/deep/bob" if "deep" in file else "/x/bob"
    await client.load({"x/data.json": {**file, "k": 1}})
    await client.store.set_policy_data("viewer", path=path)
    await client.store.delete_policy_data(path=path)
    without_bob = json.loads(json.dumps(opa.data["x"]))

    await client.update({"x/data.json": {**file, "k": 2}})

    assert opa.data == {"x": {**without_bob, "k": 2}}
    assert "bob" not in json.dumps(opa.data)


@pytest.mark.asyncio
async def test_data_that_was_there_before_the_first_policy_stays(
    opa: FakeOpaData, client: _Client
) -> None:
    """Policy and data are loaded at the same time, so either may come first."""
    await client.store.set_policy_data({"bob": 1}, path="/x/users")

    await client.load({"x/data.json": {"k": 1, "deep": {"a": 1}}})

    assert opa.data == {"x": {"k": 1, "deep": {"a": 1}, "users": {"bob": 1}}}


@pytest.mark.asyncio
async def test_an_empty_object_of_a_file_is_there_and_leaves_the_data_of_others_in_it(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.store.set_policy_data({"x": {"roles": {"bob": 1}}})

    await client.load({"x/data.json": {"roles": {}, "teams": {}}, "z/data.json": {}})

    assert opa.data == {"x": {"roles": {"bob": 1}, "teams": {}}, "z": {}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_folder_that_is_no_object_any_more_is_written_whole(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"k": 1, "deep": {"a": 1, "b": 1}}})
    await client.store.set_policy_data("closed", path="/x/deep")

    await client.update({"x/data.json": {"k": 1, "deep": {"a": 2, "b": 1}}})

    assert opa.data == {"x": {"k": 1, "deep": {"a": 2, "b": 1}}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_diff_restores_a_folder_that_opa_lost(opa: FakeOpaData, client: _Client) -> None:
    """An OPA that the client does not run may restart without the client knowing."""
    await client.load({"x/data.json": {"k": 1, "gone": 1, "deep": {"a": 1}}})
    await client.store.set_policy_data({"bob": 1}, path="/x/users")
    opa.data = {}

    await client.update({"x/data.json": {"k": 2, "deep": {"a": 1}}})

    assert opa.data == {"x": {"k": 2, "deep": {"a": 1}}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_full_bundle_deletes_the_files_that_are_gone(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"k": 1}, "z/data.json": {"k": 1}, "a/b/data.json": {"k": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/x/users")
    await client.store.set_policy_data({"bob": 1}, path="/users")

    await client.load({"a/data.json": {"k": 2}})

    assert opa.data == {"a": {"k": 2}, "x": {"users": {"bob": 1}}, "users": {"bob": 1}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_full_bundle_leaves_what_the_client_did_not_write(
    opa: FakeOpaData, client: _Client
) -> None:
    """It may be a data file that an earlier run of the client stored, or data of anyone else."""
    opa.data = {"old": {"k": 1}, "x": {"old": 1}}

    await client.load({"x/data.json": {"k": 1}})

    assert opa.data == {"old": {"k": 1}, "x": {"k": 1}}


@pytest.mark.parametrize("failures", [[], ["down"] * 4, ["lost"] * 4, [None, "lost"] * 4])
@pytest.mark.asyncio
async def test_the_first_bundle_leaves_only_files_and_data_updates_in_the_folder_of_a_file(
    opa: FakeOpaData, client: _Client, failures: list[Literal["down", "lost"] | None]
) -> None:
    """OPA has data of before the client started: of an earlier run, or of a backup.

    Only the client's own data updates are known not to be of an older version of the file.
    """
    opa.data = {
        "x": {"admins": ["bob"], "k": 1, "deep": {"old": 1, "more": {"old": 1}}, "roles": {"a": 1}},
        "z": {"old": 1},
    }
    opa.rules = {("x", "allow"), ("x", "deep", "allow")}
    await client.store.set_policy_data({"bob": 1}, path="/x/users")
    await client.store.set_policy_data({"bob": 1}, path="/x/deep/users")
    await client.store.set_policy_data({"b": 1}, path="/x/roles")
    files = {"x/data.json": {"k": 2, "deep": {"a": 1}}}
    opa.faults = [*failures]
    with suppress(RetryError):
        await client.load(files)
    opa.faults.clear()

    await client.load(files)

    expected = {"k": 2, "deep": {"a": 1, "users": {"bob": 1}}, "users": {"bob": 1}}
    assert opa.data == {"x": {**expected, "roles": {"b": 1}}, "z": {"old": 1}}
    assert client.copy() == {"x": opa.data["x"]}


@pytest.mark.asyncio
async def test_a_file_that_is_added_replaces_what_an_older_one_left_in_its_folder(
    opa: FakeOpaData, client: _Client
) -> None:
    """The file was deleted while the client was down, and is there again later."""
    opa.data = {"x": {"admins": ["bob"]}}
    await client.store.set_policy_data({"bob": 1}, path="/x/users")
    await client.load({})
    assert opa.data == {"x": {"admins": ["bob"], "users": {"bob": 1}}}

    await client.update({"x/data.json": {"k": 1}})

    assert opa.data == {"x": {"k": 1, "users": {"bob": 1}}}


@pytest.mark.asyncio
async def test_the_first_bundle_is_stored_when_opa_cannot_tell_what_it_has(
    opa: FakeOpaData, client: _Client
) -> None:
    """OPA evaluates the rules of the folder to answer, and one of them may fail."""
    opa.data = {"x": {"old": 1}}
    await client.store.set_policy_data({"bob": 1}, path="/x/users")
    opa.query_failures = [503, 500]

    with capture_logs() as logs:
        await client.load({"x/data.json": {"k": 1}})

    assert opa.data == {"x": {"old": 1, "k": 1, "users": {"bob": 1}}}
    assert not opa.query_failures
    assert "keys it has under /x, so older data may stay there" in logs.combined


@pytest.mark.parametrize(
    ("update", "path", "writes"),
    [
        pytest.param({"bob": 1}, "", [("PUT", "/x")] * 2, id="others-wrote-the-root"),
        pytest.param(
            {"bob": 1}, "/x", [("PUT", "/x"), ("PATCH", "")], id="others-wrote-the-folder"
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_folder_that_opa_lacks_is_made_and_then_written_whole(
    opa: FakeOpaData, client: _Client, update: object, path: str, writes: list[tuple[str, str]]
) -> None:
    await client.store.set_policy_data(update, path=path)
    opa.writes.clear()
    users = {str(number): {"roles": {"viewer": True}} for number in range(2500)}

    await client.load({"x/data.json": {"users": users}})

    assert opa.data["x"]["users"] == users
    assert opa.writes == writes


def _users(count: int, role: str) -> dict[str, Any]:
    return {f"u{number}": {"active": True, "roles": {role: True}} for number in range(count)}


def _methods(opa: FakeOpaData) -> dict[str, int]:
    """How many writes of each method OPA got. Each value refused for lack of a folder adds PUTs."""
    return dict(Counter(method for method, _path in opa.writes))


@pytest.mark.asyncio
async def test_new_objects_in_a_folder_that_others_made_go_a_thousand_to_a_request(
    opa: FakeOpaData, client: _Client
) -> None:
    """A data update of the root came before the first policy, and another made the folder."""
    await client.store.set_policy_data({"base": 1})
    await client.store.set_policy_data({"bob": 1}, path="/x/live")
    opa.writes.clear()
    users = _users(2500, "viewer")

    await client.load({"x/data.json": users})

    assert opa.data == {"base": 1, "x": {**users, "live": {"bob": 1}}}
    assert client.copy() == opa.data
    assert opa.writes[0] == ("PUT", "/x")
    assert _methods(opa) == {"PUT": 1, "PATCH": 3}
    assert len(opa.queries) == 1

    opa.writes.clear()
    await client.update({"x/data.json": {"u0": {"active": False, "roles": {"viewer": True}}}})

    expected = {"u0": {"active": False, "roles": {"viewer": True}}, "live": {"bob": 1}}
    assert opa.data == {"base": 1, "x": expected}
    assert client.copy() == opa.data
    assert _methods(opa) == {"PATCH": 3}


@pytest.mark.asyncio
async def test_new_objects_under_a_key_that_others_wrote_are_written_whole_next_to_theirs(
    opa: FakeOpaData, client: _Client
) -> None:
    """OPA has the key, and some of the objects in it: those are still merged key by key."""
    await client.store.set_policy_data({"x": {"users": {"bob": {"roles": {"admin": True}}}}})
    opa.writes.clear()
    users = _users(2500, "viewer")

    await client.load({"x/data.json": {"users": {**users, "bob": {"roles": {"viewer": True}}}}})

    bob = {"roles": {"admin": True, "viewer": True}}
    assert opa.data == {"x": {"users": {**users, "bob": bob}}}
    assert client.copy() == opa.data
    assert _methods(opa) == {"PUT": 1, "PATCH": 3}
    # one for each level: /x, /x/users and /x/users/bob
    assert len(opa.queries) == 3


@pytest.mark.parametrize("failures", [[500], [None, 500]], ids=["folder", "key-in-it"])
@pytest.mark.asyncio
async def test_new_objects_are_written_value_by_value_when_opa_cannot_tell_its_keys(
    opa: FakeOpaData, client: _Client, failures: list[int | None]
) -> None:
    """OPA evaluates the rules of the folder to answer, and one of them may fail."""
    await client.store.set_policy_data({"x": {"users": {"bob": {"roles": {"admin": True}}}}})
    opa.query_failures = [*failures]
    users = _users(3, "viewer")

    with capture_logs() as logs:
        await client.load({"x/data.json": {"users": users}})

    assert opa.data == {"x": {"users": {**users, "bob": {"roles": {"admin": True}}}}}
    assert client.copy() == opa.data
    assert "objects there are written value by value" in logs.combined


@pytest.mark.asyncio
async def test_large_new_objects_go_about_a_mebibyte_to_a_request(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.store.set_policy_data({"base": 1})
    await client.store.set_policy_data({"bob": 1}, path="/x/live")
    opa.writes.clear()
    # five of them fit in a mebibyte, and the last one is larger than that alone
    file = {f"u{number}": {"blob": "a" * 200_000} for number in range(24)}
    file["large"] = {"blob": "b" * 1_200_000}

    await client.load({"x/data.json": file})

    assert opa.data == {"base": 1, "x": {**file, "live": {"bob": 1}}}
    assert _methods(opa) == {"PUT": 1, "PATCH": 6}


LARGE = "a" * 1_200_000


async def _load_a_large_file(
    client: _Client,
) -> tuple[dict[str, Any], dict[str, str]]:
    await client.load({"x/data.json": {"blob": LARGE}})
    return {"x": {"blob": LARGE}}, {}


async def _put_large_data(client: _Client) -> tuple[dict[str, Any], dict[str, str]]:
    await client.store.set_policy_data({"blob": LARGE}, path="/x")
    return {"x": {"blob": LARGE}}, {}


async def _put_a_large_policy(client: _Client) -> tuple[dict[str, Any], dict[str, str]]:
    raw = f"package large\n\n# {LARGE}\n"
    await client.store.set_policy("large.rego", raw)
    return {}, {"large.rego": raw}


async def _ask_for_the_keys_of_many_folders(
    client: _Client,
) -> tuple[dict[str, Any], dict[str, str]]:
    """The folders that the query names are a mebibyte long. Each data update is less."""
    keys = [f"{number:04}{'k' * 1000}" for number in range(1100)]
    await client.store.set_policy_data({"x": {key: {"a": 1} for key in keys[:550]}})
    await client.store.patch_policy_data(
        [{"op": "add", "path": f"/x/{key}", "value": {"a": 1}} for key in keys[550:]]
    )
    await client.load({"x/data.json": {key: {"n": {"v": 1}} for key in keys}})
    return {"x": {key: {"a": 1, "n": {"v": 1}} for key in keys}}, {}


@pytest.mark.parametrize(
    "send",
    [_load_a_large_file, _put_large_data, _put_a_large_policy, _ask_for_the_keys_of_many_folders],
)
@pytest.mark.asyncio
async def test_a_request_over_a_mebibyte_is_streamed(
    opa: FakeOpaData,
    policies: FakeOpaPolicies,
    client: _Client,
    send: Callable[[_Client], Awaitable[tuple[dict[str, Any], dict[str, str]]]],
) -> None:
    """Sent at once, it would hold the event loop: aiohttp warns, which fails a test."""
    data, modules = await send(client)

    assert opa.data == data
    assert policies.modules == modules


@pytest.mark.parametrize("faults", [["lost"], [None, "lost"]])
@pytest.mark.asyncio
async def test_a_file_whose_folder_was_lost_is_the_files_again_also_without_an_answer(
    opa: FakeOpaData, client: _Client, faults: list[Literal["lost"] | None]
) -> None:
    """A data update of the root removed the folder, and the answers to the next writes are lost."""
    await client.load({"x/data.json": {"k": 1, "admins": ["bob"]}})
    await client.store.set_policy_data({"users": {"bob": 1}}, path="")
    opa.faults = [*faults]
    await client.update({"x/data.json": {"k": 2, "admins": ["bob"]}})
    assert opa.data == {"users": {"bob": 1}, "x": {"k": 2, "admins": ["bob"]}}

    await client.update({"x/data.json": {"k": 2}})

    assert opa.data == {"users": {"bob": 1}, "x": {"k": 2}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_folder_that_was_lost_is_whole_after_a_commit_that_was_given_up(
    opa: FakeOpaData, client: _Client
) -> None:
    """The first write that got no answer leaves an empty folder, as if the files were there."""
    await client.load({"x/data.json": {"k": 1, "admins": ["bob"]}})
    await client.store.set_policy_data({"users": {"bob": 1}}, path="")
    opa.faults = [None, "lost"]
    opa.faults += ["down"] * 100
    with pytest.raises(RetryError):
        await client.update({"x/data.json": {"k": 2, "admins": ["bob"]}})
    opa.faults.clear()

    await client.update({"x/data.json": {"k": 3, "admins": ["bob"]}})

    assert opa.data == {"users": {"bob": 1}, "x": {"k": 3, "admins": ["bob"]}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_new_file_whose_write_got_no_answer_leaves_no_key_when_it_is_gone_again(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.store.set_policy_data({"users": {"bob": 1}}, path="")
    opa.faults = ["lost"]
    opa.faults += ["down"] * 100
    with pytest.raises(RetryError):
        await client.load({"x/data.json": {"admins": ["bob"]}})
    opa.faults.clear()

    await client.load({"z/data.json": {"k": 1}})

    assert _without_empty(opa.data) == {"users": {"bob": 1}, "z": {"k": 1}}


@pytest.mark.asyncio
async def test_older_data_goes_although_a_data_update_came_after_a_bundle_that_failed(
    opa: FakeOpaData, client: _Client
) -> None:
    opa.data = {"x": {"users": {"mallory": 1}}}
    files = {"x/data.json": {"k": 1}}
    opa.faults = ["down"] * 100
    with pytest.raises(RetryError):
        await client.load(files)
    opa.faults.clear()
    await client.store.set_policy_data(1, path="/x/users/bob")

    await client.load(files)

    assert opa.data == {"x": {"k": 1, "users": {"bob": 1}}}


@pytest.mark.asyncio
async def test_a_full_bundle_restores_what_opa_lost(opa: FakeOpaData, client: _Client) -> None:
    files = {"x/data.json": {"k": 1}, "z/data.json": {"k": 1}}
    await client.load(files)
    opa.data = {"z": {"k": 1}}

    await client.load(files)

    assert opa.data == {"x": {"k": 1}, "z": {"k": 1}}


async def _restore(client: _Client, backup: Path, data: _Documents) -> None:
    exported = {"policies": {"app.rego": "package app"}, "data": data}
    backup.write_text(json.dumps(exported))  # noqa: ASYNC240  # a small local file
    async with aiofiles.open(backup) as reader:
        await client.store.full_import(reader)


@pytest.mark.parametrize("keeps_copy", [True, False])
@pytest.mark.asyncio
async def test_a_full_bundle_replaces_the_files_of_a_backup(
    opa: FakeOpaData, client: _Client, tmp_path: Path, *, keeps_copy: bool
) -> None:
    """Loaded at the client's start, or at any time by a client that keeps no copy of the data."""
    if not keeps_copy:
        client.store._policy_data_cache = None
        await client.load({"x/data.json": {"k": 2}})
    data = {"x": {"k": 1, "old": 1}, "users": {"bob": 1}}
    await _restore(client, tmp_path / "backup.json", data)
    assert opa.data == data

    await client.load({"x/data.json": {"k": 3}})

    assert opa.data == {"x": {"k": 3}, "users": {"bob": 1}}


@pytest.mark.asyncio
async def test_an_opa_that_restarted_gets_the_data_the_client_wrote_since_the_backup(
    opa: FakeOpaData, client: _Client, tmp_path: Path
) -> None:
    files = {"x/data.json": {"k": 1}}
    await client.load(files)
    await client.store.set_policy_data({"alice": "viewer"}, path="/users")
    await client.store.set_policy_data({"bob": 1}, path="/x/roles")
    newest = {"x": {"k": 1, "roles": {"bob": 1}}, "users": {"alice": "viewer"}}
    assert opa.data == newest

    opa.data = {}
    await _restore(client, tmp_path / "backup.json", {"users": {"alice": "admin"}})
    assert opa.data == newest
    assert client.copy() == newest

    # what the server sends then leaves the data of others, as before the restart
    await client.load(files)
    assert opa.data == newest


@pytest.mark.asyncio
async def test_a_restored_backup_does_not_bring_deleted_data_back(
    opa: FakeOpaData, client: _Client, tmp_path: Path
) -> None:
    await client.store.set_policy_data({"alice": "admin"}, path="/users")
    await client.store.delete_policy_data()

    await _restore(client, tmp_path / "backup.json", {"users": {"alice": "admin"}})

    assert opa.data == {}
    assert client.copy() == {}


@pytest.mark.parametrize("change", ["patch", "delete"])
@pytest.mark.asyncio
async def test_a_first_write_of_any_kind_makes_the_copy_the_one_to_restore(
    opa: FakeOpaData, client: _Client, tmp_path: Path, change: str
) -> None:
    opa.data = {"old": 1}
    if change == "patch":
        add = {"op": "add", "path": "/users", "value": {"alice": "viewer"}}
        await client.store.patch_policy_data([add])
    else:
        await client.store.delete_policy_data("/old")
    newest = client.copy()

    await _restore(client, tmp_path / "backup.json", {"users": {"alice": "admin"}, "old": 1})

    assert opa.data == newest == ({"users": {"alice": "viewer"}} if change == "patch" else {})


@pytest.mark.asyncio
async def test_data_written_while_the_policies_are_restored_is_kept(
    monkeypatch: pytest.MonkeyPatch, opa: FakeOpaData, client: _Client, tmp_path: Path
) -> None:
    async def set_policy(**_policy: str) -> None:
        await client.store.set_policy_data("viewer", path="/users/alice")

    monkeypatch.setattr(client.store, "set_policy", set_policy)
    await _restore(client, tmp_path / "backup.json", {"users": {"alice": "admin", "bob": "admin"}})

    assert opa.data == {"users": {"alice": "viewer", "bob": "admin"}}
    assert client.copy() == opa.data


@pytest.mark.parametrize("fault", ["down", "lost"])
@pytest.mark.parametrize("users", [None, {"bob": 1}])
@pytest.mark.asyncio
async def test_the_revert_of_a_commit_that_may_have_been_written_undoes_it(
    opa: FakeOpaData,
    client: _Client,
    fault: Literal["down", "lost"],
    users: dict[str, int] | None,
) -> None:
    """When the answer to a write is lost, the client cannot know whether it was made."""
    base = {"x/data.json": {"k": 1, "gone": 1}}
    await client.load(base)
    if users is not None:
        await client.store.set_policy_data(users, path="/x/users")
    before = json.loads(json.dumps(opa.data))
    opa.faults = [fault] * 100
    with pytest.raises(RetryError):
        await client.update({"x/data.json": {"k": 2, "new": 1}})
    opa.faults.clear()

    await client.update(base)

    assert opa.data == before
    assert client.copy() == before


@pytest.mark.asyncio
async def test_a_file_that_is_not_json_leaves_its_data_as_it_was(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"k": 1}, "z/data.json": {"k": 1}})

    with capture_logs() as logs:
        await client.update({"x/data.json": "{", "z/data.json": {"k": 2}})
    assert opa.data == {"x": {"k": 1}, "z": {"k": 2}}
    assert "bundle contains non-json data module: /x" in logs.combined

    await client.update({"x/data.json": {"k": 3}, "z/data.json": {"k": 2}})
    assert opa.data == {"x": {"k": 3}, "z": {"k": 2}}


@pytest.mark.asyncio
async def test_a_data_update_waits_for_the_data_file_that_is_written_above_it(
    opa: FakeOpaData, client: _Client
) -> None:
    """Made first, the data update would go with everything that the file's write replaces."""
    await client.load({"x/data.json": {"k": 1}})
    opa.faults = ["held"]
    async with asyncio.timeout(STUCK), asyncio.TaskGroup() as tasks:
        tasks.create_task(client.update({"x/data.json": {"k": 2}}))
        await opa.holding.wait()
        tasks.create_task(client.store.set_policy_data({"bob": 1}, path="/x/users"))
        await _until(lambda: len(client.store._data_lock._waiters) == 1)
        opa.release.set()

    assert opa.data == {"x": {"k": 2, "users": {"bob": 1}}}


@pytest.mark.asyncio
async def test_data_updates_do_not_wait_while_files_are_parsed(
    opa: FakeOpaData, client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Large files take seconds. Here each takes until a data update was made."""
    parsing = threading.Semaphore(0)
    updated = threading.Semaphore(0)
    waited: list[bool] = []

    def loads(text: str) -> object:
        parsing.release()
        waited.append(updated.acquire(timeout=STUCK))
        return json.loads(text)

    await client.load({"x/data.json": {"k": 1}})
    monkeypatch.setattr(
        data_files,
        "json",
        SimpleNamespace(loads=loads, dumps=json.dumps, JSONDecodeError=json.JSONDecodeError),
    )
    async with asyncio.TaskGroup() as tasks:
        commit = tasks.create_task(client.update({"x/data.json": {"k": 2}}))
        while not commit.done():
            if parsing.acquire(blocking=False):
                await client.store.set_policy_data({"bob": len(waited)}, path="/x/users")
                updated.release()
            await asyncio.sleep(0.001)

    # when the bundle is read, and for each of its two versions
    assert waited == [True] * 3
    assert opa.data == {"x": {"k": 2, "users": {"bob": 2}}}


@pytest.mark.asyncio
async def test_an_outer_file_is_parsed_once_for_all_files_added_under_it(
    opa: FakeOpaData, client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = {"k": 1, "x": {"0": {"own": 1}}}
    await client.load({"data.json": outer, "x/0/a/data.json": {"k": 0}})
    parsed: list[object] = []

    def encode(data: object) -> object:
        parsed.append(json.loads(json.dumps(data)))
        return policy_store_json(data)

    monkeypatch.setattr(data_files, "policy_store_json", encode)
    nested = {f"x/{number}/data.json": {"k": number} for number in range(5)}

    await client.update({"data.json": outer, "x/0/a/data.json": {"k": 0}, **nested})

    assert parsed.count(outer) == 1
    added = {str(number): {"k": number} for number in range(5)}
    assert opa.data == {"k": 1, "x": {**added, "0": {"k": 0, "a": {"k": 0}}}}


@pytest.mark.asyncio
async def test_a_file_added_over_a_commit_that_was_not_written_brings_all_of_it(
    opa: FakeOpaData, client: _Client
) -> None:
    """OPA still has the files of before that commit, and both have the outer file's value."""
    outer = {"data.json": {"x": {"own": 1}}}
    await client.load({**outer, "x/a/data.json": {"k": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/x/users")
    opa.faults = ["down"] * 100
    with pytest.raises(RetryError):
        await client.update({**outer, "x/a/data.json": {"k": 2}})
    opa.faults.clear()

    await client.update({**outer, "x/a/data.json": {"k": 2}, "x/data.json": {"n": 1}})

    assert opa.data == {"x": {"n": 1, "a": {"k": 2}, "users": {"bob": 1}}}
    assert client.copy() == opa.data


async def _commit_whose_second_request_fails_once(
    opa: FakeOpaData,
    client: _Client,
    files: _Documents,
    *,
    fault: Literal["down", "lost"],
    updated_path: str,
) -> None:
    """Stores the files, with a data update that waits for their folder before a request fails."""
    opa.writes.clear()
    opa.faults = ["held", fault]
    async with asyncio.timeout(STUCK), asyncio.TaskGroup() as tasks:
        tasks.create_task(client.update(files))
        await opa.holding.wait()
        tasks.create_task(client.store.set_policy_data({"bob": 1}, path=updated_path))
        await _until(lambda: len(client.store._data_lock._waiters) == 1)
        opa.release.set()


@pytest.mark.asyncio
async def test_a_data_update_is_written_after_the_last_attempt_to_write_the_files(
    opa: FakeOpaData, client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opa_client, "_CHANGES_PER_PATCH", 1)
    await client.load({"x/data.json": {"k": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/x/users")

    await _commit_whose_second_request_fails_once(
        opa,
        client,
        {"x/data.json": {"k": 1, "deep": {"a": 1}, "new": 1}},
        fault="down",
        updated_path="/x/deep/users",
    )

    assert opa.writes == [("PATCH", "")] * 4 + [("PUT", "/x/deep/users")]
    users = {"users": {"bob": 1}}
    assert opa.data == {"x": {"k": 1, "new": 1, "deep": {"a": 1, **users}, **users}}

    await client.update({"x/data.json": {"k": 1}})
    assert opa.data == {"x": {"k": 1, "deep": users, **users}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_data_update_after_a_lost_answer_is_in_opa_and_in_the_copy(
    opa: FakeOpaData, client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Made before the next attempt, it is in the copy without the files' values next to it."""
    monkeypatch.setattr(opa_client, "_CHANGES_PER_PATCH", 1)
    await client.load({"x/data.json": {"k": 1, "users": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/x/live")

    await _commit_whose_second_request_fails_once(
        opa,
        client,
        {"x/data.json": {"k": 2, "users": {"u0": {"r": 2}, "u1": {"r": 2}}}},
        fault="lost",
        updated_path="/x/users/u1",
    )

    users = {"u0": {"r": 2}, "u1": {"bob": 1}}
    assert opa.data == {"x": {"k": 2, "users": users, "live": {"bob": 1}}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_data_update_under_a_value_that_the_files_remove_is_not_erased(
    opa: FakeOpaData, client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Made before the next attempt, it goes when that one removes the value again."""
    monkeypatch.setattr(opa_client, "_CHANGES_PER_PATCH", 1)
    await client.load({"x/data.json": {"a": 2, "b": 1, "d": 1}})
    await client.store.set_policy_data({"bob": 1}, path="/x/live")

    await _commit_whose_second_request_fails_once(
        opa,
        client,
        {"x/data.json": {"b": 2, "d": 2}},
        fault="down",
        updated_path="/x/a/u0",
    )

    assert opa.data == {"x": {"b": 2, "d": 2, "a": {"u0": {"bob": 1}}, "live": {"bob": 1}}}
    assert client.copy() == opa.data


@pytest.mark.asyncio
async def test_a_commit_that_is_cancelled_between_two_attempts_leaves_its_folder_free(
    opa: FakeOpaData, client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until then, a data update under the folder waits as well."""
    waiting = asyncio.Event()

    async def wait_for_good(_seconds: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(OpaClient._write_data_files.retry, "sleep", wait_for_good)
    await client.load({"x/data.json": {"k": 1}})
    opa.faults = ["down"]
    async with asyncio.timeout(STUCK), asyncio.TaskGroup() as tasks:
        commit = tasks.create_task(client.update({"x/data.json": {"k": 2}}))
        await waiting.wait()
        update = tasks.create_task(client.store.set_policy_data({"bob": 1}, path="/x/users"))
        await _until(lambda: update.done() or len(client.store._data_lock._waiters) == 1)
        assert not update.done()
        commit.cancel()

    assert commit.cancelled()
    assert opa.data == {"x": {"k": 1, "users": {"bob": 1}}}


@pytest.mark.asyncio
async def test_a_commit_that_opa_refused_leaves_the_data_of_data_updates(
    opa: FakeOpaData, client: _Client
) -> None:
    """OPA takes all changes of a PATCH or none, and none that gives data to the path of a rule."""
    opa.rules = {("x", "taken")}
    await client.load({"x/data.json": {"mode": "file"}})
    await client.store.set_policy_data("update", path="/x/mode")
    with pytest.raises(UnexpectedStatusError) as refused:
        await client.update({"x/data.json": {"mode": "new", "taken": 2}})
    assert refused.value.status == 400

    await client.update({"x/data.json": {"k": 1}})

    assert opa.data == {"x": {"k": 1, "mode": "update"}}


@pytest.mark.asyncio
async def test_a_value_is_the_files_again_although_the_answer_to_its_write_was_lost(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"k": 1, "mode": "file"}})
    await client.store.set_policy_data("update", path="/x/mode")
    opa.faults = ["lost"]
    opa.faults += ["down"] * 100
    with pytest.raises(RetryError):
        await client.update({"x/data.json": {"k": 1, "mode": "new"}})
    opa.faults.clear()

    await client.update({"x/data.json": {"k": 1}})

    assert opa.data == {"x": {"k": 1}}


@pytest.mark.asyncio
async def test_a_data_update_under_a_key_of_a_file_leaves_the_files_other_values_there(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"x/data.json": {"users": {"bob": 1}}})
    await client.store.set_policy_data(1, path="/x/users/alice")

    await client.update({"x/data.json": {"users": {}}})

    assert opa.data == {"x": {"users": {"alice": 1}}}


@pytest.mark.asyncio
async def test_a_file_with_an_empty_key_replaces_the_data_of_others_with_a_warning(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.store.set_policy_data({"bob": 1}, path="/x/users")

    with capture_logs() as logs:
        await client.load({"x/data.json": {"": 1, "k": 1}})

    assert opa.data == {"x": {"": 1, "k": 1}}
    assert "replaces what data updates wrote at /x" in logs.combined


@pytest.mark.asyncio
async def test_a_list_at_the_root_is_put_in_an_object_with_one_warning(
    opa: FakeOpaData, client: _Client
) -> None:
    await client.load({"data.json": [1]})
    await client.store.set_policy_data({"bob": 1}, path="/users")

    with capture_logs() as logs:
        await client.update({"data.json": [2]})

    assert opa.data == {"items": [2], "users": {"bob": 1}}
    assert len([line for line in logs.text if "put a list on OPA's root document" in line]) == 1


@pytest.mark.parametrize("folder", [(), ("x",)])
def test_data_updates_away_from_the_files_data_are_not_remembered_one_by_one(
    folder: _Path,
) -> None:
    files = StoredDataFiles()
    bundle = _bundle(1, {folder: {"k": 1}}, None)
    files.take(bundle, read_data_files(bundle))
    files.data_stored()

    for number in range(100):
        files.others_wrote(("users", str(number), "role"))

    assert files._data.parts.keys() == {"users"}
    assert not files._data.parts["users"].parts


type _Path = tuple[str, ...]

FOLDERS: list[_Path] = [(), ("x",), ("x", "y"), ("z",)]


def _bundle(
    number: int,
    files: dict[_Path, dict[str, Any]],
    base: tuple[int, dict[_Path, dict[str, Any]]] | None,
    rng: random.Random | None = None,
) -> PolicyBundle:
    """A bundle of the files, whole or as a diff from a base, in any order."""
    old = {} if base is None else base[1]
    changed = [path for path in files if old.get(path) != files[path]]
    if rng is not None:
        rng.shuffle(changed)
    return PolicyBundle(
        manifest=["/".join([*path, "data.json"]) for path in changed],
        hash=str(number),
        old_hash=None if base is None else str(base[0]),
        data_modules=[
            DataModule(path="/".join(path) or ".", data=json.dumps(files[path])) for path in changed
        ],
        policy_modules=[],
        deleted_files=DeletedFiles(
            data_modules=[Path(*path) for path in old if path not in files], policy_modules=[]
        ),
    )


def _random_files(rng: random.Random) -> dict[_Path, dict[str, Any]]:
    """Files of some of the folders, whose keys are also the names of folders."""
    folders = [folder for folder in FOLDERS if rng.random() < 0.6] or FOLDERS[-1:]
    return {
        folder: {
            key: rng.randrange(3) if key == "a" else {"a": rng.randrange(3)}
            for key in ("a", "b", "x", "y")
            if rng.random() < 0.5
        }
        for folder in folders
    }


#: Each uses the one before it. A full bundle deletes them by name.
CHAIN = {
    "b.rego": "package users\n\nfound(name) := name\n",
    "a.rego": "package roles\n\nimport data.users\n\nof(name) := users.found(name)\n",
    "c.rego": "package app\n\nimport data.roles\n\ndefault admin := false\n",
}
RULE_AMONG_DATA = {"x/rules.rego": "package x\n\ndefault allow := false\n"}


def _random_policies(rng: random.Random) -> dict[str, str]:
    """The first few policies of the chain, and maybe a rule in the folder of a data file."""
    chosen = [*CHAIN.items()][: rng.randrange(len(CHAIN) + 1)]
    if rng.random() < 0.5:
        chosen += RULE_AMONG_DATA.items()
    return {name: f"{raw}# {rng.randrange(2)}\n" for name, raw in chosen}


def _with_policies(
    bundle: PolicyBundle, policies: dict[str, str], old: dict[str, str]
) -> PolicyBundle:
    changed = [name for name, raw in policies.items() if old.get(name) != raw]
    gone = [Path(name) for name in old if name not in policies]
    assert bundle.deleted_files is not None
    deleted = bundle.deleted_files.model_copy(update={"policy_modules": gone})
    modules = [
        RegoModule(path=name, package_name=policies[name].split()[1], rego=policies[name])
        for name in changed
    ]
    return bundle.model_copy(
        update={
            "manifest": [*bundle.manifest, *changed],
            "policy_modules": modules,
            "deleted_files": deleted,
        }
    )


def _put_at(document: dict[str, Any], path: _Path, value: object) -> None:
    for key in path[:-1]:
        document = document.setdefault(key, {})
    document[path[-1]] = value


def _expected(
    older: dict[str, Any], files: dict[_Path, dict[str, Any]], updates: dict[_Path, int]
) -> dict[str, Any]:
    """The older data, the files' over it, deeper folders over outer ones, and the updates'."""
    document = {"root": deepcopy(older)}
    for folder in sorted(files, key=len):
        _put_at(document, ("root", *folder), deepcopy(files[folder]))
    for path, value in updates.items():
        _put_at(document, ("root", *path), value)
    return document["root"]


def _without_empty(document: dict[str, Any]) -> dict[str, Any]:
    """The document without the objects that hold nothing, which a removal may leave."""
    kept = {
        key: _without_empty(value) if isinstance(value, dict) else value
        for key, value in document.items()
    }
    return {key: value for key, value in kept.items() if value != {}}


class _History:
    """Sends a store random commits and data updates, and knows what OPA must have then."""

    def __init__(
        self, opa_url: str, opa: FakeOpaData, policies: FakeOpaPolicies, rng: random.Random
    ) -> None:
        self._opa_url = opa_url
        self._opa = opa
        self._policies = policies
        self._rng = rng
        self._number = 0
        self.restart_client()

    def restart_client(self) -> None:
        """Starts a new client. OPA keeps its data, which the client knows nothing of."""
        self._store = OpaClient(self._opa_url, cache_policy_data=True)
        self._stored: tuple[int, dict[_Path, dict[str, Any]]] | None = None
        self._stored_policies: dict[str, str] = {}
        self._updates: dict[_Path, int] = {}
        #: What OPA has of before the client started, but for what data updates wrote over.
        self._older = {"root": deepcopy(self._opa.data)}
        #: The folders of all files sent since, also in commits that were not stored.
        self._folders: set[_Path] = set()

    async def update_data(self) -> None:
        """Writes or deletes a key that no file has, anywhere among the files' data."""
        folder = self._rng.choice([*FOLDERS, ("b",), ("x", "b"), ("x", "y", "b"), ("w",)])
        path = (*folder, self._rng.choice(["u1", "u2"]))
        self._forget_older(path)
        if self._updates.pop(path, None) is None:
            self._number += 1
            self._updates[path] = self._number
            await self._store.set_policy_data(self._number, path="/".join(path))
        else:
            await self._store.delete_policy_data(path="/".join(path))

    def _forget_older(self, path: _Path) -> None:
        document = self._older
        for key in ("root", *path)[:-1]:
            document = document.get(key, {})
        document.pop(("root", *path)[-1], None)

    async def commit(self) -> None:
        """Stores the bundle of a commit, whole or as a diff, and checks what OPA has then."""
        self._number += 1
        files, policies = _random_files(self._rng), _random_policies(self._rng)
        base = None if self._rng.random() < 0.2 else self._stored
        bundle = _bundle(self._number, files, base, self._rng)
        old_policies = {} if base is None else self._stored_policies
        self._folders |= files.keys()
        await self._store.set_policies(_with_policies(bundle, policies, old_policies))
        self._stored, self._stored_policies = (self._number, files), policies

        for folder in self._folders:
            self._forget_older(folder)
        older = self._older.get("root", {})
        assert _without_empty(self._opa.data) == _without_empty(
            _expected(older, files, self._updates)
        )
        assert self._policies.modules == policies
        expected = _expected({}, files, self._updates)
        copy = self._store._policy_data_cache
        assert copy is not None
        assert _without_empty(copy.get_data()) == _without_empty(expected)
        # what is left is in no file's folder, so that nobody knows whose it is
        self._opa.data, self._older = expected, {}


@pytest.mark.parametrize("seed", range(2))
@pytest.mark.asyncio
async def test_opa_has_the_newest_files_and_all_data_updates_after_any_history(
    opa: FakeOpaData, policies: FakeOpaPolicies, opa_url: str, seed: int
) -> None:
    """Commits, full bundles, data updates, client restarts and failed writes, in any order."""
    rng = random.Random(seed)  # noqa: S311  # a repeatable history, not a secret
    history = _History(opa_url, opa, policies, rng)
    for _ in range(15):
        if rng.random() < 0.1:
            history.restart_client()
        for _ in range(rng.randrange(3)):
            await history.update_data()
        opa.faults = [rng.choice([None, None, None, "down", "lost"]) for _ in range(6)]
        with suppress(RetryError):
            await history.commit()
        opa.faults.clear()

    await history.commit()
