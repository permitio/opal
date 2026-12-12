import asyncio
import json
import os
from typing import Any, List

from fastapi import HTTPException, status
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import (
    DataSourceEntryWithPollingInterval,
    DataUpdate,
    ServerDataSourceConfig,
)
from opal_common.topics.publisher import ServerSideTopicPublisher, TopicPublisher
from opal_server.config import opal_server_config
from opal_server.pubsub_resilience import (
    POSTGRES_NOTIFY_MAX_BYTES,
    FreezablePubSubEndpoint,
    backbone_is_postgres,
    topics_for_log,
)

TOPIC_DELIMITER = "/"
PREFIX_DELIMITER = ":"

# The biggest data update, as compact JSON, that reaches a client with
# opal-client's default 1 MiB websocket limit: 1 MiB less 64 KiB for the
# message around the data.
FITS_A_DEFAULT_CLIENT_BYTES = 1024 * 1024 - 64 * 1024


def json_size(data: Any) -> int:
    """How many bytes ``data`` takes as compact JSON in UTF-8."""
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return len(text.encode("utf-8", "surrogatepass"))


class DataUpdateTooLarge(HTTPException):
    """A data update bigger than ``OPAL_DATA_UPDATE_MAX_BYTES``: 413."""

    def __init__(self, size: int, max_bytes: int):
        super().__init__(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The data update is {size} bytes as JSON, more than the {max_bytes} "
                "bytes OPAL_DATA_UPDATE_MAX_BYTES allows"
            ),
        )


class TooBigForTheBackbone(HTTPException):
    """A data update whose broadcast Postgres's NOTIFY would refuse: 413."""

    def __init__(self, size: int):
        super().__init__(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The data update's broadcast is {size} bytes; the broadcaster "
                f"backbone, Postgres, takes less than {POSTGRES_NOTIFY_MAX_BYTES}"
            ),
        )


def _broadcast_bytes(topic: str, payload: Any) -> int:
    """How many bytes the broadcast of ``payload`` on ``topic`` takes, as the
    broadcaster sends it to the backbone (with a notifier id of its own)."""
    notification = BroadcastNotification(
        notifier_id="0" * 32, topics=[topic], data=payload
    )
    return len(notification.model_dump_json().encode())


def largest_broadcast_bytes(update: DataUpdate) -> int:
    """The size of the biggest broadcast publishing ``update`` sends to the
    backbone: one per topic, its topics expanded. ``update`` is not
    changed."""
    published = update.model_copy(deep=True)
    topics = _expand_topics(published)
    payload = published.model_dump(by_alias=True, mode="json")
    return max((_broadcast_bytes(topic, payload) for topic in topics), default=0)


def broadcast_too_big(update: DataUpdate) -> int:
    """The size of ``update``'s biggest broadcast when the backbone is Postgres
    and its NOTIFY would refuse it; 0 otherwise."""
    if not backbone_is_postgres(opal_server_config.BROADCAST_URI):
        return 0
    size = largest_broadcast_bytes(update)
    return size if size >= POSTGRES_NOTIFY_MAX_BYTES else 0


def check_data_update_size(topics: List[str], size: int) -> None:
    """Hold a data update of ``size`` bytes (as compact JSON) on ``topics`` to
    ``OPAL_DATA_UPDATE_MAX_BYTES``.

    The update goes to every subscriber of its topics in one websocket
    message. With the setting on, a bigger update is refused. With it off
    (0), the update goes out as before, and one bigger than
    ``FITS_A_DEFAULT_CLIENT_BYTES`` gets a WARNING: a client with the default
    websocket limit drops its connection and reloads all its data rather
    than take it.

    Raises:
        DataUpdateTooLarge: the update is bigger than the setting allows.
    """
    max_bytes = opal_server_config.DATA_UPDATE_MAX_BYTES
    if max_bytes > 0:
        if size <= max_bytes:
            return
        logger.warning(
            "Refused a data update on topics {topics}: it is {size} bytes as JSON, "
            "more than OPAL_DATA_UPDATE_MAX_BYTES ({max_bytes})",
            topics=topics_for_log(topics),
            size=size,
            max_bytes=max_bytes,
        )
        raise DataUpdateTooLarge(size, max_bytes)
    if size <= FITS_A_DEFAULT_CLIENT_BYTES:
        return
    logger.warning(
        "A data update on topics {topics} is {size} bytes as JSON, more than the "
        "{fits} bytes that reach a client with opal-client's default 1 MiB websocket "
        "limit (OPAL_PUBSUB_MAX_MESSAGE_BYTES): such a client drops its connection "
        "and reloads all its data instead. It is published, as "
        "OPAL_DATA_UPDATE_MAX_BYTES is off; set it to refuse such updates.",
        topics=topics_for_log(topics),
        size=size,
        fits=FITS_A_DEFAULT_CLIENT_BYTES,
    )


PREFIX_DELIMITER = ":"


def _expand_topics(update: DataUpdate) -> set:
    """Expand each entry's topics, in place, to include their sub topic combos
    (publish 'a/b/c' as 'a', 'a/b' and 'a/b/c'), so a client does not have to
    expand them again; return every topic of the update."""
    all_topic_combos = set()
    for entry in update.entries:
        if entry.topics:
            topic_combos = []
            for topic in entry.topics:
                topic_combos.extend(DataUpdatePublisher.get_topic_combos(topic))
            entry.topics = topic_combos
            all_topic_combos.update(topic_combos)
    return all_topic_combos


