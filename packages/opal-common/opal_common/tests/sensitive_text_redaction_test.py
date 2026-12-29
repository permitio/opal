"""Masking of auth headers, tokens and sensitive query params in free text.

Also the exception rendering used by log lines (``describe_error``).
"""

import io
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Never

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey
from loguru import logger
from opal_common.http_utils import redact_sensitive_text, redact_url_in_text
from opal_common.logger import _scrub_record_message
from opal_common.logging_utils.errors import describe_error, describe_validation_error
from opal_common.logging_utils.scrubbing import (
    CredentialScrubbingFileSink,
    CredentialScrubbingStream,
)
from opal_common.tests.redaction_fixtures import (
    capture_logs,
    response_error,
    without_log_patcher,
)
from pydantic import BaseModel, ValidationError
from tenacity import RetryError, retry, retry_if_result, stop_after_attempt
from yarl import URL

FAKE_KEY = "FAKE-KEY-123"
# The base64 of "fake-user:FAKE-KEY-123".
FAKE_BASIC = "ZmFrZS11c2VyOkZBS0UtS0VZLTEyMw=="


@pytest.fixture(autouse=True)
def _no_global_log_patcher() -> Iterator[None]:
    """The stream tests below check what the stream wrapper masks.

    So nothing may be masked before it (by the patcher an earlier
    ``configure_logs()`` installed).
    """
    with without_log_patcher():
        yield


@pytest.mark.parametrize(
    "text",
    [
        "fatal: 'https://gl.example/o/r.git?private_token=glpat-S3CR3T' not found",
        "Cloning repo at 'git:pw-S3CR3T@github.com:org/repo.git' to '/x'",
        "Could not clone repo at deploy:p@ss-S3CR3T@10.0.0.5:org/r.git: refused",
        "url=git:p:w-S3CR3T@[::1]:org/r.git",
        "source key=git:pw-S3CR3T@h.example:org/r.git",
        "source git:S3CR3T@h_x.example:o/r",
        "(git:pw-S3CR3T@github.com:org/repo.git)",
        "fetching\ngit:pw-S3CR3T@github.com:org/repo.git",
    ],
)
def test_free_text_masks_private_token_and_scp_passwords(text: str) -> None:
    out = redact_sensitive_text(text)
    assert "S3CR3T" not in out
    assert "***" in out
    assert redact_sensitive_text(out) == out


def _assert_redacted_in_linear_time(repeated: str) -> None:
    """Sixteen times the text takes about 16 times the CPU time."""

    def cpu_seconds(repeats: int) -> float:
        text = repeated * repeats
        started = time.thread_time()
        redact_sensitive_text(text)
        return time.thread_time() - started

    short = min(cpu_seconds(1_000) for _ in range(3))
    assert min(cpu_seconds(16_000) for _ in range(3)) < 64 * short


@pytest.mark.parametrize(
    "repeated",
    [
        "=a:",
        "a-",
        "a-token ",
        "cookie:a",
        "%3A%2F%2F",
        "<SignatureProvided>a",
        "\\",
        '\\"',
        '"a": "{\\"b\\": ',
    ],
)
def test_free_text_that_almost_holds_a_credential_is_redacted_in_linear_time(
    repeated: str,
) -> None:
    """Every log record goes through this.

    48 KB of ``=a:`` took two seconds when an scp password could run to the end
    of the text: about 250 times the CPU time for sixteen times the text.
    """
    text = repeated * 100
    assert redact_sensitive_text(text) == text
    _assert_redacted_in_linear_time(repeated)


@pytest.mark.parametrize(
    "repeated",
    [
        '"token": "a", ',
        '"token": "',
        '"token": "\\',
        '"token": "\\\\"a',
        '\\"token\\": \\"a\\\\\\"',
        '"token": "\'token\': \'\\"token\\": \\"',
        '"a": "',
        "\"a\": \"'a':\\''token':\\\"",
    ],
)
def test_quoted_credentials_are_redacted_in_linear_time(repeated: str) -> None:
    _assert_redacted_in_linear_time(repeated)


def test_free_text_keeps_what_comes_before_an_scp_url() -> None:
    text = "source key=git:pw-S3CR3T@h.example:org/r.git"
    assert redact_sensitive_text(text) == "source key=***@h.example:org/r.git"


