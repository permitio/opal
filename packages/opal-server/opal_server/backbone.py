"""What OPAL adds to the pub/sub library's broadcaster: backbone limits, log helpers, the freeze.

The library's ``EventBroadcaster`` reconnects to the backbone, holds the broadcasts it could
not send and sends them once the backbone is back, and reports each gap. OPAL adds here what is
its own: Postgres's NOTIFY limit, short log names for topics, and an endpoint that freezes the
publishes for clients while the backbone is in a gap (``BROADCAST_FREEZE_ON_DISCONNECT``).
"""

from typing import TYPE_CHECKING, Any, override

from fastapi_websocket_pubsub import PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.topics.utils import POLICY_PREFIX

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# Postgres's NOTIFY takes a payload shorter than this many bytes.
POSTGRES_NOTIFY_MAX_BYTES = 8000

# One count per publish a backbone gap froze, tagged with its kind (frozen_publish_kind).
FROZEN_PUBLISHES_METRIC = "opal_server.broadcast.frozen_publishes"

# How many characters of a topic a log line names.
TOPIC_CHARS_SHOWN = 100
# How many topics of a list a log line names (topics_for_log).
TOPICS_SHOWN = 10


def backbone_is_postgres(uri: object) -> bool:
    """Whether the broadcaster backbone at ``uri`` is Postgres.

    Its NOTIFY takes payloads shorter than ``POSTGRES_NOTIFY_MAX_BYTES``. A driver named in the
    scheme, as SQLAlchemy writes it (``postgresql+asyncpg://``), is ignored, as the broadcaster
    ignores it when it picks the backend.
    """
    if not isinstance(uri, str):
        return False
    scheme = uri.split("://", 1)[0].lower()
    return scheme.split("+", 1)[0] in ("postgres", "postgresql")


def broadcast_bytes(topic: str, payload: object) -> int:
    """How many bytes the broadcast of ``payload`` on ``topic`` takes on the backbone.

    That is as the broadcaster sends it (with a notifier id of its own), to compare with
    ``POSTGRES_NOTIFY_MAX_BYTES``.

    Args:
        topic: The topic, with its prefix.
        payload: The data published, JSON-serializable.

    Returns:
        The size in bytes.
    """
    notification = BroadcastNotification(notifier_id="0" * 32, topics=[topic], data=payload)
    return len(notification.model_dump_json().encode())


def topic_for_log(topic: object) -> object:
    """``topic`` as a log line names it, cut to ``TOPIC_CHARS_SHOWN`` characters.

    It is whole when it is at most ``TOPIC_CHARS_SHOWN`` characters long (its
    ``repr`` for a topic that is not a string), else its first
    ``TOPIC_CHARS_SHOWN`` characters and its length.
    """
    text = topic if isinstance(topic, str) else repr(topic)
    if len(text) <= TOPIC_CHARS_SHOWN:
        return topic
    return f"{text[:TOPIC_CHARS_SHOWN]}...({len(text)} chars)"


def topics_for_log(topics: Sequence[object]) -> str:
    """``topics`` as a log line names them, so that the line stays short.

    It stays short however many topics, and however long, the list holds:
    all of them when there are at most ``TOPICS_SHOWN``, else the first
    ``TOPICS_SHOWN`` and how many there are, each cut by ``topic_for_log``.
    """
    shown = [topic_for_log(topic) for topic in topics[:TOPICS_SHOWN]]
    if len(topics) <= TOPICS_SHOWN:
        return repr(shown)
    return f"{shown!r} (the first {TOPICS_SHOWN} of {len(topics)})"


def _is_policy_topic(topic: object) -> bool:
    return isinstance(topic, str) and (
        topic.startswith(POLICY_PREFIX) or f":{POLICY_PREFIX}" in topic
    )


def frozen_publish_kind(topics: str | Sequence[object] | None) -> str:
    """What a publish on ``topics`` carries, read from the topics' shape.

    It is the ``kind`` tag of ``opal_server.broadcast.frozen_publishes``.

    ``policy`` when every topic is a policy topic (``policy:<dir>``, or a
    scope's ``<scope_id>:policy:<dir>``); ``data`` when none is, as the only
    other topics a gap freezes are data topics, which take any name; ``other``
    for a mix of both, or no topics.
    """
    if isinstance(topics, str):
        topics = [topics]
    if topics is None or len(topics) == 0:
        return "other"
    policy = [_is_policy_topic(topic) for topic in topics]
    if all(policy):
        return "policy"
    if not any(policy):
        return "data"
    return "other"


class PublishFrozenError(Exception):
    """A backbone gap froze a publish: no client got it, and none will."""


