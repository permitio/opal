import unicodedata
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from opal_common.logger import logger
from opal_common.topics.publisher import PeriodicPublisher, ServerSideTopicPublisher

if TYPE_CHECKING:
    from fastapi_websocket_pubsub import Topic

# The query options the Redis backend of permit-broadcaster takes: its TLS settings.
_REDIS_URI_OPTIONS = frozenset(
    {"ssl_ca_certs", "ssl_cert_reqs", "ssl_certfile", "ssl_check_hostname", "ssl_keyfile"}
)
_FALSE = frozenset({"false", "no", "0"})


def password_decodes_to_control_characters(uri: str) -> bool:
    """Whether the URI's password decodes to a control character.

    The Postgres broadcaster client, asyncpg, percent-decodes the password
    in the URI, so a ``%`` written raw is read as the start of an escape:
    ``%07`` reaches the backbone as a control character and authentication
    fails. A ``%`` written as ``%25`` reaches it as ``%``. A real password
    holds no control characters, so one after decoding means a ``%`` that
    was not escaped. (A Redis password is sent as written: see
    ``redis_uri_for_the_broadcaster``.)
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

    Warns when ``uri`` is a Redis URI whose password holds a ``%``, which reaches Redis as
    written, or another URI whose password decodes to a control character.

    Args:
        uri: The broadcast URI to check.
    """
    if urlsplit(uri).scheme in ("redis", "rediss"):
        try:
            password = urlsplit(uri).password
        except ValueError:  # a malformed URI, such as one with unmatched brackets
            return
        if password is not None and "%" in password:
            logger.warning(
                "The Redis password in OPAL_BROADCAST_URI holds a %: it is sent to Redis as "
                "written, not percent-decoded (as by every release before), so a %25 in it "
                "reaches Redis as %25. Write the password in the URI exactly as Redis has it."
            )
        return
    if not password_decodes_to_control_characters(uri):
        return
    logger.warning(
        "The password in OPAL_BROADCAST_URI decodes to a control character: the "
        "URI's password is percent-decoded, so a % in it starts an escape. Write a "
        "% in the password as %25 (urllib.parse.quote does it)."
    )


def redis_uri_for_the_broadcaster(uri: str) -> str:
    """``uri``, written for the Redis backend of the broadcaster to use it as OPAL 0.10.0 did.

    The backend percent-decodes the password, which OPAL 0.10.0 and every release before it
    sent to Redis as written: it is percent-encoded once more, so that it reaches Redis as
    written. The user name is percent-decoded, as in 0.10.0.

    OPAL 0.10.0 handed every redis-py option of a Redis URI to redis-py. The Redis backend of
    permit-broadcaster takes only its TLS options, on a ``rediss://`` URI, and refuses any
    other, which would stop the server at start. Those others are dropped, with a warning that
    names them: none changes what a pub/sub channel delivers. The TLS options of redis-py that
    the backend does not take (``ssl_ca_path``, ``ssl_password`` and others) are dropped with a
    warning of their own, which names the options the backend takes: without them TLS can fail.
    A ``rediss://`` URI that turns TLS verification off gets a warning too. Other URIs are
    returned as they are.

    Args:
        uri: The broadcast URI.

    Returns:
        The URI to give the broadcaster.
    """
    parts = urlsplit(uri)
    if parts.scheme not in ("redis", "rediss"):
        return uri
    netloc = _netloc_with_the_password_as_written(parts.netloc)
    query = _redis_query_for_the_broadcaster(parts.scheme, parts.query)
    if (netloc, query) == (parts.netloc, parts.query):
        return uri
    return urlunsplit(parts._replace(netloc=netloc, query=query))


def _netloc_with_the_password_as_written(netloc: str) -> str:
    """``netloc``, with its password percent-encoded, so that decoding it gives it as written."""
    userinfo, _, host = netloc.rpartition("@")
    username, _, password = userinfo.partition(":")
    if not password:
        return netloc
    return f"{username}:{quote(password, safe='')}@{host}"


def _redis_query_for_the_broadcaster(scheme: str, query: str) -> str:
    """``query``, without the options the Redis backend does not take, with a warning."""
    if not query:
        return query
    options = parse_qsl(query, keep_blank_values=True)
    taken = _REDIS_URI_OPTIONS if scheme == "rediss" else frozenset()
    kept = [(name, value) for name, value in options if name in taken]
    if scheme == "rediss" and any(
        (name == "ssl_cert_reqs" and value.lower() == "none")
        or (name == "ssl_check_hostname" and value.lower() in _FALSE)
        for name, value in kept
    ):
        logger.warning(
            "OPAL_BROADCAST_URI turns TLS verification off (ssl_cert_reqs or "
            "ssl_check_hostname): the broadcaster does not verify that it talks to the "
            "Redis the URI names"
        )
    if len(kept) == len(options):
        return query
    dropped = sorted({name for name, _ in options if name not in taken})
    tls = [name for name in dropped if scheme == "rediss" and name.startswith("ssl_")]
    others = [name for name in dropped if name not in tls]
    if others:
        logger.warning(
            "OPAL_BROADCAST_URI has Redis options that have no effect since OPAL 0.10.1, and "
            "the server ignores them: {names}. Remove them from the URI.",
            names=", ".join(others),
        )
    if tls:
        logger.warning(
            "OPAL_BROADCAST_URI has TLS options that the broadcaster does not take since OPAL "
            "0.10.1, and the server ignores them: {names}. It takes {taken}: a private CA goes "
            "in ssl_ca_certs, as a file, a client key must not need a password, and the TLS "
            "versions and ciphers are Python's defaults. Otherwise TLS with Redis may fail.",
            names=", ".join(tls),
            taken=", ".join(sorted(_REDIS_URI_OPTIONS)),
        )
    return urlencode(kept)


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
