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

The rest of a Redis URI means what it did in 0.10.0 too, whose redis-py read
its host, port and path more loosely than the backend does.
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
    pulsar_uri_for_the_broadcaster,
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
        "redis://:plain@redis:6379",
        "redis://redis:6379",
        "redis://us%40er:pw@redis",
    ],
    ids=["plain", "escaped", "redis-plain", "redis-no-password", "redis-percent-in-user"],
)
def test_no_warning_for_a_plain_or_escaped_password(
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
        (
            "redis://redis:6379/0?port=7000&host=other",
            "redis://redis:6379/0",
            "host, port",
        ),
        ("redis://redis:6379/0?client_name=opal@prod", "redis://redis:6379/0", "client_name"),
        (
            "rediss://redis:6380?ssl_ca_certs=/etc/opal@prod/ca.pem",
            "rediss://redis:6380?ssl_ca_certs=%2Fetc%2Fopal%40prod%2Fca.pem",
            None,
        ),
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
        "query-address-beside-the-one-of-the-uri",
        "at-in-an-option",
        "at-in-a-tls-option",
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
    So is a host or port, when the URI has none in its place. The backend refuses an option
    without a value, which redis-py's ``parse_qs`` left out, and a raw ``@`` in a value.
    """
    assert redis_uri_for_the_broadcaster(uri) == expected
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    if dropped is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert f"the server ignores them: {dropped}." in warning
        assert "have no effect" in warning


def test_text_in_the_query_that_is_no_redis_option_is_not_shown(
    captured_warnings: list[Record],
) -> None:
    """An ``&`` that is not percent-encoded ends the password: what follows is a part of it."""
    uri = redis_uri_for_the_broadcaster("redis://redis:6379/0?password=first-41&second-41")

    assert connection_options(uri)["password"] == "first-41"
    [warning] = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    assert "holds text that is no Redis option" in warning
    assert not [r for r in captured_warnings if "-41" in str(r["message"])]


@pytest.mark.parametrize(
    ("uri", "host", "port"),
    [
        ("redis://redis?port=6380", "redis", 6380),
        ("redis://redis:?port=6380", "redis", 6380),
        ("redis://?host=other&port=6380", "other", 6380),
        ("redis:///0?host=other", "other", 6379),
        ("redis://:6381?host=other", "other", 6381),
        ("redis://opal:pw@?host=other", "other", 6379),
        ("redis://?host=%3A%3A1&port=6380", "::1", 6380),
        ("rediss://[::1]?port=6380", "::1", 6380),
        ("redis://redis?port=6380&port=6381", "redis", 6380),
        ("redis://[fe80::1%25eth0]:6380", "fe80::1%eth0", 6380),
    ],
    ids=[
        "port",
        "port-beside-an-empty-one",
        "both",
        "host",
        "host-beside-a-port",
        "host-beside-credentials",
        "ipv6-host",
        "port-beside-an-ipv6-host",
        "first-of-two-ports",
        "ipv6-zone",
    ],
)
def test_the_redis_client_connects_to_the_address_that_redis_py_read(
    captured_warnings: list[Record], *, uri: str, host: str, port: int
) -> None:
    """0.10.0's redis-py took the host and the port from the query when the URI had none.

    Without them the server would connect to localhost, or to port 6379. redis-py also
    percent-decoded the host, which the backend does not.
    """
    options = connection_options(redis_uri_for_the_broadcaster(uri))

    assert (options["host"], options["port"]) == (host, port)
    assert not [r for r in captured_warnings if r["level"].name == "WARNING"]


@pytest.mark.parametrize(
    ("end", "database", "ignored"),
    [
        ("/", 0, None),
        ("/3", 3, None),
        ("/3/", 3, None),
        ("//3", 3, None),
        ("/%33", 3, None),
        ("/3 ", 3, None),
        ("/my-db", 0, "The path"),
        ("/-1", 0, "The path"),
        ("/3#my-db", 3, "a fragment"),
    ],
)
def test_a_redis_uri_may_end_as_redis_py_let_it(
    captured_warnings: list[Record], *, end: str, database: int, ignored: str | None
) -> None:
    """The backend takes only ``/`` and digits, and refuses a fragment; the server starts.

    0.10.0's redis-py read the database from the path without its slashes, and ignored one that
    is no number, and a fragment. A warning says so, without the text it ignores.
    """
    options = connection_options(redis_uri_for_the_broadcaster(f"redis://redis:6379{end}"))

    assert (options["host"], options["port"], options["db"]) == ("redis", 6379, database)
    warnings = [str(r["message"]) for r in captured_warnings if r["level"].name == "WARNING"]
    if ignored is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert ignored in warning
        assert "the server ignores it" in warning
        assert "my-db" not in warning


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
        "redis://redis:6379/0/",
        "redis://redis:6379/opal#main",
        "redis://?host=redis&port=6380",
    ],
    ids=[
        "redis-py-option",
        "tls-option-without-a-value",
        "tls-options-without-a-counterpart",
        "tls-ca-data",
        "query-credentials",
        "check-hostname-off",
        "check-hostname-beside-no-verification",
        "slash-after-the-database",
        "path-and-fragment",
        "query-address",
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
        ("redis://redis:6379/0?username=opal&password=p@ss", "opal", "p@ss"),
        ("redis://opal@redis:6379/0?password=p%2Fw%3Fx%23y%5Bz%5D%26", "opal", "p/w?x#y[z]&"),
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
        "raw-at",
        "characters-no-password-before-the-host-can-hold",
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


@pytest.mark.parametrize(
    "uri",
    [
        "pulsar://opal:s3cret@pulsar:6650",
        "pulsar://pulsar:6650?token=s3cret",
        "pulsar://pulsar:6650#s3cret",
    ],
    ids=["credentials", "query", "fragment"],
)
def test_what_0_10_0_ignored_in_a_pulsar_uri_is_dropped_with_a_warning(
    uri: str, captured_warnings: list[Record]
) -> None:
    """The Pulsar backend would refuse the URI, and the server would not start."""
    assert pulsar_uri_for_the_broadcaster(uri) == "pulsar://pulsar:6650"
    (warning,) = captured_warnings
    assert warning["level"].name == "WARNING"
    assert "OPAL_BROADCAST_URI has credentials, a query or a fragment" in warning["message"]
    assert "s3cret" not in warning["message"]


@pytest.mark.parametrize(
    "uri",
    [
        "pulsar://pulsar:6650",
        "pulsar://opal:s3/cret@pulsar:6650",
        "pulsar://[pulsar:6650?token=s3cret",
        "postgres://opal:s3cret@db/opal?sslmode=require",
    ],
    ids=["plain", "slash-in-the-password", "not-a-valid-url", "another-backbone"],
)
def test_other_uris_reach_the_broadcaster_as_written(
    uri: str, captured_warnings: list[Record]
) -> None:
    """The broadcaster refuses the ones it cannot use, without showing the password."""
    assert pulsar_uri_for_the_broadcaster(uri) == uri
    assert captured_warnings == []


def test_the_broadcaster_the_server_builds_gets_a_pulsar_uri_it_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The driver is not installed here, so the URI is taken where the server hands it over."""
    given: list[str] = []

    def broadcaster(uri: str, *_args: object, **_kwargs: object) -> None:
        given.append(uri)

    monkeypatch.setattr(pubsub_module, "EventBroadcaster", broadcaster)
    PubSub(signer=_signer(), broadcaster_uri="pulsar://opal:s3cret@pulsar:6650")
    assert given == ["pulsar://pulsar:6650"]
