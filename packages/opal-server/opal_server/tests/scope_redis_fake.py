"""A stand-in for the Redis client behind a RedisDB, on dicts.

For tests of the scope routes on the real ScopeRepository and SourceChanges, which care what is
stored when: it keeps the order of the writes, and fails on demand. What the scripts do in Redis
itself is checked on a real one, by the tests of the code that sends them.
"""

from typing import Self, cast

from opal_server.redis_utils import _REPLACE_SCRIPT, RedisDB
from opal_server.scopes import source_changes
from redis.asyncio import Redis


def _bytes(value: bytes | str) -> bytes:
    return value if isinstance(value, bytes) else value.encode()


class FakeRedis:
    """The commands RedisDB sends, on ``values`` (the keys) and ``hashes``."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.hashes: dict[str, dict[bytes, bytes]] = {}
        #: The key of each write, in their order.
        self.written: list[str] = []
        #: What each command on a hash raises.
        self.hash_error: Exception | None = None
        #: What each command that stores a key raises once it has stored it.
        self.reply_error: Exception | None = None
        #: How many round trips read a hash.
        self.hash_reads = 0

    def db(self) -> RedisDB:
        """A RedisDB whose client is this one."""
        db = RedisDB("redis://localhost:1")
        db._redis = cast(Redis, self)
        return db

    def _hash(self, key: str) -> dict[bytes, bytes]:
        if self.hash_error is not None:
            raise self.hash_error
        return self.hashes.setdefault(key, {})

    def _exists(self, key: str) -> int:
        return int(key in self.values or key in self.hashes)

    def _start(self, key: str, end: int) -> bytes:
        return self.values.get(key, b"")[: end + 1]

    def _store(self, key: str, value: bytes | str) -> None:
        self.values[key] = _bytes(value)
        self.written.append(key)
        if self.reply_error is not None:
            raise self.reply_error

    async def get(self, key: str) -> bytes | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, *, nx: bool = False) -> bool | None:
        if nx and key in self.values:
            return None
        self._store(key, value)
        return True

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)
        self.written.append(key)

    async def scan(self, _cursor: int, *, match: str, count: int) -> tuple[int, list[bytes]]:
        del count  # every key comes in one page
        prefix = match.removesuffix("*")
        return 0, [key.encode() for key in self.values if key.startswith(prefix)]

    async def hset(self, key: str, field: str, value: str) -> int:
        self._hash(key)[field.encode()] = value.encode()
        self.written.append(key)
        return 1

    async def hscan(self, key: str, _cursor: int, *, count: int) -> tuple[int, dict[bytes, bytes]]:
        del count  # every field comes in one page
        return 0, dict(self._hash(key))

    async def eval(self, script: str, _keys: int, key: str, *args: bytes | str) -> int:
        assert script == source_changes._REMOVE_SCRIPT
        fields = self._hash(key)
        for field, value in zip(args[::2], args[1::2], strict=True):
            if fields.get(_bytes(field)) == _bytes(value):
                del fields[_bytes(field)]
        return 1

    def pipeline(self, *, transaction: bool) -> _Pipeline:
        assert transaction is False
        return _Pipeline(self)


class _Pipeline:
    """A pipeline of GET, GETRANGE, HGET, EXISTS, or of RedisDB.replace_many's scripts."""

    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._gets: list[str] = []
        self._sought: list[str] = []
        self._starts: list[tuple[str, int]] = []
        self._fields: list[tuple[str, str]] = []
        self._scripts: list[tuple[str, bytes, str]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    def get(self, key: bytes | str) -> None:
        self._gets.append(_bytes(key).decode())

    def hget(self, key: str, field: str) -> None:
        self._fields.append((key, field))

    def exists(self, key: str) -> None:
        self._sought.append(key)

    def getrange(self, key: str, start: int, end: int) -> None:
        assert start == 0
        self._starts.append((key, end))

    def eval(self, script: str, _keys: int, key: str, expected: bytes, value: str) -> None:
        assert script == _REPLACE_SCRIPT
        self._scripts.append((key, expected, value))

    async def execute(self) -> list[bytes | int | None]:
        if self._fields:
            self._redis.hash_reads += 1
            return [self._redis._hash(key).get(field.encode()) for key, field in self._fields]
        if self._sought:
            return [self._redis._exists(key) for key in self._sought]
        if self._starts:
            return [self._redis._start(*start) for start in self._starts]
        return [self._redis.values.get(key) for key in self._gets] + [
            self._replace(*script) for script in self._scripts
        ]

    def _replace(self, key: str, expected: bytes, value: str) -> int:
        if self._redis.values.get(key, b"") not in (expected, value.encode()):
            return 0
        self._redis._store(key, value)
        return 1
