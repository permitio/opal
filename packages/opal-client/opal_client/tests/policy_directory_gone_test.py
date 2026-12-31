"""A client of several directories of a policy repo, one of which the repo does not have.

The server answers 404 to a request that names a directory that is not there, whatever else it
names. A client asks for all its directories at each update, so one that is gone must not keep the
updates of the others from it. The policies of the one that is gone leave the policy store.

The server here answers from a git repo as every release of opal-server does.
"""

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager
from pathlib import Path
from typing import override

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from git import Actor, Commit, Repo
from opal_client.config import opal_client_config
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import retry_waits
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.schemas.policy import DeletedFiles, PolicyBundle
from opal_common.schemas.store import StoreTransaction

STUCK = 30
#: The requests of one fetch before it gives up.
ATTEMPTS = 2
AUTHOR = Actor("A developer", "developer@example.com")
#: What the client subscribes to.
DIRECTORIES = ["team-a", "team-b"]
#: The client loads the files of both teams, and none of the others.
FILES = {
    ".manifest": "team-b/z.rego\nteam-b/y.rego\nteam-a/z.rego\nteam-a/y.rego\n",
    "root.rego": "package root",
    "team-a/y.rego": "package a.y",
    "team-a/z.rego": "package a.z",
    "team-a/data.json": '{"of": "a"}',
    "team-b/y.rego": "package b.y",
    "team-b/z.rego": "package b.z",
    "team-b/data.json": '{"of": "b"}',
    "team-b/deep/data.json": '{"of": "b, deep"}',
    "team-c/y.rego": "package c.y",
    "team-c/data.json": '{"of": "c"}',
}


def _without(directory: str, files: Mapping[str, str] = FILES) -> dict[str, str]:
    return {name: text for name, text in files.items() if not name.startswith(f"{directory}/")}


class _PolicyServer:
    """Serves the bundles of a git repo, and records the directories and base of each request."""

    def __init__(self, root: Path) -> None:
        self.git = Repo.init(root, initial_branch="master")
        self.asked: list[tuple[list[str], str | None]] = []
        self._root = root
        self._files: set[str] = set()
        app = web.Application()
        app.router.add_get("/policy", self._policy)
        self.server = TestServer(app)

    def commit(self, files: Mapping[str, str]) -> Commit:
        """Commits these files alone."""
        gone = sorted(self._files - files.keys())
        if gone:
            self.git.index.remove([str(self._root / name) for name in gone], working_tree=True)
        for name, text in files.items():
            path = self._root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git.index.add([str(self._root / name) for name in files])
        self._files = set(files)
        return self.git.index.commit("change", author=AUTHOR, committer=AUTHOR)

    def bundle(self, directories: list[str], base_hash: str | None) -> PolicyBundle:
        maker = BundleMaker(
            self.git,
            in_directories={Path(directory.removeprefix("/")) for directory in directories},
            extensions=[".rego", ".json"],
        )
        head = self.git.head.commit
        if base_hash is None:
            return maker.make_bundle(head)
        return maker.make_diff_bundle(self.git.commit(base_hash), head)

    async def _policy(self, request: web.Request) -> web.Response:
        directories = request.query.getall("path")
        base_hash = request.query.get("base_hash")
        self.asked.append((directories, base_hash))
        with CommitViewer(self.git.head.commit) as viewer:
            if not all(viewer.exists(Path(name.removeprefix("/"))) for name in directories):
                return web.json_response({"detail": "path not found"}, status=404)
        return web.json_response(self.bundle(directories, base_hash).model_dump(mode="json"))


class _Store(MockPolicyStoreClient):
    """A store of policy bundles: the files it has, and whether each transaction succeeded."""

    def __init__(self) -> None:
        super().__init__()
        self.version: str | None = None
        self.policies: set[str] = set()
        self.data: set[str] = set()
        self.bundles: list[PolicyBundle] = []
        self.transactions: list[bool] = []

    @override
    async def get_policy_version(self) -> str | None:
        return self.version

    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        if bundle.old_hash is None:
            self.policies.clear()
            self.data.clear()
        deleted = bundle.deleted_files or DeletedFiles()
        self.policies -= {str(file) for file in deleted.policy_modules}
        self.data -= {str(folder) for folder in deleted.data_modules}
        self.policies |= {module.path for module in bundle.policy_modules}
        self.data |= {module.path for module in bundle.data_modules}
        self.version = bundle.hash
        self.bundles.append(bundle)

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.transactions.append(transaction.success)

    def has_files_of(self, *directories: str) -> bool:
        """Whether it has the files that FILES has in the directories, and no others."""
        names = [Path(name) for name in FILES if name.startswith(tuple(directories))]
        return self.policies == {str(name) for name in names if name.suffix == ".rego"} and (
            self.data == {str(name.parent) for name in names if name.suffix == ".json"}
        )


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[_PolicyServer]:
    stand_in = _PolicyServer(tmp_path / "repo")
    yield stand_in
    stand_in.git.close()


@pytest_asyncio.fixture
async def policy_server(
    repo: _PolicyServer, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_PolicyServer]:
    await repo.server.start_server()
    base_url = str(repo.server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "SERVER_URL", base_url)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    monkeypatch.setattr(opal_client_config, "POLICY_SUBSCRIPTION_DIRS", DIRECTORIES)
    monkeypatch.setattr(
        opal_client_config,
        "POLICY_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=ATTEMPTS, wait_time=0),
    )
    # no fetch that failed is made again but for an update
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", 3600)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", 3600)
    try:
        yield repo
    finally:
        await repo.server.close()


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(0.005)


