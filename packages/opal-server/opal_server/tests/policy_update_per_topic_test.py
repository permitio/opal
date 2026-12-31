"""A policy update that changes many directories reaches every worker's clients on Postgres.

A policy update that changes many directories reaches the clients of every
worker on a Postgres backbone.

The server publishes a policy update on the topic of each changed directory
(``policy:<directory>``, ``<scope_id>:policy:<directory>`` for a scope), and
the backbone carries one broadcast per topic to the other workers and pods.
Each broadcast carried every changed directory, so a push that changes a few
hundred directories made every one of them 8000 bytes or more: Postgres's
NOTIFY refuses those, the broadcaster dropped them with an ERROR, and the
clients of the other workers missed the update. On a Postgres backbone such
an update is now published on each topic with that topic's directory only,
with a WARNING. This tree's client fetches every directory it subscribes to
at each policy update; an opal-client 0.9 the changed directories it
subscribes to. A client subscribed to one directory, to its parent or to the
root fetches what it fetched before, and one subscribed to a directory and a
directory under it loads the same policy. A 0.9 client subscribed to sibling
directories gets each in an update of its own and loads the changes of the
first only (its first fetch moves its policy hash to the new commit); this
tree's loads them all. An update whose broadcasts fit, and any update on
another backbone, is published as before: every topic with every changed
directory.

Each client case runs for this tree's opal-client and for an opal-client 0.9,
the release clients in the field run, which this tree cannot import: its
topics and its policy update callback, on pydantic v1 as it is.

The backbone is broadcaster's in-memory backend with Postgres's NOTIFY
payload limit emulated; no Postgres is contacted. A client of another worker
gets what reached the backbone, as that worker's reader hands it on.
"""

import json
import logging
from pathlib import Path
from typing import Any, cast, override

import git
import pydantic.v1
import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_client.config import opal_client_config
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.paths import PathUtils
from opal_common.schemas.policy import (
    PolicyUpdateMessage,
    PolicyUpdateMessageNotification,
)
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.policy.watcher.callbacks import (
    publications_of,
    publish_changed_directories,
)
from opal_server.pubsub import PubSub
from opal_server.scopes.service import NewCommitsCallbacks
from opal_server.tests.pg_like_backbone import PG_NOTIFY_MAX_PAYLOAD, PgLikeBackbone
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub

AUTHOR = git.Actor("test", "test@example.com")
POSTGRES = "postgres://opal:secret@db:5432/opal"
SCOPE_ID = "acme"
# A push of this many directories makes a broadcast that carries all of them
# far bigger than Postgres's NOTIFY takes; one of two directories fits.
MANY = 400
FEW = 2
SERVICE = "policies/service-{:03d}"
ONE_DIRECTORY = SERVICE.format(1)
SIBLINGS = [SERVICE.format(0), SERVICE.format(1)]
MOVED = "moved.rego"
CLIENTS = pytest.mark.parametrize(
    "subscription",
    [
        pytest.param(ONE_DIRECTORY, id="one directory"),
        pytest.param("policies", id="its parent directory"),
        pytest.param(".", id="the root"),
    ],
)
SIZES = pytest.mark.parametrize("count", [FEW, MANY], ids=["few", "many"])
_SPLIT = "A policy update of"


def _root(repo: git.Repo) -> Path:
    root = repo.working_tree_dir
    assert root is not None, "the repo has no working tree"
    return Path(root)


def _commit(repo: git.Repo, relpaths: list[str]) -> git.Commit:
    for relpath in relpaths:
        path = _root(repo) / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("package rules\n")
    # One git process for all of them: the index's add runs one per file.
    repo.git.add("--all")
    return repo.index.commit("update", author=AUTHOR, committer=AUTHOR)


def _push(repo_dir: Path, count: int) -> tuple[git.Commit, git.Commit]:
    """A repo at ``repo_dir`` with a push adding a policy file in each of ``count`` directories."""
    with git.Repo.init(repo_dir) as repo:
        old = _commit(repo, ["base.rego"])
        new = _commit(repo, [f"{SERVICE.format(n)}/rules.rego" for n in range(count)])
    return old, new


