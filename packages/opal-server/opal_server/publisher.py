import unicodedata
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from opal_common.logger import logger
from opal_common.topics.publisher import PeriodicPublisher, ServerSideTopicPublisher
from opal_server.broadcast_redis import is_redis_url

if TYPE_CHECKING:
    from fastapi_websocket_pubsub import Topic


def password_decodes_to_control_characters(uri: str) -> bool:
    """Whether the URI's password decodes to a control character.

    The Postgres broadcaster client, asyncpg, percent-decodes the password
    in the URI, so a ``%`` written raw is read as the start of an escape:
    ``%07`` reaches the backbone as a control character and authentication
    fails. A ``%`` written as ``%25`` reaches it as ``%``. A real password
    holds no control characters, so one after decoding means a ``%`` that
    was not escaped. (The Redis backend sends the password as written.)
    """
    try:
        password = urlsplit(uri).password
    except ValueError:  # a malformed URI, such as one with unmatched brackets
        return False
    if password is None:
        return False
    return any(unicodedata.category(char) == "Cc" for char in unquote(password))


def warn_on_unescaped_percent_in_uri(uri: str) -> None:
    """Log a warning, without the password, when the URI's password looks wrongly escaped.

    Warns when ``uri`` is a Redis URI whose password holds a ``%``, or another URI
    whose password decodes to a control character.

    Args:
        uri: The broadcast URI to check.
    """
    if is_redis_url(uri):
        try:
            password = urlsplit(uri).password
        except ValueError:  # a malformed URI, such as one with unmatched brackets
            return
        if password is not None and "%" in password:
            logger.warning(
                "The Redis password in OPAL_BROADCAST_URI holds a %: it is sent to "
                "Redis as written, not percent-decoded (as before 0.10), so a %25 "
                "in it reaches Redis as %25. Write the password in the URI exactly "
                "as Redis has it."
            )
        return
    if not password_decodes_to_control_characters(uri):
        return
    logger.warning(
        "The password in OPAL_BROADCAST_URI decodes to a control character: the "
        "URI's password is percent-decoded, so a % in it starts an escape. Write a "
        "% in the password as %25 (urllib.parse.quote does it)."
    )


def setup_broadcaster_keepalive_task(
    publisher: ServerSideTopicPublisher,
    time_interval: int,
    topic: Topic = "__broadcast_session_keepalive__",
) -> PeriodicPublisher:
    """Create a periodic publisher that keeps the broadcast channel's session alive.

    The publisher triggers messages on the broadcast channel, so that the session
    to the backbone won't become idle and close on the backbone end.

    Args:
        publisher: The server-side publisher to publish with.
        time_interval: Seconds between two keepalive messages.
        topic: The topic the keepalive messages go to.

    Returns:
        The periodic publisher (not started).
    """
    return PeriodicPublisher(
        publisher, time_interval, topic, task_name="broadcaster keepalive task"
    )