class FreezingPubSubEndpoint(PubSubEndpoint):
    """The library's endpoint, which freezes the server's publishes for clients in a backbone gap.

    A publish of the server reaches this worker's clients at once, and the other workers'
    through the backbone. While the broadcaster is in a gap (``in_gap``), the other workers'
    clients would get it only after the gap, so a policy or data update would be served by one
    worker alone for the whole outage. With the freeze, such a publish reaches no client, during
    the gap or after it: it is logged and counted, and nothing holds it. The resync after the gap
    (``BROADCAST_RESYNC_ON_RECONNECT``) has this worker's clients fetch their policy and their
    data sources again. One-off updates outside them (an inline data payload, a fetch URL that is
    no configured source) are dropped, and the data routes tell their caller (``would_freeze``),
    who sends them again.

    A worker freezes in every gap: before its first subscription too, and when the other workers
    kept theirs. Those workers' clients are not resynced then, and get a frozen update only once
    it is published again, as the scopes API does with the data entries of a ``PUT /scopes``
    after the gap. A worker whose broadcaster runs no reader, as one without clients may
    be outside scopes mode, has no gap: the library holds its publish for the other workers.

    Topics prefixed ``__`` and ``freeze_exempt_topics`` are never frozen: they carry the
    coordination of the servers (statistics, keepalive, the git webhook trigger with the scope
    refreshes and announced commits, the scopes' cache purge, the refused scopes), which no
    resync rebuilds. Publishes of ``/ws`` peers do not come through ``publish`` and are not
    frozen.
    """

    def __init__(
        self,
        *args: Any,
        freeze_on_disconnect: bool = True,
        freeze_exempt_topics: Iterable[str] = (),
        **kwargs: Any,
    ) -> None:
        """Make the endpoint; ``args`` and ``kwargs`` go to ``PubSubEndpoint``.

        Args:
            *args: ``PubSubEndpoint``'s positional arguments.
            freeze_on_disconnect: Whether publishes freeze during a backbone gap.
            freeze_exempt_topics: Topics whose publishes never freeze, besides those
                prefixed ``__``.
            **kwargs: ``PubSubEndpoint``'s keyword arguments.
        """
        super().__init__(*args, **kwargs)
        self._freeze_on_disconnect = freeze_on_disconnect
        self._freeze_exempt_topics = frozenset(freeze_exempt_topics)
        # Publishes frozen in the current gap: the first logs a WARNING, the rest DEBUG, and
        # the first publish after the gap logs how many there were.
        self._frozen_in_gap = 0
        # The gap (the broadcaster's gap_count) those publishes were frozen in.
        self._frozen_gap: int | None = None

    def _is_exempt(self, topics: str | Sequence[str] | None) -> bool:
        if isinstance(topics, str):
            topics = [topics]
        if topics is None or len(topics) == 0:
            return False
        return all(
            topic.startswith("__") or topic in self._freeze_exempt_topics for topic in topics
        )

    def _in_gap(self) -> bool:
        return (
            self._freeze_on_disconnect and self.broadcaster is not None and self.broadcaster.in_gap
        )

    def would_freeze(self, topics: str | Sequence[str] | None) -> bool:
        """Whether a publish on ``topics`` made now would be frozen: no client gets it.

        A route asks before it publishes, to tell its caller so; a gap that
        opens between the question and the publish still freezes the
        publish, which is then only logged and counted.
        """
        return self._in_gap() and not self._is_exempt(topics)

    @override
    async def publish(self, topics: str | list[str], data: object = None) -> None:
        """Publish ``data`` on ``topics``, unless a backbone gap freezes the publish.

        A frozen publish reaches no client; it is logged and counted.
        """
        if not self._froze(topics):
            await super().publish(topics, data)

    async def publish_or_raise(self, topics: str | list[str], data: object = None) -> None:
        """Publish ``data`` on ``topics`` as ``publish`` does, and raise when a gap freezes it.

        For a caller that publishes again later. The question and the publish are one step: no
        other task runs between them, so no gap can open there. One that opens during the
        publish finds it on its way to this worker's clients, and the library holds it for the
        other workers.

        Raises:
            PublishFrozenError: The backbone is in a gap. No client got the publish.
        """
        if self._froze(topics):
            msg = "the broadcaster backbone is in a gap, which freezes the publish"
            raise PublishFrozenError(msg)
        await super().publish(topics, data)

    def _froze(self, topics: str | Sequence[str]) -> bool:
        """Whether a gap freezes a publish on ``topics`` made now, which this logs and counts."""
        in_gap = self._in_gap()
        if in_gap and self.broadcaster is not None and not self._is_exempt(topics):
            gap = self.broadcaster.gap_count
            if self._frozen_in_gap and gap != self._frozen_gap:
                self._log_gap_summary()
            self._frozen_gap = gap
            self._frozen_in_gap += 1
            metrics.increment(FROZEN_PUBLISHES_METRIC, tags={"kind": frozen_publish_kind(topics)})
            log = logger.warning if self._frozen_in_gap == 1 else logger.debug
            log(
                "Broadcaster backbone gap; freezing publish to preserve fleet consistency: no "
                "client gets it, during the gap or after it. After the gap this worker's clients "
                "fetch their policy and data sources again; send a frozen data update again. "
                "topics={topics} ({count} frozen so far in this gap)",
                topics=topics_for_log([topics] if isinstance(topics, str) else topics),
                count=self._frozen_in_gap,
            )
            return True
        if self._frozen_in_gap and not in_gap:
            self._log_gap_summary()
        return False

    def _log_gap_summary(self) -> None:
        count, self._frozen_in_gap = self._frozen_in_gap, 0
        logger.warning(
            "Backbone recovered; froze {count} publish(es) during the gap. This worker's clients "
            "fetch their policy and data sources again; send a frozen data update again",
            count=count,
        )
