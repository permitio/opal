from typing import AsyncIterator, List, Optional, Sequence, Tuple, Union

import redis.asyncio as redis
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from pydantic import BaseModel
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError

# SCAN's COUNT for scan(): how many keys Redis looks at per call, and so about
# how many GETs one pipeline sends. With 1,000, thousands of keys take a few
# round trips rather than one per key, and each reply stays small.
_SCAN_COUNT = 1000

# redis-py 8's default for both socket timeouts.
_SOCKET_TIMEOUT_SECONDS = 5.0

# replace_many(): sets KEYS[1] to ARGV[2] only while it holds ARGV[1]. One script on
# one key, so nothing runs between the comparison and the SET, in cluster mode
# too. A key that is gone is never set: a nil reply is false in Lua.
_REPLACE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[2])
  return 1
end
return 0
"""

#: A key, the value read from it, and the value to store in its place.
Replacement = Tuple[Union[bytes, str], bytes, Union[bytes, str]]


class RedisDB:
    """Small utility class to persist objects in Redis."""

    def __init__(self, redis_url):
        self._url = redis_url
        logger.debug("Connecting to Redis: {url}", url=redact_url(self._url))

        # A command or a pipeline that fails with a connection error is sent
        # once more, at once, on a new connection: after Redis restarts, or
        # closes idle connections, the pool hands out closed connections as
        # open ones, and the first command on each would fail. A Redis that
        # is down fails the second try too. GET, SET, DEL, SCAN and a
        # pipeline of GETs can each be sent twice. replace_many()'s pipeline
        # sent twice stores the same values; a key it stored before its
        # connection was lost is then reported as not stored.
        #
        # RESP2, as every redis-py before 8 spoke, unless the URL's query says
        # protocol=3 (the URL's parameters win). redis-py 8 opens each
        # connection with HELLO 3, which a Redis-compatible server or proxy
        # without HELLO refuses (redis-py then warns on every connection), and
        # under RESP3 acts on Redis's maintenance notices by itself.
        #
        # A command and a connect each time out after 5 seconds, and each
        # connection has TCP keepalive, unless the URL's query says otherwise:
        # redis-py 8 sets these by default, 6 and 7 none. Without them, a
        # Redis lost without a reset (a partition, a failover) holds a command
        # until the system gives up on the connection, about 15 minutes on
        # Linux.
        self._redis = redis.Redis.from_url(
            self._url,
            protocol=2,
            socket_timeout=_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=_SOCKET_TIMEOUT_SECONDS,
            socket_keepalive=True,
            retry=Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,)),
        )

    @property
    def redis_connection(self) -> redis.Redis:
        return self._redis

    async def set(self, key: str, value: BaseModel):
        await self._redis.set(key, self._serialize(value))

    async def set_text(self, key: str, value: str) -> None:
        """Store ``value`` under ``key`` as it is."""
        await self._redis.set(key, value)

    async def replace_many(self, replacements: Sequence[Replacement]) -> List[bool]:
        """For each ``(key, expected, value)``, store ``value`` under ``key``
        only while ``key`` holds ``expected``: up to _SCAN_COUNT of them per
        pipeline (one round trip), each one script on one key.

        Returns:
            For each, whether it was stored: False when another write
            changed or deleted ``key`` since ``expected`` was read.
        """
        stored: List[bool] = []
        for start in range(0, len(replacements), _SCAN_COUNT):
            async with self._redis.pipeline(transaction=False) as pipe:
                for key, expected, value in replacements[start : start + _SCAN_COUNT]:
                    pipe.eval(_REPLACE_SCRIPT, 1, key, expected, value)
                results = await pipe.execute()
            stored.extend(bool(result) for result in results)
        return stored

    async def get(self, key: str) -> bytes:
        return await self._redis.get(key)

    async def get_many(
        self, keys: Sequence[Union[bytes, str]]
    ) -> List[Optional[bytes]]:
        """The value of each of ``keys``, in their order, None for a key
        Redis does not hold: up to _SCAN_COUNT GETs per pipeline (one round
        trip), as scan() reads a page.

        Single-key commands only, as in scan(): an MGET would span hash
        slots, which a Redis in cluster mode refuses.
        """
        values: List[Optional[bytes]] = []
        for start in range(0, len(keys), _SCAN_COUNT):
            async with self._redis.pipeline(transaction=False) as pipe:
                for key in keys[start : start + _SCAN_COUNT]:
                    pipe.get(key)
                values.extend(await pipe.execute())
        return values

    async def scan(self, pattern: str) -> AsyncIterator[Tuple[bytes, Optional[bytes]]]:
        """Every key that matches ``pattern``, with its value: a SCAN page of
        up to _SCAN_COUNT keys at a time, each page's values read with one
        pipeline of GETs (one round trip).

        Single-key commands only: an MGET of a page would span hash slots,
        which a Redis in cluster mode refuses (CROSSSLOT), even one whose
        every slot one node serves. A key deleted between the SCAN and its
        GET comes with None, and a key SCAN returns more than once comes
        more than once.
        """
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(
                cursor, match=pattern, count=_SCAN_COUNT
            )
            if keys:
                async with self._redis.pipeline(transaction=False) as pipe:
                    for key in keys:
                        pipe.get(key)
                    values = await pipe.execute()
                for key, value in zip(keys, values, strict=True):
                    yield key, value
            if not cursor:
                return

    async def scan_keys(self, pattern: str, count: int) -> AsyncIterator[bytes]:
        """Every key that matches ``pattern``, read with SCAN alone.

        ``count`` is SCAN's COUNT, how many keys Redis looks at per call.
        A key can come more than once, as SCAN may return it more than once.
        """
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(cursor, match=pattern, count=count)
            for key in keys:
                yield key
            if not cursor:
                return

    async def delete(self, key: str):
        await self._redis.delete(key)

    async def close(self) -> None:
        """Close every connection the client's pool opened: the client
        from_url builds owns its pool, and aclose() closes it too."""
        await self._redis.aclose()

    def _serialize(self, value: BaseModel) -> str:
        return value.model_dump_json()
