"""OPAL_BROADCAST_URI credentials must reach the backbone byte-for-byte.

A Postgres password containing percent signs (``s3cretPw%071lS``) made
every server<->server broadcast connection fail and the client websocket get
dropped right after opening. The Postgres backend percent-decodes the
password in the URI, so a ``%xx`` sequence written raw is decoded before it
reaches the backbone -- ``%07`` became a control character -- and
authentication failed.

For Postgres the escape syntax is the *contract* (a URI user info is
percent-decoded), so the code cannot un-break existing URIs; what it can do
is tell an operator at startup when the password decodes to something no
password holds, a control character, without warning about a correctly
escaped one. A Redis password is sent to Redis as written, as by every
release before 0.10.1, although the broadcaster's Redis backend decodes it.
"""

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl

import pytest
from broadcaster._backends.redis import connection_options
from fastapi_websocket_pubsub import EventBroadcaster
from loguru import logger
from opal_common.authentication.signer import JWTSigner
from opal_server import pubsub as pubsub_module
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
def test_a_redis_password_with_a_percent_gets_a_warning_that_it_is_sent_as_written(
    captured_warnings: list[Record], uri: str
) -> None:
    """A ``%`` in a Redis password reaches Redis as a ``%``; the server says so at startup.

    Every release before 0.10.1 sent the password to Redis as written, and so does 0.10.1.
    """
    PubSub(signer=_signer(), broadcaster_uri=uri)
    warnings = [r for r in captured_warnings if r["level"].name == "WARNING"]
    assert len(warnings) == 1
    message = str(warnings[0]["message"])
    assert "it is sent to Redis as written" in message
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
        ("redis://:ab%41cd@redis:6379/0", None, "ab%41cd"),
        ("redis://:p%40ss%7Aw@redis:6379/0", None, "p%40ss%7Aw"),
        ("redis://:p%25ss%40word@redis:6379/0", None, "p%25ss%40word"),
        ("redis://:100%@redis:6379", None, "100%"),
        ("redis://:p%ss@w0rd@redis:6379/0", None, "p%ss@w0rd"),
        ("redis://:p:ss@redis:6379", None, "p:ss"),
        ("rediss://opal:p%C3%A4ss@redis:6380", "opal", "p%C3%A4ss"),
        ("redis://:pässw@redis:6379", None, "pässw"),
        ("rediss://op%40al:s3cret@redis:6380", "op@al", "s3cret"),
        ("rediss://op%40al:s3%25cret@[::1]:6380?ssl_cert_reqs=required", "op@al", "s3%25cret"),
        ("redis://opal:@redis:6379", "opal", None),
        ("redis://redis:6379/0", None, None),
    ],
    ids=[
        "percent-hex",
        "percent-escapes",
        "percent-encoded-percent",
        "percent-without-escape",
        "raw-at",
        "colon",
        "percent-encoded-utf8",
        "raw-utf8",
        "acl-user",
        "acl-user-ipv6-tls",
        "empty-password",
        "none",
    ],
)
def test_the_redis_client_gets_the_password_as_written(
    *, uri: str, username: str | None, password: str | None
) -> None:
    """As OPAL 0.10.0 and every release before it; the user name is percent-decoded, as in 0.10.0.

    The broadcaster's Redis backend percent-decodes both.
    """
    options = connection_options(redis_uri_for_the_broadcaster(uri))
    assert options.get("password") == password
    assert options.get("username") == username


