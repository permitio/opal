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
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from git import Actor, Commit, Repo
from opal_client.policy_store.data_files import StoredDataFiles
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.fake_opa_data import FakeOpaData
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.schemas.policy import DataModule, DeletedFiles, PolicyBundle
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import RetryError, wait_none

type _Documents = Mapping[str, object]

STUCK = 10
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


@pytest_asyncio.fixture
async def opa_url(opa: FakeOpaData, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async def no_policies(_request: web.Request) -> web.Response:
        return web.json_response({"result": []})

    # the store's own attempts, whose wait is set when its module is imported
    monkeypatch.setattr(OpaClient._store_data_files_at.retry, "wait", wait_none())

    async def store_policy(_request: web.Request) -> web.Response:
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/v1/policies", no_policies)
    app.router.add_put("/v1/policies/{name}", store_policy)
    opa.add_routes(app)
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


def test_data_updates_away_from_the_data_files_are_not_remembered_one_by_one() -> None:
    files = StoredDataFiles()
    files.take(_bundle(1, {("x",): {"k": 1}}, None))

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
    return {
        folder: {
            key: rng.randrange(3) if key == "a" else {"a": rng.randrange(3)}
            for key in ("a", "b", "x", "y")
            if rng.random() < 0.5
        }
        for folder in FOLDERS
        if rng.random() < 0.6
    }


def _put_at(document: dict[str, Any], path: _Path, value: object) -> None:
    for key in path[:-1]:
        document = document.setdefault(key, {})
    document[path[-1]] = value


def _expected(files: dict[_Path, dict[str, Any]], updates: dict[_Path, int]) -> dict[str, Any]:
    """The files' data, those of deeper folders over those of outer ones, and the updates'."""
    document = {"root": {}}
    for folder in sorted(files, key=len):
        _put_at(document, ("root", *folder), json.loads(json.dumps(files[folder])))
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
    """Sends the store random commits and data updates, and knows what OPA must have then."""

    def __init__(self, store: OpaClient, opa: FakeOpaData, rng: random.Random) -> None:
        self._store = store
        self._opa = opa
        self._rng = rng
        self._number = 0
        self._stored: tuple[int, dict[_Path, dict[str, Any]]] | None = None
        self._updates: dict[_Path, int] = {}

    async def update_data(self) -> None:
        """Writes or deletes a key that no file has, anywhere among the files' data."""
        folder = self._rng.choice([*FOLDERS, ("b",), ("x", "b"), ("x", "y", "b"), ("w",)])
        path = (*folder, self._rng.choice(["u1", "u2"]))
        if self._updates.pop(path, None) is None:
            self._number += 1
            self._updates[path] = self._number
            await self._store.set_policy_data(self._number, path="/".join(path))
        else:
            await self._store.delete_policy_data(path="/".join(path))

    async def commit(self) -> None:
        """Stores the bundle of a commit, whole or as a diff, and checks what OPA has then."""
        self._number += 1
        files = _random_files(self._rng)
        base = None if self._rng.random() < 0.2 else self._stored
        await self._store.set_policies(_bundle(self._number, files, base, self._rng))
        self._stored = (self._number, files)

        expected = _without_empty(_expected(files, self._updates))
        assert _without_empty(self._opa.data) == expected
        copy = self._store._policy_data_cache
        assert copy is not None
        assert _without_empty(copy.get_data()) == expected


@pytest.mark.parametrize("seed", range(10))
@pytest.mark.asyncio
async def test_opa_has_the_newest_files_and_all_data_updates_after_any_history(
    opa: FakeOpaData, opa_url: str, seed: int
) -> None:
    """Commits, full bundles, data updates and failed writes, in any order."""
    rng = random.Random(seed)  # noqa: S311  # a repeatable history, not a secret
    history = _History(OpaClient(opa_url, cache_policy_data=True), opa, rng)
    for _ in range(40):
        if rng.random() < 0.5:
            await history.update_data()
        opa.faults = [rng.choice([None, None, None, "down", "lost"]) for _ in range(6)]
        with suppress(RetryError):
            await history.commit()
        opa.faults.clear()

    await history.commit()
