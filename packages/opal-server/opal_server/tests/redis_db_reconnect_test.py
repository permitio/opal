"""RedisDB, the scope store's client, after Redis closes its connections; and what it sends.

A command or a pipeline that fails on a closed connection is sent once more,
on a new one. And what it says to Redis: RESP2, and nothing deprecated.

A Redis restart closes every connection in the client's pool, as does a
Redis ``timeout`` on idle ones. The pool hands such a connection out as
if it were open, so the first command on each one failed with
ConnectionError: the first refresh, ``PUT /scopes``, scope read or policy
request after a restart answered 500.

The tests run against the Redis on 127.0.0.1:6379, the unit job's service,
and close the store's connections from Redis's side (CLIENT KILL). They
skip where no Redis answers there. redis-py 8 checks a pooled connection as
it hands it out, which races with Redis closing it, so without the store's
retry these pass or fail by timing: the test that needs the retry runs
against a stand-in that closes a connection on the command sent on it.
"""

import asyncio
import os
import socket
import tempfile
import uuid
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
import redis.asyncio as redis
from opal_common.tests.keyless_start import free_port
from opal_server.redis_utils import RedisDB
from opal_server.tests.preload_reset_test import _read_command
from pydantic import BaseModel
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import MaxConnectionsError

REDIS_HOST = "127.0.0.1"
REDIS_PORT = 6379


def _redis_answers() -> bool:
    try:
        with socket.create_connection((REDIS_HOST, REDIS_PORT), timeout=1) as sock:
            sock.sendall(b"PING\r\n")
            return sock.recv(7) == b"+PONG\r\n"
    except OSError:
        return False


# With TESTS_REQUIRE_REDIS=1, as in CI, the tests run and fail without one.
requires_redis = pytest.mark.skipif(
    os.environ.get("TESTS_REQUIRE_REDIS") != "1" and not _redis_answers(),
    reason=(
        f"no Redis answers PING on {REDIS_HOST}:{REDIS_PORT} without a password. "
        "Skipped rather than passed: without a Redis these assert nothing."
    ),
)


class _Record(BaseModel):
    value: str


@dataclass
class _Store:
    db: RedisDB
    admin: redis.Redis
    client_name: str
    prefix: str

    def key(self, name: str) -> str:
        return f"{self.prefix}{name}"

    async def close_connections(self) -> int:
        """Close every connection the store's client has open, and return how many it closed.

        They are closed from Redis's side, as a Redis restart does.
        """
        ids = [
            client["id"]
            for client in await self.admin.client_list()
            if client["name"] == self.client_name
        ]
        assert ids, "the store's client has no open connection to close"
        for client_id in ids:
            await self.admin.client_kill_filter(_id=client_id)
        return len(ids)


@pytest_asyncio.fixture
async def store() -> AsyncIterator[_Store]:
    """A RedisDB whose connections carry a name of their own, and a second client to close them.

    The store has a key prefix of its own, its keys deleted at the end.
    """
    tag = uuid.uuid4().hex
    client_name = f"opal-test-{tag}"
    db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}?client_name={client_name}")
    admin = redis.Redis(host=REDIS_HOST, port=REDIS_PORT)
    store = _Store(db, admin, client_name, prefix=f"opal-test:{tag}:")
    try:
        yield store
    finally:
        keys = [key async for key in admin.scan_iter(match=f"{store.prefix}*")]
        if keys:
            await admin.delete(*keys)
        await db.close()
        await admin.aclose()


@requires_redis
@pytest.mark.asyncio
async def test_get_after_redis_closed_the_connections(store: _Store) -> None:
    await store.db.set(store.key("a"), _Record(value="a"))
    await store.close_connections()

    assert await store.db.get(store.key("a")) == b'{"value":"a"}'


@requires_redis
@pytest.mark.asyncio
async def test_set_after_redis_closed_the_connections(store: _Store) -> None:
    await store.db.get(store.key("a"))
    await store.close_connections()

    await store.db.set(store.key("a"), _Record(value="a"))

    assert await store.admin.get(store.key("a")) == b'{"value":"a"}'


