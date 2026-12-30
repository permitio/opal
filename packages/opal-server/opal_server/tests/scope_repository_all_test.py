"""ScopeRepository's reads of many scopes take a few round trips and parse off the loop.

They read every stored scope, or those of the ids given, in a few round
trips of single-key commands.

A sync pass starts with all(). Read a key at a time, each scope cost a
round trip, and every record was parsed on the loop. SCAN pages of 1,000
keys are read with one pipeline of GETs each (an MGET would span hash
slots, which a Redis in cluster mode refuses), and the records are
parsed on a thread. get_many() and all_of() read their keys the same way,
1,000 GETs per pipeline.

first() reads the same pages, and stops at the first one that holds a scope
the caller looks for. It answers None only once every record was read: a
purge takes None for "no scope uses this clone".
"""

import asyncio
import base64
import fnmatch
import secrets
import threading
from collections.abc import Callable, Iterable
from typing import Any, Self, cast

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import redis_utils
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import scope_repository as scope_repository_module
from opal_server.scopes.purge import find_scope_sharing_source
from opal_server.scopes.record_encryption import RecordKeys, ScopeRecordError
from opal_server.scopes.scope_repository import ScopeRepository
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError


def _encoded(key: str | bytes) -> bytes:
    """A key as Redis stores it: redis-py sends a str key UTF-8 encoded."""
    return key.encode() if isinstance(key, str) else key


class _Pipeline:
    def __init__(self, redis: _Redis) -> None:
        self._redis = redis
        self._keys: list[bytes] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    def get(self, key: str | bytes) -> _Pipeline:
        self._keys.append(_encoded(key))
        return self

    async def execute(self) -> list[bytes | None]:
        self._redis.calls.append(f"PIPELINE {len(self._keys)} GET")
        await asyncio.sleep(self._redis.latency)
        if len(self._redis.calls) == self._redis.fails_at_call:
            msg = "Connection closed by server."
            raise RedisConnectionError(msg)
        return [self._redis.values.get(key) for key in self._keys]


class _Redis:
    """The redis.asyncio calls RedisDB.scan makes, answered as a Redis in cluster mode would.

    It answers them from a dict, counting the round trips: a command on keys
    of more than one hash slot is refused (CROSSSLOT).

    SCAN answers COUNT keys per call (10 when none is given, as Redis
    roughly does), in insertion order, the keys that do not match left
    out. Each round trip (a SCAN, a GET, a pipeline) takes ``latency``
    seconds. The pipeline that is round trip ``fails_at_call`` loses its
    connection.
    """

    def __init__(self, latency: float = 0.0) -> None:
        self.values: dict[bytes, bytes | None] = {}
        self.calls: list[str] = []
        self.latency = latency
        self.fails_at_call: int | None = None

    async def scan(
        self, cursor: int, match: str | None = None, count: int | None = None
    ) -> tuple[int, list[bytes]]:
        page = count or 10
        self.calls.append(f"SCAN {page}")
        await asyncio.sleep(self.latency)
        start = int(cursor)
        keys = list(self.values)
        following = start + page
        if following >= len(keys):
            following = 0
        found = keys[start : start + page]
        assert match is not None
        return following, [k for k in found if fnmatch.fnmatchcase(k.decode(), match)]

    async def get(self, key: str | bytes) -> bytes | None:
        self.calls.append("GET")
        await asyncio.sleep(self.latency)
        return self.values.get(_encoded(key))

    def pipeline(self, *, transaction: bool = True) -> _Pipeline:
        assert transaction is False, "a MULTI of keys in many slots is refused too"
        return _Pipeline(self)

    async def mget(self, keys: list[bytes]) -> list[bytes | None]:
        if len(keys) > 1:
            msg = "CROSSSLOT Keys in request don't hash to the same slot"
            raise ResponseError(msg)
        return [self.values.get(key) for key in keys]


def _scope(scope_id: str, url: str = "https://git.example.test/policy.git") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch="main",
            auth=NoAuthData(),
        ),
    )


def _stored(redis: _Redis, scope_ids: list[str]) -> ScopeRepository:
    for scope_id in scope_ids:
        key = f"permit.io/Scope:{scope_id}".encode()
        redis.values[key] = _scope(scope_id).model_dump_json().encode()
    return ScopeRepository(_db(redis))


def _store_sealed_with_a_lost_key(redis: _Redis, scope_id: str) -> None:
    """Store ``scope_id`` sealed with a key that the settings do not give."""
    key = f"k1:{base64.b64encode(secrets.token_bytes(32)).decode()}"
    record = _scope(scope_id).model_dump_json().encode()
    sealed = RecordKeys(key, []).seal(scope_id, record).encode()
    redis.values[f"permit.io/Scope:{scope_id}".encode()] = sealed


