from contextlib import aclosing
from typing import TYPE_CHECKING, cast

import redis.asyncio as redis
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Collection, Sequence

    from pydantic import BaseModel

# SCAN's COUNT for scan_pages(): how many keys Redis looks at per call, and so
# about how many GETs one pipeline sends. With 1,000, thousands of keys take a few
# round trips rather than one per key, and each reply stays small.
_SCAN_COUNT = 1000

# replace_many(): sets KEYS[1] to ARGV[2] only while it holds ARGV[1]. One script on
# one key, so nothing runs between the comparison and the SET, in cluster mode
# too. A key that is gone (a nil reply, false in Lua) holds the empty string
# here, so only an empty ARGV[1] sets it. A key that holds ARGV[2] already
# counts as set: the client sends the script again when its connection is lost
# before the reply, and the first one may have set the key.
_REPLACE_SCRIPT = """
local held = redis.call('GET', KEYS[1]) or ''
if held == ARGV[2] then
  return 1
end
if held == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[2])
  return 1
end
return 0
"""

# How many connections the client's pool may open: no limit in practice, as in every
# redis-py before 8, whose limit of 100 fails each command past it at once.
_MAX_CONNECTIONS = 2**31

#: A key, the value read from it (empty when Redis did not hold the key), and
#: the value to store in its place.
Replacement = tuple[bytes | str, bytes, bytes | str]