@pytest.mark.parametrize(
    "text",
    [
        "user@host:path",
        "git@github.com:org/repo.git",
        "[::1]:8080",
        "at 12:30 on host:8080",
        "ssh://***@h:22/r",
        "opal_server.git_fetcher:_clone:4073 - Cloning repo",
        "a:b@c, not a host",
    ],
)
def test_free_text_without_an_scp_password_is_unchanged(text: str) -> None:
    assert redact_sensitive_text(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("GET http://h/p?token=FAKE-KEY-123 failed", "GET http://h/p?token=*** failed"),
        ("http://h/p?x=1&api_key=FAKE-KEY-123&y=2", "http://h/p?x=1&api_key=***&y=2"),
        ("http://h/p#access_token=FAKE-KEY-123", "http://h/p#access_token=***"),
        ("http://h/p;sig=FAKE-KEY-123", "http://h/p;sig=***"),
        ("url='http://h/p?TOKEN=FAKE-KEY-123'", "url='http://h/p?TOKEN=***'"),
        (
            '{"url": "http://h/?password=FAKE-KEY-123"}',
            '{"url": "http://h/?password=***"}',
        ),
    ],
)
def test_redact_url_in_text_masks_sensitive_query_params(text: str, expected: str) -> None:
    assert redact_url_in_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "http://h/p?page=2&monkey=1",  # "key" only as a suffix of another name
        "token=FAKE-KEY-123 without a separator before it",
        # already masked: the text right after the value stays
        "fetch http://h/p?token=***: TimeoutError",
        "",
    ],
)
def test_redact_url_in_text_keeps_text_without_sensitive_params(text: str) -> None:
    assert redact_url_in_text(text) == text


MASKED_CASES = [
    # aiohttp's RequestInfo renders headers as a CIMultiDictProxy repr
    (
        "<CIMultiDictProxy('Authorization': 'Bearer FAKE-KEY-123')>",
        "<CIMultiDictProxy('Authorization': '***')>",
    ),
    (
        "{'authorization': 'FAKE-KEY-123', 'accept': 'json'}",
        "{'authorization': '***', 'accept': 'json'}",
    ),
    ('{"Authorization": "FAKE-KEY-123"}', '{"Authorization": "***"}'),
    # JSON embedded in a JSON string (a serialized log record's "text")
    (
        '{"text": "{\\"Authorization\\": \\"FAKE-KEY-123\\"}"}',
        '{"text": "{\\"Authorization\\": \\"***\\"}"}',
    ),
    (
        "Proxy-Authorization: Basic " + FAKE_BASIC + "\nHost: h",
        "Proxy-Authorization: ***\nHost: h",
    ),
    ("authorization: FAKE-KEY-123", "authorization: ***"),
    ("Authorization: ***: rejected", "Authorization: ***: rejected"),
    ("sent bearer FAKE-KEY-123 to h", "sent bearer *** to h"),
    # a lowercase word of 16+ characters is a credential, not prose
    ("sent Bearer abcdefghijklmnop to h", "sent Bearer *** to h"),
    ("sent Basic " + FAKE_BASIC + " to h", "sent Basic *** to h"),
    (
        "fatal: https://user:FAKE-KEY-123@h/r.git?access_token=FAKE-KEY-123",
        "fatal: https://***@h/r.git?access_token=***",
    ),
    ("fatal: //user:FAKE-KEY-123@h/r.git", "fatal: //***@h/r.git"),
    # a percent-encoded URL, such as another URL's parameter
    (
        "GET https://p/get?url=https%3A%2F%2Fuser%3AFAKE-KEY-123%40h%2Fr.git&x=1 failed",
        "GET https://p/get?url=https%3A%2F%2F***%40h%2Fr.git&x=1 failed",
    ),
    ("https%3a%2f%2fFAKE-KEY-123%40h failed", "https%3a%2f%2f***%40h failed"),
    (
        "https%3A%2F%2Fh%2Fr%3Fa%3D1%26token%3DFAKE-KEY-123",
        "https%3A%2F%2Fh%2Fr%3Fa%3D1%26token%3D***",
    ),
    # request headers, as a server may echo them in an error
    ("PRIVATE-TOKEN: FAKE-KEY-123\nHost: h", "PRIVATE-TOKEN: ***\nHost: h"),
    ("X-Api-Key : FAKE-KEY-123; Host: h", "X-Api-Key : ***; Host: h"),
    ("x-amz-security-token:FAKE-KEY-123", "x-amz-security-token:***"),
    ("X-Auth-Token: Bearer FAKE-KEY-123, Host: h", "X-Auth-Token: ***, Host: h"),
    ("X-Api-Key: ***: rejected", "X-Api-Key: ***: rejected"),
    ("X-Api-Key:\nHost: h", "X-Api-Key:\nHost: h"),
    (
        "{'sent': 'GET /\\nX-Api-Key: FAKE-KEY-123\\nAuthorization: FAKE-KEY-123\\nHost: h'}",
        "{'sent': 'GET /\\nX-Api-Key: ***\\nAuthorization: ***\\nHost: h'}",
    ),
    ("Cookie: a=1; session=FAKE-KEY-123\nHost: h", "Cookie: ***\nHost: h"),
    (
        "{'Set-Cookie': 'session=FAKE-KEY-123; Path=/', 'Server': 's'}",
        "{'Set-Cookie': '***', 'Server': 's'}",
    ),
    (
        (
            "Authorization: AWS4-HMAC-SHA256 Credential=FAKE-KEY-123/2026/s3/aws4_request, "
            "SignedHeaders=host;x-amz-date, Signature=FAKE-KEY-123\nHost: h"
        ),
        "Authorization: ***\nHost: h",
    ),
    ("Authorization: ApiKey FAKE-KEY-123 rejected", "Authorization: *** rejected"),
    ("Authorization: FAKE-KEY-123 Host: h", "Authorization: *** Host: h"),
    ("Authorization: FAKE-KEY-123, status=403", "Authorization: ***, status=403"),
    # Amazon S3's SignatureDoesNotMatch error, as a bundle server's reply is logged: it echoes
    # the signature of the request, a pre-signed URL's own, and the access key ID
    (
        (
            "Unexpected response code 403: <Error><Code>SignatureDoesNotMatch</Code>"
            "<AWSAccessKeyId>FAKE-KEY-123</AWSAccessKeyId>"
            "<StringToSign>AWS4-HMAC-SHA256\n20270101T000000Z</StringToSign>"
            "<SignatureProvided>FAKE-KEY-123</SignatureProvided></Error>"
        ),
        (
            "Unexpected response code 403: <Error><Code>SignatureDoesNotMatch</Code>"
            "<AWSAccessKeyId>***</AWSAccessKeyId>"
            "<StringToSign>AWS4-HMAC-SHA256\n20270101T000000Z</StringToSign>"
            "<SignatureProvided>***</SignatureProvided></Error>"
        ),
    ),
    (
        "<signatureprovided>\nFAKE-KEY-123\n</signatureprovided>",
        "<signatureprovided>***</signatureprovided>",
    ),
]