@pytest.mark.asyncio
async def test_every_stored_scope_is_read_one_pipeline_per_page_of_1000() -> None:
    """One round trip per SCAN page, with the page size asked for.

    Mutation: an MGET per page (refused across slots), a GET per key, or
    SCAN's default COUNT fails here.
    """
    redis = _Redis()
    ids = [f"s{i:04d}" for i in range(2500)]
    repository = _stored(redis, ids)

    scopes = await repository.all()

    assert sorted(s.scope_id for s in scopes) == ids
    assert redis_utils._SCAN_COUNT == 1000
    assert redis.calls == [
        "SCAN 1000",
        "PIPELINE 1000 GET",
        "SCAN 1000",
        "PIPELINE 1000 GET",
        "SCAN 1000",
        "PIPELINE 500 GET",
    ]


@pytest.mark.asyncio
async def test_a_page_with_no_scope_key_sends_no_read() -> None:
    """SCAN may answer a page with no key that matches: nothing is read for it."""
    redis = _Redis()
    for i in range(1000):
        redis.values[f"other:{i}".encode()] = b"{}"
    repository = _stored(redis, ["a"])

    scopes = await repository.all()

    assert [s.scope_id for s in scopes] == ["a"]
    assert redis.calls == ["SCAN 1000", "SCAN 1000", "PIPELINE 1 GET"]


@pytest.mark.asyncio
async def test_a_scope_deleted_between_the_scan_and_its_read_is_left_out() -> None:
    redis = _Redis()
    repository = _stored(redis, ["a", "b", "c"])
    redis.values[b"permit.io/Scope:b"] = None  # GET answers nil for a deleted key

    scopes = await repository.all()

    assert [s.scope_id for s in scopes] == ["a", "c"]


@pytest.mark.asyncio
async def test_a_record_that_does_not_parse_still_raises() -> None:
    redis = _Redis()
    repository = _stored(redis, ["a"])
    redis.values[b"permit.io/Scope:a"] = b"{not a scope"

    with pytest.raises(ValidationError):
        await repository.all()