def _push_that_moves_a_file(repo_dir: Path, count: int) -> tuple[git.Commit, git.Commit]:
    """A repo at ``repo_dir`` with a push that also moves a file between SIBLINGS.

    A repo at ``repo_dir`` with a push that adds a policy file in each of
    ``count`` directories and moves a file from the second of SIBLINGS to the
    first, its package renamed after its new directory: git sees a file
    deleted and another added.
    """
    source, target = (Path(directory) / MOVED for directory in reversed(SIBLINGS))
    with git.Repo.init(repo_dir) as repo:
        root = _root(repo)
        (root / source).parent.mkdir(parents=True)
        (root / source).write_text("package service_001\n")
        old = _commit(repo, ["base.rego"])
        (root / source).unlink()
        (root / target).parent.mkdir(parents=True)
        (root / target).write_text("package service_000\n")
        new = _commit(repo, [f"{SERVICE.format(n)}/rules.rego" for n in range(count)])
    return old, new


def _changed_directories(count: int) -> list[str]:
    return [".", "policies", *(SERVICE.format(n) for n in range(count))]


@pytest.fixture
def backbone(monkeypatch: pytest.MonkeyPatch) -> PgLikeBackbone:
    """A Postgres backbone.

    A Postgres backbone: the server's BROADCAST_URI says so, and its
    broadcasts reach an in-memory backbone that refuses what NOTIFY does.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_URI", POSTGRES)
    return PgLikeBackbone()


def _worker(backbone: PgLikeBackbone) -> PubSub:
    """A worker that publishes through ``backbone``."""
    pubsub = _pubsub(broadcaster_uri=POSTGRES)
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None, "a worker on a backbone has a broadcaster"
    # The broadcaster opens a channel by calling this with its URL.
    broadcaster._broadcast_type = lambda _url: backbone.channel("memory://")
    return pubsub


class _Client:
    """An opal-client: the directories it fetches for each policy update it gets on ``topics``."""

    def __init__(self, topics: list[str]) -> None:
        self.topics = topics
        self.fetches: list[list[str]] = []

    async def on_policy_update(self, topic: str, data: dict[str, Any]) -> None:
        raise NotImplementedError

    async def receive(self, topic: str, data: dict[str, Any]) -> None:
        if topic in self.topics:
            await self.on_policy_update(topic, data)

    async def connect_to(self, worker: PubSub) -> None:
        """Subscribe to ``worker``'s own deliveries, as a client connected to it."""

        async def _deliver(subscription: Subscription, data: dict[str, Any]) -> None:
            await self.receive(subscription.topic, data)

        await worker.endpoint.subscribe(self.topics, _deliver)

    async def get_broadcasts(self, backbone: PgLikeBackbone) -> None:
        """Get what reached ``backbone``, as a client of another worker."""
        for note in backbone.published:
            [topic] = note["topics"]
            await self.receive(topic, note["data"])


class _ThisClient(_Client):
    """This tree's opal-client: its PolicyUpdater."""

    def __init__(self, *subscriptions: str) -> None:
        updater = PolicyUpdater(
            token="client-token",
            pubsub_url="ws://127.0.0.1:1/ws",
            subscription_directories=list(subscriptions),
            policy_store=MockPolicyStoreClient(),
        )
        super().__init__(updater.topics)

        # Stands in for PolicyUpdater.trigger_update_policy, with its signature.
        async def _fetch(
            directories: list[str] | None = None,
            force_full_update: bool = False,  # noqa: FBT001, FBT002  # the real one's signature
        ) -> None:
            del force_full_update  # what a fetch here records is its directories
            assert directories is not None, "a policy update names its directories"
            self.fetches.append(sorted(directories))

        updater.trigger_update_policy = _fetch
        self._updater = updater

    @override
    async def on_policy_update(self, topic: str, data: dict[str, Any]) -> None:
        await self._updater._update_policy_callback(data=data, topic=topic)


class _OldPolicyUpdateMessage(pydantic.v1.BaseModel):
    """PolicyUpdateMessage as opal-client 0.9 has it, on pydantic v1."""

    class Config:
        orm_mode = True

    old_policy_hash: str
    new_policy_hash: str
    changed_directories: list[str]


