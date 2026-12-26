"""OPAL_BROADCAST_URI credentials must reach the backbone byte-for-byte.

A Postgres password containing percent signs (``s3cretPw%071lS``) made
every server<->server broadcast connection fail and the client websocket get
dropped right after opening. The broadcaster's backends, Postgres's and
Redis's alike, percent-decode the password in the URI, so a ``%xx`` sequence
written raw is decoded before it reaches the backbone -- ``%07`` became a
control character -- and authentication failed.

The escape syntax is the *contract* (a URI user info is percent-decoded),
so the code cannot un-break existing URIs; what it can do is tell an
operator at startup when the password decodes to something no password
holds, a control character, without warning about a correctly escaped one.
"""

from collections.abc import Iterator
from typing import TYPE_CHECKING, cast

import pytest
from broadcaster._backends.redis import connection_options
from fastapi_websocket_pubsub import EventBroadcaster
from loguru import logger
from opal_common.authentication.signer import JWTSigner
from opal_server.publisher import (
    password_decodes_to_control_characters,
    redis_uri_for_the_broadcaster,
)
from opal_server.pubsub import PubSub

if TYPE_CHECKING:
    from loguru import Record


def _signer() -> JWTSigner:
    """A stand-in for the signer, which PubSub only keeps."""
    return cast(JWTSigner, object())


@pytest.fixture
def captured_warnings() -> Iterator[list[Record]]:
    """Capture loguru records, whose text has URL credentials scrubbed out.

    OPAL scrubs URL credentials out of every log message (redact_url_in_text),
    so URI arguments must not be asserted on verbatim from the record text.
    """
    records: list[Record] = []
    sink_id = logger.add(lambda m: records.append(m.record), level="DEBUG")
    yield records
    logger.remove(sink_id)


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("postgres://db:5432/opal", False),
        ("postgres://opal@db:5432/opal", False),
        ("postgres://opal:plain@db:5432/opal", False),
        ("kafka://broker:9092/topic", False),
        # the password from the report, written raw: %07 decodes to BEL
        ("postgres://opal:s3cretPw%071lS@db:5432/opal", True),
        # the same password escaped: %2507 decodes to the literal %07
        ("postgres://opal:s3cretPw%25071lS@db:5432/opal", False),
        ("redis://:p%40ss@host:6379/0", False),
        ("redis://:p%25ss@host:6379/0", False),
        ("redis://:p%0Ass@host:6379/0", True),
        ("rediss://opal:p%7Fss@host:6380", True),
        # a % that starts no escape is kept as written
        ("redis://:100%@host:6379", False),
        ("postgres://opal:x@[::1/opal", False),
    ],
)
def test_password_decodes_to_control_characters(*, uri: str, expected: bool) -> None:
    assert password_decodes_to_control_characters(uri) is expected


def test_warning_logged_for_raw_percent_password(captured_warnings: list[Record]) -> None:
    """PubSub surfaces the encoding pitfall at startup.

    PubSub must surface it instead of letting the broadcaster fail invisibly.
    """
    uri = "postgres://opal:s3cretPw%071lS@db:5432/opal"
    pubsub = PubSub(signer=_signer(), broadcaster_uri=uri)
    warnings = [r for r in captured_warnings if r["level"].name == "WARNING"]
    assert warnings, "a raw % in the password must produce a startup warning"
    # the warning must not leak the credentials themselves
    assert all("s3cretPw" not in str(r["message"]) for r in warnings)
    # the warning must not change which broadcaster gets built
    assert isinstance(pubsub.broadcaster, EventBroadcaster)


@pytest.mark.parametrize(
    "uri",
    [
        "postgres://opal:plain@db:5432/opal",
        "postgres://opal:s3cretPw%25071lS@db:5432/opal",
    ],
    ids=["plain", "escaped"],
)
def test_no_warning_for_plain_or_escaped_password(
    captured_warnings: list[Record], uri: str
) -> None:
    PubSub(signer=_signer(), broadcaster_uri=uri)
    assert not [r for r in captured_warnings if r["level"].name == "WARNING"]


@pytest.mark.parametrize(
    "uri",
    ["redis://:s3cretPw%071lS@redis:6379", "rediss://opal:ab%41cd@redis:6380"],
    ids=["control", "letter"],
)
def test_a_redis_password_with_a_percent_gets_a_warning_that_it_is_decoded(
    captured_warnings: list[Record], uri: str
) -> None:
    """A ``%`` in a Redis password is percent-decoded again; the server says so at startup.

    OPAL 0.10.0 sent it to Redis as written; before 0.10 and since 0.10.1 it is decoded.
    """
    PubSub(signer=_signer(), broadcaster_uri=uri)
    warnings = [r for r in captured_warnings if r["level"].name == "WARNING"]
    assert len(warnings) == 1
    message = str(warnings[0]["message"])
    assert "percent-decoded" in message
    assert "%25" in message
    assert "s3cretPw" not in message
    assert "ab%41cd" not in message


