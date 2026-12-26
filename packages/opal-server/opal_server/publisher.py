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
# The values of ssl_check_hostname that the backend takes, in any case, and what they mean.
_BACKEND_BOOLEANS = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}
# The values that redis-py's to_bool, which read ssl_check_hostname in OPAL 0.10.0, took for false
# once upper-cased. It took any other value for true.
_REDIS_PY_FALSE = frozenset({"0", "F", "FALSE", "N", "NO", "OFF"})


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

    OPAL 0.10.0 handed every redis-py option of a Redis URI's query to redis-py. A ``username``
    or ``password`` there, which redis-py used when the URI has none before its host, moves
    before the host, as redis-py read it. The Redis backend of permit-broadcaster takes no
    other option but its TLS ones, on a ``rediss://`` URI, and refuses any other, or one without
    a value (which redis-py ignored), which would stop the server at start. Those others are
    dropped, with a warning that names them: none changes which Redis the server reaches, how
    it authenticates, or what a pub/sub channel delivers. The TLS options of redis-py that the
    backend does not take (``ssl_ca_path``, ``ssl_password`` and others) are dropped with a
    warning of their own, which names the options the backend takes: without them TLS can fail.
    A TLS option given more than once keeps its first value that is not blank, which redis-py
    used (the backend would take the last), and the warning of options without effect names the
    option. An ``ssl_check_hostname`` that the backend refuses, or reads otherwise than redis-py
    did, is written as ``true`` or ``false``, as redis-py read it, with a warning that names the
    value used. A ``rediss://`` URI whose first values turn TLS verification off gets a warning
    too. Other URIs are returned as they are.

    Args:
        uri: The broadcast URI.

    Returns:
        The URI to give the broadcaster.
    """
    parts = urlsplit(uri)
    if parts.scheme not in ("redis", "rediss"):
        return uri
    options = parse_qsl(parts.query, keep_blank_values=True)
    netloc, moved = _redis_netloc_for_the_broadcaster(parts.netloc, options)
    taken = _REDIS_URI_OPTIONS if parts.scheme == "rediss" else frozenset()
    kept, repeated = _first_values(options, taken)
    kept = _check_hostname_as_redis_py_read_it(kept)
    if parts.scheme == "rediss" and any(
        (name == "ssl_cert_reqs" and value.lower() == "none")
        or (name == "ssl_check_hostname" and value.lower() in _FALSE)
        for name, value in kept
    ):
        logger.warning(
            "OPAL_BROADCAST_URI turns TLS verification off (ssl_cert_reqs or "
            "ssl_check_hostname): the broadcaster does not verify that it talks to the "
            "Redis the URI names"
        )
    _warn_on_dropped_redis_options(parts.scheme, options, kept, moved, repeated)
    query = parts.query if kept == options else urlencode(kept)
    if (netloc, query) == (parts.netloc, parts.query):
        return uri
    return urlunsplit(parts._replace(netloc=netloc, query=query))


def _redis_netloc_for_the_broadcaster(
    netloc: str, options: list[tuple[str, str]]
) -> tuple[str, set[str]]:
    """``netloc`` for the Redis backend, and the names of the query options moved into it.

    The backend percent-decodes the user name and the password. The password is percent-encoded
    once more, so that it reaches Redis as written. The first ``username`` and ``password`` of
    the query that have a value, as redis-py read them, move in when ``netloc`` has none.
    """
    userinfo, _, host = netloc.rpartition("@")
    username, _, password = userinfo.partition(":")
    moved: set[str] = set()
    if not username and (value := _first_value(options, "username")):
        username = quote(value, safe="")
        moved.add("username")
    if not password and (value := _first_value(options, "password")):
        password = value
        moved.add("password")
    if not password and not moved:
        return netloc, moved
    credentials = username + (f":{quote(password, safe='')}" if password else "")
    return f"{credentials}@{host}", moved


def _first_value(options: list[tuple[str, str]], name: str) -> str:
    """The first value of the option ``name`` that is not blank, else ``""``."""
    return next((value for option, value in options if option == name and value), "")


def _first_values(
    options: list[tuple[str, str]], taken: frozenset[str]
) -> tuple[list[tuple[str, str]], set[str]]:
    """The first value that is not blank of each option in ``taken``, and those with more.

    redis-py, in OPAL 0.10.0, used the first value of an option given more than once. The
    backend reads the query into a dict, so it would take the last.

    Returns:
        The options with their first value, in the order they come, and the names of those
        that have more values that are not blank.
    """
    kept: dict[str, str] = {}
    repeated: set[str] = set()
    for name, value in options:
        if name not in taken or not value:
            continue
        if name in kept:
            repeated.add(name)
        else:
            kept[name] = value
    return list(kept.items()), repeated


def _check_hostname_as_redis_py_read_it(kept: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``kept``, with an ``ssl_check_hostname`` the backend refuses written as one it takes.

    redis-py read the option with ``to_bool`` in OPAL 0.10.0: 0, f, false, n, no and off, in any
    case, meant false, and any other value true. With ``ssl_cert_reqs=none`` it did not check the
    host name, whatever the value. The backend takes true, false, yes, no, 1 and 0, in any case,
    refuses true beside ``ssl_cert_reqs=none``, and refuses any other value: the server would
    stop at start. Such a value is replaced by ``true`` or ``false``, which does what redis-py
    did, with a warning that names the value used. redis-py read other options with ``to_bool``
    too, such as ``socket_keepalive``, but the backend takes none of them, and they are dropped.
    """
    options = dict(kept)
    given = options.get("ssl_check_hostname")
    if given is None:
        return kept
    checks = given.upper() not in _REDIS_PY_FALSE and options.get("ssl_cert_reqs") != "none"
    if _BACKEND_BOOLEANS.get(given.lower()) == checks:
        return kept
    used = "true" if checks else "false"
    logger.warning(
        "OPAL_BROADCAST_URI has ssl_check_hostname={given}{beside}, which the broadcaster does "
        "not take since OPAL 0.10.1: the server uses ssl_check_hostname={used}, which does what "
        "the URI did with OPAL 0.10.0. Write ssl_check_hostname={used} in the URI.",
        given=given,
        beside=" beside ssl_cert_reqs=none" if given.lower() in _BACKEND_BOOLEANS else "",
        used=used,
    )
    return [(name, used if name == "ssl_check_hostname" else value) for name, value in kept]


def _warn_on_dropped_redis_options(
    scheme: str,
    options: list[tuple[str, str]],
    kept: list[tuple[str, str]],
    moved: set[str],
    repeated: set[str],
) -> None:
    """Warn, naming them, about the query options neither ``kept`` nor ``moved``.

    A TLS option of a ``rediss://`` URI that had a value, which redis-py used, gets a warning of
    its own, which names the TLS options the backend takes. The options ``repeated`` are named
    with the options without effect: their values after the first one are dropped.
    """
    dropped = {name for name, _ in options} - {name for name, _ in kept} - moved
    tls = sorted(
        name
        for name in dropped
        if scheme == "rediss" and name.startswith("ssl_") and _first_value(options, name)
    )
    others = sorted(dropped.difference(tls))
    others += [f"{name} (each value after the first)" for name in sorted(repeated)]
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
