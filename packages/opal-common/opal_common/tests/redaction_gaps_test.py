"""Credentials that log masking used to miss: signed-URL and OAuth parameters,
passwords holding ``/``, ``?`` or ``#``, credential-named keys in dict reprs,
and loguru's report of a failing sink."""

import sys
import time

import pytest
from loguru import logger
from opal_common.http_utils import redact_sensitive_text, redact_url
from opal_common.logging_utils import scrubbing

SECRET = "FAKE-SECRET-123"

SENSITIVE_PARAMS = [
    "X-Amz-Signature",
    "X-Amz-Credential",
    "X-Amz-Security-Token",
    "X-Goog-Signature",
    "X-Goog-Credential",
    "client_secret",
    "refresh_token",
    "id_token",
    "access_token",
    "ACCESS_TOKEN",
    "access%5Ftoken",
    "db_password",
    "sas_signature",
    "token",
    "key",
    "apikey",
    "api_key",
    "sig",
]


@pytest.mark.parametrize("name", SENSITIVE_PARAMS)
def test_a_credential_named_query_parameter_is_masked_in_a_url(name):
    url = f"https://bucket.example.com/b.tar.gz?X-Amz-Date=20260101T000000Z&{name}={SECRET}&page=2"

    redacted = redact_url(url)

    assert SECRET not in redacted
    assert redacted == (
        f"https://bucket.example.com/b.tar.gz?X-Amz-Date=20260101T000000Z&{name}=***&page=2"
    )


@pytest.mark.parametrize("name", SENSITIVE_PARAMS)
def test_a_credential_named_query_parameter_is_masked_in_text(name):
    text = f"GET https://h/p?{name}={SECRET}&X-Amz-Expires=300 failed: 403"

    assert redact_sensitive_text(text) == (
        f"GET https://h/p?{name}=***&X-Amz-Expires=300 failed: 403"
    )


@pytest.mark.parametrize(
    "name", ["page", "X-Amz-Date", "X-Amz-Expires", "monkey", "tokens_count", "keyword"]
)
def test_other_parameters_are_kept(name):
    url = f"https://h/p?{name}=value"

    assert redact_url(url) == url
    assert redact_sensitive_text(f"see {url}") == f"see {url}"


@pytest.mark.parametrize(
    "password", ["pa/ss", "pa?ss", "pa#ss", "p@ss/w?rd#x", "a/b@c", "/"]
)
def test_a_password_with_url_delimiters_is_masked(password):
    url = f"https://user:{password}@git.example.com:8443/org/repo.git?ref=main"

    assert redact_url(url) == "https://***@git.example.com:8443/org/repo.git?ref=main"
    assert redact_sensitive_text(f"clone of {url} failed") == (
        "clone of https://***@git.example.com:8443/org/repo.git?ref=main failed"
    )


def test_an_at_sign_in_the_path_is_not_taken_for_userinfo():
    url = "https://registry.example.com/@scope/pkg"

    assert redact_url(url) == url
    assert redact_sensitive_text(f"fetching {url}") == f"fetching {url}"


def test_with_a_password_userinfo_runs_to_the_last_at_sign():
    """A password may hold ``@``: the last ``@`` before a host ends it, which
    in a URL with an ``@`` in its path takes the host too, rather than leave
    part of the password."""
    url = f"https://user:{SECRET}@registry.example.com/@scope/pkg"

    assert redact_url(url) == "https://***@scope/pkg"
    assert redact_sensitive_text(url) == "https://***@scope/pkg"


@pytest.mark.parametrize(
    "rendered",
    [
        "{'X-Amz-Security-Token': '%s', 'Content-Type': 'application/json'}",
        '{"client_secret": "%s", "client_id": "opal"}',
        "{'x-api-key': '%s'}",
        '{\\"refresh_token\\": \\"%s\\"}',
        "{'Private-Token': '%s'}",
    ],
)
def test_a_credential_named_key_in_a_dict_repr_or_json_is_masked(rendered):
    text = "fetch config: " + rendered % SECRET

    scrubbed = redact_sensitive_text(text)

    assert SECRET not in scrubbed
    assert "***" in scrubbed
    assert redact_sensitive_text(scrubbed) == scrubbed