@requires_redis
@pytest.mark.asyncio
async def test_scan_after_redis_closed_the_connections(store: _Store) -> None:
    """The pipeline of GETs runs after the SCAN has reopened one of the closed connections.

    The pool holds other closed connections.
    """
    for name in ("a", "b", "c"):
        await store.db.set(store.key(name), _Record(value=name))
    await asyncio.gather(*(store.db.get(store.key("a")) for _ in range(4)))
    assert await store.close_connections() > 1

    found = [pair async for pair in store.db.scan(f"{store.prefix}*")]

    assert sorted(found) == [
        (store.key(name).encode(), f'{{"value":"{name}"}}'.encode()) for name in ("a", "b", "c")
    ]


@requires_redis
@pytest.mark.asyncio
async def test_get_many_after_redis_closed_the_connections(store: _Store) -> None:
    """Each key's value in the keys' order, None for a key Redis does not hold.

    They come from a pipeline sent after Redis closed the pool's connections.
    """
    for name in ("a", "c"):
        await store.db.set(store.key(name), _Record(value=name))
    await asyncio.gather(*(store.db.get(store.key("a")) for _ in range(4)))
    assert await store.close_connections() > 1

    values = await store.db.get_many([store.key(n) for n in ("c", "missing", "a")])

    assert values == [b'{"value":"c"}', None, b'{"value":"a"}']


@requires_redis
@pytest.mark.asyncio
async def test_replace_many_after_redis_closed_the_connections(store: _Store) -> None:
    """The pipeline of scripts the reseal at start sends stores its values."""
    await store.db.set_text(store.key("a"), "old")
    await store.close_connections()

    stored = await store.db.replace_many([(store.key("a"), b"old", "new")])

    assert stored == [True]
    assert await store.admin.get(store.key("a")) == b"new"


def _named_url(query: str = "") -> tuple[str, str]:
    """A URL whose connections carry a name of their own, and that name."""
    client_name = f"opal-test-{uuid.uuid4().hex}"
    url = f"redis://{REDIS_HOST}:{REDIS_PORT}?client_name={client_name}{query}"
    return url, client_name


async def _connections(client_name: str) -> list[dict[str, Any]]:
    admin = redis.Redis(host=REDIS_HOST, port=REDIS_PORT)
    try:
        return [client for client in await admin.client_list() if client["name"] == client_name]
    finally:
        await admin.aclose()


@requires_redis
@pytest.mark.parametrize(
    ("query", "resp"), [("", "2"), ("&protocol=3", "3")], ids=["default", "url-says-3"]
)
@pytest.mark.asyncio
async def test_the_store_speaks_resp2_unless_its_url_says_3(query: str, resp: str) -> None:
    """The store's connections speak RESP2, as with every earlier redis-py, unless the URL says 3.

    redis-py 8 opens a connection with HELLO 3 unless told otherwise, which
    a Redis-compatible server or proxy without HELLO refuses, and under RESP3
    acts on Redis's maintenance notices by itself. The store's connections
    speak RESP2, as with every earlier redis-py, unless the URL asks for
    RESP3.
    """
    url, client_name = _named_url(query)
    db = RedisDB(url)
    try:
        await asyncio.gather(*(db.get("opal-test:absent") for _ in range(3)))
        connections = await _connections(client_name)
    finally:
        await db.close()
    assert connections
    assert {client["resp"] for client in connections} == {resp}


_SET_FIELD_SCRIPT = "return redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])"


async def _hash_items(db: RedisDB, key: str) -> dict[bytes, bytes]:
    return {field: value async for page in db.hash_pages(key) for field, value in page.items()}


@requires_redis
@pytest.mark.asyncio
async def test_a_hash_larger_than_a_page_is_read_whole(store: _Store) -> None:
    """Redis keeps a hash of 3,000 fields in more than one page of the scan."""
    key = store.key("hash")
    fields = {f"field-{number}": str(number) for number in range(3000)}
    await store.admin.hset(key, items=[text for field in fields.items() for text in field])

    assert len([page async for page in store.db.hash_pages(key)]) > 1
    assert await _hash_items(store.db, key) == {
        field.encode(): value.encode() for field, value in fields.items()
    }


@requires_redis
@pytest.mark.asyncio
async def test_a_hash_or_a_field_redis_lacks_reads_as_none(store: _Store) -> None:
    key = store.key("hash")
    assert await store.db.hash_field(key, "a") is None
    assert await _hash_items(store.db, key) == {}

    assert await store.db.run_script(_SET_FIELD_SCRIPT, key, "a", 1) == 1
    assert await store.db.hash_field(key, "a") == b"1"
    assert await store.db.hash_field(key, "b") is None


