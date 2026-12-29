import json
import os
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.topics.publisher import ServerSideTopicPublisher, TopicPublisher
from opal_server.config import opal_server_config
from opal_server.pubsub_resilience import (
    POSTGRES_NOTIFY_MAX_BYTES,
    FreezablePubSubEndpoint,
    backbone_is_postgres,
    topics_for_log,
)
from opal_server.ws_refusals import log_refusal

if TYPE_CHECKING:
    from opal_common.schemas.data import DataUpdate

TOPIC_DELIMITER = "/"
PREFIX_DELIMITER = ":"

# The biggest data update, as compact JSON, that reaches a client with
# opal-client's default 1 MiB websocket limit: 1 MiB less 64 KiB for the
# message around the data.
FITS_A_DEFAULT_CLIENT_BYTES = 1024 * 1024 - 64 * 1024


def json_size(data: object) -> int:
    """How many bytes ``data`` takes as compact JSON in UTF-8.

    Args:
        data: JSON-serializable data.

    Returns:
        The size in bytes.
    """
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return len(text.encode("utf-8", "surrogatepass"))


class DataUpdateTooLarge(HTTPException):
    """A data update bigger than ``OPAL_DATA_UPDATE_MAX_BYTES``: 413."""

    def __init__(self, size: int, max_bytes: int) -> None:
        """Create the 413 for an update of ``size`` bytes, more than ``max_bytes``.

        Args:
            size: The update's size as compact JSON, in bytes.
            max_bytes: OPAL_DATA_UPDATE_MAX_BYTES.
        """
        super().__init__(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The data update is {size} bytes as JSON, more than the {max_bytes} "
                "bytes OPAL_DATA_UPDATE_MAX_BYTES allows"
            ),
        )


class TooBigForTheBackbone(HTTPException):
    """A data update whose broadcast Postgres's NOTIFY would refuse: 413."""

    def __init__(self, size: int) -> None:
        """Create the 413 for a broadcast of ``size`` bytes.

        Args:
            size: The size of the update's biggest broadcast, in bytes.
        """
        super().__init__(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The data update's broadcast is {size} bytes; the broadcaster "
                f"backbone, Postgres, takes less than {POSTGRES_NOTIFY_MAX_BYTES}"
            ),
        )


def _broadcast_bytes(topic: str, payload: object) -> int:
    """How many bytes the broadcast of ``payload`` on ``topic`` takes.

    That is as the broadcaster sends it to the backbone (with a notifier id of
    its own).
    """
    notification = BroadcastNotification(notifier_id="0" * 32, topics=[topic], data=payload)
    return len(notification.model_dump_json().encode())


def largest_broadcast_bytes(update: DataUpdate) -> int:
    """The size of the biggest broadcast publishing ``update`` sends to the backbone.

    There is one per topic, its topics expanded, with that topic's part (see
    ``_parts_by_topic``). ``update`` is not changed.

    Args:
        update: The data update.

    Returns:
        The size in bytes; 0 for an update without topics.
    """
    parts = _parts_by_topic(update.model_copy(deep=True))
    return max(
        (_broadcast_bytes(topic, payload) for topics, payload in parts for topic in topics),
        default=0,
    )


def broadcast_too_big(update: DataUpdate) -> int:
    """The size of ``update``'s biggest broadcast when Postgres's NOTIFY would refuse it.

    Args:
        update: The data update.

    Returns:
        The size in bytes when the backbone is Postgres and its NOTIFY would
        refuse the broadcast; 0 otherwise.
    """
    if not backbone_is_postgres(opal_server_config.BROADCAST_URI):
        return 0
    size = largest_broadcast_bytes(update)
    return size if size >= POSTGRES_NOTIFY_MAX_BYTES else 0