def test_the_broadcaster_the_server_builds_sends_a_redis_password_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls: list[str] = []
    real = pubsub_module.EventBroadcaster

    def recording(url: str, *args: Any, **kwargs: Any) -> EventBroadcaster:
        urls.append(url)
        return real(url, *args, **kwargs)

    monkeypatch.setattr(pubsub_module, "EventBroadcaster", recording)
    PubSub(signer=_signer(), broadcaster_uri="redis://:p%40ss%7Aw@redis:6379/0")
    [url] = urls
    assert connection_options(url)["password"] == "p%40ss%7Aw"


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
        (
            "redis://redis:6379/0?ssl_ca_path=%2Fetc%2Fca&ssl_password=pw",
            "redis://redis:6379/0",
            "ssl_ca_path, ssl_password",
        ),
        (
            "redis://:netloc@redis:6379/0?password=query",
            "redis://:netloc@redis:6379/0",
            "password",
        ),
        (
            "redis://opal:pw@redis:6379/0?username=other&db=2",
            "redis://opal:pw@redis:6379/0",
            "db, username",
        ),
        (
            "redis://redis:6379/0?username=opal&password=secret",
            "redis://opal:secret@redis:6379/0",
            None,
        ),
        (
            "rediss://redis:6380?ssl_cert_reqs=required&ssl_ca_certs=&ssl_check_hostname",
            "rediss://redis:6380?ssl_cert_reqs=required",
            "ssl_ca_certs, ssl_check_hostname",
        ),
        (
            "rediss://redis:6380?ssl_ca_certs=&ssl_ca_certs=%2Fca.pem",
            "rediss://redis:6380?ssl_ca_certs=%2Fca.pem",
            None,
        ),
        ("rediss://redis:6380?ssl_password=", "rediss://redis:6380", "ssl_password"),
        ("redis://redis:6379?password=", "redis://redis:6379", "password"),
    ],
    ids=[
        "no-options",
        "not-redis",
        "tls-options",
        "redis-py-options",
        "mixed",
        "tls-options-without-tls",
        "tls-options-without-a-counterpart-without-tls",
        "query-password-beside-one-before-the-host",
        "query-user-beside-one-before-the-host",
        "query-credentials-moved-before-the-host",
        "tls-options-without-a-value",
        "tls-option-without-a-value-beside-one-with",
        "tls-option-without-a-counterpart-or-a-value",
        "query-password-without-a-value",
    ],
)
def test_redis_options_the_broadcaster_does_not_take_are_dropped_with_a_warning(
    captured_warnings: list[Record], *, uri: str, expected: str, dropped: str | None
) -> None:
    """The Redis backend refuses options other than its TLS ones; 0.10.0 passed them to redis-py.

    Dropping them keeps such a URI working: none changes which Redis the server reaches, how it
    authenticates, or what a pub/sub channel delivers. TLS options mean nothing without
    ``rediss://``, where the backend refuses them too. A user name or password in the query is
    used when the URI has none before its host, as redis-py did; beside one, it had no effect.
    The backend refuses an option without a value, which redis-py's ``parse_qs`` left out.
    """
    assert redis_uri_for_the_broadcaster(uri) == expected
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    if dropped is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert f"the server ignores them: {dropped}." in warning
        assert "have no effect" in warning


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


@pytest.mark.parametrize(
    ("query", "first", "verification_off"),
    [
        ("ssl_cert_reqs=required&ssl_cert_reqs=none", "required", False),
        ("ssl_cert_reqs=none&ssl_cert_reqs=required", "none", True),
        ("ssl_cert_reqs=&ssl_cert_reqs=required&ssl_cert_reqs=none", "required", False),
    ],
    ids=["verifying-first", "not-verifying-first", "blank-first"],
)
def test_a_repeated_tls_option_keeps_its_first_value_as_redis_py_did(
    captured_warnings: list[Record], *, query: str, first: str, verification_off: bool
) -> None:
    """0.10.0's redis-py used the first value of a repeated option; the backend takes the last.

    The values after the first that is not blank are dropped, with a warning that names the
    option, and only the first tells whether verification is off.
    """
    uri = redis_uri_for_the_broadcaster(f"rediss://redis:6380?{query}")

    assert uri == f"rediss://redis:6380?ssl_cert_reqs={first}"
    assert connection_options(uri)["ssl_cert_reqs"] == first
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    [repeated] = [warning for warning in warnings if "have no effect" in warning]
    assert "the server ignores them: ssl_cert_reqs (each value after the first)." in repeated
    off = [warning for warning in warnings if "turns TLS verification off" in warning]
    assert len(off) == int(verification_off)
    assert len(warnings) == 1 + len(off)


@pytest.mark.parametrize(
    ("query", "used", "checks"),
    [
        ("ssl_check_hostname=off", "false", False),
        ("ssl_check_hostname=OFF", "false", False),
        ("ssl_check_hostname=f", "false", False),
        ("ssl_check_hostname=F", "false", False),
        ("ssl_check_hostname=n", "false", False),
        ("ssl_check_hostname=N", "false", False),
        ("ssl_check_hostname=on", "true", True),
        ("ssl_check_hostname=t", "true", True),
        ("ssl_check_hostname=y", "true", True),
        ("ssl_check_hostname=2", "true", True),
        ("ssl_check_hostname=maybe", "true", True),
        ("ssl_check_hostname=+", "true", True),
        ("ssl_cert_reqs=optional&ssl_check_hostname=on", "true", True),
        ("ssl_check_hostname=off&ssl_check_hostname=true", "false", False),
        ("ssl_cert_reqs=none&ssl_check_hostname=true", "false", False),
        ("ssl_cert_reqs=none&ssl_check_hostname=on", "false", False),
    ],
)
def test_an_ssl_check_hostname_the_backend_refuses_means_what_redis_py_read(
    captured_warnings: list[Record], *, query: str, used: str, checks: bool
) -> None:
    """0.10.0's redis-py read it with ``to_bool``: 0, f, false, n, no, off, in any case, are false.

    It took any other value for true, and checked no host name beside ``ssl_cert_reqs=none``. The
    backend takes true, false, yes, no, 1 and 0, and refuses true beside ``ssl_cert_reqs=none``:
    such a value is written as one it takes, which means the same, with a warning naming it.
    """
    uri = redis_uri_for_the_broadcaster(f"rediss://redis:6380?{query}")

    assert f"ssl_check_hostname={used}" in uri
    assert connection_options(uri)["ssl_check_hostname"] is checks
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    [written] = [warning for warning in warnings if "the server uses ssl_check_hostname" in warning]
    [given, *_] = [value for name, value in parse_qsl(query) if name == "ssl_check_hostname"]
    assert f"has ssl_check_hostname={given}" in written
    assert f"the server uses ssl_check_hostname={used}," in written