class _OldClient(_Client):
    """opal-client 0.9's PolicyUpdater (opal_client/policy/updater.py there).

    A client of the default scope subscribes to the topics of its
    directories, those under another one left out; a scope's client to the
    scope's root. It parses each update from the JSON the server sends and
    fetches the changed directories it subscribes to. An update it cannot
    parse fails the test (0.9 logs a warning and fetches nothing).
    """

    def __init__(self, *subscriptions: str) -> None:
        scope_id = opal_client_config.SCOPE_ID
        if scope_id == "default":
            roots = PathUtils.non_intersecting_directories([Path(d) for d in subscriptions])
            topics = [f"policy:{root}" for root in roots]
        else:
            topics = [f"{scope_id}:policy:."]
        super().__init__(topics)
        self._subscriptions = set(subscriptions)

    @override
    async def on_policy_update(self, topic: str, data: dict[str, Any]) -> None:
        del topic  # 0.9 fetches by the directories the message names
        message = _OldPolicyUpdateMessage(**json.loads(json.dumps(data)))
        changed = set(message.changed_directories)
        self.fetches.append(sorted(changed & self._subscriptions))


_ClientKind = type[_ThisClient] | type[_OldClient]
KINDS = pytest.mark.parametrize(
    "client_kind",
    [
        pytest.param(_ThisClient, id="this client"),
        pytest.param(_OldClient, id="a 0.9 client"),
    ],
)


def _maker(repo: git.Repo, directories: list[str]) -> BundleMaker:
    """The bundle maker of GET /policy for ``directories``: no directory is the whole repo."""
    in_directories = {Path(d) for d in directories} or {Path()}
    return BundleMaker(repo, in_directories=in_directories, extensions=[".rego"])


def _bundle(
    repo_dir: Path, directories: list[str], old: git.Commit, new: git.Commit
) -> dict[str, Any]:
    """The bundle the server sends a client at ``old`` that fetches ``directories``."""
    with git.Repo(repo_dir) as repo:
        bundle = _maker(repo, directories).make_diff_bundle(
            repo.commit(old.hexsha), repo.commit(new.hexsha)
        )
    return bundle.model_dump()


def _policy_files(repo_dir: Path, directories: list[str], commit: git.Commit) -> set[str]:
    """The policy files of ``directories`` at ``commit``: what a full bundle holds."""
    with git.Repo(repo_dir) as repo:
        bundle = _maker(repo, directories).make_bundle(repo.commit(commit.hexsha))
    return {module.path for module in bundle.policy_modules}


def _loaded_in_order(
    repo_dir: Path, subscriptions: list[str], fetches: list[list[str]], old: git.Commit
) -> set[str]:
    """The policy files a client of ``subscriptions`` holds after ``fetches``, in order.

    The policy files a client of ``subscriptions`` that held ``old`` holds
    once it applied the bundle of each of ``fetches`` in order. Each fetch's
    base hash is the store's: ``old`` for the first, then the hash of the
    bundle before it.
    """
    loaded = _policy_files(repo_dir, subscriptions, old)
    with git.Repo(repo_dir) as repo:
        head = repo.head.commit
        base = repo.commit(old.hexsha)
        for directories in fetches:
            bundle = _maker(repo, directories).make_diff_bundle(base, head)
            if bundle.deleted_files is not None:
                loaded -= {str(path) for path in bundle.deleted_files.policy_modules}
            loaded |= {module.path for module in bundle.policy_modules}
            base = repo.commit(bundle.hash)
    return loaded