@requires_redis
@pytest.mark.asyncio
async def test_the_fields_of_several_hashes_come_in_the_order_they_were_asked_for(
    store: _Store,
) -> None:
    first, second = store.key("first"), store.key("second")
    await store.db.set_hash_field(first, "a", "1")
    await store.db.set_hash_field(second, "b", "2")

    asked = [(second, "b"), (first, "b"), (first, "a"), (store.key("none"), "a")]

    assert await store.db.hash_fields(asked) == [b"2", None, b"1", None]


@requires_redis
@pytest.mark.asyncio
async def test_the_store_calls_nothing_redis_py_deprecates() -> None:
    """Reading, writing, scanning and closing call nothing redis-py deprecates.

    A deprecated redis-py call is one the next major may remove.
    """
    url, _ = _named_url()
    key = f"opal-test:{uuid.uuid4().hex}"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        db = RedisDB(url)
        try:
            await db.set_text(key, "old")
            await db.replace_many([(key, b"old", "new")])
            assert [pair async for pair in db.scan(key)] == [(key.encode(), b"new")]
            await db.delete(key)
            await db.run_script(_SET_FIELD_SCRIPT, key, "field", "value")
            assert await db.hash_field(key, "field") == b"value"
            assert await _hash_items(db, key) == {b"field": b"value"}
            await db.delete(key)
        finally:
            await db.close()
    assert [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, DeprecationWarning)
    ] == []


# What the stand-in Redis answers each command with; anything else gets OK.
_ANSWERS = {
    b"SCAN": b"*2\r\n$1\r\n0\r\n*1\r\n$3\r\nkey\r\n",
    b"GET": b"$5\r\nvalue\r\n",
    b"EVAL": b":1\r\n",
    b"HGET": b"$5\r\nvalue\r\n",
    b"HSCAN": b"*2\r\n$1\r\n0\r\n*2\r\n$5\r\nfield\r\n$5\r\nvalue\r\n",
}


async def _answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while (command := await _read_command(reader)) is not None:
            writer.write(_ANSWERS.get(command[0].upper(), b"+OK\r\n"))
            await writer.drain()
    finally:
        writer.close()