@pytest.mark.parametrize(
    "uri",
    ["redis://:plain@redis:6379", "redis://redis:6379", "redis://us%40er:pw@redis"],
    ids=["plain", "no-password", "percent-in-user"],
)
def test_no_warning_for_a_redis_password_without_a_percent(
    captured_warnings: list[Record], uri: str
) -> None:
    PubSub(signer=_signer(), broadcaster_uri=uri)
    assert not [r for r in captured_warnings if r["level"].name == "WARNING"]


@pytest.mark.parametrize(
    ("uri", "username", "password"),
    [
        ("redis://:ab%41cd@redis:6379/0", None, "abAcd"),
        ("redis://:p%25ss%40word@redis:6379/0", None, "p%ss@word"),
        ("rediss://op%40al:s3cret@redis:6380", "op@al", "s3cret"),
        ("redis://redis:6379/0", None, None),
    ],
    ids=["percent-hex", "percent-escapes", "acl-user", "none"],
)
def test_the_redis_client_gets_the_password_percent_decoded(
    *, uri: str, username: str | None, password: str | None
) -> None:
    options = connection_options(uri)
    assert options.get("password") == password
    assert options.get("username") == username


@pytest.mark.parametrize(
    ("uri", "expected", "dropped"),
    [
        ("redis://redis:6379/0", "redis://redis:6379/0", None),
        ("postgres://db/opal?sslmode=require", "postgres://db/opal?sslmode=require", None),
        (
            "rediss://redis:6380?ssl_cert_reqs=required&ssl_ca_certs=%2Fca.pem",
            "rediss://redis:6380?ssl_cert_reqs=required&ssl_ca_certs=%2Fca.pem",
            None,
        ),
        (
            "redis://:pw@redis:6379/0?socket_timeout=5&health_check_interval=10",
            "redis://:pw@redis:6379/0",
            "health_check_interval, socket_timeout",
        ),
        (
            "rediss://redis:6380?ssl_cert_reqs=required&protocol=3",
            "rediss://redis:6380?ssl_cert_reqs=required",
            "protocol",
        ),
        (
            "redis://redis:6379/0?ssl_cert_reqs=none",
            "redis://redis:6379/0",
            "ssl_cert_reqs",
        ),
    ],
    ids=[
        "no-options",
        "not-redis",
        "tls-options",
        "redis-py-options",
        "mixed",
        "tls-options-without-tls",
    ],
)
def test_redis_options_the_broadcaster_does_not_take_are_dropped_with_a_warning(
    captured_warnings: list[Record], *, uri: str, expected: str, dropped: str | None
) -> None:
    """The Redis backend refuses options other than its TLS ones; 0.10.0 passed them to redis-py.

    Dropping them keeps such a URI working: none changes what a pub/sub channel delivers. TLS
    options mean nothing without ``rediss://``, where the backend refuses them too.
    """
    assert redis_uri_for_the_broadcaster(uri) == expected
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    if dropped is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert dropped in warning


@pytest.mark.parametrize(
    "dropped",
    ["ssl_ca_path", "ssl_ca_data", "ssl_password", "ssl_min_version", "ssl_ciphers"],
)
def test_tls_options_the_broadcaster_does_not_take_get_a_warning_that_says_what_it_takes(
    captured_warnings: list[Record], dropped: str
) -> None:
    """0.10.0 handed every TLS option to redis-py; the backend takes 5, and refuses the others.

    Dropping a CA directory or a key's password can make every TLS connection fail, so the
    warning does not call them options without effect: it names what the backend takes.
    """
    uri = f"rediss://redis:6380?ssl_cert_reqs=required&{dropped}=x&protocol=3"

    assert redis_uri_for_the_broadcaster(uri) == "rediss://redis:6380?ssl_cert_reqs=required"

    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    [tls] = [warning for warning in warnings if dropped in warning]
    assert "protocol" not in tls
    assert "have no effect" not in tls
    for taken in ("ssl_ca_certs", "ssl_cert_reqs", "ssl_certfile", "ssl_check_hostname"):
        assert taken in tls
    assert "ssl_keyfile" in tls
    [other] = [warning for warning in warnings if warning != tls]
    assert "protocol" in other


@pytest.mark.parametrize(
    "query",
    [
        "ssl_cert_reqs=none",
        "ssl_check_hostname=false",
        "ssl_cert_reqs=optional&ssl_check_hostname=0",
    ],
)
def test_a_rediss_uri_that_turns_verification_off_gets_a_warning(
    captured_warnings: list[Record], query: str
) -> None:
    uri = f"rediss://redis:6380?{query}"
    assert redis_uri_for_the_broadcaster(uri) == uri
    [warning] = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    assert "turns TLS verification off" in warning


def test_pubsub_starts_with_a_redis_uri_that_has_redis_py_options() -> None:
    """A URI that worked with 0.10.0 still starts the server."""
    pubsub = PubSub(signer=_signer(), broadcaster_uri="redis://redis:6379/0?socket_timeout=5")
    assert isinstance(pubsub.broadcaster, EventBroadcaster)
