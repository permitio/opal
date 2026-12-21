"""A logged RetryError shows the error of the last attempt, not tenacity's wrapper.

The patcher configure_logs installs swaps the exception of such a record, so that
``logger.exception`` after a retried call names what failed.
"""

from loguru import logger
from opal_common.logger import _scrub_record_message
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import RetryError, retry, retry_if_result, stop_after_attempt


@retry(stop=stop_after_attempt(2))
def _always_refused() -> None:
    msg = "the store refused it"
    raise LookupError(msg)


@retry(stop=stop_after_attempt(2), retry=retry_if_result(lambda answer: answer is None))
def _never_answers() -> None:
    return None


def test_a_retry_error_is_logged_as_the_last_attempts_error() -> None:
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        try:
            _always_refused()
        except RetryError:
            patched.exception("Failed to save")

    assert "LookupError: the store refused it" in logs.text[0]
    assert "in _always_refused" in logs.text[0]
    assert "RetryError" not in logs.text[0]


def test_a_retry_error_with_no_exception_is_logged_as_it_is() -> None:
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        try:
            _never_answers()
        except RetryError:
            patched.exception("Failed to save")

    assert "RetryError" in logs.text[0]
