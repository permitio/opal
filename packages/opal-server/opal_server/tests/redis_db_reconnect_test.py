"""RedisDB, the scope store's client, after Redis closes its connections: a
command that fails on a closed connection is sent once more, on a new one.

A Redis restart closes every connection in the client's pool, as does a
Redis ``timeout`` on idle ones. The pool hands such a connection out as
if it were open, so the first command on each one failed with
ConnectionError: the first refresh, ``PUT /scopes``, scope read or policy
request after a restart answered 500.

The tests run against the Redis on 127.0.0.1:6379, the unit job's service,
and close the store's connections from Redis's side (CLIENT KILL). They
skip where no Redis answers there.
"""

import asyncio
import socket
import uuid
from dataclasses import dataclass
from typing import AsyncIterator

import pytest
import pytest_asyncio
import redis.asyncio as redis
from opal_common.tests.keyless_start import free_port
from opal_server.redis_utils import RedisDB
from pydantic import BaseModel
from redis.exceptions import ConnectionError as RedisConnectionError

REDIS_HOST = "127.0.0.1"
REDIS_PORT = 6379


def _redis_answers() -> bool:
    try:
        with socket.create_connection((REDIS_HOST, REDIS_PORT), timeout=1) as sock:
            sock.sendall(b"PING\r\n")
            return sock.recv(7) == b"+PONG\r\n"
    except OSError:
        return False


requires_redis = pytest.mark.skipif(
    not _redis_answers(),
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
        """Close every connection the store's client has open, from Redis's
        side, as a Redis restart does, and return how many it closed."""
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
    """A RedisDB whose connections carry a name of their own, a second
    client to close them with, and a key prefix of its own, its keys
    deleted at the end."""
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
        await admin.close(close_connection_pool=True)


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
    """The pipeline of GETs is not sent again on a connection error, as
    redis-py 4.x retries only a pipeline's timeouts: it runs on the
    connection its SCAN has just reopened, though the pool holds other
    closed ones."""
    for name in ("a", "b", "c"):
        await store.db.set(store.key(name), _Record(value=name))
    await asyncio.gather(*(store.db.get(store.key("a")) for _ in range(4)))
    assert await store.close_connections() > 1

    found = [pair async for pair in store.db.scan(f"{store.prefix}*")]

    assert sorted(found) == [
        (store.key(name).encode(), f'{{"value":"{name}"}}'.encode())
        for name in ("a", "b", "c")
    ]


@pytest.mark.asyncio
async def test_a_redis_that_refuses_connections_still_fails_the_command() -> None:
    db = RedisDB(f"redis://127.0.0.1:{free_port()}")
    try:
        with pytest.raises(RedisConnectionError):
            await db.get("any")
    finally:
        await db.close()