@pytest.mark.parametrize(("text", "expected"), MASKED_CASES)
def test_redact_sensitive_text_masks_credentials(text: str, expected: str) -> None:
    assert redact_sensitive_text(text) == expected


@pytest.mark.parametrize(("text", "expected"), MASKED_CASES)
def test_redact_sensitive_text_is_idempotent(text: str, expected: str) -> None:
    assert redact_sensitive_text(redact_sensitive_text(text)) == expected


def test_redact_sensitive_text_masks_real_aiohttp_error_repr() -> None:
    err = response_error({"Authorization": f"Bearer {FAKE_KEY}"})
    assert FAKE_KEY in repr(err)  # what the redaction is for

    assert FAKE_KEY not in redact_sensitive_text(repr(err))


@pytest.mark.parametrize(
    "text",
    [
        "Bearer token is not valid!",
        "Basic handler to queue a fetch event",
        "Bearer abcdefghijklmno is fifteen letters",
        "opa run --authorization=basic --authentication=token",
        "Authorization header is required!",
        "invalid token: Expected a string",
        "password: Too short",
        "X-Api-Key: missing",
        "Content-Type: application/json",
        "Set-Cookie: not allowed",
        "GET https://p/get?url=https%3A%2F%2Fh%3A8080%2Fr%2Fa%2540b",
        "https%3A%2F%2Fregistry.example%2F%40scope%2Fpkg",
        "//h/r and //user@h/r",
    ],
)
def test_redact_sensitive_text_keeps_prose_and_flags(text: str) -> None:
    assert redact_sensitive_text(text) == text


@pytest.mark.parametrize(
    "value",
    [None, "", 42, b"Bearer FAKE-KEY-123", '"Authorization": "FAKE', "Bearer", "\\"],
)
def test_redact_sensitive_text_never_raises(value: bytes | int | str | None) -> None:
    result = redact_sensitive_text(value)  # ty: ignore[invalid-argument-type]  # what no caller should pass: it must not raise
    if not isinstance(value, str) or not value:
        assert result is value