def refuse_oversized_data_update(update: DataUpdate) -> None:
    """Refuse ``update`` before anything else is done for it, when
    ``OPAL_DATA_UPDATE_MAX_BYTES`` is set and the update, as
    ``publish_data_updates`` would publish it, is bigger.

    A route that stores something before it publishes calls this first, so
    that a refused update leaves no state behind. With the setting off
    nothing is checked here: ``publish_data_updates`` warns of a big update.
    ``update`` is not changed.

    Raises:
        DataUpdateTooLarge: the update is bigger than the setting allows.
    """
    if opal_server_config.DATA_UPDATE_MAX_BYTES <= 0:
        return
    published = update.model_copy(deep=True)
    topics = list(_expand_topics(published))
    check_data_update_size(
        topics, json_size(published.model_dump(by_alias=True, mode="json"))
    )


def _refuse_too_big_for_the_backbone(topics: List[str], payload: Any) -> None:
    """Refuse a data update whose broadcast Postgres's NOTIFY would refuse, on
    a Postgres backbone, before anything is published: it would reach this
    worker's clients and no other's.

    Raises:
        TooBigForTheBackbone: a topic's broadcast is too big.
    """
    if not backbone_is_postgres(opal_server_config.BROADCAST_URI):
        return
    size = max((_broadcast_bytes(topic, payload) for topic in topics), default=0)
    if size < POSTGRES_NOTIFY_MAX_BYTES:
        return
    logger.error(
        "A data update on topics {topics} is {size} bytes as a broadcast, too big "
        "for Postgres's NOTIFY (less than {limit} bytes), the broadcaster backbone: "
        "refused, nothing published",
        topics=topics_for_log(topics),
        size=size,
        limit=POSTGRES_NOTIFY_MAX_BYTES,
    )
    raise TooBigForTheBackbone(size)


class DataUpdatePublisher:
    def __init__(self, publisher: TopicPublisher) -> None:
        self._publisher = publisher

    @staticmethod
    def get_topic_combos(topic: str) -> List[str]:
        """Get the The combinations of sub topics for the given topic e.g.
        "policy_data/users/keys" -> ["policy_data", "policy_data/users",
        "policy_data/users/keys"]

        If a colon (':') is present, only split after the right-most one,
        and prepend the prefix before it to every topic, e.g.
        "data:policy_data/users/keys" -> ["data:policy_data", "data:policy_data/users",
        "data:policy_data/users/keys"]

        Args:
            topic (str): topic string with sub topics delimited by delimiter

        Returns:
            List[str]: The combinations of sub topics for the given topic
        """
        topic_combos = []

        prefix = None
        if PREFIX_DELIMITER in topic:
            prefix, topic = topic.rsplit(":", 1)

        sub_topics = topic.split(TOPIC_DELIMITER)

        if sub_topics:
            current_topic = sub_topics[0]

            if prefix:
                topic_combos.append(f"{prefix}{PREFIX_DELIMITER}{current_topic}")
            else:
                topic_combos.append(current_topic)
            if len(sub_topics) > 1:
                for sub in sub_topics[1:]:
                    current_topic = f"{current_topic}{TOPIC_DELIMITER}{sub}"
                    if prefix:
                        topic_combos.append(
                            f"{prefix}{PREFIX_DELIMITER}{current_topic}"
                        )
                    else:
                        topic_combos.append(current_topic)

        return topic_combos

    def would_freeze(self, update: DataUpdate) -> bool:
        """Whether publishing ``update`` now would be frozen by a broadcaster
        backbone gap (see ``FreezablePubSubEndpoint.would_freeze``), so that
        no client gets it. ``update`` is not changed.

        False for a publisher that publishes through no such endpoint.
        """
        if not isinstance(self._publisher, ServerSideTopicPublisher):
            return False
        endpoint = self._publisher.endpoint
        if not isinstance(endpoint, FreezablePubSubEndpoint):
            return False
        topics = list(_expand_topics(update.model_copy(deep=True)))
        return endpoint.would_freeze(topics)

    async def publish_data_updates(self, update: DataUpdate):
        """Notify OPAL subscribers of a new data update by topic.

        Args:
            topics (List[str]): topics (with hierarchy) to notify subscribers of
            update (DataUpdate): update data-source configuration for subscribers to fetch data from

        Raises:
            DataUpdateTooLarge: the update is bigger than
                ``OPAL_DATA_UPDATE_MAX_BYTES`` allows; nothing is published.
        """
        # a nicer format of entries to the log
        logged_entries = [
            dict(
                url=redact_url(entry.url),
                method=entry.save_method,
                path=entry.dst_path or "/",
                inline_data=(entry.data is not None),
                topics=entry.topics,
            )
            for entry in update.entries
        ]

        for entry in update.entries:
            if not entry.topics:
                logger.warning(
                    "[{pid}] No topics were provided for the entry with url: {url}",
                    pid=os.getpid(),
                    url=redact_url(entry.url),
                )
        all_topic_combos = _expand_topics(update)

        # publish all topics with all their sub combinations
        logger.debug(
            "[{pid}] Publishing data update to topics: {topics}, reason: {reason}, entries: {entries}",
            pid=os.getpid(),
            topics=all_topic_combos,
            reason=update.reason,
            entries=logged_entries,
        )

        # ``mode="json"`` so the published payload is plain JSON types. A
        # python-mode dump keeps enum members (e.g. ``HttpMethods.GET`` inside a
        # fetcher config), which pydantic v1's ``.dict()`` unwrapped at dump
        # time but v2 does not - leaving a payload that any downstream
        # ``json.dumps`` rejects.
        payload = update.model_dump(by_alias=True, mode="json")
        topics = list(all_topic_combos)
        check_data_update_size(topics, json_size(payload))
        _refuse_too_big_for_the_backbone(topics, payload)
        await self._publisher.publish(topics, payload)
