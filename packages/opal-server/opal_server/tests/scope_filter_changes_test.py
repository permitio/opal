"""A PUT that changes only the filters of a scope reaches the clients that hold the branch's head.

The filters are the directories, extensions, manifest and bundle_ignore of a scope's source. No
commit comes with a change of them, so a client that holds the head was told of nothing, and one
that asked got the difference from the head to itself: no file the new filters let in, and none
to drop that they leave out.

Now the PUT stores when the filters changed, before it stores the scope, and its sync tells the
scope's clients whatever head they have. A request whose base_hash is a commit dated up to a day
after the change gets the whole policy, and one with a later commit the difference, as before.

The routes and the leader run here on the real ScopeRepository and SourceChanges, over a stand-in
for the Redis client, and on real clones of a repository on local disk.
"""

import base64
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pygit2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData, UserPassAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import api as scopes_api
from opal_server.scopes import source_changes
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.loader import DEFAULT_SCOPE_ID, load_scopes
from opal_server.scopes.record_encryption import RecordKeys
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_changes import SourceChanges, filters_fingerprint
from opal_server.scopes.task import ScopesPolicyWatcherTask
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.redis_db_reconnect_test import REDIS_HOST, REDIS_PORT, requires_redis
from opal_server.tests.repoint_notify_all_test import SCOPE_ID, PubSub
from opal_server.tests.scope_fakes import DisabledAuthenticator
from opal_server.tests.scope_redis_fake import FakeRedis
from opal_server.tests.token_cutoff_fakes import NOW, ManualTime

_WEBHOOK_TOPIC = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
_RECORD = f"permit.io/Scope:{SCOPE_ID}"
_DAY = 86_400
_WEEK = 7 * _DAY

# The files at the head of the repository of these tests, besides policy.rego and data.json at its
# root.
_FILES = {
    "a/one.rego": "package one\n",
    "a/data.json": '{"a": 1}',
    "b/two.rego": "package two\n",
    "order": "b/two.rego\na/one.rego\n",
}
# The filters a client's policy was made with, and the files they let through.
_BEFORE: Mapping[str, Any] = {"directories": ["a", "b"]}
_FILES_BEFORE = {"a/one.rego", "a/data.json", "b/two.rego"}


def _scope(url: str, *, revision: int | None = None, **source: Any) -> Scope:
    fields: dict[str, Any] = {"auth": NoAuthData(), **_BEFORE, **source}
    policy = GitPolicyScopeSource(source_type="git", url=url, branch="master", **fields)
    return Scope(scope_id=SCOPE_ID, policy=policy, revision=revision)


def _commit(origin: GitOrigin, files: Mapping[str, str], when: int) -> str:
    """Commit ``files`` (path -> text) on top of master, dated ``when``, and return its hash."""
    repo = origin.repo
    parent = repo[repo.references["refs/heads/master"].target]
    assert isinstance(parent, pygit2.Commit), parent
    index = pygit2.Index()
    index.read_tree(parent.tree)
    for path, text in files.items():
        blob = repo.create_blob(text.encode())
        index.add(pygit2.IndexEntry(path, blob, pygit2.enums.FileMode.BLOB))
    who = pygit2.Signature("opal-test", "opal-test@example.com", when, 0)
    tree = index.write_tree(repo)
    return str(repo.create_commit("refs/heads/master", who, who, "a commit", tree, [parent.id]))