def check_data_update_size(topics: list[str], size: int) -> None:
    """Hold a data update of ``size`` bytes (as compact JSON) to OPAL_DATA_UPDATE_MAX_BYTES.

    The update is on ``topics``. It goes to every subscriber of its topics in one websocket
    message. With the setting on, a bigger update is refused. With it off
    (0), the update goes out as before, and one bigger than
    ``FITS_A_DEFAULT_CLIENT_BYTES`` gets a WARNING: a client with the default
    websocket limit drops its connection and reloads all its data rather
    than take it.

    Args:
        topics: The update's topics, for the log.
        size: The update's size as compact JSON, in bytes.

    Raises:
        DataUpdateTooLarge: the update is bigger than the setting allows.
    """
    max_bytes = opal_server_config.DATA_UPDATE_MAX_BYTES
    if max_bytes > 0:
        if size <= max_bytes:
            return
        log_refusal(
            "OPAL_DATA_UPDATE_MAX_BYTES",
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


def _expand_topics(update: DataUpdate) -> set[str]:
    """Expand each entry's topics, in place, to include their sub topic combos.

    'a/b/c' is published as 'a', 'a/b' and 'a/b/c', so a client does not have
    to expand them again.

    Returns:
        Every topic of the update.
    """
    all_topic_combos: set[str] = set()
    for entry in update.entries:
        if entry.topics:
            topic_combos = []
            for topic in entry.topics:
                topic_combos.extend(DataUpdatePublisher.get_topic_combos(topic))
            entry.topics = topic_combos
            all_topic_combos.update(topic_combos)
    return all_topic_combos


def _parts_by_topic(update: DataUpdate) -> list[tuple[list[str], dict[str, Any]]]:
    """Expand ``update``'s topics in place and split it into what each topic is sent.

    The topics are expanded as ``_expand_topics`` does. Each topic is sent the
    update, with its id, reason and callback, holding only the entries on that
    topic, so that no subscriber gets another topic's entries and their fetch
    configs. Topics with the same entries share one part; an entry without
    topics is in no part, as no client applies it.

    Returns:
        Each part's topics and its payload, as plain JSON types.
    """
    _expand_topics(update)
    # ``mode="json"`` so the published payload is plain JSON types. A
    # python-mode dump keeps enum members (e.g. ``HttpMethods.GET`` inside a
    # fetcher config), which pydantic v1's ``.dict()`` unwrapped at dump
    # time but v2 does not - leaving a payload that any downstream
    # ``json.dumps`` rejects.
    payload = update.model_dump(by_alias=True, mode="json")
    entries_on_topic: dict[str, list[int]] = {}
    for index, entry in enumerate(update.entries):
        for topic in dict.fromkeys(entry.topics or []):
            entries_on_topic.setdefault(topic, []).append(index)
    topics_of_entries: dict[tuple[int, ...], list[str]] = {}
    for topic, indexes in entries_on_topic.items():
        topics_of_entries.setdefault(tuple(indexes), []).append(topic)
    return [
        (topics, {**payload, "entries": [payload["entries"][i] for i in indexes]})
        for indexes, topics in topics_of_entries.items()
    ]


def refuse_oversized_data_update(update: DataUpdate) -> None:
    """Refuse ``update`` up front when a part is bigger than OPAL_DATA_UPDATE_MAX_BYTES.

    It is refused before anything else is done for it, when
    ``OPAL_DATA_UPDATE_MAX_BYTES`` is set and a part of the update, as
    ``publish_data_updates`` would publish it to a topic, is bigger.

    A route that stores something before it publishes calls this first, so
    that a refused update leaves no state behind. With the setting off
    nothing is checked here: ``publish_data_updates`` warns of a big update.
    ``update`` is not changed.

    Args:
        update: The data update.

    Raises:
        DataUpdateTooLarge: a part is bigger than the setting allows.
    """
    if opal_server_config.DATA_UPDATE_MAX_BYTES <= 0:
        return
    for topics, payload in _parts_by_topic(update.model_copy(deep=True)):
        check_data_update_size(topics, json_size(payload))


def refuse_too_big_for_the_backbone(topics: list[str], payload: object) -> None:
    """Refuse a data update whose broadcast Postgres's NOTIFY would refuse.

    On a Postgres backbone it is refused before anything is published: it
    would reach this worker's clients and no other's.

    Args:
        topics: the topics ``payload`` is published on, each broadcast on
            its own.
        payload: the data as it is published.

    Raises:
        TooBigForTheBackbone: a topic's broadcast is too big.
    """
    if not backbone_is_postgres(opal_server_config.BROADCAST_URI):
        return
    size = max((_broadcast_bytes(topic, payload) for topic in topics), default=0)
    if size < POSTGRES_NOTIFY_MAX_BYTES:
        return
    log_refusal(
        "an update too big for the backbone",
        "A data update on topics {topics} is {size} bytes as a broadcast, too big "
        "for Postgres's NOTIFY (less than {limit} bytes), the broadcaster backbone: "
        "refused, nothing published",
        level="ERROR",
        topics=topics_for_log(topics),
        size=size,
        limit=POSTGRES_NOTIFY_MAX_BYTES,
    )
    raise TooBigForTheBackbone(size)


class DataUpdatePublisher:
    """Publishes data updates to the clients subscribed to their topics."""

    def __init__(self, publisher: TopicPublisher) -> None:
        """Publish through ``publisher``.

        Args:
            publisher: Publishes on the server's pub/sub.
        """
        self._publisher = publisher

    @staticmethod
    def get_topic_combos(topic: str) -> list[str]:
        """Get the combinations of sub topics for the given topic.

        E.g. "policy_data/users/keys" -> ["policy_data", "policy_data/users",
        "policy_data/users/keys"].

        If a colon (':') is present, only split after the right-most one,
        and prepend the prefix before it to every topic, e.g.
        "data:policy_data/users/keys" -> ["data:policy_data", "data:policy_data/users",
        "data:policy_data/users/keys"]

        Args:
            topic (str): topic string with sub topics delimited by delimiter

        Returns:
            List[str]: The combinations of sub topics for the given topic
        """
        topic_combos: list[str] = []

        prefix = ""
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
                        topic_combos.append(f"{prefix}{PREFIX_DELIMITER}{current_topic}")
                    else:
                        topic_combos.append(current_topic)

        return topic_combos

    def would_freeze(self, update: DataUpdate) -> bool:
        """Whether publishing ``update`` now would be frozen by a broadcaster backbone gap.

        See ``FreezablePubSubEndpoint.would_freeze``: no client would get it.
        ``update`` is not changed.

        Args:
            update: The data update.

        Returns:
            Whether it would be frozen; False for a publisher that publishes
            through no such endpoint.
        """
        if not isinstance(self._publisher, ServerSideTopicPublisher):
            return False
        endpoint = self._publisher.endpoint
        if not isinstance(endpoint, FreezablePubSubEndpoint):
            return False
        topics = list(_expand_topics(update.model_copy(deep=True)))
        return endpoint.would_freeze(topics)

    async def publish_data_updates(self, update: DataUpdate) -> None:
        """Notify OPAL subscribers of a new data update by topic.

        Each topic, its sub topics expanded, is sent only the entries on it
        (see ``_parts_by_topic``). Every part is checked before any is
        published, so the update is published whole or not at all.

        Args:
            update (DataUpdate): update data-source configuration for subscribers
                to fetch data from; its entries' topics are expanded in place

        Raises:
            DataUpdateTooLarge: a part is bigger than
                ``OPAL_DATA_UPDATE_MAX_BYTES`` allows; nothing is published.
            TooBigForTheBackbone: a part's broadcast is too big for a Postgres
                backbone's NOTIFY; nothing is published.
        """
        # a nicer format of entries to the log
        logged_entries = [
            {
                "url": redact_url(entry.url),
                "method": entry.save_method,
                "path": entry.dst_path or "/",
                "inline_data": (entry.data is not None),
                "topics": entry.topics,
            }
            for entry in update.entries
        ]

        for entry in update.entries:
            if not entry.topics:
                logger.warning(
                    "[{pid}] No topics were provided for the entry with url: {url}",
                    pid=os.getpid(),
                    url=redact_url(entry.url),
                )
        parts = _parts_by_topic(update)
        all_topic_combos = {topic for topics, _ in parts for topic in topics}

        # publish all topics with all their sub combinations
        logger.debug(
            "[{pid}] Publishing data update to topics: {topics}, reason: {reason}, "
            "entries: {entries}",
            pid=os.getpid(),
            topics=all_topic_combos,
            reason=update.reason,
            entries=logged_entries,
        )

        for topics, payload in parts:
            check_data_update_size(topics, json_size(payload))
            refuse_too_big_for_the_backbone(topics, payload)
        for topics, payload in parts:
            await self._publisher.publish(topics, payload)
