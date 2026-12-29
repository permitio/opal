"""A backbone in memory that several broadcasters share, as the workers of a fleet share one.

Like Postgres's LISTEN/NOTIFY, a broadcast reaches the connections subscribed at that moment,
and nothing is kept for the others. ``fault()`` stands for a backbone that goes down: every
subscription ends, and every connect and publish fails until ``recover()``.
"""

import asyncio
from typing import TYPE_CHECKING, override

from broadcaster import Broadcast, Event
from broadcaster._backends.base import BroadcastBackend

if TYPE_CHECKING:
    from collections.abc import Sequence

CHANNEL = "EventNotifier"
_LOST = object()


class SharedBackbone:
    """The backbone, which hands each connection of a broadcaster a ``Broadcast`` on it."""

    def __init__(self) -> None:
        self.faulted = False
        self.opened = 0
        self._connections: set[_Connection] = set()

    def factory(self, _url: str) -> Broadcast:
        """A new ``Broadcast`` on this backbone: an ``EventBroadcaster``'s ``broadcast_type``."""
        self.opened += 1
        return _SharedBroadcast(_Connection(self))

    def subscriber_count(self, channel: str = CHANNEL) -> int:
        """How many connections are subscribed to ``channel`` now."""
        return sum(1 for connection in self._connections if channel in connection.channels)

    def fault(self) -> None:
        """Take the backbone down: subscriptions end, connects and publishes fail."""
        self.faulted = True
        for connection in list(self._connections):
            connection.lose()

    def recover(self) -> None:
        """Bring the backbone back."""
        self.faulted = False

    def check(self) -> None:
        """Fail as a backbone that is down does.

        Raises:
            ConnectionError: the backbone is down.
        """
        if self.faulted:
            msg = "backbone down"
            raise ConnectionError(msg)

    def add(self, connection: _Connection) -> None:
        self._connections.add(connection)

    def remove(self, connection: _Connection) -> None:
        self._connections.discard(connection)

    def deliver(self, channel: str, message: str) -> None:
        for connection in list(self._connections):
            if channel in connection.channels:
                connection.queue.put_nowait(Event(channel=channel, message=message))


class _Connection(BroadcastBackend):
    """One connection to the shared backbone."""

    def __init__(self, backbone: SharedBackbone) -> None:
        self._backbone = backbone
        self.channels: set[str] = set()
        self.queue: asyncio.Queue[object] = asyncio.Queue()

    def lose(self) -> None:
        self.channels.clear()
        self.queue.put_nowait(_LOST)

    @override
    async def connect(self) -> None:
        self._backbone.check()
        self._backbone.add(self)

    @override
    async def disconnect(self) -> None:
        self._backbone.remove(self)

    @override
    async def subscribe(self, channel: str, /) -> None:
        self._backbone.check()
        self.channels.add(channel)

    @override
    async def unsubscribe(self, channel: str, /) -> None:
        self.channels.discard(channel)

    @override
    async def publish(self, channel: str, message: str) -> None:
        self._backbone.check()
        self._backbone.deliver(channel, message)

    @override
    async def publish_some(self, channel: str, messages: Sequence[str]) -> int:
        for message in messages:
            await self.publish(channel, message)
        return len(messages)

    @override
    async def next_published(self) -> Event:
        item = await self.queue.get()
        if not isinstance(item, Event):
            msg = "backbone lost"
            raise ConnectionError(msg)
        return item


class _SharedBroadcast(Broadcast):
    """The library's ``Broadcast``, on a connection to the shared backbone."""

    def __init__(self, connection: _Connection) -> None:
        # Broadcast lets a subclass set its backend without calling __init__.
        self._backend = connection
