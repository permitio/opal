"""An in-memory backbone that refuses what Postgres's NOTIFY refuses, and keeps what it took."""

import json
from typing import Any, override

import asyncpg
from broadcaster import Broadcast

# Postgres's NOTIFY refuses a payload of 8000 bytes or more.
PG_NOTIFY_MAX_PAYLOAD = 8000


class PgLikeBackbone:
    """The backbone: each broadcast it took, decoded, in ``published``."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def channel(self, url: str) -> Broadcast:
        """A ``Broadcast`` on this backbone: an ``EventBroadcaster``'s ``broadcast_type``."""
        return PgLikeChannel(url, self)


class PgLikeChannel(Broadcast):
    """The library's in-memory ``Broadcast``, which refuses a payload NOTIFY refuses."""

    def __init__(self, url: str, backbone: PgLikeBackbone) -> None:
        super().__init__(url)
        self._backbone = backbone

    @override
    async def publish(self, channel: str, message: str) -> None:
        if len(message.encode()) >= PG_NOTIFY_MAX_PAYLOAD:
            msg = "payload string too long"
            raise asyncpg.exceptions.InvalidParameterValueError(msg)
        self._backbone.published.append(json.loads(message))
        await super().publish(channel, message)