def test_other_keys_in_a_dict_repr_are_kept():
    text = "{'Content-Type': 'application/json', 'client_id': 'opal', 'keys': 'a'}"

    assert redact_sensitive_text(text) == text


def test_the_report_of_a_failing_sink_masks_credentials(capsys):
    """Loguru writes a failing sink's record to stderr: its extra values and
    the exception were not masked by the patcher."""
    scrubbing.scrub_handler_error_reports()

    def failing_sink(message):
        raise OSError(f"cannot write https://user:{SECRET}@host/p?token={SECRET}")

    sink_id = logger.add(failing_sink, catch=True)
    try:
        logger.bind(config={"url": f"https://user:{SECRET}@host/p"}).info("hello")
    finally:
        logger.remove(sink_id)

    err = capsys.readouterr().err
    assert "Logging error in Loguru Handler" in err
    assert "OSError" in err
    assert SECRET not in err


def test_reporting_is_installed_once():
    scrubbing.scrub_handler_error_reports()
    from loguru._error_interceptor import ErrorInterceptor

    first = ErrorInterceptor.print
    scrubbing.scrub_handler_error_reports()

    assert ErrorInterceptor.print is first
    assert sys.stderr is not None


def test_a_long_word_is_scanned_in_linear_time():
    """A scheme is at most 32 characters: a long run of letters with no
    ``://`` used to be scanned once from each of its positions."""
    text = "'n': '" + "a" * 200_000

    started = time.monotonic()
    assert redact_sensitive_text(text) == text
    assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    "interceptor_module",
    [None, type(sys)("loguru._error_interceptor")],
    ids=["module gone", "class gone"],
)
def test_a_loguru_without_the_private_error_report_still_starts(
    monkeypatch, interceptor_module
):
    """The replacement of loguru's failing-sink report reaches into a private
    module; a loguru release that moves it must not stop OPAL (or an app built
    on it) from starting: the report is then left as loguru writes it, and a
    WARNING says so, once."""
    monkeypatch.setitem(sys.modules, "loguru._error_interceptor", interceptor_module)
    monkeypatch.setattr(scrubbing, "_warned_about_the_error_report", False)
    warnings = []
    sink_id = logger.add(lambda message: warnings.append(message), level="WARNING")
    try:
        scrubbing.scrub_handler_error_reports()
        scrubbing.scrub_handler_error_reports()
    finally:
        logger.remove(sink_id)

    assert len(warnings) == 1
    assert "not masked" in warnings[0]


def test_a_report_without_a_handler_id_is_still_written(capsys):
    class Interceptor:
        pass

    try:
        raise OSError(f"cannot write https://user:{SECRET}@host/p")
    except OSError as error:
        scrubbing._report_handler_error(
            Interceptor(), {"message": "m"}, exception=error
        )

    err = capsys.readouterr().err
    assert "Logging error in Loguru Handler" in err
    assert SECRET not in err


def test_file_logging_without_loguru_file_sink_names_the_fix(monkeypatch, tmp_path):
    """The masked log file is built on loguru's private FileSink; without it,
    file logging stops with an error that says what to change, rather than an
    ImportError from inside loguru, and no file is written unmasked."""
    monkeypatch.setitem(sys.modules, "loguru._file_sink", None)

    with pytest.raises(RuntimeError, match="OPAL_LOG_TO_FILE") as refused:
        scrubbing.CredentialScrubbingFileSink(tmp_path / "opal.log")

    assert "loguru<0.9" in str(refused.value)
    assert not (tmp_path / "opal.log").exists()