class _Bed:
    """A server's scope routes and its leader, on one Redis."""

    def __init__(
        self, base_dir: Path, redis: FakeRedis | None = None, pubsub: PubSub | None = None
    ) -> None:
        self.redis = redis or FakeRedis()
        self.pubsub = pubsub or PubSub()
        db = self.redis.db()
        scopes = ScopeRepository(db)
        changes = SourceChanges(db)
        endpoint = cast(PubSubEndpoint, self.pubsub)
        self.service = ScopesService(base_dir, scopes, endpoint, source_changes=changes)
        app = FastAPI()
        app.include_router(
            init_scope_router(
                scopes,
                cast(JWTAuthenticator, DisabledAuthenticator()),
                endpoint,
                self.service,
                source_changes=changes,
            ),
            prefix="/scopes",
        )
        self._http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        )
        self._leader = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
        self._leader._service = ScopesService(base_dir, scopes, endpoint, source_changes=changes)
        self._delivered = 0

    async def put(self, scope: Scope) -> httpx.Response:
        return await self._http.put("/scopes", json=scope.model_dump(mode="json"))

    async def delete(self) -> httpx.Response:
        """DELETE the scope: its clone is removed, and the leader hears of it."""
        response = await self._http.delete(f"/scopes/{SCOPE_ID}")
        await self.service.stop()
        self._leader._service.forget_scope(SCOPE_ID)
        return response

    def store(self, scope: Scope) -> None:
        """Store ``scope`` as a server of an earlier release does: its record alone."""
        self.redis.values[_RECORD] = scope.model_dump_json().encode()

    async def policy(self, base_hash: str | None = None) -> httpx.Response:
        params = {} if base_hash is None else {"base_hash": base_hash}
        return await self._http.get(f"/scopes/{SCOPE_ID}/policy", params=params)

    def syncs(self) -> list[dict[str, Any]]:
        """The syncs the routes asked the leader for."""
        return [data for topics, data in self.pubsub.published if topics == _WEBHOOK_TOPIC]

    async def lead(self, data: dict[str, Any]) -> None:
        """Let the leader run one sync."""
        await self._leader.trigger(_WEBHOOK_TOPIC, data)

    async def deliver(self) -> None:
        """Let the leader run each sync asked for since the last time."""
        syncs = self.syncs()
        for data in syncs[self._delivered :]:
            await self.lead(data)
        self._delivered = len(syncs)

    async def sync(self) -> None:
        """A sync of the scope that no PUT asked for."""
        await self.lead({"scope_id": SCOPE_ID, "force_fetch": True})

    def changed_at(self) -> int | None:
        """The stored time of the last change of the scope's filters."""
        times = self.redis.hashes.get(source_changes._FILTERS_KEY, {})
        value = times.get(SCOPE_ID.encode())
        return None if value is None else int(value)


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    # No request here waits for a fetch or a clone: the test runs the leader's syncs itself.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(scopes_api, "_fresh_fetch_claims", OrderedDict())
    monkeypatch.setattr(scopes_api, "_ahead_first_held", OrderedDict())
    monkeypatch.setattr(scopes_api, "_branch_first_missed", OrderedDict())
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualTime:
    """The clock the changes are dated with."""
    clock = ManualTime()
    monkeypatch.setattr(source_changes, "time", clock)
    return clock


@pytest.fixture
def bed(tmp_path: Path) -> _Bed:
    return _Bed(tmp_path / "base")


@pytest.fixture
def origin(tmp_path: Path, make_origin: Callable[[Path], GitOrigin]) -> GitOrigin:
    return make_origin(tmp_path / "origin.git")


async def _client_at_the_head(bed: _Bed, origin: GitOrigin) -> str:
    """Store the scope with _BEFORE, and return the head whose policy its client then holds."""
    head = _commit(origin, _FILES, NOW - 3600)
    assert (await bed.put(_scope(origin.url))).status_code == 201
    await bed.deliver()
    held = (await bed.policy()).json()
    assert held["hash"] == head
    assert set(held["manifest"]) == _FILES_BEFORE
    # The fetch that a client with no policy asks for, which finds nothing new.
    await bed.deliver()
    return head


# --- a client that holds the head -------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "files"),
    [
        pytest.param(
            {"directories": ["."]}, {*_FILES_BEFORE, "policy.rego", "data.json"}, id="more files"
        ),
        pytest.param({"directories": ["b"]}, {"b/two.rego"}, id="fewer directories"),
        pytest.param({"extensions": [".json"]}, {"a/data.json"}, id="extensions"),
        pytest.param({"bundle_ignore": ["a/**"]}, {"b/two.rego"}, id="bundle_ignore"),
        pytest.param({"manifest": "order"}, _FILES_BEFORE, id="manifest"),
    ],
)
@pytest.mark.asyncio
async def test_a_client_that_holds_the_head_gets_the_policy_the_new_filters_make(
    bed: _Bed, origin: GitOrigin, changed: dict[str, Any], files: set[str]
) -> None:
    """It is told, though the head is the same, and asks with the head as its base_hash.

    Without the flag on the sync nobody tells it; without the time of the change it gets a
    difference with nothing in it.
    """
    head = await _client_at_the_head(bed, origin)
    told = len(bed.pubsub.published)

    assert (await bed.put(_scope(origin.url, **changed))).status_code == 201
    await bed.deliver()

    assert bed.pubsub.heads_told(told) == [head]
    bundle = (await bed.policy(head)).json()
    assert bundle["old_hash"] is None
    assert bundle["hash"] == head
    assert set(bundle["manifest"]) == files
    if "manifest" in changed:
        order = bundle["manifest"]
        assert order.index("b/two.rego") < order.index("a/one.rego")


