"""PUT /scopes with a ``revision``: an older PUT cannot replace a newer scope.

Whoever writes the scopes numbers each version of a scope. PUTs of one scope
can arrive out of order (a retry, two servers behind a load balancer), and the
one that arrived last used to win. A PUT whose revision is lower than the
stored scope's is now answered 200 with ``{"ignored": true}``: nothing of it is
stored, purged or published, and the stored scope's clients are told of its
policy and data again. One with the stored revision is a repeat: it is stored
and tells everyone again too.

Comparing the revision and storing the scope are one step in Redis (a script on
the scope's key), so two servers that get two PUTs at the same moment cannot
both store. A scope without a revision is stored as before, byte for byte.

The routes run here on the real ScopeRepository and RedisDB, over a stand-in for
the Redis client. What the script does in Redis itself is checked at the end,
against the Redis on 127.0.0.1:6379 (skipped where none answers).
"""

import asyncio
import base64
import itertools
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Self, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from httpx2 import Response
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.data import DataSourceConfig, DataSourceEntry
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import api as scopes_api
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests import redis_db_reconnect_test
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.redis_db_reconnect_test import _Store, requires_redis
from opal_server.tests.scope_fakes import DisabledAuthenticator, RecordingPubSub, git_scope
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

# The Redis of the tests at the end: that module's fixture.
store = redis_db_reconnect_test.store

_SEALING_KEY = f"k1:{base64.b64encode(bytes(range(32))).decode()}"
_OLD_URL = "https://git.example.test/old.git"
_NEW_URL = "https://git.example.test/new.git"
_METRIC = ("opal_server.scopes.put_ignored", None)


class _Redis:
    """The Redis calls a PUT, a GET and a DELETE of one scope make, on a dict.

    ``before_write`` holds what happens in Redis between a PUT's read of the
    record and its write over it (its script, or its SET NX of a new scope),
    one entry per write: another server's write. ``read_between`` holds what a
    reader gets after each command. ``read_errors`` holds what each of the next
    reads fails with, and ``read_error`` what every read fails with.
    """

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.before_write: list[Callable[[], None]] = []
        self.read_between: list[bytes | None] = []
        self.scripts = 0
        self.read_error: Exception | None = None
        self.read_errors: list[Exception] = []
        self.reads = 0
        self.reply_error: Exception | None = None

    def others_write(self) -> None:
        if self.before_write:
            self.before_write.pop(0)()

    def let_a_reader_in(self) -> None:
        self.read_between.append(self.values.get("permit.io/Scope:a"))

    async def get(self, key: str) -> bytes | None:
        self.reads += 1
        if self.read_errors:
            raise self.read_errors.pop(0)
        if self.read_error is not None:
            raise self.read_error
        self.let_a_reader_in()
        return self.values.get(key)

    async def set(self, key: str, value: str, *, nx: bool = False) -> bool | None:
        if nx:
            self.others_write()
            if key in self.values:
                return None
        self.values[key] = value.encode()
        self.let_a_reader_in()
        return True

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)
        self.let_a_reader_in()

    def pipeline(self, *, transaction: bool) -> _Pipeline:
        assert transaction is False
        return _Pipeline(self)