class RedisDB:
    """Small utility class to persist objects in Redis.

    Its client does not decode Redis's replies, so keys and values come back
    as bytes; redis-py's types say ``bytes | str``, for a client that does.
    """

    def __init__(self, redis_url: str) -> None:
        self._url = redis_url
        logger.debug("Connecting to Redis: {url}", url=redact_url(self._url))

        # A command or a pipeline that fails with a connection error is sent
        # once more, at once, on a new connection: after Redis restarts, or
        # closes idle connections, the pool hands out closed connections as
        # open ones, and the first command on each would fail. A Redis that
        # is down fails the second try too. GET, SET, DEL, EXPIRE, SCAN, HGET, HSET,
        # HDEL, HSCAN and a pipeline of GET, GETRANGE, EXISTS or HGET can each be sent
        # twice, and so can replace_many()'s pipeline: a key it stored before its
        # connection was lost is reported as stored, unless another write changed it in
        # between. set_if_absent() reports such a key as not stored.
        #
        # RESP2, as every redis-py before 8 spoke, unless the URL's query says
        # protocol=3 (the URL's parameters win). redis-py 8 opens each
        # connection with HELLO 3, which a Redis-compatible server or proxy
        # without HELLO refuses (redis-py then warns on every connection), and
        # under RESP3 acts on Redis's maintenance notices by itself.
        #
        # A command and a connect each time out after 5 seconds, and each TCP
        # connection has keepalive, unless the URL's query says otherwise:
        # redis-py 8's defaults, which nothing here overrides. Without them, a
        # Redis lost without a reset (a partition, a failover) holds a command
        # until the system gives up on the connection, about 15 minutes on
        # Linux. Passing socket_keepalive here would break a unix:// URL:
        # redis-py's Unix socket connection does not take it.
        #
        # One sync pass can read more than 100 scopes at the same time (with
        # SCOPES_GIT_MAX_WORKERS above 12), and so can the requests of clients
        # that reconnect together while Redis is slow to answer. A
        # max_connections in the URL's query limits the pool.
        self._redis = redis.Redis.from_url(
            self._url,
            protocol=2,
            max_connections=_MAX_CONNECTIONS,
            retry=Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,)),
        )

    @property
    def redis_connection(self) -> redis.Redis:
        """The Redis client."""
        return self._redis

    async def set(self, key: str, value: BaseModel) -> None:
        """Store ``value``'s JSON under ``key``.

        Args:
            key: The key to store under.
            value: The model to store.
        """
        await self._redis.set(key, self._serialize(value))

    async def set_text(self, key: str, value: str) -> None:
        """Store ``value`` under ``key`` as it is.

        Args:
            key: The key to store under.
            value: The text to store.
        """
        await self._redis.set(key, value)

    async def set_if_absent(self, key: str, value: str) -> bool:
        """Store ``value`` under ``key``, unless Redis holds a value there.

        Args:
            key: The key to store under.
            value: The text to store.

        Returns:
            Whether it was stored. False can also mean that it was, and that
            the connection was lost before the reply: the client sends the
            command again, which then finds the key set.
        """
        return bool(await self._redis.set(key, value, nx=True))

    async def replace_many(self, replacements: Sequence[Replacement]) -> list[bool]:
        """Store each ``(key, expected, value)``'s value only while its key holds ``expected``.

        Up to _SCAN_COUNT of them go per pipeline (one round trip), each one
        script on one key.

        Args:
            replacements: The ``(key, expected, value)`` of each replacement.
                An empty ``expected`` stands for a key Redis does not hold.

        Returns:
            For each, whether ``key`` holds the value now: False when
            another write changed or deleted ``key`` since ``expected`` was
            read, and left something else in it.
        """
        stored: list[bool] = []
        for start in range(0, len(replacements), _SCAN_COUNT):
            async with self._redis.pipeline(transaction=False) as pipe:
                for key, expected, value in replacements[start : start + _SCAN_COUNT]:
                    pipe.eval(_REPLACE_SCRIPT, 1, key, expected, value)
                results = await pipe.execute()
            stored.extend(bool(result) for result in results)
        return stored

    async def get(self, key: str) -> bytes | None:
        """Return the value of ``key``, or None when Redis does not hold it.

        Args:
            key: The key to read.

        Returns:
            The value, or None.
        """
        return cast("bytes | None", await self._redis.get(key))

    async def get_many(self, keys: Sequence[bytes | str]) -> list[bytes | None]:
        """Return the value of each of ``keys``, in their order, None for a key Redis lacks.

        Up to _SCAN_COUNT GETs go per pipeline (one round trip), as scan()
        reads a page. Single-key commands only, as in scan(): an MGET would
        span hash slots, which a Redis in cluster mode refuses.

        Args:
            keys: The keys to read.

        Returns:
            The values, None for a key Redis does not hold.
        """
        values: list[bytes | None] = []
        for start in range(0, len(keys), _SCAN_COUNT):
            async with self._redis.pipeline(transaction=False) as pipe:
                for key in keys[start : start + _SCAN_COUNT]:
                    pipe.get(key)
                values.extend(await pipe.execute())
        return values

    async def exist_many(self, keys: Sequence[str]) -> list[bool]:
        """Return for each of ``keys``, in their order, whether Redis holds it.

        No value is read. The commands go as in get_many().

        Args:
            keys: The keys to look for.
        """
        exist: list[bool] = []
        for start in range(0, len(keys), _SCAN_COUNT):
            async with self._redis.pipeline(transaction=False) as pipe:
                for key in keys[start : start + _SCAN_COUNT]:
                    pipe.exists(key)
                exist.extend(bool(found) for found in await pipe.execute())
        return exist

    async def starts_of(self, keys: Sequence[str], length: int) -> list[bytes]:
        """Return the first bytes of the value of each of ``keys``, in their order.

        The commands go as in get_many().

        Args:
            keys: The keys to read.
            length: How many bytes, at least one.

        Returns:
            Up to ``length`` bytes of each, none for a key Redis does not hold.
        """
        starts: list[bytes] = []
        for start in range(0, len(keys), _SCAN_COUNT):
            async with self._redis.pipeline(transaction=False) as pipe:
                for key in keys[start : start + _SCAN_COUNT]:
                    pipe.getrange(key, 0, length - 1)
                starts.extend(await pipe.execute())
        return starts

    async def scan(self, pattern: str) -> AsyncIterator[tuple[bytes, bytes | None]]:
        """Yield every key that matches ``pattern``, with its value, read as scan_pages() does.

        Args:
            pattern: The SCAN MATCH pattern.

        Yields:
            Each key and its value, None for a key deleted since the SCAN.
        """
        async with aclosing(self.scan_pages(pattern)) as pages:
            async for page in pages:
                for key, value in page:
                    yield key, value

    async def scan_pages(self, pattern: str) -> AsyncGenerator[list[tuple[bytes, bytes | None]]]:
        """Yield the keys that match ``pattern``, with their values, a page at a time.

        SCAN reads a page of up to _SCAN_COUNT keys at a time, and each page's
        values are read with one pipeline of GETs (one round trip). A page is
        read only when it is asked for: a caller that stops early closes the
        generator (contextlib.aclosing), and nothing more is read.

        Single-key commands only: an MGET of a page would span hash slots,
        which a Redis in cluster mode refuses (CROSSSLOT), even one whose
        every slot one node serves. A key deleted between the SCAN and its
        GET comes with None, and a key SCAN returns more than once comes
        more than once.

        Args:
            pattern: The SCAN MATCH pattern.

        Yields:
            Each page's keys and their values, None for a key deleted since
            the SCAN. A page on which no key matches is left out.
        """
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(cursor, match=pattern, count=_SCAN_COUNT)
            if keys:
                async with self._redis.pipeline(transaction=False) as pipe:
                    for key in keys:
                        pipe.get(key)
                    values = await pipe.execute()
                yield [
                    (cast("bytes", key), cast("bytes | None", value))
                    for key, value in zip(keys, values, strict=True)
                ]
            if not cursor:
                return

    async def scan_keys(self, pattern: str, count: int) -> AsyncIterator[bytes]:
        """Yield every key that matches ``pattern``, read with SCAN alone.

        A key can come more than once, as SCAN may return it more than once.

        Args:
            pattern: The SCAN MATCH pattern.
            count: SCAN's COUNT, how many keys Redis looks at per call.

        Yields:
            Each key.
        """
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(cursor, match=pattern, count=count)
            for key in keys:
                yield cast("bytes", key)
            if not cursor:
                return

    async def delete(self, key: str) -> None:
        """Delete ``key``.

        Args:
            key: The key to delete.
        """
        await self._redis.delete(key)

    async def expire(self, key: str, seconds: int) -> bool:
        """Have Redis delete ``key`` in ``seconds`` seconds, whatever end it had.

        Args:
            key: The key.
            seconds: How long to keep it from now on.

        Returns:
            Whether Redis holds the key.
        """
        return bool(await self._redis.expire(key, seconds))

    async def close(self) -> None:
        """Close every connection the client's pool opened.

        The client from_url builds owns its pool, and aclose() closes it too.
        """
        await self._redis.aclose()

    def _serialize(self, value: BaseModel) -> str:
        return value.model_dump_json()

    async def hash_field(self, key: str, field: str) -> bytes | None:
        """Return the value of ``field`` of the hash ``key``, or None when Redis lacks either.

        Args:
            key: The key of the hash.
            field: The field to read.

        Returns:
            The value, or None.
        """
        return cast("bytes | None", await self._redis.hget(key, field))

    async def hash_fields(self, fields: Sequence[tuple[str, str]]) -> list[bytes | None]:
        """Return the values of a few fields, of one hash or of several, in one round trip.

        Single-key commands only, as in get_many().

        Args:
            fields: The key of the hash and the field, of each value to read.

        Returns:
            The values in their order, None for one Redis does not hold.
        """
        async with self._redis.pipeline(transaction=False) as pipe:
            for key, field in fields:
                pipe.hget(key, field)
            return cast("list[bytes | None]", await pipe.execute())

    async def set_hash_field(self, key: str, field: str, value: str) -> None:
        """Store ``value`` in ``field`` of the hash ``key``, over the one it holds.

        Args:
            key: The key of the hash.
            field: The field to store in.
            value: The text to store.
        """
        await self._redis.hset(key, field, value)

    async def delete_hash_fields(self, key: str, fields: Collection[bytes | str]) -> None:
        """Delete ``fields`` of the hash ``key``; one it does not have is left out.

        Args:
            key: The key of the hash.
            fields: The fields to delete, at least one.
        """
        await self._redis.hdel(key, *fields)

    async def hash_pages(self, key: str) -> AsyncIterator[dict[bytes, bytes]]:
        """Yield the fields and values of the hash ``key``, about _SCAN_COUNT of them at a time.

        Read with HSCAN, so neither Redis nor the event loop is held for as
        long as the whole hash takes. A field may come more than once, and one
        written meanwhile may be missing.

        Args:
            key: The key of the hash.

        Yields:
            Some of the fields, each with its value.
        """
        cursor = 0
        while True:
            cursor, page = await self._redis.hscan(key, cursor, count=_SCAN_COUNT)
            # redis-py's type also covers a scan without the values (a list), and a client that
            # decodes its answers to text. Neither is this one.
            yield cast("dict[bytes, bytes]", cast("object", page))
            if not cursor:
                return

    async def run_script(self, script: str, key: str, *args: bytes | str | int) -> object:
        """Run the Lua ``script`` on ``key`` alone, as one step no other command runs within.

        It may be sent twice (see ``__init__``), so running it again with the
        same arguments must change nothing more.

        Args:
            script: The script; the key is its KEYS[1].
            key: The one key it reads and writes.
            *args: Its ARGV.

        Returns:
            What the script returns.
        """
        return await self._redis.eval(script, 1, key, *args)