def _refused_broadcasts(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The pub/sub library's line for each broadcast the backbone refused, which it dropped."""
    return [r.getMessage() for r in caplog.records if "refused a broadcast" in r.getMessage()]


async def _publish(worker: PubSub, old: git.Commit, new: git.Commit) -> None:
    publisher = ServerSideTopicPublisher(worker.endpoint)
    await publish_changed_directories(old, new, publisher, [".rego"])


# --- what reaches the backbone ----------------------------------------------------


@pytest.mark.asyncio
async def test_every_broadcast_of_a_policy_update_of_many_directories_is_sent(
    tmp_path: Path, backbone: PgLikeBackbone, caplog: pytest.LogCaptureFixture
) -> None:
    old, new = _push(tmp_path / "repo", MANY)
    caplog.set_level(logging.WARNING, logger="fastapi_ws_rpc")
    await _publish(_worker(backbone), old, new)

    topics = sorted(topic for note in backbone.published for topic in note["topics"])
    assert topics == sorted(f"policy:{d}" for d in _changed_directories(MANY))
    assert _refused_broadcasts(caplog) == []


@pytest.mark.asyncio
async def test_each_topic_of_a_split_update_carries_its_own_directory(
    tmp_path: Path, backbone: PgLikeBackbone
) -> None:
    old, new = _push(tmp_path / "repo", MANY)
    await _publish(_worker(backbone), old, new)

    assert backbone.published
    for note in backbone.published:
        [topic] = note["topics"]
        assert note["data"]["changed_directories"] == [topic[len("policy:") :]]
        assert note["data"]["old_policy_hash"] == old.hexsha
        assert note["data"]["new_policy_hash"] == new.hexsha


@pytest.mark.asyncio
async def test_a_split_update_is_logged_once_as_a_warning(
    tmp_path: Path, backbone: PgLikeBackbone
) -> None:
    old, new = _push(tmp_path / "repo", MANY)
    with capture_records() as logs:
        await _publish(_worker(backbone), old, new)

    [line] = starting_with(logs.emitted, _SPLIT)
    assert line["level"].name == "WARNING"
    assert f"{len(_changed_directories(MANY))} directories" in line["message"]
    assert str(PG_NOTIFY_MAX_PAYLOAD) in line["message"]
    assert "OPAL_POLICY_SUBSCRIPTION_DIRS" in line["message"]
    assert "opal-client before 0.10.0" in line["message"]
    assert "secret" not in line["message"]


@pytest.mark.asyncio
async def test_an_update_of_a_repo_without_policy_files_publishes_nothing(
    tmp_path: Path, backbone: PgLikeBackbone
) -> None:
    """A repo without policy files has no topic to measure.

    The watcher's notification of the whole repo names no directory when
    the repo has no policy file: there is no topic to measure.
    """
    with git.Repo.init(tmp_path / "repo") as repo:
        (_root(repo) / "README.md").write_text("no policy here\n")
        repo.git.add("--all")
        head = repo.index.commit("readme", author=AUTHOR, committer=AUTHOR)

    await _publish(_worker(backbone), head, head)

    assert backbone.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("is_diff", [False, True], ids=["every directory", "the changed ones"])
async def test_an_update_is_sent_whatever_the_name_of_a_directory(
    tmp_path: Path, backbone: PgLikeBackbone, *, is_diff: bool
) -> None:
    """A name that is not UTF-8 is sent as text, the same by both kinds of update.

    Mutation: the name as the commit's tree has it is no JSON, and nobody is told of any
    directory.
    """
    with git.Repo.init(tmp_path / "repo") as repo:
        old = _commit(repo, ["base.rego"])
        entry = f"100644,{old.tree['base.rego'].hexsha},name-\udce9/rules.rego"
        repo.git.update_index("--add", "--cacheinfo", entry)
        tree = repo.git.write_tree()
        made = git.Commit.create_from_tree(repo, tree, "add", author=AUTHOR, committer=AUTHOR)
        new = repo.commit(made.hexsha)

    await _publish(_worker(backbone), old if is_diff else new, new)

    topics = sorted(topic for note in backbone.published for topic in note["topics"])
    assert topics == ["policy:.", "policy:name-\ufffd"]
    for note in backbone.published:
        assert sorted(note["data"]["changed_directories"]) == [".", "name-\ufffd"]


@pytest.mark.asyncio
async def test_an_update_that_fits_is_not_split_and_logs_nothing(
    tmp_path: Path, backbone: PgLikeBackbone
) -> None:
    old, new = _push(tmp_path / "repo", FEW)
    with capture_records() as logs:
        await _publish(_worker(backbone), old, new)

    assert len(backbone.published) == len(_changed_directories(FEW))
    for note in backbone.published:
        assert note["data"]["changed_directories"] == _changed_directories(FEW)
    assert starting_with(logs.emitted, _SPLIT) == []


def _notification(directories: list[str]) -> PolicyUpdateMessageNotification:
    return PolicyUpdateMessageNotification(
        topics=[f"policy:{d}" for d in directories],
        update=PolicyUpdateMessage(
            old_policy_hash="a" * 40,
            new_policy_hash="b" * 40,
            changed_directories=directories,
        ),
    )


@pytest.mark.usefixtures("backbone")
def test_the_prefix_a_scope_puts_before_its_topics_counts_toward_the_limit() -> None:
    """The size is measured on the topics as published, a scope's prefix included.

    The most directories whose broadcasts fit without a prefix do not fit
    with a scope's: the size is measured on the topics as published.
    """
    prefix = "s" * 64 + ":"
    directories = ["."]
    while True:
        more = [*directories, f"d{len(directories):07d}"]
        if len(publications_of(_notification(more))) > 1:
            break
        directories = more

    assert len(publications_of(_notification(directories))) == 1
    assert len(publications_of(_notification(directories), prefix)) == len(directories)


# --- what each client fetches ------------------------------------------------------


@pytest.mark.asyncio
@SIZES
@CLIENTS
@KINDS
async def test_a_client_of_the_publishing_worker_fetches_what_it_did(
    tmp_path: Path,
    backbone: PgLikeBackbone,
    count: int,
    subscription: str,
    client_kind: _ClientKind,
) -> None:
    """This client fetches its own directory once, as on the base.

    On the base, every topic carried every changed directory, and this
    client fetched its own directory once.
    """
    old, new = _push(tmp_path / "repo", count)
    worker = _worker(backbone)
    client = client_kind(subscription)
    await client.connect_to(worker)

    await _publish(worker, old, new)

    assert client.fetches == [[subscription]]


@pytest.mark.asyncio
@SIZES
@CLIENTS
@KINDS
async def test_a_client_of_another_worker_fetches_what_one_of_the_publishing_worker_does(
    tmp_path: Path,
    backbone: PgLikeBackbone,
    count: int,
    subscription: str,
    client_kind: _ClientKind,
) -> None:
    old, new = _push(tmp_path / "repo", count)
    client = client_kind(subscription)

    await _publish(_worker(backbone), old, new)
    await client.get_broadcasts(backbone)

    assert client.fetches == [[subscription]]


@pytest.mark.asyncio
@SIZES
@KINDS
async def test_a_client_of_a_directory_and_one_under_it_loads_what_it_did(
    tmp_path: Path, backbone: PgLikeBackbone, count: int, client_kind: _ClientKind
) -> None:
    """It subscribes to the topic of the directory only.

    This client fetches both directories; a 0.9 client fetches both in an update that fits, and in a
    split one the directory alone, whose bundle holds the one under it.
    """
    repo_dir = tmp_path / "repo"
    old, new = _push(repo_dir, count)
    subscriptions = ["policies", ONE_DIRECTORY]
    client = client_kind(*subscriptions)

    await _publish(_worker(backbone), old, new)
    await client.get_broadcasts(backbone)

    assert len(client.fetches) == 1, client.fetches
    loaded = _bundle(repo_dir, client.fetches[0], old, new)
    assert f"{ONE_DIRECTORY}/rules.rego" in loaded["manifest"]
    assert loaded == _bundle(repo_dir, subscriptions, old, new)


@pytest.mark.asyncio
@KINDS
async def test_a_client_of_several_directories_gets_all_of_them_in_an_update_that_fits(
    tmp_path: Path, backbone: PgLikeBackbone, client_kind: _ClientKind
) -> None:
    """Its first fetch gets every changed directory it subscribes to.

    Each update it gets names every changed directory it subscribes to, so
    its first fetch, which moves its policy hash to the new commit, gets all
    of them.
    """
    old, new = _push(tmp_path / "repo", FEW)
    both = [SERVICE.format(0), SERVICE.format(1)]
    worker = _worker(backbone)
    local, remote = client_kind(*both), client_kind(*both)
    await local.connect_to(worker)

    await _publish(worker, old, new)
    await remote.get_broadcasts(backbone)

    assert local.fetches == [both, both]
    assert remote.fetches == [both, both]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_kind", "fetches"),
    [
        pytest.param(_ThisClient, [SIBLINGS, SIBLINGS], id="this client"),
        pytest.param(_OldClient, [[SIBLINGS[0]], [SIBLINGS[1]]], id="a 0.9 client"),
    ],
)
async def test_a_client_of_several_directories_gets_each_in_an_update_of_its_own_when_split(
    tmp_path: Path, backbone: PgLikeBackbone, client_kind: _ClientKind, fetches: list[list[str]]
) -> None:
    """Each directory comes in an update of its own.

    This client fetches every directory it subscribes to at each of them;
    a 0.9 client the one directory each names, what the WARNING of a split
    update says.
    """
    old, new = _push(tmp_path / "repo", MANY)
    client = client_kind(*SIBLINGS)

    await _publish(_worker(backbone), old, new)
    await client.get_broadcasts(backbone)

    assert sorted(client.fetches) == fetches