@pytest.mark.parametrize("value", ["true", "TRUE", "yes", "1", "false", "No", "0"])
def test_an_ssl_check_hostname_the_backend_takes_is_given_as_written(
    captured_warnings: list[Record], value: str
) -> None:
    """The backend reads these as redis-py did: the URI is not rewritten for them."""
    uri = f"rediss://redis:6380?ssl_check_hostname={value}"

    assert redis_uri_for_the_broadcaster(uri) == uri
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    assert not [warning for warning in warnings if "ssl_check_hostname=" in warning]


@pytest.mark.parametrize(
    "uri",
    [
        "redis://redis:6379/0?socket_timeout=5",
        "rediss://redis:6380?ssl_cert_reqs=",
        "rediss://:s3cret@redis:6380?ssl_ca_path=%2Fetc%2Fopal%2Fcas&ssl_password=pass-word-41",
        "rediss://redis:6380?ssl_ca_data=-----BEGIN+CERTIFICATE-----",
        "redis://redis:6379/0?username=opal&password=s3cret",
        "rediss://redis:6380?ssl_check_hostname=off",
        "rediss://redis:6380?ssl_cert_reqs=none&ssl_check_hostname=true",
    ],
    ids=[
        "redis-py-option",
        "tls-option-without-a-value",
        "tls-options-without-a-counterpart",
        "tls-ca-data",
        "query-credentials",
        "check-hostname-off",
        "check-hostname-beside-no-verification",
    ],
)
def test_pubsub_starts_with_a_redis_uri_that_worked_with_0_10_0(uri: str) -> None:
    """Nothing a customer must change at once: the server does not refuse such a URI.

    A TLS option that the backend has nothing for is dropped with a warning: an
    ``ssl_ca_path`` that names CAs the system trusts already works without it.
    """
    pubsub = PubSub(signer=_signer(), broadcaster_uri=uri)
    assert isinstance(pubsub.broadcaster, EventBroadcaster)


@pytest.mark.parametrize(
    ("uri", "username", "password"),
    [
        ("redis://redis:6379/0?password=secret&username=opal", "opal", "secret"),
        ("redis://redis:6379/0?password=p%2540ss%3Aw", None, "p%40ss:w"),
        ("rediss://redis:6380?ssl_cert_reqs=required&password=s+cret", None, "s cret"),
        ("redis://redis:6379/0?password=first&password=second", None, "first"),
        ("redis://redis:6379/0?password=&password=second", None, "second"),
        ("redis://opal:@redis:6379?password=pw", "opal", "pw"),
        ("redis://us%40er@redis:6379?username=other&password=pw", "us@er", "pw"),
        ("redis://:netloc@redis:6379?username=opal&password=query", "opal", "netloc"),
        ("redis://redis:6379/0?username=op%40al", "op@al", None),
    ],
    ids=[
        "both",
        "percent-escapes",
        "plus-is-a-space",
        "first-of-two",
        "first-with-a-value",
        "empty-password-before-the-host",
        "user-before-the-host",
        "password-before-the-host",
        "user-alone",
    ],
)
def test_the_redis_client_gets_the_credentials_of_the_query_as_redis_py_did(
    *, uri: str, username: str | None, password: str | None
) -> None:
    """OPAL 0.10.0 handed them to redis-py, which used them when the URI had none before its host.

    redis-py read the query with ``parse_qs``: percent-decoded once, a ``+`` as a space, the first
    value that is not blank.
    """
    options = connection_options(redis_uri_for_the_broadcaster(uri))
    assert options.get("username") == username
    assert options.get("password") == password


def test_the_broadcaster_the_server_builds_gets_the_password_of_the_query(
    monkeypatch: pytest.MonkeyPatch, captured_warnings: list[Record]
) -> None:
    """As with 0.10.0, and without a warning or the password in the log."""
    urls: list[str] = []
    real = pubsub_module.EventBroadcaster

    def recording(url: str, *args: Any, **kwargs: Any) -> EventBroadcaster:
        urls.append(url)
        return real(url, *args, **kwargs)

    monkeypatch.setattr(pubsub_module, "EventBroadcaster", recording)
    PubSub(signer=_signer(), broadcaster_uri="redis://redis:6379/0?password=s3cr%25t")
    [url] = urls
    assert connection_options(url)["password"] == "s3cr%t"
    assert not [r for r in captured_warnings if r["level"].name == "WARNING"]
    assert all("s3cr" not in str(r["message"]) for r in captured_warnings)