def _connector_error_with_proxy_auth() -> aiohttp.ClientConnectorError:
    """As a session with ``trust_env`` makes it for a proxy with credentials.

    ``BasicAuth.from_url`` makes the credentials as aiohttp does, without the deprecation
    warning aiohttp 3.14 gives for ``BasicAuth(...)``.
    """
    credentials = aiohttp.BasicAuth.from_url(URL(f"http://fake-user:{FAKE_KEY}@proxy"))
    # the ConnectionKey field set differs between aiohttp versions
    fields: dict[str, Any] = dict.fromkeys(ConnectionKey._fields)
    fields.update(
        host="h", port=443, is_ssl=True, ssl=True, proxy=URL("http://proxy"), proxy_auth=credentials
    )
    return aiohttp.ClientConnectorError(ConnectionKey(**fields), OSError(61, "Connection refused"))


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: response_error({"Authorization": f"Bearer {FAKE_KEY}"}),
        lambda: response_error(
            {"Authorization": f"Bearer {FAKE_KEY}"},
            error_type=aiohttp.ContentTypeError,
        ),
        _connector_error_with_proxy_auth,
        lambda: RuntimeError(f"GET https://user:{FAKE_KEY}@h/p?token={FAKE_KEY}"),
        lambda: RuntimeError(f"sent Authorization: Bearer {FAKE_KEY}"),
    ],
    ids=[
        "ClientResponseError",
        "ContentTypeError",
        "ClientConnectorError",
        "url",
        "header",
    ],
)
def test_describe_error_never_renders_credentials(make_error: Callable[[], BaseException]) -> None:
    err = make_error()
    assert FAKE_KEY in repr(err)  # what describe_error replaces

    described = describe_error(err)

    assert FAKE_KEY not in described
    assert described.startswith(f"{type(err).__name__}: ")


def test_describe_error_keeps_the_useful_parts() -> None:
    err = response_error({"Authorization": f"Bearer {FAKE_KEY}"}, status=502)

    assert describe_error(err) == (
        "ClientResponseError: 502, message='Bad Gateway', url='http://example.com/v1/data'"
    )


def test_describe_error_without_message_is_the_type_name() -> None:
    assert describe_error(TimeoutError()) == "TimeoutError"


def _giving_up(attempt: Callable[[], Never]) -> RetryError:
    """What ``attempt`` raises once its retries, which do not reraise, are over."""
    with pytest.raises(RetryError) as exc_info:
        retry(stop=stop_after_attempt(2))(attempt)()
    return exc_info.value


def test_describe_error_of_retries_that_gave_up_is_the_last_attempt_s_error() -> None:
    """Not ``RetryError[<Future at 0x... state=finished raised ...>]``, nested retries included."""

    def _fails() -> Never:
        msg = f"GET https://user:{FAKE_KEY}@h.example/p refused"
        raise ConnectionError(msg)

    def _gives_up() -> Never:
        raise _giving_up(_fails)

    expected = "ConnectionError: GET https://***@h.example/p refused"
    assert describe_error(_giving_up(_fails)) == expected
    assert describe_error(_giving_up(_gives_up)) == expected


def test_describe_error_of_retries_that_gave_up_on_a_result_is_the_retry_error() -> None:
    with pytest.raises(RetryError) as exc_info:
        retry(stop=stop_after_attempt(1), retry=retry_if_result(bool))(lambda: True)()

    assert describe_error(exc_info.value).startswith("RetryError: ")


class _Entry(BaseModel):
    url: str
    headers: dict[Any, Any]


def _validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        _Entry.model_validate({"url": "http://h", "headers": f"Authorization: Bearer {FAKE_KEY}"})
    return exc_info.value


def test_describe_validation_error_omits_the_input() -> None:
    err = _validation_error()
    assert FAKE_KEY in str(err)  # pydantic v2 renders input_value by default

    assert describe_validation_error(err) == ("1 validation error for _Entry: headers (dict_type)")
    assert FAKE_KEY not in describe_error(err)


def test_describe_validation_error_lists_every_location() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _Entry.model_validate_json('{"headers": [1]}')

    assert describe_validation_error(exc_info.value) == (
        "2 validation errors for _Entry: url (missing); headers (dict_type)"
    )


def test_describe_validation_error_on_invalid_json_omits_the_document() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _Entry.model_validate_json('{"headers": {"Authorization": "' + FAKE_KEY)

    described = describe_validation_error(exc_info.value)
    assert FAKE_KEY not in described
    assert "<root> (json_invalid)" in described


def test_log_patcher_masks_message_and_str_extra_values() -> None:
    """Every keyword argument of a log call lands in ``extra``.

    A serialized sink writes ``extra`` even when the message does not reference it.
    """
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        patched.warning(
            "request failed: {err}",
            err=f"Authorization: Bearer {FAKE_KEY}",
            url=f"https://h/p?token={FAKE_KEY}",
        )

    assert FAKE_KEY not in logs.combined
    record = json.loads(logs.serialized[0])["record"]
    assert record["message"] == "request failed: Authorization: ***"
    assert record["extra"]["url"] == "https://h/p?token=***"