class _Pipeline:
    """RedisDB.replace_many's pipeline of scripts."""

    def __init__(self, redis: _Redis) -> None:
        self._redis = redis
        self._scripts: list[tuple[str, bytes, str]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    def eval(self, _script: str, _keys: int, key: str, expected: bytes, value: str) -> None:
        self._scripts.append((key, expected, value))

    async def execute(self) -> list[int]:
        return [self._run(*script) for script in self._scripts]

    def _run(self, key: str, expected: bytes, value: str) -> int:
        redis = self._redis
        redis.scripts += 1
        redis.others_write()
        held = redis.values.get(key, b"")
        stored = held in (expected, value.encode())
        if stored:
            redis.values[key] = value.encode()
        redis.let_a_reader_in()
        if redis.reply_error is not None:
            raise redis.reply_error
        return int(stored)


class _Server:
    """The scope routes on a store, and what they published."""

    def __init__(self, base_dir: Path) -> None:
        db = RedisDB("redis://localhost:1")
        self.redis = _Redis()
        db._redis = cast(Redis, self.redis)
        self.repository = ScopeRepository(db)
        self.pubsub = RecordingPubSub()
        endpoint = cast(PubSubEndpoint, self.pubsub)
        app = FastAPI()
        app.include_router(
            init_scope_router(
                self.repository,
                cast(JWTAuthenticator, DisabledAuthenticator()),
                endpoint,
                ScopesService(base_dir=base_dir, scopes=self.repository, pubsub_endpoint=endpoint),
            ),
            prefix="/scopes",
        )
        self.client = TestClient(app)

    def put(self, scope: Scope, **params: object) -> Response:
        return self.client.put(
            "/scopes", json=scope.model_dump(mode="json"), params=cast(dict[str, Any], params)
        )

    @property
    def raw(self) -> bytes:
        """The record of scope ``a`` as Redis holds it."""
        return self.redis.values["permit.io/Scope:a"]

    def write(self, scope: Scope) -> None:
        """Store ``scope`` as another server would, also in the middle of a request here."""
        record = scope.model_dump_json()
        keys = self.repository._keys
        if keys.sealing_key_id is not None:
            record = keys.seal("a", record.encode())
        self.redis.values["permit.io/Scope:a"] = record.encode()

    def stored(self) -> Scope:
        return asyncio.run(self.repository.get("a"))

    def published_on(self, topic: str) -> list[object]:
        return [data for topics, data in self.pubsub.published if topic in topics]

    def data_sent(self) -> list[str]:
        """The header of each data update sent to the scope's clients (see ``_scope``)."""
        return [
            cast(dict[str, Any], data)["entries"][0]["config"]["headers"]["Authorization"]
            for data in self.published_on("a:data:users")
        ]

    def syncs(self) -> list[object]:
        """The syncs this server asked for."""
        return self.published_on(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC)

    def purged(self) -> list[object]:
        """The source ids this server asked to purge."""
        return [
            cast(dict[str, object], data)["source_id"]
            for data in self.published_on(opal_server_config.SCOPES_PURGE_CHANNEL)
        ]


def _scope(revision: int | None = None, url: str = _OLD_URL, header: str = "") -> Scope:
    """Scope ``a`` on ``url``; with ``header``, with a data entry that sends it."""
    entries = [
        DataSourceEntry(
            url="https://data.example.test/users",
            config={"headers": {"Authorization": f"Bearer {header}"}},
            topics=["users"],
            dst_path="/users",
        )
    ]
    scope = git_scope("a", url)
    return scope.model_copy(
        update={"revision": revision, "data": DataSourceConfig(entries=entries if header else [])}
    )


#: The sync of a PUT that tells the scope's clients whatever commit they have.
_TELL_EVERYONE = {"scope_id": "a", "force_fetch": True, "repointed": True}


def _source_id(url: str) -> str:
    return GitPolicyFetcher.source_id(git_scope("a", url).policy)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    yield from cleared_fetcher_caches()


@pytest.fixture(params=[None, _SEALING_KEY], ids=["plain", "sealed"])
def server(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _Server:
    """The scope routes, on records stored as their JSON and on sealed ones."""
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", request.param)
    return _Server(tmp_path)


@pytest.mark.parametrize("force_fetch", [False, True])
def test_a_put_with_a_lower_revision_changes_nothing_and_tells_of_the_stored_scope_again(
    server: _Server, emitted: list[tuple[str, dict[str, str] | None]], *, force_fetch: bool
) -> None:
    """The late PUT names another repository and other data.

    It may repeat a PUT that was stored and told nobody, so the stored scope's
    clients are told of it, forced fetch or not. Mutation: without the
    comparison it is stored, the stored scope's source is purged and its own
    data published; publishing its own data and not the stored scope's, or a
    sync that is no repoint, fails here too.
    """
    server.write(_scope(10, _NEW_URL, header="new"))
    raw = server.raw

    with capture_records() as logs:
        response = server.put(_scope(9, _OLD_URL, header="old"), force_fetch=force_fetch)

    assert response.status_code == 200
    assert response.json() == {"ignored": True, "revision": 10}
    assert server.raw == raw
    assert server.redis.scripts == 0
    assert server.data_sent() == ["Bearer new"]
    assert server.syncs() == [_TELL_EVERYONE]
    assert len(server.pubsub.published) == 2
    assert emitted.count(_METRIC) == 1
    [line] = starting_with(logs.deployed, "Ignored a PUT of scope a")
    assert line["level"].name == "INFO"
    assert [record for record in logs.deployed if record["level"].no > line["level"].no] == []


@pytest.mark.parametrize("revision", [10, 11])
def test_a_put_with_the_same_or_a_higher_revision_is_stored_and_synced(
    server: _Server, revision: int, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    server.write(_scope(10, _OLD_URL))

    response = server.put(_scope(revision, _NEW_URL, header="new"))

    assert response.status_code == 201
    assert server.stored() == _scope(revision, _NEW_URL, header="new")
    assert server.purged() == [_source_id(_OLD_URL)]
    assert len(server.published_on("a:data:users")) == 1
    assert server.syncs() == [_TELL_EVERYONE]
    assert _METRIC not in emitted


@pytest.mark.parametrize("header", ["same", ""], ids=["data", "no-data"])
def test_a_put_with_the_stored_revision_tells_everyone_again(server: _Server, header: str) -> None:
    """It repeats the stored scope, which a PUT may have stored and then told nobody of.

    Mutation: comparing its content alone finds nothing changed, so the
    clients get neither the policy nor the data.
    """
    server.write(_scope(10, header=header))

    response = server.put(_scope(10, header=header))

    assert response.status_code == 201
    assert server.stored() == _scope(10, header=header)
    assert server.syncs() == [_TELL_EVERYONE]
    assert len(server.published_on("a:data:users")) == (1 if header else 0)
    assert server.purged() == []


@pytest.mark.parametrize("revision", [11, None])
def test_a_put_that_only_raises_the_revision_or_has_none_repeats_nothing(
    server: _Server, revision: int | None
) -> None:
    """The control of the test above: the same content, and not the stored number."""
    server.write(_scope(10, header="same"))

    assert server.put(_scope(revision, header="same")).status_code == 201

    assert server.syncs() == [{"scope_id": "a", "force_fetch": False, "repointed": False}]
    assert server.published_on("a:data:users") == []


def test_a_put_without_a_revision_is_stored_and_keeps_the_stored_one(server: _Server) -> None:
    """Mutation: storing the PUT as it came drops the revision, and the late 9 is stored."""
    server.write(_scope(10, _OLD_URL))

    unnumbered = server.put(_scope(None, _NEW_URL))
    late = server.put(_scope(9, _OLD_URL))

    assert (unnumbered.status_code, late.status_code) == (201, 200)
    assert server.stored() == _scope(10, _NEW_URL)


def test_the_first_put_with_a_revision_replaces_a_scope_that_has_none(server: _Server) -> None:
    server.write(_scope(None, _OLD_URL))

    first = server.put(_scope(0, _NEW_URL))

    assert first.status_code == 201
    assert server.stored() == _scope(0, _NEW_URL)
    assert server.purged() == [_source_id(_OLD_URL)]


def test_after_a_delete_any_revision_is_stored(server: _Server) -> None:
    """A DELETE is the way out of a revision that was set too high."""
    assert server.put(_scope(2**63 - 1)).status_code == 201
    assert server.put(_scope(9)).status_code == 200

    asyncio.run(server.repository.delete("a"))

    assert server.put(_scope(9)).status_code == 201
    assert server.stored().revision == 9


def test_a_scope_without_a_revision_is_stored_as_before(server: _Server) -> None:
    """The record is the one a model without the field writes, stored with a SET and no script.

    Mutation: a dump that holds ``"revision":null`` fails here.
    """
    scope = _scope(None, header="h")

    assert server.put(scope).status_code == 201
    assert server.put(_scope(None, _NEW_URL, header="h")).status_code == 201
    assert server.put(scope).status_code == 201

    record = server.repository._keys.open("a", server.raw)
    assert record == scope.model_dump_json(exclude={"revision"}).encode()
    assert list(json.loads(record)) == ["scope_id", "policy", "data"]
    assert server.redis.scripts == 0


def test_a_newer_scope_stored_by_another_server_meanwhile_is_kept(server: _Server) -> None:
    """Two servers read revision 9; the other one stores 11 before this one stores 10.

    Mutation: comparing here and storing with a plain SET replaces 11 by 10,
    and purges the source of a scope it did not replace.
    """
    server.write(_scope(9, _OLD_URL))
    server.redis.before_write = [lambda: server.write(_scope(11, _NEW_URL))]

    response = server.put(_scope(10, "https://git.example.test/late.git", header="late"))

    assert response.status_code == 200
    assert response.json() == {"ignored": True, "revision": 11}
    assert server.stored() == _scope(11, _NEW_URL)
    assert server.pubsub.published == [
        (opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, _TELL_EVERYONE)
    ]


def test_an_older_scope_stored_by_another_server_meanwhile_is_replaced(server: _Server) -> None:
    """This server's 11 read nothing; the other one stores 10 before it.

    The purge then names the source of the scope it did replace.
    """
    server.redis.before_write = [lambda: server.write(_scope(10, _OLD_URL))]

    response = server.put(_scope(11, _NEW_URL))

    assert response.status_code == 201
    assert server.redis.scripts == 2
    assert server.stored() == _scope(11, _NEW_URL)
    assert server.purged() == [_source_id(_OLD_URL)]


def test_a_put_without_a_revision_keeps_the_one_stored_meanwhile(server: _Server) -> None:
    server.write(_scope(10, _OLD_URL))
    server.redis.before_write = [lambda: server.write(_scope(11, _OLD_URL))]

    assert server.put(_scope(None, _NEW_URL)).status_code == 201

    assert server.stored() == _scope(11, _NEW_URL)


def test_a_new_scope_without_a_revision_keeps_the_one_stored_meanwhile(server: _Server) -> None:
    """It read no scope, and another server stores the first one with a number before it.

    Mutation: a plain SET of a new scope drops the number, and an older PUT is stored later.
    """
    server.redis.before_write = [lambda: server.write(_scope(10, _OLD_URL))]

    assert server.put(_scope(None, _NEW_URL)).status_code == 201

    assert server.stored() == _scope(10, _NEW_URL)
    assert server.purged() == [_source_id(_OLD_URL)]


def test_an_empty_record_is_replaced_only_while_it_is_empty(server: _Server) -> None:
    """No scope is readable there, and another server stores one before this PUT does.

    Mutation: a plain SET over the empty record drops the number, and an older PUT is stored later.
    """
    server.redis.values["permit.io/Scope:a"] = b""
    server.redis.before_write = [lambda: None, lambda: server.write(_scope(10, _OLD_URL))]

    assert server.put(_scope(None, _NEW_URL)).status_code == 201

    assert server.redis.before_write == []
    assert server.stored() == _scope(10, _NEW_URL)
    assert server.purged() == [_source_id(_OLD_URL)]


def test_a_scope_deleted_meanwhile_is_stored_as_a_new_one(server: _Server) -> None:
    """The source it had is purged all the same: this PUT may be what replaced it."""
    server.write(_scope(10, _OLD_URL))
    server.redis.before_write = [server.redis.values.clear]

    assert server.put(_scope(11, _NEW_URL)).status_code == 201

    assert server.stored() == _scope(11, _NEW_URL)
    assert server.purged() == [_source_id(_OLD_URL)]


@pytest.mark.parametrize(
    ("before", "revision", "meanwhile"),
    [(10, 11, 10), (10, None, 11), (None, 11, 10)],
    ids=["numbered", "unnumbered", "first-number"],
)
def test_what_a_put_changes_is_collected_over_all_its_tries(
    server: _Server, before: int | None, revision: int | None, meanwhile: int
) -> None:
    """The first try reads the old scope; the second finds the PUT's own content stored.

    So does a PUT whose write was stored while its reply was lost, when
    another write came before the client sent it again: only this request
    knows what the scope was before. Mutation: judging by the last record read
    purges nothing, publishes no data and asks for a sync that tells nobody.
    """
    server.write(_scope(before, _OLD_URL, header="old"))
    server.redis.before_write = [lambda: server.write(_scope(meanwhile, _NEW_URL, header="new"))]

    assert server.put(_scope(revision, _NEW_URL, header="new")).status_code == 201

    assert server.redis.scripts == 2
    assert server.purged() == [_source_id(_OLD_URL)]
    assert len(server.published_on("a:data:users")) == 1
    assert server.syncs() == [_TELL_EVERYONE]


def test_a_new_scope_whose_reply_was_lost_still_tells_everyone(server: _Server) -> None:
    """The client sends the SET NX again, which finds what the first one stored.

    Mutation: judging by the last record read, the PUT's own, asks for a sync that tells nobody
    and publishes no data.
    """
    scope = _scope(None, _NEW_URL, header="new")
    server.redis.before_write = [lambda: server.write(scope)]

    assert server.put(scope).status_code == 201

    assert server.stored() == scope
    assert len(server.published_on("a:data:users")) == 1
    assert server.syncs() == [_TELL_EVERYONE]


def test_a_scope_that_keeps_changing_is_answered_503_with_nothing_published(
    server: _Server,
) -> None:
    """Another write lands before each script: the PUT gives up, and says when to come back."""
    server.write(_scope(1, _OLD_URL))
    server.redis.before_write = [
        lambda revision=revision: server.write(_scope(revision, _OLD_URL))
        for revision in range(2, 2 + 2 * scopes_api._PUT_TRIES)
    ]

    response = server.put(_scope(99, _NEW_URL, header="new"))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert server.redis.scripts == scopes_api._PUT_TRIES
    assert server.stored() == _scope(1 + scopes_api._PUT_TRIES, _OLD_URL)
    assert server.pubsub.published == []


@pytest.mark.parametrize("revision", [3, None])
@pytest.mark.parametrize(
    "record",
    [b'{"scope_id": "a"', b"opal-sealed", b""],
    ids=["cut-off", "not-json", "empty"],
)
def test_a_record_that_cannot_be_read_is_replaced(
    server: _Server, record: bytes, revision: int | None
) -> None:
    """It counts as one without a number, and never blocks the PUT that repairs it.

    Mutation: a SET NX alone never replaces the empty one, and the PUT ends in a 503.
    """
    server.redis.values["permit.io/Scope:a"] = record

    assert server.put(_scope(revision)).status_code == 201

    assert server.stored() == _scope(revision)
    assert server.syncs() == [_TELL_EVERYONE]


@pytest.mark.parametrize(
    ("stored", "revision"),
    [(None, None), (None, 11), (10, None), (10, 10), (10, 11), (10, 9)],
)
def test_a_reader_always_finds_the_old_scope_or_the_new_one(
    server: _Server, stored: int | None, revision: int | None
) -> None:
    """A reader comes after each command that the PUT sends to Redis.

    A client that finds no scope starts without its policy. Mutation: deleting the record before
    storing the new one lets the reader find none.
    """
    server.write(_scope(stored, _OLD_URL))
    old = server.raw

    assert server.put(_scope(revision, _NEW_URL)).status_code in {200, 201}

    assert server.redis.read_between
    assert set(server.redis.read_between) <= {old, server.raw}


def test_a_store_that_cannot_be_read_does_not_pass_for_a_scope_without_a_revision(
    server: _Server,
) -> None:
    """Mutation: taking the failed read for a broken record stores 9 over 10."""
    server.write(_scope(10, _NEW_URL))
    server.redis.read_error = RedisConnectionError("Redis is down")

    with pytest.raises(RedisConnectionError):
        server.put(_scope(9, _OLD_URL))

    server.redis.read_error = None
    assert server.stored() == _scope(10, _NEW_URL)
    assert server.pubsub.published == []


@pytest.mark.parametrize(
    "error",
    [
        RedisConnectionError("Connection closed by server."),
        RedisTimeoutError("Timeout reading from socket"),
        ConnectionResetError("reset by peer"),
        TimeoutError("timed out"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_a_put_without_a_revision_reads_again_when_redis_fails_the_read(
    server: _Server, error: Exception
) -> None:
    """Mutation: with a single read the PUT drops the stored revision, and the late 9 is stored."""
    server.write(_scope(10, _OLD_URL, header="same"))
    server.redis.read_errors = [error]

    unnumbered = server.put(_scope(None, _NEW_URL, header="same"))
    late = server.put(_scope(9, _OLD_URL))

    assert (unnumbered.status_code, late.status_code) == (201, 200)
    assert server.stored() == _scope(10, _NEW_URL, header="same")
    assert server.purged() == [_source_id(_OLD_URL)]


def test_a_put_without_a_revision_is_stored_when_the_second_read_fails_too(
    server: _Server,
) -> None:
    """It reads twice and no more, and is stored with a plain SET, as before."""
    server.write(_scope(10, _OLD_URL))
    server.redis.read_error = RedisConnectionError("Redis is down")

    with capture_records() as logs:
        assert server.put(_scope(None, _NEW_URL)).status_code == 201

    assert server.redis.reads == 2
    assert len(starting_with(logs.deployed, "Could not read previous record for scope a")) == 1
    server.redis.read_error = None
    assert server.stored() == _scope(None, _NEW_URL)


def test_a_record_that_cannot_be_opened_is_read_once_before_it_is_replaced(
    server: _Server,
) -> None:
    """A second read finds the same. Mutation: reading again after any error reads it twice."""
    server.redis.values["permit.io/Scope:a"] = b'{"scope_id": "a"'

    assert server.put(_scope(None, _NEW_URL)).status_code == 201

    assert server.redis.reads == 1
    assert server.stored() == _scope(None, _NEW_URL)


def test_a_script_that_ran_and_lost_its_reply_still_purges_the_old_source(
    server: _Server,
) -> None:
    """A retry finds the new source stored, so only this request can name the old one."""
    server.write(_scope(10, _OLD_URL))
    server.redis.reply_error = RedisConnectionError("lost after the script ran")

    with pytest.raises(RedisConnectionError):
        server.put(_scope(11, _NEW_URL))

    assert server.stored() == _scope(11, _NEW_URL)
    assert server.purged() == [_source_id(_OLD_URL)]


def test_a_put_that_was_stored_and_failed_is_made_up_for_by_its_repeat(server: _Server) -> None:
    """So the failed one logs no WARNING of what a retry loses, as one without a revision does.

    Mutation: treating the stored revision like a higher one tells no client of the new policy
    and data.
    """
    server.write(_scope(10, _OLD_URL, header="old"))
    server.redis.reply_error = RedisConnectionError("lost after the script ran")
    with capture_records() as logs, pytest.raises(RedisConnectionError):
        server.put(_scope(11, _NEW_URL, header="new"))
    assert server.syncs() == []
    assert not starting_with(logs.emitted, "Repoint of scope a")
    assert not starting_with(logs.emitted, "The data update of scope a")
    server.redis.reply_error = None

    assert server.put(_scope(11, _NEW_URL, header="new")).status_code == 201

    assert server.syncs() == [_TELL_EVERYONE]
    assert len(server.published_on("a:data:users")) == 1


def test_a_put_that_failed_is_made_up_for_by_its_repeat_after_a_newer_one(
    server: _Server,
) -> None:
    """The newer PUT finds the source and the data stored already, and tells nobody of them.

    Mutation: ignoring the late repeat without a word leaves the scope's clients on the policy
    and the data of revision 9.
    """
    server.write(_scope(9, _OLD_URL, header="old"))
    server.redis.reply_error = RedisConnectionError("lost after the script ran")
    with pytest.raises(RedisConnectionError):
        server.put(_scope(10, _NEW_URL, header="new"))
    server.redis.reply_error = None
    assert server.put(_scope(11, _NEW_URL, header="new")).status_code == 201
    assert server.data_sent() == []
    assert _TELL_EVERYONE not in server.syncs()

    assert server.put(_scope(10, _NEW_URL, header="new")).status_code == 200

    assert server.data_sent() == ["Bearer new"]
    assert _TELL_EVERYONE in server.syncs()
    assert server.stored().revision == 11


def test_a_late_put_is_ignored_without_data_when_the_stored_scope_has_none(
    server: _Server,
) -> None:
    server.write(_scope(10))

    assert server.put(_scope(9, header="old")).status_code == 200

    assert server.pubsub.published == [
        (opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, _TELL_EVERYONE)
    ]


def test_a_late_put_is_not_refused_for_the_size_of_the_stored_scope_s_data(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit was lowered after the scope was stored.

    Mutation: letting the refusal out answers this PUT, which has no data, 413.
    """
    server.write(_scope(10, header="new"))
    monkeypatch.setattr(opal_server_config, "DATA_UPDATE_MAX_BYTES", 10)

    assert server.put(_scope(9)).status_code == 200

    assert server.data_sent() == []
    assert server.syncs() == [_TELL_EVERYONE]


def test_a_scope_is_read_with_its_revision_and_without_the_field_when_it_has_none(
    server: _Server,
) -> None:
    server.write(_scope(10))
    numbered = server.client.get("/scopes/a").json()
    server.write(_scope(None))
    unnumbered = server.client.get("/scopes/a").json()

    assert numbered["revision"] == 10
    assert "revision" not in unnumbered


@pytest.mark.parametrize("revision", [-1, 2**63, 1.0, 1.5, "10", True])
def test_a_revision_that_is_no_whole_number_in_range_is_refused(
    tmp_path: Path, revision: object
) -> None:
    server = _Server(tmp_path)
    body = git_scope("a", _OLD_URL).model_dump(mode="json") | {"revision": revision}

    response = server.client.put("/scopes", json=body)

    assert response.status_code == 422
    assert server.redis.values == {}


@pytest.mark.parametrize(
    ("held", "expected", "stored", "after"),
    [
        (None, b"", True, b"new"),
        (b"other", b"", False, b"other"),
        (b"old", b"old", True, b"new"),
        (b"other", b"old", False, b"other"),
        (None, b"old", False, None),
        (b"new", b"old", True, b"new"),
    ],
    ids=["new-key", "created", "unchanged", "changed", "deleted", "sent-twice"],
)
@requires_redis
@pytest.mark.asyncio
async def test_redis_stores_a_value_only_over_the_one_that_was_read(
    held: bytes | None, *, expected: bytes, stored: bool, after: bytes | None, store: _Store
) -> None:
    """What the script does in Redis.

    ``sent-twice``: the client sends a script again when its connection is
    lost before the reply. Mutation: a script that only compares with the value
    read reports the scope it has just stored as not stored.
    """
    if held is not None:
        await store.admin.set(store.key("a"), held)

    assert await store.db.replace_many([(store.key("a"), expected, "new")]) == [stored]

    assert await store.admin.get(store.key("a")) == after


@requires_redis
@pytest.mark.asyncio
async def test_redis_stores_a_new_value_only_where_there_is_none(store: _Store) -> None:
    """Mutation: a SET without NX replaces the first value."""
    stored = [await store.db.set_if_absent(store.key("a"), value) for value in ["one", "two"]]

    assert stored == [True, False]
    assert await store.admin.get(store.key("a")) == b"one"


@pytest.mark.parametrize("compared", [True, False], ids=["script", "set"])
@requires_redis
@pytest.mark.asyncio
async def test_a_reader_finds_a_value_while_it_is_replaced(
    store: _Store, *, compared: bool
) -> None:
    """A second client reads for as long as the value is replaced, 200 times over.

    Mutation: a DEL and a SET in place of either write let it find no value.
    """
    key = store.key("a")
    values = [f"value-{n}" for n in range(201)]
    await store.admin.set(key, values[0])
    is_reading, is_done = asyncio.Event(), asyncio.Event()

    async def _read() -> set[bytes | str | None]:
        found: set[bytes | str | None] = set()
        while not is_done.is_set():
            found.add(await store.admin.get(key))
            is_reading.set()
        return found

    async with asyncio.TaskGroup() as tasks:
        reader = tasks.create_task(_read())
        await is_reading.wait()
        for held, value in itertools.pairwise(values):
            if compared:
                assert await store.db.replace_many([(key, held.encode(), value)]) == [True]
            else:
                await store.db.set_text(key, value)
        is_done.set()

    assert reader.result() <= {value.encode() for value in values}


@requires_redis
@pytest.mark.asyncio
async def test_of_many_writers_that_read_the_same_record_one_stores(store: _Store) -> None:
    """Mutation: a GET and a SET in place of the script let several of them store."""
    await store.admin.set(store.key("a"), b"old")

    results = await asyncio.gather(
        *(store.db.replace_many([(store.key("a"), b"old", f"new-{i}")]) for i in range(20))
    )

    winners = [i for i, result in enumerate(results) if result == [True]]
    assert len(winners) == 1
    assert await store.admin.get(store.key("a")) == f"new-{winners[0]}".encode()