@pytest.mark.asyncio
async def test_a_client_of_sibling_directories_loads_every_change_of_a_split_update(
    tmp_path: Path, backbone: PgLikeBackbone
) -> None:
    """The first fetch brings the changes of every directory it subscribes to.

    Its first fetch moves the policy hash of its store to the new commit,
    so a later fetch of the same update gets an empty diff: the first one
    brings the changes of every directory it subscribes to.
    """
    repo_dir = tmp_path / "repo"
    old, new = _push_that_moves_a_file(repo_dir, MANY)
    client = _ThisClient(*SIBLINGS)

    await _publish(_worker(backbone), old, new)
    await client.get_broadcasts(backbone)

    loaded = _loaded_in_order(repo_dir, SIBLINGS, client.fetches, old)
    assert f"{SIBLINGS[0]}/{MOVED}" in loaded
    assert f"{SIBLINGS[1]}/{MOVED}" not in loaded
    assert loaded == _policy_files(repo_dir, SIBLINGS, new)


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", [None, "redis://redis:6379", "kafka://kafka:9092"])
@KINDS
async def test_other_backbones_get_every_directory_on_every_topic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uri: str | None, client_kind: _ClientKind
) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_URI", None)
    worker = _pubsub()
    # The backbone the update is published for. The worker has none, so that
    # no broadcast is sent anywhere.
    monkeypatch.setattr(opal_server_config, "BROADCAST_URI", uri)
    old, new = _push(tmp_path / "repo", MANY)
    both = [SERVICE.format(0), SERVICE.format(1)]
    client = client_kind(*both)
    await client.connect_to(worker)

    with capture_records() as logs:
        await _publish(worker, old, new)

    assert client.fetches == [both, both]
    assert starting_with(logs.emitted, _SPLIT) == []