@pytest.mark.parametrize(
    ("after_the_change", "is_whole"),
    [(-1, True), (_DAY, True), (_DAY + 1, False)],
    ids=["before", "a day after", "more than a day after"],
)
@pytest.mark.asyncio
async def test_the_difference_is_sent_again_from_a_commit_dated_a_day_after_the_change(
    bed: _Bed, origin: GitOrigin, after_the_change: int, *, is_whole: bool
) -> None:
    """A client may have got a commit dated before that with the old filters.

    The first two fail without the time of the change, or with a comparison that leaves out the
    day itself; the last with one that never sends a difference again.
    """
    await _client_at_the_head(bed, origin)
    await bed.put(_scope(origin.url, directories=["b"]))
    base = _commit(origin, {"b/three.rego": "package three\n"}, NOW + after_the_change)
    head = _commit(origin, {"b/four.rego": "package four\n"}, NOW + 3 * _DAY)
    await bed.deliver()

    bundle = (await bed.policy(base)).json()

    assert bundle["hash"] == head
    assert bundle["old_hash"] == (None if is_whole else base)
    everything = {"b/two.rego", "b/three.rego", "b/four.rego"}
    assert set(bundle["manifest"]) == (everything if is_whole else {"b/four.rego"})


@pytest.mark.asyncio
async def test_a_client_ahead_of_the_clone_is_not_sent_an_older_policy_after_a_change(
    bed: _Bed, origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the clone is behind the client is asked with the base_hash the client sent.

    Asked with none, as the bundle is then made, it gets the whole policy of the clone's older
    head. The wait for a fetch is on here, with no slot left for the request.
    """
    await _client_at_the_head(bed, origin)
    await bed.put(_scope(origin.url, directories=["b"]))
    await bed.deliver()
    newer = _commit(origin, {"b/three.rego": "package three\n"}, NOW + 60)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 10.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 1)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 1)

    response = await bed.policy(newer)

    assert response.status_code == 503, response.text


@pytest.mark.asyncio
async def test_a_scope_stored_again_with_other_filters_after_its_delete_sends_the_whole_policy(
    bed: _Bed, origin: GitOrigin
) -> None:
    """Its client held on to the policy it had: the PUT finds no record to compare with.

    Without the time the DELETE stores, the client gets a difference with nothing in it.
    """
    head = await _client_at_the_head(bed, origin)

    assert (await bed.delete()).status_code == 204
    assert (await bed.put(_scope(origin.url, directories=["b"]))).status_code == 201
    await bed.deliver()

    bundle = (await bed.policy(head)).json()
    assert bundle["old_hash"] is None
    assert set(bundle["manifest"]) == {"b/two.rego"}


# --- what a PUT stores, and when --------------------------------------------------


@pytest.mark.asyncio
async def test_the_time_of_the_change_is_stored_before_the_scope(
    bed: _Bed, origin: GitOrigin
) -> None:
    """A request that finds the new record between the two writes finds the time too."""
    await bed.put(_scope(origin.url))
    bed.redis.written.clear()

    await bed.put(_scope(origin.url, directories=["b"]))

    assert bed.redis.written == [source_changes._FILTERS_KEY, _RECORD]
    assert bed.changed_at() == NOW


@pytest.mark.asyncio
async def test_a_change_whose_put_failed_once_it_was_stored_reaches_the_clients_at_the_next_sync(
    bed: _Bed, origin: GitOrigin
) -> None:
    """The PUT asked for no sync, and its retry finds nothing changed.

    Without the filters in what the leader keeps of what it told, the clients stay with the old
    ones until the next commit, and longer when they reconnect.
    """
    head = await _client_at_the_head(bed, origin)
    told = len(bed.pubsub.published)
    bed.redis.reply_error = ConnectionError("lost after it was stored")
    assert (await bed.put(_scope(origin.url, directories=["b"]))).status_code == 500
    bed.redis.reply_error = None
    assert len(bed.pubsub.published) == told

    assert (await bed.put(_scope(origin.url, directories=["b"]))).status_code == 201
    await bed.deliver()

    assert bed.pubsub.heads_told(told) == [head]
    assert set((await bed.policy(head)).json()["manifest"]) == {"b/two.rego"}


@pytest.mark.asyncio
async def test_a_put_that_cannot_store_the_time_of_its_change_stores_nothing(
    bed: _Bed, origin: GitOrigin
) -> None:
    """The caller's retry then does it all. Stored without the time, the change reaches nobody."""
    await bed.put(_scope(origin.url))
    stored = bed.redis.values[_RECORD]
    published = len(bed.pubsub.published)
    bed.redis.hash_error = ConnectionError("Redis is away")

    response = await bed.put(_scope(origin.url, directories=["b"]))

    assert response.status_code == 500
    assert bed.redis.values[_RECORD] == stored
    assert len(bed.pubsub.published) == published


@pytest.mark.parametrize(
    "same",
    [
        pytest.param({}, id="nothing"),
        pytest.param({"directories": ["b/", "a", "./a"]}, id="directories written differently"),
        pytest.param({"extensions": [".json", ".rego"]}, id="extensions in another order"),
        pytest.param({"bundle_ignore": []}, id="an empty bundle_ignore"),
        pytest.param({"manifest": "./.manifest"}, id="manifest written differently"),
        pytest.param({"poll_updates": True}, id="poll_updates"),
        pytest.param({"auth": UserPassAuthData(username="u", password="p")}, id="auth"),
    ],
)
@pytest.mark.asyncio
async def test_a_put_with_the_same_filters_tells_nobody_and_stores_no_time(
    bed: _Bed, same: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the fields are compared as they are written, or any other field is.

    One clone for every credential here: with a clone of its own, other credentials are another
    source.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", False)
    url = "https://git.example.test/policy.git"
    await bed.put(_scope(url))

    assert (await bed.put(_scope(url, **same))).status_code == 201

    assert bed.syncs()[-1] == {"scope_id": SCOPE_ID, "force_fetch": False, "repointed": False}
    assert bed.changed_at() is None


@pytest.mark.asyncio
async def test_a_new_scope_stores_no_time(bed: _Bed) -> None:
    """Its clients have no policy of it yet; with a time they would get no difference for a day."""
    await bed.put(_scope("https://git.example.test/policy.git", directories=["b"]))

    assert bed.changed_at() is None


@pytest.mark.asyncio
async def test_a_put_that_an_older_revision_makes_ignored_changes_nothing(bed: _Bed) -> None:
    """Fails when the time is stored before the revisions are compared."""
    url = "https://git.example.test/policy.git"
    await bed.put(_scope(url, revision=10))
    published = len(bed.pubsub.published)

    response = await bed.put(_scope(url, revision=9, directories=["b"]))

    assert response.json() == {"ignored": True, "revision": 10}
    assert bed.changed_at() is None
    assert len(bed.pubsub.published) == published


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_counts_as_one_with_other_filters(bed: _Bed) -> None:
    """Nobody knows what its clients' policy was made with."""
    bed.redis.values[_RECORD] = b"no scope"

    assert (await bed.put(_scope("https://git.example.test/policy.git"))).status_code == 201

    assert bed.changed_at() == NOW


# --- a change that another server stored ------------------------------------------


@pytest.mark.asyncio
async def test_a_change_that_came_without_a_time_gets_one_before_the_clients_are_told(
    bed: _Bed, origin: GitOrigin
) -> None:
    """During a rollout a server of an earlier release may store it, which stores no time.

    The leader finds other filters than it told the clients of last. It tells nobody while it
    cannot store the time: a client told then would get a difference with nothing in it, and
    nothing would tell it again.
    """
    head = await _client_at_the_head(bed, origin)
    told = len(bed.pubsub.published)
    bed.store(_scope(origin.url, directories=["b"]))

    bed.redis.hash_error = ConnectionError("Redis is away")
    with capture_records() as logs:
        await bed.sync()
    assert bed.pubsub.heads_told(told) == []
    [warned] = starting_with(logs.emitted, f"Could not store that the filters of scope {SCOPE_ID}")
    assert warned["level"].name == "WARNING"

    bed.redis.hash_error = None
    await bed.sync()

    assert bed.pubsub.heads_told(told) == [head]
    assert bed.changed_at() == NOW
    assert set((await bed.policy(head)).json()["manifest"]) == {"b/two.rego"}


@pytest.mark.asyncio
async def test_a_sync_after_the_change_was_told_stores_no_later_time(
    bed: _Bed, origin: GitOrigin, clock: ManualTime
) -> None:
    """Each later time puts off the first difference the clients get again."""
    await _client_at_the_head(bed, origin)
    await bed.put(_scope(origin.url, directories=["b"]))
    await bed.deliver()

    clock.now = NOW + 60
    await bed.sync()

    assert bed.changed_at() == NOW


@pytest.mark.asyncio
async def test_a_leader_that_told_the_clients_nothing_yet_stores_no_time(
    bed: _Bed, origin: GitOrigin
) -> None:
    """It knows of no earlier filters: after its start it would date a change of every scope."""
    await _client_at_the_head(bed, origin)
    bed.store(_scope(origin.url, directories=["b"]))
    after_a_restart = _Bed(Path(opal_server_config.BASE_DIR), bed.redis)

    await after_a_restart.sync()

    assert bed.changed_at() is None


# --- without Redis ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_whole_policy_is_served_while_the_times_cannot_be_read(
    bed: _Bed, origin: GitOrigin
) -> None:
    """One WARNING for the outage, however many ask, and one line when it is over.

    Fails when a failed read fails the request, logs at each one, or counts as no change: the client
    was told of the change once, and gets a difference with nothing in it.
    """
    head = await _client_at_the_head(bed, origin)
    await bed.put(_scope(origin.url, directories=["b"]))
    await bed.deliver()
    bed.redis.hash_error = ConnectionError("Redis is away")

    with capture_records() as logs:
        during = [await bed.policy(head) for _ in range(3)]
        bed.redis.hash_error = None
        after = await bed.policy(head)

    for response in (*during, after):
        assert response.status_code == 200, response.text
        assert response.json()["old_hash"] is None
        assert response.json()["manifest"] == ["b/two.rego"]
    about = "from Redis when the sources of scopes last changed"
    [warned] = starting_with(logs.emitted, f"Could not read {about}")
    assert warned["level"].name == "WARNING"
    assert len(starting_with(logs.emitted, "Read from Redis again when the sources")) == 1


@pytest.mark.parametrize("has_a_base", [True, False])
@pytest.mark.asyncio
async def test_a_request_reads_when_the_source_changed_in_one_round_trip(
    bed: _Bed, origin: GitOrigin, *, has_a_base: bool
) -> None:
    """Whatever the client holds. Fails when the filters and the move are read one by one."""
    head = await _client_at_the_head(bed, origin)
    bed.redis.hash_reads = 0

    assert (await bed.policy(head if has_a_base else None)).json()["hash"] == head

    assert bed.redis.hash_reads == 1


# --- the scope default, which each leader stores at its start -----------------------


_DEFAULT_RECORD = f"permit.io/Scope:{DEFAULT_SCOPE_ID}"


async def _server_starts(
    redis: FakeRedis, origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, manifest: str
) -> _Bed:
    """A server with OPAL_POLICY_REPO_MANIFEST_PATH at ``manifest``, whose leader is a new one."""
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", origin.url)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_MAIN_BRANCH", "master")
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_MANIFEST_PATH", manifest)
    bed = _Bed(Path(opal_server_config.BASE_DIR), redis)
    await load_scopes(ScopeRepository(redis.db()))
    await bed.lead({"scope_id": DEFAULT_SCOPE_ID, "force_fetch": True})
    return bed