class _Client:
    """A client's policy updater, which the server tells of its commits."""

    def __init__(self, server: _PolicyServer, store: _Store) -> None:
        self.updater = PolicyUpdater(
            token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=store
        )
        self._server = server
        self._store = store

    async def connects(self) -> None:
        await self._updated(self.updater.trigger_update_policy)

    async def is_told_of(self, commit: Commit) -> None:
        notice = {
            "old_policy_hash": self._store.version or commit.hexsha,
            "new_policy_hash": commit.hexsha,
            "changed_directories": ["."],
        }
        await self._updated(lambda: self.updater._update_policy_callback(notice, topic="policy:."))

    async def _updated(self, update: Callable[[], Awaitable[None]]) -> None:
        done = len(self._store.transactions)
        await update()
        await _until(lambda: len(self._store.transactions) > done)


@asynccontextmanager
async def _client_of(server: _PolicyServer, store: _Store) -> AsyncGenerator[_Client]:
    client = _Client(server, store)
    client.updater._policy_update_task = asyncio.create_task(client.updater.handle_policy_updates())
    try:
        yield client
    finally:
        async with asyncio.timeout(STUCK):
            await client.updater.stop()


@pytest.mark.asyncio
async def test_the_other_directories_are_updated_and_the_policies_of_the_gone_one_leave(
    policy_server: _PolicyServer,
) -> None:
    store = _Store()
    policy_server.commit(FILES)
    async with _client_of(policy_server, store) as client:
        await client.connects()
        assert store.has_files_of("team-a", "team-b")

        changed = _without("team-b") | {"team-a/y.rego": "package a.y2", "root.rego": "package r"}
        await client.is_told_of(policy_server.commit(changed))
        assert store.has_files_of("team-a")
        assert [module.rego for module in store.bundles[-1].policy_modules] == ["package a.y2"]

        changed["team-a/y.rego"] = "package a.y3"
        await client.is_told_of(policy_server.commit(changed))
        assert [module.rego for module in store.bundles[-1].policy_modules] == ["package a.y3"]

        await client.is_told_of(policy_server.commit(FILES))
        assert store.has_files_of("team-a", "team-b")

    assert store.transactions == [True] * 4


@pytest.mark.asyncio
async def test_a_commit_that_only_removes_a_directory_takes_its_policies_away(
    policy_server: _PolicyServer,
) -> None:
    store = _Store()
    policy_server.commit(FILES)
    async with _client_of(policy_server, store) as client:
        await client.connects()
        await client.is_told_of(policy_server.commit(_without("team-b")))

    assert store.has_files_of("team-a")
    assert store.transactions == [True, True]


@pytest.mark.asyncio
async def test_a_client_that_starts_without_one_of_its_directories_gets_the_others(
    policy_server: _PolicyServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole repo is asked for once, and its files are in the order of the repo's manifest."""
    monkeypatch.setattr(opal_client_config, "POLICY_SUBSCRIPTION_DIRS", ["/team-a", "team-b"])
    store = _Store()
    policy_server.commit(_without("team-b"))
    async with _client_of(policy_server, store) as client:
        await client.connects()

    assert store.has_files_of("team-a")
    assert store.transactions == [True]
    assert [base_hash for directories, base_hash in policy_server.asked if "." in directories] == [
        None
    ]
    assert store.bundles[0].manifest == policy_server.bundle(["team-a"], None).manifest


@pytest.mark.asyncio
async def test_the_policies_stay_when_none_of_the_directories_is_there(
    policy_server: _PolicyServer,
) -> None:
    """As with a client of one directory: the update fails, and the next one is made of it too."""
    store = _Store()
    policy_server.commit(FILES)
    async with _client_of(policy_server, store) as client:
        await client.connects()
        await client.is_told_of(policy_server.commit(_without("team-a", _without("team-b"))))
        assert store.has_files_of("team-a", "team-b")
        assert client.updater._missed_fetch is not None

        await client.is_told_of(policy_server.commit(_without("team-b")))
        assert client.updater._missed_fetch is None

    assert store.has_files_of("team-a")
    assert store.transactions == [True, False, True]


@pytest.mark.asyncio
async def test_a_directory_with_no_policy_left_is_there(policy_server: _PolicyServer) -> None:
    """Its policies were deleted, and it was not: that is a change like any other."""
    store = _Store()
    policy_server.commit(FILES)
    async with _client_of(policy_server, store) as client:
        await client.connects()
        emptied = _without("team-a", _without("team-b")) | {"team-a/README.md": "No policy yet"}
        await client.is_told_of(policy_server.commit(emptied))

    assert store.has_files_of("no-team")
    assert store.transactions == [True, True]


@pytest.mark.asyncio
async def test_a_scope_is_asked_for_once_in_each_attempt(
    policy_server: _PolicyServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope has directories of its own: its 404 says that the server does not store it."""
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "a-scope")
    asked: list[list[str]] = []

    async def _no_scope(request: web.Request) -> web.Response:
        asked.append(sorted(request.query.getall("path")))
        return web.json_response({"detail": "no such scope"}, status=404)

    scopes = web.Application()
    scopes.router.add_get("/scopes/a-scope/policy", _no_scope)
    async with TestServer(scopes) as server:
        monkeypatch.setattr(opal_client_config, "SERVER_URL", str(server.make_url("")).rstrip("/"))
        store = _Store()
        async with _client_of(policy_server, store) as client:
            await client.connects()

    assert asked == [DIRECTORIES] * ATTEMPTS
    assert store.transactions == [False]