@pytest.mark.parametrize("read", ["all", "first", "get_many", "all_of"])
@pytest.mark.asyncio
async def test_parsing_the_records_never_stalls_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Every record is parsed on another thread than the loop's.

    Mutation: parsing on the loop (no run_sync) fails here.
    """
    redis = _Redis()
    ids = [f"s{i:02d}" for i in range(30)]
    repository = _stored(redis, ids)
    parse = Scope.model_validate_json
    threads: list[int] = []

    def _recording_parse(*args: Any, **kwargs: Any) -> Scope:
        threads.append(threading.get_ident())
        return parse(*args, **kwargs)

    monkeypatch.setattr(Scope, "model_validate_json", _recording_parse)

    if read == "all":
        assert len(await repository.all()) == 30
    elif read == "first":
        assert await repository.first(lambda _scope: False) is None
    elif read == "all_of":
        assert len(await repository.all_of(ids)) == 30
    else:
        assert len(await repository.get_many(ids)) == 30

    assert len(threads) == 30
    assert threading.get_ident() not in threads, "parsed on the event loop"


# --- first ------------------------------------------------------------------------


def _named(scope_id: str) -> Callable[[Scope], bool]:
    return lambda scope: scope.scope_id == scope_id


@pytest.mark.parametrize(
    ("scope_id", "calls"),
    [
        ("s0999", ["SCAN 1000", "PIPELINE 1000 GET"]),
        ("s1000", ["SCAN 1000", "PIPELINE 1000 GET"] * 2),
    ],
    ids=["first-page", "second-page"],
)
@pytest.mark.asyncio
async def test_first_reads_no_page_after_the_one_with_a_match(
    scope_id: str, calls: list[str]
) -> None:
    """Mutation: reading every scope before looking (over all()) reads 3 pages and fails here."""
    redis = _Redis()
    repository = _stored(redis, [f"s{i:04d}" for i in range(2500)])

    found = await repository.first(_named(scope_id))

    assert found is not None
    assert found.scope_id == scope_id
    assert redis.calls == calls


@pytest.mark.asyncio
async def test_first_reads_every_page_before_it_says_none() -> None:
    redis = _Redis()
    repository = _stored(redis, [f"s{i:04d}" for i in range(2500)])

    assert await repository.first(_named("missing")) is None

    assert redis.calls == [
        "SCAN 1000",
        "PIPELINE 1000 GET",
        "SCAN 1000",
        "PIPELINE 1000 GET",
        "SCAN 1000",
        "PIPELINE 500 GET",
    ]


@pytest.mark.asyncio
async def test_first_of_an_empty_store_is_none() -> None:
    assert await _stored(_Redis(), []).first(lambda _scope: True) is None


@pytest.mark.asyncio
async def test_first_skips_a_scope_deleted_between_the_scan_and_its_read() -> None:
    """A deleted scope is no scope, and no record that could not be read either."""
    redis = _Redis()
    repository = _stored(redis, ["a", "b", "c"])
    redis.values[b"permit.io/Scope:b"] = None  # GET answers nil for a deleted key

    assert await repository.first(_named("b")) is None


@pytest.mark.parametrize("broken", ["not-a-scope", "sealed-with-a-lost-key"])
@pytest.mark.asyncio
async def test_first_says_none_only_when_it_could_read_every_record(broken: str) -> None:
    """A record that cannot be read may be the one the caller looks for.

    The error names the scope and nothing of its record.

    Mutation: leaving the record out, as all() does with a sealed one, answers None and fails
    here.
    """
    redis = _Redis()
    repository = _stored(redis, ["a", "b", "c"])
    if broken == "not-a-scope":
        redis.values[b"permit.io/Scope:b"] = b'{"scope_id": "b", "policy": "s3cret"}'
    else:
        _store_sealed_with_a_lost_key(redis, "b")

    with pytest.raises(ScopeRecordError) as raised:
        await repository.first(_named("missing"))

    assert raised.value.scope_id == "b"
    assert "s3cret" not in str(raised.value)


@pytest.mark.parametrize("scope_id", ["a", "c"], ids=["before", "after"])
@pytest.mark.asyncio
async def test_first_finds_a_match_beside_a_record_it_cannot_read(scope_id: str) -> None:
    """A match is an answer, whatever else is stored.

    Mutation: raising for the record as soon as it is read fails here.
    """
    redis = _Redis()
    repository = _stored(redis, ["a", "b", "c"])
    redis.values[b"permit.io/Scope:b"] = b"{not a scope"

    found = await repository.first(_named(scope_id))

    assert found is not None
    assert found.scope_id == scope_id


@pytest.mark.asyncio
async def test_first_raises_when_a_page_cannot_be_read() -> None:
    """Mutation: ending the read at the failed page answers None and fails here."""
    redis = _Redis()
    repository = _stored(redis, [f"s{i:04d}" for i in range(2500)])
    redis.fails_at_call = 4  # the values of the second page

    with pytest.raises(RedisConnectionError):
        await repository.first(_named("missing"))

    assert redis.calls == ["SCAN 1000", "PIPELINE 1000 GET"] * 2


@pytest.mark.asyncio
async def test_first_computes_a_pages_clone_ids_before_it_looks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller reads each scope's clone id on the event loop: its slow part ran before.

    Mutation: leaving compute_clone_ids out fails here.
    """
    steps: list[str] = []

    async def _compute(sources: Iterable[GitPolicyScopeSource]) -> None:
        steps.append(f"clone ids of {len(list(sources))}")

    def _look(scope: Scope) -> bool:
        steps.append(scope.scope_id)
        return False

    monkeypatch.setattr(scope_repository_module, "compute_clone_ids", _compute)

    await _stored(_Redis(), ["a", "b"]).first(_look)

    assert steps == ["clone ids of 2", "a", "b"]


@pytest.mark.asyncio
async def test_the_check_for_a_shared_clone_reads_one_page_when_a_scope_there_uses_it() -> None:
    """What a delete asks of the store, over the real repository.

    Mutation: find_scope_sharing_source over all() reads 3 pages and fails here.
    """
    redis = _Redis()
    repository = _stored(redis, [f"s{i:04d}" for i in range(2500)])
    shared = GitPolicyFetcher.source_id(_scope("deleted").policy)

    assert await find_scope_sharing_source(repository, shared) == "s0000"

    assert redis.calls == ["SCAN 1000", "PIPELINE 1000 GET"]


@pytest.mark.asyncio
async def test_the_check_for_a_shared_clone_raises_when_a_record_cannot_be_read() -> None:
    """None would let a purge drop a clone that the unread scope may use."""
    redis = _Redis()
    repository = _stored(redis, ["a", "b"])
    unused = GitPolicyFetcher.source_id(_scope("x", "https://git.example.test/x.git").policy)
    assert await find_scope_sharing_source(repository, unused) is None

    _store_sealed_with_a_lost_key(redis, "b")

    with pytest.raises(ScopeRecordError):
        await find_scope_sharing_source(repository, unused)


# --- get_many ---------------------------------------------------------------------


def _db(redis: _Redis) -> RedisDB:
    db = RedisDB("redis://localhost:1")
    db._redis = cast(Redis, redis)
    return db