async def _default_policy(bed: _Bed, base_hash: str) -> dict[str, Any]:
    response = await bed._http.get(
        f"/scopes/{DEFAULT_SCOPE_ID}/policy", params={"base_hash": base_hash}
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_a_start_with_another_manifest_path_reaches_a_client_that_holds_the_head(
    origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It connects again after the start, and asks with the head as its base_hash.

    Fails when the start stores no time: the client gets a difference with nothing in it.
    """
    head = _commit(origin, _FILES, NOW - 3600)
    redis = FakeRedis()
    before = await _server_starts(redis, origin, monkeypatch, "")
    assert (await _default_policy(before, head))["old_hash"] == head

    after = await _server_starts(redis, origin, monkeypatch, "order")

    bundle = await _default_policy(after, head)
    assert (bundle["old_hash"], bundle["hash"]) == (None, head)
    order = bundle["manifest"]
    assert order.index("b/two.rego") < order.index("a/one.rego")


@pytest.mark.parametrize("path", ["order", "./order"])
@pytest.mark.asyncio
async def test_a_start_that_changes_no_filter_stores_no_time(
    origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Nor does the first one, which finds no scope. The record is stored each time."""
    redis = FakeRedis()
    await _server_starts(redis, origin, monkeypatch, "order")
    assert redis.written == [_DEFAULT_RECORD]

    await _server_starts(redis, origin, monkeypatch, path)

    assert redis.written == [_DEFAULT_RECORD] * 2


@pytest.mark.asyncio
async def test_servers_with_two_manifest_paths_that_start_in_turn_date_each_change_once(
    origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, clock: ManualTime
) -> None:
    """Each start that finds the other path stored changes what the clients are served.

    Fails when only the first change is dated: a client that got the policy of the last commit
    from the other path, a day later, keeps it.
    """
    redis = FakeRedis()
    dated: list[int] = []
    for hour, path in enumerate(["old", "new", "new", "old", "old", "new"]):
        clock.now = NOW + 3600 * hour
        await _server_starts(redis, origin, monkeypatch, path)
        times = redis.hashes.get(source_changes._FILTERS_KEY, {})
        dated += [(int(value) - NOW) // 3600 for value in times.values()]

    assert dated == [1, 1, 3, 3, 5]
    assert redis.written.count(source_changes._FILTERS_KEY) == 3


@pytest.mark.parametrize("sealed", [False, True], ids=["no scope", "sealed with a lost key"])
@pytest.mark.asyncio
async def test_a_start_over_a_record_it_cannot_read_stores_the_scope_and_the_time(
    origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, *, sealed: bool
) -> None:
    """The record may have had other filters. The time is stored first, and a WARNING says why."""
    lost = RecordKeys("lost:" + base64.b64encode(bytes(32)).decode(), [])
    redis = FakeRedis()
    redis.values[_DEFAULT_RECORD] = (
        lost.seal(DEFAULT_SCOPE_ID, b"{}").encode() if sealed else b'{"scope_id": "default"}'
    )

    with capture_records() as logs:
        await _server_starts(redis, origin, monkeypatch, "")

    assert redis.written == [source_changes._FILTERS_KEY, _DEFAULT_RECORD]
    [warned] = starting_with(logs.deployed, "Could not read the stored default scope")
    assert warned["level"].name == "WARNING"


# --- the store of the times --------------------------------------------------------


@pytest.mark.parametrize(
    "other",
    [
        {"directories": ["a"]},
        {"extensions": [".rego"]},
        {"bundle_ignore": ["a"]},
        {"manifest": "a/.manifest"},
        # Each value in the place of another one.
        {"directories": [".rego"], "extensions": ["a", "b"]},
    ],
)
def test_other_filters_have_another_fingerprint(other: dict[str, Any]) -> None:
    def fingerprint(**source: Any) -> str:
        return filters_fingerprint(_scope("https://git.example.test/policy.git", **source).policy)

    assert fingerprint(**other) != fingerprint()


@pytest_asyncio.fixture(params=["stand-in", pytest.param("redis", marks=requires_redis)])
async def times(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[SourceChanges, RedisDB]]:
    """The store of the times and its Redis: the stand-in, and the one on 127.0.0.1:6379."""
    if request.param == "stand-in":
        db = FakeRedis().db()
        yield SourceChanges(db), db
        return
    filters_key, moves_key = (f"opal-test:{uuid4().hex}" for _ in range(2))
    monkeypatch.setattr(source_changes, "_FILTERS_KEY", filters_key)
    monkeypatch.setattr(source_changes, "_MOVES_KEY", moves_key)
    db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")
    try:
        yield SourceChanges(db), db
    finally:
        await db.delete(filters_key)
        await db.delete(moves_key)
        await db.close()


async def _filters_at(changes: SourceChanges, scope_id: str) -> int | None:
    return (await changes.last_changes(scope_id, "no move")).filters_at


@pytest.mark.asyncio
async def test_the_time_of_a_change_and_of_a_move_are_told_apart(
    times: tuple[SourceChanges, RedisDB], clock: ManualTime
) -> None:
    """Fails when the two values of the one read are taken for each other."""
    changes, _ = times
    await changes.note_filter_change("a")
    clock.now = NOW + 5
    await changes.note_move("a place")

    assert await changes.last_changes("a", "a place") == (NOW, NOW + 5)
    assert await changes.last_changes("a", "another") == (NOW, None)
    assert await changes.last_changes("b", "a place") == (None, NOW + 5)


@pytest.mark.asyncio
async def test_the_times_of_moves_to_places_no_scope_is_on_are_forgotten_after_a_week(
    times: tuple[SourceChanges, RedisDB], clock: ManualTime
) -> None:
    """The place of a stored scope keeps its time, however old.

    Fails when a move is kept for as long as its scope is stored: each branch a scope was ever on
    would stay.
    """
    changes, _ = times
    for place in ["now", "before", "lately"]:
        clock.now = NOW + _WEEK if place == "lately" else NOW
        await changes.note_move(place)
    clock.now = NOW + _WEEK + 1

    await changes.forget_gone_scopes({"a"}, {"now"})

    left = [(await changes.last_changes("a", i)).moved_at for i in ["now", "before", "lately"]]
    assert left == [NOW, None, NOW + _WEEK]


@pytest.mark.asyncio
async def test_the_times_of_scopes_gone_for_a_week_are_forgotten(
    times: tuple[SourceChanges, RedisDB], clock: ManualTime
) -> None:
    """A stored scope keeps its time, however old, and a deleted one for a week."""
    changes, _ = times
    for scope_id in ["stored", "gone", "gone lately"]:
        clock.now = NOW + _WEEK if scope_id == "gone lately" else NOW
        await changes.note_filter_change(scope_id)
    clock.now = NOW + _WEEK + 1

    await changes.forget_gone_scopes({"stored"}, set())

    left = [await _filters_at(changes, i) for i in ["stored", "gone", "gone lately"]]
    assert left == [NOW, None, NOW + _WEEK]


@pytest.mark.asyncio
async def test_a_time_stored_again_since_the_sweep_read_it_stays(
    times: tuple[SourceChanges, RedisDB],
) -> None:
    """Fails when the script removes the field whatever it holds by then."""
    changes, db = times
    await changes.note_filter_change("a")
    await changes.note_filter_change("b")

    await db.run_script(
        source_changes._REMOVE_SCRIPT,
        source_changes._FILTERS_KEY,
        *(b"a", str(NOW - 1).encode()),
        *(b"b", str(NOW).encode()),
    )

    assert await _filters_at(changes, "a") == NOW
    assert await _filters_at(changes, "b") is None


@pytest.mark.parametrize("value", ["", "soon", "-5", "9" * 19])
@pytest.mark.asyncio
async def test_a_stored_value_that_is_no_time_counts_as_none(
    times: tuple[SourceChanges, RedisDB], value: str
) -> None:
    changes, db = times
    await db.set_hash_field(source_changes._FILTERS_KEY, "a", value)
    await db.set_hash_field(source_changes._MOVES_KEY, "a place", value)

    assert await changes.last_changes("a", "a place") == (None, None)