@pytest.mark.parametrize(
    ("query", "socket_timeout", "connect_timeout", "keepalive"),
    [
        ("", 5, 5, True),
        (
            "?socket_timeout=0.5&socket_connect_timeout=0.25&socket_keepalive=no",
            0.5,
            0.25,
            False,
        ),
    ],
    ids=["default", "url-sets-them"],
)
@pytest.mark.asyncio
async def test_a_command_and_a_connect_time_out_and_a_connection_has_tcp_keepalive(
    query: str, socket_timeout: float, connect_timeout: float, *, keepalive: bool
) -> None:
    """A store connection has a command timeout, a connect timeout and TCP keepalive.

    Without them, a Redis lost without a reset (a partition, a failover)
    holds a store command until the system gives up on the connection. The
    store takes them from redis-py 8's defaults, and the URL's query still
    sets its own.

    It fails on a redis-py that changes those defaults, at a lock update.
    """
    server = await asyncio.start_server(_answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    db = RedisDB(f"redis://127.0.0.1:{port}{query}")
    connection = db.redis_connection.connection_pool.make_connection()
    timeouts = (connection.socket_timeout, connection.socket_connect_timeout)
    # the connect only shows the socket's keepalive: it gets all the time it needs
    connection.socket_timeout = connection.socket_connect_timeout = 3600
    try:
        await connection.connect()
        sock = connection._writer.get_extra_info("socket")
        has_keepalive = sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    finally:
        await connection.disconnect()
        await db.close()
        server.close()
        await server.wait_closed()
    assert timeouts == (socket_timeout, connect_timeout)
    assert has_keepalive is keepalive


async def _scanned(db: RedisDB) -> list[tuple[bytes, bytes | None]]:
    return [pair async for pair in db.scan("*")]


@pytest.mark.parametrize(
    ("call", "answer", "closed_on"),
    [
        (lambda db: db.get("key"), b"value", b"GET"),
        (_scanned, [(b"key", b"value")], b"GET"),
        (lambda db: db.set("key", _Record(value="value")), None, b"SET"),
        (lambda db: db.replace_many([("key", b"old", "new")]), [True], b"EVAL"),
        (lambda db: db.run_script("script", "key", "argument"), 1, b"EVAL"),
        (lambda db: db.hash_field("key", "field"), b"value", b"HGET"),
        (lambda db: db.hash_fields([("key", "field")]), [b"value"], b"HGET"),
        (lambda db: _hash_items(db, "key"), {b"field": b"value"}, b"HSCAN"),
    ],
    ids=[
        "get",
        "scan-pipeline",
        "set",
        "replace-many-pipeline",
        "script",
        "hash-field",
        "hash-fields-pipeline",
        "hash-pages",
    ],
)
@pytest.mark.asyncio
async def test_a_command_whose_connection_closes_unanswered_is_sent_once_more(
    call: Callable[[RedisDB], Awaitable[object]], answer: object, closed_on: bytes
) -> None:
    """A command whose connection Redis closes unanswered is sent once more, on a new connection.

    The connection was open when the pool handed it out, and Redis closes
    it on the command, unanswered: the command, alone or in a pipeline, is
    sent once more, on a new connection.

    Mutation: with no retry, the call fails with ConnectionError.
    """
    sent = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal sent
        try:
            while (command := await _read_command(reader)) is not None:
                name = command[0].upper()
                if name == closed_on:
                    sent += 1
                    if sent == 1:
                        return
                writer.write(_ANSWERS.get(name, b"+OK\r\n"))
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    db = RedisDB(f"redis://127.0.0.1:{port}")
    try:
        assert await call(db) == answer
    finally:
        await db.close()
        server.close()
        await server.wait_closed()
    assert sent == 2


@pytest.mark.asyncio
async def test_more_commands_at_once_than_redis_pys_own_limit_all_get_their_answer() -> None:
    """Redis answers none of them until it has them all, so each has a connection of its own.

    Mutation: with redis-py 8's limit of 100 connections, every command past it fails.
    """
    commands = 160
    arrived = 0
    all_arrived = asyncio.Event()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal arrived
        try:
            while (command := await _read_command(reader)) is not None:
                if command[0].upper() == b"GET":
                    arrived += 1
                    if arrived == commands:
                        all_arrived.set()
                    await all_arrived.wait()
                writer.write(_ANSWERS.get(command[0].upper(), b"+OK\r\n"))
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, backlog=commands)
    port = server.sockets[0].getsockname()[1]
    # No time limit of its own: what is tested is the number of connections.
    db = RedisDB(f"redis://127.0.0.1:{port}?socket_timeout=3600&socket_connect_timeout=3600")
    gets = [asyncio.ensure_future(db.get("key")) for _ in range(commands)]
    try:
        await asyncio.wait(gets, return_when=asyncio.FIRST_EXCEPTION)
        all_arrived.set()  # after a failure, for the others to end
        values = await asyncio.gather(*gets, return_exceptions=True)
    finally:
        await db.close()
        server.close()
        await server.wait_closed()
    assert values == [b"value"] * commands


@pytest.mark.asyncio
async def test_the_url_limits_the_stores_connections() -> None:
    server = await asyncio.start_server(_answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    db = RedisDB(f"redis://127.0.0.1:{port}?max_connections=1")
    try:
        first, second = await asyncio.gather(db.get("key"), db.get("key"), return_exceptions=True)
    finally:
        await db.close()
        server.close()
        await server.wait_closed()
    assert first == b"value"
    assert isinstance(second, MaxConnectionsError)


@pytest.mark.asyncio
async def test_a_redis_that_refuses_connections_still_fails_the_command() -> None:
    db = RedisDB(f"redis://127.0.0.1:{free_port()}")
    try:
        with pytest.raises(RedisConnectionError):
            await db.get("any")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_store_whose_url_names_a_unix_socket_reads_from_it() -> None:
    """A store on a ``unix://`` URL sends its commands to that socket.

    Mutation: with socket_keepalive passed to from_url, which redis-py's Unix
    socket connection does not take, the command fails with TypeError.
    """
    with tempfile.TemporaryDirectory(prefix="opal-redis-") as directory:
        path = f"{directory}/redis.sock"
        server = await asyncio.start_unix_server(_answer, path)
        db = RedisDB(f"unix://{path}")
        try:
            assert await db.get("key") == b"value"
        finally:
            await db.close()
            server.close()
            await server.wait_closed()