# --- a scope's policy update -------------------------------------------------------


@pytest.mark.asyncio
@KINDS
async def test_a_scope_update_of_many_directories_reaches_its_clients_on_every_worker(
    tmp_path: Path,
    backbone: PgLikeBackbone,
    monkeypatch: pytest.MonkeyPatch,
    client_kind: _ClientKind,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = GitPolicyScopeSource(
        source_type="git",
        url="https://git.example.com/org/policy.git",
        auth=NoAuthData(),
    )
    _, new = _push(GitPolicyFetcher.repo_clone_path(tmp_path, source), MANY)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", SCOPE_ID)
    client = client_kind(".")
    callbacks = NewCommitsCallbacks(tmp_path, SCOPE_ID, source, _worker(backbone).endpoint)
    caplog.set_level(logging.WARNING, logger="fastapi_ws_rpc")

    # As the fetcher calls it at a first sync, through PolicyFetcherCallbacks.
    await cast(PolicyFetcherCallbacks, callbacks).on_update(None, new.hexsha)
    await client.get_broadcasts(backbone)

    topics = sorted(topic for note in backbone.published for topic in note["topics"])
    directories = _changed_directories(MANY)
    assert topics == sorted(f"{SCOPE_ID}:policy:{d}" for d in directories)
    assert _refused_broadcasts(caplog) == []
    assert client.fetches == [["."]]