@pytest.mark.asyncio
async def test_get_many_reads_up_to_1000_keys_per_pipeline_in_the_keys_order() -> None:
    """Each key's value where it was asked for, None for a key that is not there.

    Mutation: an MGET (refused across slots), a GET per key, or one
    pipeline of every key fails here.
    """
    redis = _Redis()
    keys = [f"k{i:04d}" for i in reversed(range(2500))]
    for i, key in enumerate(keys):
        if i % 7:
            redis.values[key.encode()] = f"v-{key}".encode()

    values = await _db(redis).get_many(keys)

    assert values == [f"v-{key}".encode() if i % 7 else None for i, key in enumerate(keys)]
    assert redis.calls == [
        "PIPELINE 1000 GET",
        "PIPELINE 1000 GET",
        "PIPELINE 500 GET",
    ]


@pytest.mark.asyncio
async def test_get_many_returns_the_stored_scopes_and_skips_the_missing_ids() -> None:
    redis = _Redis()
    repository = _stored(redis, ["a", "c"])

    found = await repository.get_many(["c", "missing", "a"])

    assert {scope_id: s.scope_id for scope_id, s in found.items()} == {
        "a": "a",
        "c": "c",
    }
    assert redis.calls == ["PIPELINE 3 GET"]


@pytest.mark.asyncio
async def test_get_many_of_no_id_sends_nothing() -> None:
    redis = _Redis()
    repository = _stored(redis, ["a"])

    assert await repository.get_many([]) == {}
    assert redis.calls == []


@pytest.mark.asyncio
async def test_get_many_raises_for_a_record_that_does_not_parse() -> None:
    """As get() does: a record that is there but is no scope is corruption, not a missing scope."""
    redis = _Redis()
    repository = _stored(redis, ["a", "b"])
    redis.values[b"permit.io/Scope:b"] = b"{not a scope"

    with pytest.raises(ValidationError):
        await repository.get_many(["a", "b"])


@pytest.mark.asyncio
async def test_get_many_raises_for_a_sealed_record_that_does_not_open() -> None:
    """get_many raises for a record it cannot read, as get() does.

    all() leaves such a record out with an ERROR, but the reader of get_many
    asked for that scope, and a scope left out would read as deleted.
    """
    redis = _Redis()
    repository = _stored(redis, ["a"])
    _store_sealed_with_a_lost_key(redis, "b")

    with pytest.raises(ScopeRecordError) as raised:
        await repository.get_many(["a", "b"])

    assert raised.value.scope_id == "b"


@pytest.mark.asyncio
async def test_get_many_computes_the_clone_ids_of_the_found_scopes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slow part of the clone ids runs once, over every scope found.

    Every reader computes a scope's clone id next; its slow part runs once
    for them all, not once per scope.
    """
    calls: list[list[str]] = []

    async def _compute(sources: Iterable[GitPolicyScopeSource]) -> None:
        calls.append(sorted(source.url for source in sources))

    monkeypatch.setattr(scope_repository_module, "compute_clone_ids", _compute)
    redis = _Redis()
    repository = _stored(redis, ["a", "b", "c"])

    await repository.get_many(["a", "b", "missing", "c"])

    assert calls == [["https://git.example.test/policy.git"] * 3]


# --- all_of -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_of_reads_the_records_of_its_ids_alone() -> None:
    """An id with no record is left out.

    Mutation: reading every record and leaving out the others sends a SCAN and fails here.
    """
    redis = _Redis()
    repository = _stored(redis, ["a", "b", "c"])

    found = await repository.all_of(["c", "missing", "a"])

    assert [scope.scope_id for scope in found] == ["c", "a"]
    assert redis.calls == ["PIPELINE 3 GET"]


@pytest.mark.asyncio
async def test_all_of_leaves_out_a_sealed_record_that_does_not_open_with_an_error() -> None:
    """As all() does: one scope whose key is lost must not end a pass over the others.

    Mutation: reading them with get_many(), which raises for such a record, fails here.
    """
    redis = _Redis()
    repository = _stored(redis, ["a", "c"])
    _store_sealed_with_a_lost_key(redis, "b")

    with capture_records() as logs:
        found = await repository.all_of(["a", "b", "c"])

    assert [scope.scope_id for scope in found] == ["a", "c"]
    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert len(errors) == 1
    assert "scope b is left out of this read" in errors[0]


@pytest.mark.asyncio
async def test_all_of_raises_for_a_record_that_does_not_parse() -> None:
    redis = _Redis()
    repository = _stored(redis, ["a", "b"])
    redis.values[b"permit.io/Scope:b"] = b"{not a scope"

    with pytest.raises(ValidationError):
        await repository.all_of(["a", "b"])
