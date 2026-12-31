"""Stand-ins for what the token cutoffs of scopes are read from: Redis, and the clock."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from typing import cast
from uuid import uuid4

from opal_server.redis_utils import RedisDB
from opal_server.scopes import token_cutoffs
from opal_server.scopes.token_cutoffs import TokenCutoffs

#: The time of a ManualTime that nothing moved.
NOW = 1_798_600_000


class ManualTime:
    """The two clocks of the time module that token_cutoffs reads, which the test moves on."""

    def __init__(self) -> None:
        self.now = float(NOW)

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


class CutoffHash:
    """The calls TokenCutoffs makes to a RedisDB, on one hash held in a dict.

    Its scripts do what the real ones do: token_cutoffs_test runs its tests of them on this
    and on a real Redis.
    """

    def __init__(self) -> None:
        self.fields: dict[bytes, bytes] = {}
        #: Each call made: "version", "fields" or "script".
        self.calls: list[str] = []
        #: The calls that fail, each with this error.
        self.failing: set[str] = set()
        self.error: Exception = ConnectionError("Redis is away")
        #: Called once, after the first page of the next read of the fields.
        self.after_first_page: Callable[[], None] | None = None
        #: The next read of the fields waits for this after its first page, and then sets
        #: ``paused``.
        self.gate: asyncio.Event | None = None
        self.paused = asyncio.Event()

    def write(self, cutoffs: Mapping[str, object]) -> None:
        """Store ``cutoffs`` as another server does: each scope's field, and a new version."""
        for scope_id, cutoff in cutoffs.items():
            self.fields[f"scope:{scope_id}".encode()] = str(cutoff).encode()
        self.fields[b"version"] = uuid4().hex.encode()

    def _called(self, name: str) -> None:
        self.calls.append(name)
        if name in self.failing:
            raise self.error

    async def hash_field(self, _key: str, field: str) -> bytes | None:
        self._called("version")
        return self.fields.get(field.encode())

    async def hash_pages(self, _key: str) -> AsyncIterator[dict[bytes, bytes]]:
        """Yield the fields as they were when the read began, two at a time."""
        self._called("fields")
        fields = list(self.fields.items())
        for start in range(0, len(fields), 2):
            yield dict(fields[start : start + 2])
            if (after_first_page := self.after_first_page) is not None:
                self.after_first_page = None
                after_first_page()
            if (gate := self.gate) is not None:
                self.gate = None
                self.paused.set()
                await gate.wait()

    async def run_script(self, script: str, _key: str, *args: str | int) -> int:
        self._called("script")
        field = str(args[0]).encode()
        if script == token_cutoffs._DELETE_SCRIPT:
            self.fields.pop(field, None)
            self.fields[b"version"] = str(args[1]).encode()
            return 1
        assert script == token_cutoffs._PUT_SCRIPT
        cutoff, latest = int(args[1]), int(args[2])
        stored = self.fields.get(field, b"")
        if stored.isdigit() and len(stored) <= token_cutoffs._MAX_DIGITS:
            cutoff = int(stored) if cutoff < int(stored) <= latest else cutoff
        self.fields[field] = str(cutoff).encode()
        self.fields[b"version"] = str(args[3]).encode()
        return cutoff


def cutoffs_of(store: CutoffHash, on_change: Callable[[], None] = lambda: None) -> TokenCutoffs:
    """The cutoffs of a worker whose Redis is ``store``."""
    return TokenCutoffs(cast(RedisDB, store), on_change)