def test_log_patcher_leaves_non_str_extra_values_untouched() -> None:
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        patched.info("count {n}", n=3)

    assert json.loads(logs.serialized[0])["record"]["extra"] == {"n": 3}


def test_scrubbing_stream_masks_auth_header_of_serialized_extra() -> None:
    """The patcher leaves non-``str`` extra values alone.

    The stream wrapper masks them in the final serialized line, keeping it valid JSON.
    """
    buffer = io.StringIO()
    sink_id = logger.add(CredentialScrubbingStream(buffer), level="DEBUG", serialize=True)
    try:
        logger.info("calling callback", headers={"Authorization": f"Bearer {FAKE_KEY}"})
    finally:
        logger.remove(sink_id)

    line = buffer.getvalue()
    assert FAKE_KEY not in line
    assert json.loads(line)["record"]["extra"]["headers"] == {"Authorization": "***"}


def test_scrubbing_stream_masks_auth_header_in_traceback() -> None:
    """A third-party exception is no OPAL model.

    So only the stream masks the header and the URL its traceback renders.
    """
    buffer = io.StringIO()
    # named, so the source line in the traceback holds no URL of its own
    url = f"https://user:{FAKE_KEY}@host/path"
    sink_id = logger.add(
        CredentialScrubbingStream(buffer),
        level="DEBUG",
        backtrace=True,
        diagnose=False,
        colorize=False,
    )
    try:
        try:
            msg = f"{response_error({'Authorization': FAKE_KEY})!r} for {url}"
            _raise_runtime_error(msg)
        except RuntimeError:
            logger.exception("request failed")
    finally:
        logger.remove(sink_id)

    assert FAKE_KEY not in buffer.getvalue()
    assert "'Authorization': '***'" in buffer.getvalue()
    assert "***@host/path" in buffer.getvalue()


def _raise_runtime_error(message: str) -> Never:
    raise RuntimeError(message)


def _log_credential_in_extra_and_traceback() -> None:
    try:
        _raise_runtime_error(repr(response_error({"Authorization": FAKE_KEY})))
    except RuntimeError:
        logger.opt(exception=True).error(
            "request failed", headers={"Authorization": f"Bearer {FAKE_KEY}"}
        )


@pytest.mark.parametrize("wrapped", [True, False], ids=["wrapped", "control-raw-path"])
def test_scrubbing_file_sink_masks_extra_and_traceback(tmp_path: Path, *, wrapped: bool) -> None:
    """The control arm adds the plain path, as configure_logs() used to.

    It shows the credential reaches the file without the wrapper.
    """
    log_file = tmp_path / "opal.log"
    sink = CredentialScrubbingFileSink(log_file) if wrapped else str(log_file)
    sink_id = logger.add(sink, level="DEBUG", serialize=True, diagnose=False)
    try:
        _log_credential_in_extra_and_traceback()
    finally:
        logger.remove(sink_id)

    output = log_file.read_text()
    record = json.loads(output)["record"]
    assert record["message"] == "request failed"
    if wrapped:
        assert FAKE_KEY not in output
        assert record["extra"]["headers"] == {"Authorization": "***"}
    else:
        assert FAKE_KEY in output


def test_scrubbing_file_sink_keeps_time_based_rotation(tmp_path: Path) -> None:
    """Time-based rotation reads message.record["time"] on every write.

    So the masked text must still carry loguru's record.
    """
    log_file = tmp_path / "opal.log"
    sink_id = logger.add(
        CredentialScrubbingFileSink(log_file, rotation="00:00"),
        level="DEBUG",
        catch=False,
    )
    try:
        logger.info("GET http://h/p?token={t}", t=FAKE_KEY)
    finally:
        logger.remove(sink_id)

    output = log_file.read_text()
    assert "GET http://h/p?token=***" in output
    assert FAKE_KEY not in output


def test_scrubbing_file_sink_closes_and_compresses_on_remove(tmp_path: Path) -> None:
    """logger.remove() reaches FileSink.stop(), which closes the file.

    It also applies the configured compression, as it does for a path sink.
    """
    log_file = tmp_path / "opal.log"
    sink_id = logger.add(CredentialScrubbingFileSink(log_file, compression="zip"), level="DEBUG")
    logger.info("one line")
    logger.remove(sink_id)

    assert not log_file.exists()
    assert (tmp_path / "opal.log.zip").exists()
