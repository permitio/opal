import asyncio
import json
import os
from typing import Any, List

from fastapi import HTTPException, status
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.schemas.data import (
    DataSourceEntryWithPollingInterval,
    DataUpdate,
    ServerDataSourceConfig,
)
from opal_common.topics.publisher import TopicPublisher
from opal_server.config import opal_server_config
from opal_server.pubsub_resilience import topic_for_log

TOPIC_DELIMITER = "/"
PREFIX_DELIMITER = ":"

# The biggest data update, as compact JSON, that reaches a client with
# opal-client's default 1 MiB websocket limit: 1 MiB less 64 KiB for the
# message around the data.
FITS_A_DEFAULT_CLIENT_BYTES = 1024 * 1024 - 64 * 1024
# How many of an update's topics a log line names.
_TOPICS_SHOWN = 10


def json_size(data: Any) -> int:
    """How many bytes ``data`` takes as compact JSON in UTF-8."""
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return len(text.encode("utf-8", "surrogatepass"))


def _topics_for_log(topics: List[str]) -> str:
    shown = [topic_for_log(topic) for topic in topics[:_TOPICS_SHOWN]]
    if len(topics) <= _TOPICS_SHOWN:
        return repr(shown)
    return f"{shown!r} (the first {_TOPICS_SHOWN} of {len(topics)})"


class DataUpdateTooLarge(HTTPException):
    """A data update bigger than ``OPAL_DATA_UPDATE_MAX_BYTES``: 413."""

    def __init__(self, size: int, max_bytes: int):
        super().__init__(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"The data update is {size} bytes as JSON, more than the {max_bytes} "
                "bytes OPAL_DATA_UPDATE_MAX_BYTES allows"
            ),
        )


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
            topics=_topics_for_log(topics),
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
        topics=_topics_for_log(topics),
        size=size,
        fits=FITS_A_DEFAULT_CLIENT_BYTES,
    )


PREFIX_DELIMITER = ":"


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

    async def publish_data_updates(self, update: DataUpdate):
        """Notify OPAL subscribers of a new data update by topic.

        Args:
            topics (List[str]): topics (with hierarchy) to notify subscribers of
            update (DataUpdate): update data-source configuration for subscribers to fetch data from

        Raises:
            DataUpdateTooLarge: the update is bigger than
                ``OPAL_DATA_UPDATE_MAX_BYTES`` allows; nothing is published.
        """
        all_topic_combos = set()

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

        # Expand the topics for each event to include sub topic combos (e.g. publish 'a/b/c' as 'a' , 'a/b', and 'a/b/c')
        for entry in update.entries:
            topic_combos = []
            if entry.topics:
                for topic in entry.topics:
                    topic_combos.extend(DataUpdatePublisher.get_topic_combos(topic))
                entry.topics = topic_combos  # Update entry with the exhaustive list, so client won't have to expand it again
                all_topic_combos.update(topic_combos)
            else:
                logger.warning(
                    "[{pid}] No topics were provided for the entry with url: {url}",
                    pid=os.getpid(),
                    url=redact_url(entry.url),
                )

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
        await self._publisher.publish(topics, payload)
