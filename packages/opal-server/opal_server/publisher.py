import unicodedata
from urllib.parse import unquote, urlsplit

from fastapi_websocket_pubsub import PubSubClient, Topic
from opal_common.confi.confi import load_conf_if_none
from opal_common.logger import logger
from opal_common.topics.publisher import (
    ClientSideTopicPublisher,
    PeriodicPublisher,
    ServerSideTopicPublisher,
    TopicPublisher,
)
from opal_common.utils import get_authorization_header
from opal_server.broadcast_redis import is_redis_url
from opal_server.config import opal_server_config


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
    """Log a warning, without the password, when ``uri`` is a Redis URI whose
    password holds a ``%``, or another URI whose password decodes to a control
    character."""
    if is_redis_url(uri):
        try:
            password = urlsplit(uri).password
        except ValueError:  # a malformed URI, such as one with unmatched brackets
            return
        if password and "%" in password:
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


def setup_publisher_task(
    server_uri: str = None,
    server_token: str = None,
) -> TopicPublisher:
    server_uri = load_conf_if_none(
        server_uri,
        opal_server_config.OPAL_WS_LOCAL_URL,
    )
    server_token = load_conf_if_none(
        server_token,
        opal_server_config.OPAL_WS_TOKEN,
    )
    return ClientSideTopicPublisher(
        client=PubSubClient(
            additional_headers=[get_authorization_header(server_token)]
        ),
        server_uri=server_uri,
    )


def setup_broadcaster_keepalive_task(
    publisher: ServerSideTopicPublisher,
    time_interval: int,
    topic: Topic = "__broadcast_session_keepalive__",
) -> PeriodicPublisher:
    """A periodic publisher with the intent to trigger messages on the
    broadcast channel, so that the session to the backbone won't become idle
    and close on the backbone end."""
    return PeriodicPublisher(
        publisher, time_interval, topic, task_name="broadcaster keepalive task"
    )
